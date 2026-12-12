# SPDX-License-Identifier: MIT
"""整理本机 Claude/Codex/MiMoCode 会话为可追溯的周报材料，不调用模型或网络。"""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import core, providers


@dataclass
class Evidence:
    id: str
    timestamp: str
    day: str
    provider: str
    session_id: str
    project: str
    kind: str
    text: str
    truncated: bool
    origins: list[dict]


# 注入前缀清单与 providers 同源——providers 的判定还会挡掉 "<" 开头的系统注入
# (<environment_context> / <system-reminder> 等),这里不再重复列。
INJECTED_PREFIXES = providers._INJECTED_PREFIXES
SECRET_ASSIGNMENT = re.compile(
    r"(?i)([\"']?[\w-]*(?:api[_-]?key|access[_-]?key|secret|password|passwd|token)"
    r"[\"']?\s*[:=]\s*)([\"'])(.*?)(\2)"
)
SECRET_BARE = re.compile(r"(?im)(\b[\w-]*(?:api[_-]?key|access[_-]?key|secret|password|passwd|token)\s*=\s*)([^\s\"';,]+)")
VERIFICATION = re.compile(r"(?i)(\b\d+\s+(?:passed|failed|errors?|skipped)\b|\b(?:pytest|ruff|unittest)\b.*\b(?:passed|failed|error)\b|退出代码\s*[:：]?\s*\d+)")


def week_window(start: str | None, timezone: str):
    zone = ZoneInfo(timezone)
    today = datetime.now(zone).date()
    monday = date.fromisoformat(start) if start else today - timedelta(days=today.weekday() + 7)
    if monday.weekday() != 0:
        raise ValueError("--week 必须是周一日期，例如 2026-11-16")
    return datetime.combine(monday, time.min, zone), datetime.combine(monday + timedelta(days=5), time.min, zone)


def redact(text: str) -> str:
    text = re.sub(r"-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----", "[私钥已遮盖]", text, flags=re.DOTALL)
    text = SECRET_ASSIGNMENT.sub(lambda m: m[1] + m[2] + "[已遮盖]" + m[2], text)
    text = SECRET_BARE.sub(lambda m: m[1] + "[已遮盖]", text)
    text = re.sub(r"(?i)(\bBearer\s+)\S+", r"\1[已遮盖]", text)
    return re.sub(r"\bsk-[A-Za-z0-9_-]{16,}\b", "[密钥已遮盖]", text)


def clipped(text: str, limit: int):
    text = redact(text.strip())
    if len(text) <= limit:
        return text, False
    head = limit * 3 // 4
    return text[:head] + "\n[中间截断；完整内容请按来源行定位]\n" + text[-(limit - head):], True


def _content(content) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") in {"text", "input_text", "output_text"})


def _real_user(text: str) -> bool:
    return providers._is_real_user_text(text)


def _parts(provider: str, record: dict):
    if provider == "claude":
        if record.get("type") not in {"user", "assistant"} or record.get("isMeta") or record.get("isCompactSummary"):
            return []
        role = record["type"]
        text = _content(record.get("message", {}).get("content"))
    else:
        payload = record.get("payload", {})
        if record.get("type") != "response_item" or payload.get("type") != "message" or payload.get("role") not in {"user", "assistant"}:
            return []
        role = payload["role"]
        text = _content(payload.get("content"))
    if not text.strip() or (role == "user" and not _real_user(text)):
        return []
    return [(role, text)]


def _timestamp(record: dict):
    value = record.get("timestamp")
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _session_id(path, provider: str):
    return core._session_id_from_path(str(path), provider)


def discover():
    """返回 (provider, path) 列表。path 一律保持字符串形态:MiMo 的 "mimo://ses_…"
    伪路径不能过 Path(),否则双斜杠被抹平,会话 id 就对不上了。"""
    paths = set()
    for provider in providers.ALL:
        for path in provider.scan():
            paths.add((provider.name, str(path)))
        if provider.name == "codex":
            archive = provider.root() / "archived_sessions"
            if archive.is_dir():
                paths.update((provider.name, str(path)) for path in archive.rglob("*.jsonl"))
    return sorted(paths, key=lambda item: (item[0], item[1]))


def _project_selected(cwd: str, selectors: list[str]):
    if not selectors:
        return True
    path = Path(cwd) if cwd else None
    for selector in selectors:
        selected = Path(selector).expanduser()
        if selected.is_absolute():
            try:
                if path and path.resolve().is_relative_to(selected.resolve()):
                    return True
            except (OSError, ValueError):
                pass
        elif cwd == selector or (cwd and Path(cwd).name == selector) or (cwd and selector in Path(cwd).parts):
            return True
    return False


def _make_evidence(kind, text, timestamp, sid, cwd, provider, origin_path, position, tz):
    rendered, truncated = clipped(text, 2500)
    digest = hashlib.sha256(f"{kind}\0{rendered}".encode()).hexdigest()[:12]
    local = timestamp.astimezone(tz)
    return Evidence(
        id=f"E-{digest}-{position}", timestamp=local.isoformat(),
        day=local.date().isoformat(), provider=provider,
        session_id=sid, project=cwd or "(未知项目)", kind=kind, text=rendered,
        truncated=truncated,
        origins=[{"path": str(origin_path), "line": position, "provider": provider, "session_id": sid}],
    )


def _read_mimo_session(path: str, begin, end, selectors, stats, warnings):
    """MiMo 会话在 SQLite 库里而非文件:只读查询 message/part 取文本证据。
    与文件管线同一套过滤(真实用户输入、时间窗、项目筛选)与证据形态。"""
    result = []
    sid = providers._mimo_sid(path)
    try:
        con = providers._mimo_connect()
    except OSError as exc:
        warnings.append(f"会话读取失败：{path}：{type(exc).__name__}")
        stats["sessions_scanned"] += 1
        return result
    try:
        row = con.execute("SELECT directory FROM session WHERE id=?", (sid,)).fetchone()
        cwd = (row[0] or "") if row else ""
        rows = con.execute(
            "SELECT m.data, p.data, p.time_created FROM message m"
            " JOIN part p ON p.message_id = m.id"
            " WHERE m.session_id=? AND m.agent_id='main'"
            " AND json_extract(p.data, '$.type')='text'"
            " ORDER BY p.time_created, p.id", (sid,)).fetchall()
    except sqlite3.Error as exc:
        warnings.append(f"会话读取失败：{path}：{type(exc).__name__}")
        stats["sessions_scanned"] += 1
        return result
    finally:
        con.close()
    for index, (raw_msg, raw_part, ms) in enumerate(rows, 1):
        try:
            role = json.loads(raw_msg).get("role")
            part = json.loads(raw_part)
        except (json.JSONDecodeError, TypeError):
            stats["invalid_json"] += 1
            continue
        text = part.get("text") or ""
        if part.get("synthetic") or role not in ("user", "assistant"):
            continue
        if role == "user" and not _real_user(text):
            continue
        timestamp = datetime.fromtimestamp(ms / 1000, timezone.utc) if ms else None
        if timestamp is None or not begin <= timestamp < end:
            continue
        if not _project_selected(cwd, selectors):
            continue
        result.append(_make_evidence(role, text, timestamp, sid, cwd, "mimo",
                                     f"{path}#{index}", index, begin.tzinfo))
    stats["sessions_scanned"] += 1
    return result


def _read_agy_session(path: str, begin, end, selectors, stats, warnings):
    """Antigravity 会话是 protobuf 编码的 SQLite 文件,复用 providers 的解码器取消息。"""
    result = []
    sid = providers.AGY.session_id(path)
    try:
        cwd = providers._agy_file_uri(providers._pb_strings(providers._read_agy_payloads(path)))
        rows = list(providers._agy_messages(path))
    except OSError as exc:
        warnings.append(f"会话读取失败：{path}：{type(exc).__name__}")
        stats["sessions_scanned"] += 1
        return result
    for index, (kind, text, ts) in enumerate(rows, 1):
        if kind == "user" and not _real_user(text):
            continue
        timestamp = datetime.fromtimestamp(ts, timezone.utc) if ts else None
        if timestamp is None or not begin <= timestamp < end:
            continue
        if not _project_selected(cwd, selectors):
            continue
        result.append(_make_evidence(kind, text, timestamp, sid, cwd, "agy",
                                     path, index, begin.tzinfo))
    stats["sessions_scanned"] += 1
    return result


def read_session(provider: str, path, begin: datetime, end: datetime, selectors: list[str], stats: Counter, warnings: list[str]):
    if provider == "mimo":
        return _read_mimo_session(str(path), begin, end, selectors, stats, warnings)
    if provider == "agy":
        return _read_agy_session(str(path), begin, end, selectors, stats, warnings)
    result = []
    sid = _session_id(path, provider)
    cwd = ""
    try:
        with Path(path).open(encoding="utf-8", errors="ignore") as stream:
            for line_number, line in enumerate(stream, 1):
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    stats["invalid_json"] += 1
                    continue
                if not cwd:
                    if provider == "claude":
                        cwd = record.get("cwd", "")
                    else:
                        cwd = record.get("payload", {}).get("cwd", "")
                timestamp = _timestamp(record)
                if timestamp is None or not begin <= timestamp < end:
                    continue
                if not _project_selected(cwd, selectors):
                    continue
                for kind, text in _parts(provider, record):
                    result.append(_make_evidence(kind, text, timestamp, sid, cwd, provider,
                                                path, line_number, begin.tzinfo))
    except (OSError, UnicodeError) as exc:
        warnings.append(f"会话读取失败：{path}：{type(exc).__name__}")
    stats["sessions_scanned"] += 1
    return result


def deduplicate(items: list[Evidence], stats: Counter):
    unique = {}
    for item in sorted(items, key=lambda x: (x.timestamp, x.id)):
        key = (item.day, item.project, item.kind, " ".join(item.text.split()))
        if item.truncated or len(item.text) < 80:
            key += (item.provider, item.session_id, item.timestamp)
        if key in unique:
            unique[key].origins.extend(item.origins)
            stats["duplicates_merged"] += 1
        else:
            unique[key] = item
    return list(unique.values())


def git_evidence(projects: list[str], begin: datetime, end: datetime, warnings: list[str]):
    result, roots = [], set()
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    for project in {p for p in projects if p and p != "(未知项目)"}:
        folder = Path(project)
        if not folder.is_absolute() or not folder.is_dir():
            continue
        try:
            root = subprocess.run(["git", "-C", str(folder), "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10, env=env)
            if root.returncode:
                continue
            repo = root.stdout.strip()
            if repo in roots:
                continue
            roots.add(repo)
            log = subprocess.run(["git", "-C", repo, "log", "--all", f"--since={begin.isoformat()}", f"--until={end.isoformat()}", "--format=%H%x09%cI%x09%s", "--no-show-signature"], capture_output=True, text=True, timeout=30, env=env)
            for line in log.stdout.splitlines():
                fields = line.split("\t", 2)
                if len(fields) == 3:
                    result.append({"repository": repo, "commit": fields[0], "commit_date": fields[1], "subject": redact(fields[2]), "evidence_type": "commit_not_workday_proof"})
        except (OSError, subprocess.TimeoutExpired):
            warnings.append(f"Git读取超时或不可用：{project}")
    return result


def write_bundle(output: Path, items: list[Evidence], commits: list[dict], begin: datetime, end: datetime, stats: Counter, warnings: list[str], selectors: list[str]):
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    days = output / "days"
    days.mkdir(mode=0o700)
    with (output / "evidence.jsonl").open("x", encoding="utf-8") as stream:
        for item in items:
            stream.write(json.dumps(asdict(item), ensure_ascii=False) + "\n")
    (output / "git.json").write_text(json.dumps(commits, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    by_day = {}
    for item in items:
        by_day.setdefault(item.day, []).append(item)
    for offset in range(5):
        day = (begin.date() + timedelta(days=offset)).isoformat()
        rows = by_day.get(day, [])
        lines = [f"# {day}", "", f"证据数：{len(rows)}。正文已截断，结论需回查来源。", ""]
        for item in rows:
            lines.append(f"- {item.timestamp} | {item.project} | {item.provider} | {item.kind} | {item.id}: {item.text.replace(chr(10), ' ')}")
        (days / f"{day}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    groups = {}
    for item in items:
        groups.setdefault((item.day, item.project, item.provider, item.session_id), []).append(item)
    index = ["# 按日/项目/会话的摘要索引", "", "先读这里定位工作，再按 E 编号回查 days/ 和 evidence.jsonl。", ""]
    for key, rows in sorted(groups.items()):
        index.append(f"## {' | '.join(key)}")
        for item in rows[:2] + rows[-1:]:
            index.append(f"- {item.id}: {item.text.replace(chr(10), ' ')[:420]}")
        index.append("")
    (output / "session_index.md").write_text("\n".join(index), encoding="utf-8")
    daily = {day: len(by_day.get(day, [])) for day in [(begin.date() + timedelta(days=i)).isoformat() for i in range(5)]}
    metadata = {"week_start": begin.date().isoformat(), "week_end_exclusive": end.date().isoformat(), "timezone": str(begin.tzinfo), "projects_filter": selectors, "stats": dict(stats), "daily": daily, "evidence_count": len(items), "git_commit_count": len(commits), "warnings": warnings, "generated_at": datetime.now(begin.tzinfo).isoformat()}
    (output / "manifest.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output / "README.md").write_text("\n".join([f"# 周报材料 {begin.date()}—{end.date() - timedelta(days=1)}", "", f"证据：{len(items)}条；Git补充：{len(commits)}条；警告：{len(warnings)}项。", "", "本目录仅整理本机 Claude/Codex/MiMoCode 记录，未调用模型；助手自述不是单独的完成证明。", "", "## 产物", "", "- session_index.md：按会话定位；days/：逐日证据；evidence.jsonl：结构化证据。", "- 总结提示词.md：交给 Claude/Codex 生成每日填报.md和证据说明.md。", "- 工时必须由本人确认，不按在线时长、Token或消息数量推算。", "", "## 警告", ""] + [f"- {w}" for w in warnings] + (["- 无读取错误。"] if not warnings else [])) + "\n", encoding="utf-8")
    prompt = f"""# 每周工时填报总结

请读取本目录，整理 {begin.date()} 至 {end.date() - timedelta(days=1)}（周一至周五）的工作。

先读 README.md、manifest.json、session_index.md，再按需回查 days/ 和 evidence.jsonl。只总结有证据的实际工作，区分需求、开发、排查、测试和未验收事项；合并多窗口同一任务，不把历史回顾记到当前日期，不把助手说完成当作验证通过，不按在线时长或Token推算工时。

输出：
1. `每日填报.md`：周一至周五每天写 2–3 句，简要交代工作目标、关键推进或排查过程、结果及未完成事项；多个项目可分句或用分号连接，内容充实但避免流水账，不写路径、命令、序列号或敏感信息，工时留给本人填写；无记录日写“未找到足够记录，待补充”。
2. `证据说明.md`：按日期列工作项，引用 E 编号或 Git 提交，注明证据强度和待本人确认项。

只在本目录生成上述两个文件，不修改源项目、会话记录或其它文件。
"""
    (output / "总结提示词.md").write_text(prompt, encoding="utf-8")
    (output / "填报草稿.md").write_text("# 每日工时填报草稿\n\n工时由本人确认，不自动推算。\n\n" + "\n".join(f"- {(begin.date() + timedelta(days=i)).isoformat()}：" for i in range(5)) + "\n", encoding="utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--week", help="周一日期，默认上一完整工作周")
    parser.add_argument("--timezone", default="Asia/Shanghai")
    parser.add_argument("--project", action="append", default=[], help="项目目录或项目名，可重复")
    parser.add_argument("--output", type=Path, help="新输出目录；已存在则拒绝覆盖")
    parser.add_argument("--no-git", action="store_true")
    args = parser.parse_args(argv)
    try:
        begin, end = week_window(args.week, args.timezone)
        output = args.output or (Path.home() / ".cchist" / "weekly" / f"{begin.date()}-{datetime.now().strftime('%Y%m%d-%H%M%S')}")
        if output.exists():
            raise ValueError(f"输出目录已存在，拒绝覆盖：{output}")
        paths = discover()
        stats, warnings, items = Counter(), [], []
        for provider, path in paths:
            items.extend(read_session(provider, path, begin, end, args.project, stats, warnings))
        items = deduplicate(items, stats)
        projects = sorted({item.project for item in items})
        commits = [] if args.no_git else git_evidence(projects, begin, end, warnings)
        write_bundle(output, items, commits, begin, end, stats, warnings, args.project)
        print(f"材料已生成：{output.resolve()}\n{len(items)}条证据，{len(commits)}条Git补充，{len(warnings)}项警告。")
        return 0
    except (OSError, ValueError, ZoneInfoNotFoundError) as exc:
        print(f"整理失败：{exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
