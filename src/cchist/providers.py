# SPDX-License-Identifier: MIT
"""多 agent provider 抽象。

不同 AI 编程工具(Claude Code / Codex 等)把会话存成不同格式、不同位置。
每个 provider 负责三件事:
  1. 会话文件在哪(scan_paths)
  2. 怎么从一个文件解析出统一信息(parse)
  3. 用什么命令 resume(resume_cmd)

其余逻辑(回收站/搜索/排序/收藏/导出/UI)全部作用在统一的 Session 上,与 provider 无关。
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sqlite3
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote


def _env_dir(var: str, default: Path) -> Path:
    v = os.environ.get(var)
    return Path(v).expanduser() if v else default


# ---- 文本提取(各家 content 结构不同) ----
def _claude_text(content) -> str:
    if isinstance(content, list):
        return " ".join(
            x.get("text", "") for x in content
            if isinstance(x, dict) and x.get("type") == "text"
        )
    return content or ""


def _codex_text(content) -> str:
    if isinstance(content, list):
        parts = []
        for x in content:
            if isinstance(x, dict) and x.get("type") in ("input_text", "output_text", "text"):
                parts.append(x.get("text", ""))
        return " ".join(parts)
    return content or ""


# 系统/宿主注入的"用户消息"开头:不是真人输入,首末句与轮数都要排除。
# 以 "<" 开头的(Claude 的 <command-*>、Codex 的 <environment_context> 等)在下方统一挡掉;
# 这里列的是纯文本形态的注入(全文见 weekly.INJECTED_PREFIXES 的同源清单)。
_INJECTED_PREFIXES = (
    "# AGENTS.md instructions",
    "Caveat:",
    "This session is being continued from a previous conversation",
    "Another language model started to solve this problem",
    # Codex 宿主协议注入(exec/自动化驱动时"user"其实是宿主程序)
    ">>> ",
    "Host notice:",
    "The following is the Codex agent history",
    "The Codex agent has requested the following",
    "Reviewed Codex session id:",
    "Planned action JSON:",
)


def _is_real_user_text(txt: str) -> bool:
    """过滤系统注入,只留真实用户输入。"""
    txt = txt.strip()
    if not txt:
        return False
    if txt.startswith("<") or txt.startswith(_INJECTED_PREFIXES):
        return False
    if "<command-" in txt or "<local-command" in txt:
        return False
    return True


# ---- 解析结果:一个中性的字典,core 据此构造 Session ----
# 首末句仅用于列表/预览显示(最多展示 300 字)与快速过滤;这里截断以免把 agent 会话
# 里动辄几十 KB 的单条消息整段塞进内存与磁盘缓存。深度检索(全文搜索)另读原文件,不受影响。
_MAX_PREVIEW = 1000


_CLAUDE_PERMISSION_MODES = {"acceptEdits", "auto", "bypassPermissions", "default", "dontAsk", "manual", "plan"}


def _parse_claude(path: str) -> dict:
    cwd = first = last_user = last_assistant = model = ""
    permission_mode = ""
    user_turns = assistant_turns = 0
    with open(path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not cwd and d.get("cwd"):
                cwd = d["cwd"]
            t = d.get("type")
            if t == "permission-mode" and not permission_mode:
                candidate = d.get("permissionMode")
                if candidate in _CLAUDE_PERMISSION_MODES:
                    permission_mode = candidate
            # isMeta / isCompactSummary 是 Claude 自己的系统注入标记(技能正文、
            # 安全拦截提示等),比猜文本前缀可靠,直接跳过
            if t in ("user", "assistant") and (d.get("isMeta") or d.get("isCompactSummary")):
                continue
            if t == "user":
                txt = _claude_text(d.get("message", {}).get("content")).strip().replace("\n", " ")
                if _is_real_user_text(txt):
                    user_turns += 1
                    if not first:
                        first = txt
                    last_user = txt
            elif t == "assistant":
                m = d.get("message", {}).get("model")
                if m and not m.startswith("<"):    # 跳过 "<synthetic>" 等系统占位
                    model = m
                txt = _claude_text(d.get("message", {}).get("content")).strip().replace("\n", " ")
                if txt:
                    assistant_turns += 1
                    last_assistant = txt
    return dict(cwd=cwd, first=first[:_MAX_PREVIEW], last_user=last_user[:_MAX_PREVIEW],
                last_assistant=last_assistant[:_MAX_PREVIEW],
                user_turns=user_turns, assistant_turns=assistant_turns, model=model,
                resume_state={"permission_mode": permission_mode} if permission_mode else {})


def _codex_resume_state(payload: dict) -> dict:
    """取 Codex 日志里可安全重放的 CLI 权限字段，不保存 managed profile。"""
    state = {}
    nested = payload.get("thread_settings") or payload.get("threadSettings")
    sources = [payload]
    if isinstance(nested, dict):
        sources.append(nested)
    approval = next((source.get("approval_policy") for source in sources if source.get("approval_policy")), None)
    if approval in {"on-request", "never"}:
        state["approval_policy"] = approval
    sandbox = next((source.get("sandbox_policy") for source in sources if source.get("sandbox_policy")), None)
    if isinstance(sandbox, dict):
        sandbox = sandbox.get("type")
    if sandbox in {"read-only", "workspace-write", "danger-full-access"}:
        state["sandbox_policy"] = sandbox
    if state.get("approval_policy") == "never" and sandbox == "danger-full-access":
        state["bypass_approvals_and_sandbox"] = True
    return state


def _parse_codex(path: str) -> dict:
    cwd = first = last_user = last_assistant = model = ""
    resume_state = {}
    user_turns = assistant_turns = 0
    with open(path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = d.get("type")
            payload = d.get("payload", {})
            if isinstance(payload, dict):
                for key, value in _codex_resume_state(payload).items():
                    resume_state.setdefault(key, value)
            if t == "turn_context" and payload.get("model"):
                model = payload["model"]
            if t == "session_meta" and not cwd:
                cwd = payload.get("cwd", "")
            elif t == "turn_context" and not cwd:
                cwd = payload.get("cwd", "")
            elif t == "response_item" and payload.get("type") == "message":
                role = payload.get("role")
                txt = _codex_text(payload.get("content")).strip().replace("\n", " ")
                if role == "user":
                    if _is_real_user_text(txt):
                        user_turns += 1
                        if not first:
                            first = txt
                        last_user = txt
                elif role == "assistant":
                    if txt:
                        assistant_turns += 1
                        last_assistant = txt
    return dict(cwd=cwd, first=first[:_MAX_PREVIEW], last_user=last_user[:_MAX_PREVIEW],
                last_assistant=last_assistant[:_MAX_PREVIEW],
                user_turns=user_turns, assistant_turns=assistant_turns, model=model,
                resume_state=resume_state)


def _transcript_claude(path: str, limit: int):
    msgs = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            t = d.get("type")
            if t not in ("user", "assistant") or d.get("isMeta") or d.get("isCompactSummary"):
                continue
            txt = _claude_text(d.get("message", {}).get("content")).strip()
            if not txt or (t == "user" and not _is_real_user_text(txt)):
                continue
            msgs.append({"role": t, "text": txt, "ts": d.get("timestamp", "")})
            if len(msgs) >= limit:
                break
    return msgs


def _transcript_codex(path: str, limit: int):
    msgs = []
    with open(path, encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                d = json.loads(line)
            except json.JSONDecodeError:
                continue
            if d.get("type") != "response_item":
                continue
            payload = d.get("payload", {})
            if payload.get("type") != "message":
                continue
            role = payload.get("role")
            if role not in ("user", "assistant"):
                continue
            txt = _codex_text(payload.get("content")).strip()
            if not txt or (role == "user" and not _is_real_user_text(txt)):
                continue
            msgs.append({"role": role, "text": txt, "ts": d.get("timestamp", "")})
            if len(msgs) >= limit:
                break
    return msgs


class Provider:
    """一个 AI 编程工具的会话适配器。

    大多数工具把一个会话存成一个文件(jsonl),scan/parse/transcript 按文件工作即可;
    但也有把会话集中存在数据库里的(如 MiMoCode),没有可移动/可 stat 的单个文件。
    因此 stat / exists / peek_cwd / search / session_id / delete 都做成可覆盖的钩子,
    默认实现按"一个会话一个文件"处理,库型 provider 覆盖为查询数据库。
    """

    def __init__(self, name, label, root_fn, scan_fn, parse_fn, transcript_fn, resume_fn, available_fn, *,
                 stat_fn=None, exists_fn=None, peek_cwd_fn=None, search_fn=None,
                 session_id_fn=None, trashable=True, delete_fn=None):
        self.name = name              # 内部标识,如 "claude"
        self.label = label            # 展示名,如 "Claude Code"
        self._root = root_fn
        self._scan = scan_fn
        self._parse = parse_fn
        self._transcript = transcript_fn
        self._resume = resume_fn
        self._available = available_fn
        self._stat = stat_fn
        self._exists = exists_fn
        self._peek_cwd = peek_cwd_fn
        self._search = search_fn
        self._session_id = session_id_fn
        self._delete = delete_fn
        self.trashable = trashable    # 会话文件能否移入回收站(库型会话为 False)

    def root(self) -> Path:
        return self._root()

    def available(self) -> bool:
        """该工具的数据目录是否存在(不存在就跳过,不报错)。"""
        return self._available()

    def scan(self) -> list:
        return self._scan() if self.available() else []

    def parse(self, path: str) -> dict:
        return self._parse(path)

    def transcript(self, path: str, limit: int = 500) -> list:
        return self._transcript(path, limit)

    def resume_cmd(self, cwd: str, session_id: str, resume_state: dict | None = None) -> list:
        """返回 resume 用的命令 argv 列表。"""
        return self._resume(cwd, session_id, resume_state or {})

    # ---- 会话定位钩子:默认按"一个会话一个文件" ----
    def stat(self, path: str):
        """返回 (mtime 秒, size 字节),用作解析缓存的失效判据。"""
        if self._stat:
            return self._stat(path)
        st = os.stat(path)
        return st.st_mtime, st.st_size

    def exists(self, path: str) -> bool:
        return self._exists(path) if self._exists else os.path.exists(path)

    def session_id(self, path: str) -> str:
        return self._session_id(path) if self._session_id else _session_id_from_filename(path)

    def peek_cwd(self, path: str, max_lines: int = 200) -> str:
        """只读文件开头若干行尽快取 cwd(忽略目录跳过解析用);取不到返回 ""。"""
        return self._peek_cwd(path, max_lines) if self._peek_cwd else _file_peek_cwd(path, max_lines)

    def search(self, path: str, query_lower: str) -> bool:
        """全文搜索单个会话(query 已小写)。"""
        return self._search(path, query_lower) if self._search else _file_search(path, query_lower)

    def delete(self, session):
        """硬删除一个会话(不进回收站)。不支持删除的 provider 抛 RuntimeError。"""
        if not self._delete:
            raise RuntimeError(f"{self.label} 会话不支持删除")
        self._delete(session)


# ---- 文件型会话的默认钩子 ----
def _session_id_from_filename(path: str) -> str:
    base = os.path.basename(path)
    if base.endswith(".jsonl"):
        base = base[:-6]
    return base


def _file_peek_cwd(path: str, max_lines: int = 200) -> str:
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            for i, line in enumerate(f):
                if i >= max_lines:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("cwd"):
                    return d["cwd"]
                payload = d.get("payload", {})
                if isinstance(payload, dict) and payload.get("cwd"):
                    return payload["cwd"]
    except OSError:
        return ""
    return ""


def _file_search(path: str, query_lower: str) -> bool:
    try:
        with open(path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if query_lower in line.lower():
                    return True
    except OSError:
        return False
    return False


# ---- Claude Code ----
def _claude_root() -> Path:
    return _env_dir("CLAUDE_CONFIG_DIR", Path.home() / ".claude")


def _claude_scan() -> list:
    return glob.glob(os.path.join(str(_claude_root() / "projects"), "*", "*.jsonl"))


# ---- Codex ----
def _codex_root() -> Path:
    return _env_dir("CODEX_HOME", Path.home() / ".codex")


def _codex_scan() -> list:
    # ~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl
    return glob.glob(os.path.join(str(_codex_root() / "sessions"), "*", "*", "*", "rollout-*.jsonl"))


def _codex_session_id(path: str) -> str:
    """Codex 文件名 rollout-<时间>-<uuid>.jsonl,取末尾 uuid(5 段)。"""
    base = _session_id_from_filename(path)
    if base.startswith("rollout-"):
        parts = base.split("-")
        if len(parts) >= 5:
            return "-".join(parts[-5:])
    return base


CLAUDE = Provider(
    name="claude", label="Claude Code",
    root_fn=_claude_root,
    scan_fn=_claude_scan,
    parse_fn=_parse_claude,
    transcript_fn=_transcript_claude,
    resume_fn=lambda cwd, sid, state: [
        "claude", "--resume", sid,
        *(["--dangerously-skip-permissions"] if state.get("permission_mode") == "bypassPermissions"
          else (["--permission-mode", state["permission_mode"]]
                if state.get("permission_mode") in _CLAUDE_PERMISSION_MODES else [])),
    ],
    available_fn=lambda: (_claude_root() / "projects").is_dir(),
)

CODEX = Provider(
    name="codex", label="Codex",
    root_fn=_codex_root,
    scan_fn=_codex_scan,
    parse_fn=_parse_codex,
    transcript_fn=_transcript_codex,
    resume_fn=lambda cwd, sid, state: [
        "codex", "resume", sid,
        *(["--dangerously-bypass-approvals-and-sandbox"]
          if state.get("bypass_approvals_and_sandbox") else []),
        *(["--sandbox", state["sandbox_policy"]]
          if state.get("sandbox_policy") in {"read-only", "workspace-write"}
          and not state.get("bypass_approvals_and_sandbox") else []),
    ],
    available_fn=lambda: (_codex_root() / "sessions").is_dir(),
    session_id_fn=_codex_session_id,
)


# ---- MiMoCode ----
# 会话不是文件,而是集中在 SQLite(~/.local/share/mimocode/mimocode.db)里。
# scan() 返回 "mimo://<session_id>" 这样的伪路径当作会话句柄;所有文件操作钩子
# (stat/exists/peek_cwd/search)都改为只读查询数据库。数据库是活跃工具的运行时状态,
# 这里只读不写;删除走官方 CLI `mimo session delete`(硬删除,无回收站)。
_MIMO_SCHEME = "mimo://"


def _mimo_db() -> Path:
    env = os.environ.get("MIMOCODE_DB")
    if env:
        return Path(env).expanduser()
    xdg = os.environ.get("XDG_DATA_HOME")
    base = Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share"
    return base / "mimocode" / "mimocode.db"


def _mimo_sid(path: str) -> str:
    return path[len(_MIMO_SCHEME):] if path.startswith(_MIMO_SCHEME) else os.path.basename(path)


def _mimo_connect() -> sqlite3.Connection:
    """只读打开(URI mode=ro):MiMoCode 正在运行也不影响,WAL 允许读者并发。"""
    uri = "file:" + quote(str(_mimo_db())) + "?mode=ro"
    try:
        return sqlite3.connect(uri, uri=True)
    except sqlite3.OperationalError as e:
        raise OSError(f"无法打开 MiMoCode 数据库: {e}") from e


def _mimo_ts(ms) -> str:
    if not ms:
        return ""
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _mimo_model(mdata: dict) -> str:
    m = mdata.get("model")
    return m.get("modelID", "") if isinstance(m, dict) else ""


def _mimo_text(part_jsons: list) -> str:
    """拼一条消息里的真实文本 part。synthetic 是系统注入(system-reminder/技能目录等),
    直接跳过——比按前缀猜更可靠;剩下的再过一遍 _is_real_user_text 兜底。"""
    parts = []
    for raw in part_jsons:
        try:
            p = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            continue
        if p.get("synthetic"):
            continue
        txt = (p.get("text") or "").strip()
        if txt:
            parts.append(txt.replace("\n", " "))
    return " ".join(parts)


def _mimo_parse(path: str) -> dict:
    sid = _mimo_sid(path)
    con = _mimo_connect()
    try:
        row = con.execute("SELECT directory FROM session WHERE id=?", (sid,)).fetchone()
        if not row:
            raise OSError(f"MiMoCode 会话不存在: {sid}")
        cwd = row[0] or ""
        # 只统计主 agent 的对话;子 agent(checkpoint-writer 等)的转写不计入轮数
        msgs = con.execute(
            "SELECT id, data FROM message WHERE session_id=? AND agent_id='main'"
            " ORDER BY time_created, id", (sid,)).fetchall()
        parts_by_msg: dict = {}
        for mid, raw in con.execute(
                "SELECT message_id, data FROM part WHERE session_id=?"
                " AND json_extract(data, '$.type')='text' ORDER BY time_created, id", (sid,)):
            parts_by_msg.setdefault(mid, []).append(raw)
    finally:
        con.close()

    first = last_user = last_assistant = model = ""
    user_turns = assistant_turns = 0
    for mid, raw_msg in msgs:
        try:
            mdata = json.loads(raw_msg)
        except (json.JSONDecodeError, TypeError):
            continue
        role = mdata.get("role")
        if role not in ("user", "assistant"):
            continue
        m = _mimo_model(mdata)
        if m:
            model = m
        txt = _mimo_text(parts_by_msg.get(mid, []))
        if role == "user":
            if not _is_real_user_text(txt):
                continue
            user_turns += 1
            if not first:
                first = txt
            last_user = txt
        else:
            if txt:
                assistant_turns += 1
                last_assistant = txt
    return dict(cwd=cwd, first=first[:_MAX_PREVIEW], last_user=last_user[:_MAX_PREVIEW],
                last_assistant=last_assistant[:_MAX_PREVIEW],
                user_turns=user_turns, assistant_turns=assistant_turns, model=model,
                resume_state={})


def _mimo_transcript(path: str, limit: int = 500) -> list:
    sid = _mimo_sid(path)
    con = _mimo_connect()
    msgs = []
    try:
        rows = con.execute(
            "SELECT m.data, p.data, p.time_created FROM message m"
            " JOIN part p ON p.message_id = m.id"
            " WHERE m.session_id=? AND m.agent_id='main'"
            " AND json_extract(p.data, '$.type')='text'"
            " ORDER BY m.time_created, p.time_created", (sid,)).fetchall()
    finally:
        con.close()
    for raw_msg, raw_part, ts in rows:
        try:
            mdata = json.loads(raw_msg)
            p = json.loads(raw_part)
        except (json.JSONDecodeError, TypeError):
            continue
        if p.get("synthetic"):
            continue
        role = mdata.get("role")
        if role not in ("user", "assistant"):
            continue
        txt = (p.get("text") or "").strip()
        if not txt or (role == "user" and not _is_real_user_text(txt)):
            continue
        msgs.append({"role": role, "text": txt, "ts": _mimo_ts(ts)})
        if len(msgs) >= limit:
            break
    return msgs


def _mimo_stat(path: str):
    """(mtime, size) 用作解析缓存失效判据:有新消息时 max(time_updated) 与体量都会变。"""
    sid = _mimo_sid(path)
    con = _mimo_connect()
    try:
        row = con.execute("SELECT time_updated FROM session WHERE id=?", (sid,)).fetchone()
        if not row:
            raise OSError(f"MiMoCode 会话不存在: {sid}")
        msg_mt = con.execute("SELECT MAX(time_updated) FROM message WHERE session_id=?", (sid,)).fetchone()[0]
        size = con.execute("SELECT COALESCE(SUM(LENGTH(data)), 0) FROM part WHERE session_id=?", (sid,)).fetchone()[0]
    finally:
        con.close()
    return max(row[0], msg_mt or 0) / 1000.0, int(size or 0)


def _mimo_exists(path: str) -> bool:
    if not _mimo_db().is_file():
        return False
    con = _mimo_connect()
    try:
        return con.execute("SELECT 1 FROM session WHERE id=?", (_mimo_sid(path),)).fetchone() is not None
    finally:
        con.close()


def _mimo_peek_cwd(path: str, max_lines: int = 200) -> str:
    con = _mimo_connect()
    try:
        row = con.execute("SELECT directory FROM session WHERE id=?", (_mimo_sid(path),)).fetchone()
    finally:
        con.close()
    return (row[0] or "") if row else ""


def _mimo_search(path: str, query_lower: str) -> bool:
    def like(q: str) -> str:
        return "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"

    # 库里的 JSON 可能存原样 UTF-8,也可能是 \uXXXX 转义;两种形态都要能搜到
    escaped = json.dumps(query_lower)[1:-1].lower()
    pats = [like(query_lower)]
    if escaped != query_lower:
        pats.append(like(escaped))
    cond = " OR ".join("LOWER(data) LIKE ? ESCAPE '\\'" for _ in pats)
    con = _mimo_connect()
    try:
        return con.execute(
            f"SELECT 1 FROM part WHERE session_id=? AND ({cond}) LIMIT 1",
            (_mimo_sid(path), *pats)).fetchone() is not None
    finally:
        con.close()


def _mimo_scan() -> list:
    if not _mimo_db().is_file():
        return []
    con = _mimo_connect()
    try:
        rows = con.execute(
            "SELECT id FROM session WHERE parent_id IS NULL ORDER BY time_updated DESC").fetchall()
    finally:
        con.close()
    return [_MIMO_SCHEME + r[0] for r in rows]


def _mimo_delete(session):
    exe = shutil.which("mimo")
    if not exe:
        raise RuntimeError("未找到 mimo 命令,请确认 MiMoCode 已安装并在 PATH 中")
    r = subprocess.run([exe, "session", "delete", session.session_id],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"mimo session delete 失败: {(r.stderr or r.stdout).strip()[:200]}")


MIMO = Provider(
    name="mimo", label="MiMoCode",
    root_fn=_mimo_db,
    scan_fn=_mimo_scan,
    parse_fn=_mimo_parse,
    transcript_fn=_mimo_transcript,
    resume_fn=lambda cwd, sid, state: ["mimo", "--session", sid],
    available_fn=lambda: _mimo_db().is_file(),
    stat_fn=_mimo_stat,
    exists_fn=_mimo_exists,
    peek_cwd_fn=_mimo_peek_cwd,
    search_fn=_mimo_search,
    session_id_fn=_mimo_sid,
    trashable=False,   # 库型会话不进回收站;删除走 `mimo session delete`(硬删除)
    delete_fn=_mimo_delete,
)

# ---- Antigravity (agy) ----
# 每个会话一个独立 SQLite 文件 ~/.gemini/antigravity-cli/conversations/<uuid>.db,
# 文件即会话(文件型钩子全部走默认实现)。会话内容是 protobuf 编码的 steps 行:
#   step_type 14=用户消息、15=助手回复;时间戳是 {秒,纳秒} 对;工作目录以 file:// URI 出现。
# 这些字段号没有官方公开 schema,是按真实数据逆向的,agy 升级可能变——因此解析做两层:
# 按已知字段路径精取,取不到再降级为"最长正文字符串"启发式,格式变了也尽量有内容。
_AGY_STEP_USER = 14
_AGY_STEP_ASSISTANT = 15
_AGY_MODEL_RE = re.compile(r"^(gemini|claude|gpt|kimi|glm|sonnet|opus|qwen)[\w.-]*$", re.I)


def _agy_root() -> Path:
    return _env_dir("AGY_HOME", Path.home() / ".gemini" / "antigravity-cli")


def _agy_scan() -> list:
    return glob.glob(os.path.join(str(_agy_root() / "conversations"), "*.db"))


def _agy_connect(path: str) -> sqlite3.Connection:
    uri = "file:" + quote(str(path)) + "?mode=ro"
    try:
        return sqlite3.connect(uri, uri=True)
    except sqlite3.OperationalError as e:
        raise OSError(f"无法打开 Antigravity 会话库: {e}") from e


def _pb_parse(buf: bytes) -> dict:
    """极简 protobuf 解析:{字段号: [值...]}。值为 int(varint)或 bytes(len-delimited)。
    只支持会话数据用到的两种 wire type;遇未知类型就停,宁可少解析也不错位。"""
    fields: dict = {}
    i, n = 0, len(buf)
    while i < n:
        tag, shift = 0, 0
        while True:
            if i >= n:
                return fields
            b = buf[i]
            i += 1
            tag |= (b & 0x7F) << shift
            if not b & 0x80:
                break
            shift += 7
        field_no, wire = tag >> 3, tag & 7
        if wire == 0:
            v, shift = 0, 0
            while True:
                if i >= n:
                    return fields
                b = buf[i]
                i += 1
                v |= (b & 0x7F) << shift
                if not b & 0x80:
                    break
                shift += 7
            fields.setdefault(field_no, []).append(v)
        elif wire == 2:
            ln, shift = 0, 0
            while True:
                if i >= n:
                    return fields
                b = buf[i]
                i += 1
                ln |= (b & 0x7F) << shift
                if not b & 0x80:
                    break
                shift += 7
            fields.setdefault(field_no, []).append(buf[i:i + ln])
            i += ln
        elif wire == 5:
            i += 4
        elif wire == 1:
            i += 8
        else:
            break
    return fields


def _pb_strings(buf: bytes, depth: int = 0) -> list:
    """递归收集 (路径, 文本)。路径是字段号链,如 "19.2"。

    注意 protobuf 的"看起来像字符串"判定有陷阱:嵌套子消息的标签/长度字节
    恰好落在可打印 ASCII 时(如长 URI 的情况),整段会被误认成字符串——所以
    无论认不认成字符串都继续往里递归,宁可多解析一层。"""
    out = []
    for field_no, values in _pb_parse(buf).items():
        for v in values:
            if isinstance(v, bytes):
                try:
                    s = v.decode("utf-8")
                except UnicodeDecodeError:
                    s = None
                if s and all(c.isprintable() or c in "\n\t" for c in s):
                    out.append((str(field_no), s))
                if depth < 3 and len(v) > 2:
                    out.extend((f"{field_no}.{p}", x) for p, x in _pb_strings(v, depth + 1))
    return out


def _agy_ts(raw) -> float | None:
    """时间戳子消息:{1: 秒, 2: 纳秒}。"""
    if not raw or not isinstance(raw, bytes):
        return None
    sub = _pb_parse(raw)
    sec = sub.get(1, [0])[0]
    return sec + sub.get(2, [0])[0] / 1e9 if sec else None


def _agy_longest_prose(strings: list) -> str:
    """降级启发式:排除 ID/URI/键名类短字符串,取最长的正文。"""
    best = ""
    for _, s in strings:
        t = s.strip()
        if t.startswith(("file://", "<")) or t in ("sessionID",):
            continue
        if len(t) < 3 or t.startswith("chatcmpl_") or re.fullmatch(r"[A-Za-z0-9_-]{8,}", t):
            continue
        if len(t) > len(best):
            best = t
    return best


def _agy_text(payload: bytes, role: str) -> str:
    """正文提取:用户消息在 f19.f2/f3,助手正文在 f20.f1/f8。
    助手的工具调用步只有 f20.f7(调用信封,无 f1/f8)——结构认识但没正文就返回空跳过,
    不当成对话内容;只有整个结构对不上(schema 漂移)才降级为最长正文启发式。"""
    top = _pb_parse(payload)
    sub_msgs = top.get(19 if role == "user" else 20, [])
    keys = (2, 3) if role == "user" else (1, 8)
    candidates = []
    for raw in sub_msgs:
        if isinstance(raw, bytes):
            sub = _pb_parse(raw)
            candidates += [v.decode("utf-8", "ignore")
                           for k in keys for v in sub.get(k, []) if isinstance(v, bytes)]
    if candidates:
        return max(candidates, key=len).strip().replace("\n", " ")
    if sub_msgs:
        return ""
    return _agy_longest_prose(_pb_strings(payload)).strip().replace("\n", " ")


def _agy_file_uri(strings: list) -> str:
    """找 file:// URI 取工作目录。优先纯净匹配;带框字节污染的(如 "b@file://…")
    作为兜底,避免消息正文里恰好提到 file:// 链接时被误当成 cwd。"""
    fallback = ""
    for _, s in strings:
        if s.startswith("file://"):
            return s[len("file://"):]
        if not fallback and "file://" in s:
            fallback = s[s.find("file://"):]
    return fallback


def _agy_messages(path: str):
    """按 idx 顺序产出 (role, text, ts_float)。transcript 与 weekly 共用。"""
    con = _agy_connect(path)
    try:
        rows = con.execute(
            "SELECT idx, step_type, metadata, step_payload FROM steps ORDER BY idx").fetchall()
    finally:
        con.close()
    for _idx, step_type, meta, payload in rows:
        role = {_AGY_STEP_USER: "user", _AGY_STEP_ASSISTANT: "assistant"}.get(step_type)
        if role is None or not payload:
            continue
        text = _agy_text(payload, role)
        if not text:
            continue
        ts = _agy_ts(_pb_parse(meta).get(1, [None])[0]) if meta else None
        yield role, text, ts


def _agy_parse(path: str) -> dict:
    first = last_user = last_assistant = ""
    user_turns = assistant_turns = 0
    cwd = _agy_file_uri(_pb_strings(_read_agy_payloads(path)))
    for role, text, _ts in _agy_messages(path):
        if role == "user":
            if not _is_real_user_text(text):
                continue
            user_turns += 1
            if not first:
                first = text
            last_user = text
        else:
            assistant_turns += 1
            last_assistant = text
    model = _agy_model(path)
    return dict(cwd=cwd, first=first[:_MAX_PREVIEW], last_user=last_user[:_MAX_PREVIEW],
                last_assistant=last_assistant[:_MAX_PREVIEW],
                user_turns=user_turns, assistant_turns=assistant_turns, model=model,
                resume_state={})


def _read_agy_payloads(path: str) -> bytes:
    """全部 step_payload 拼接,用于扫 file:// URI 等全局信息。"""
    con = _agy_connect(path)
    try:
        return b"".join(b for (b,) in con.execute(
            "SELECT step_payload FROM steps WHERE step_payload IS NOT NULL") if b)
    finally:
        con.close()


def _agy_model(path: str) -> str:
    """从元数据 blob 的字符串里认模型名(如 gemini-4-argon)。"""
    con = _agy_connect(path)
    try:
        blobs = [b for (b,) in con.execute(
            "SELECT data FROM executor_metadata WHERE data IS NOT NULL")
            ] + [b for (b,) in con.execute(
            "SELECT data FROM gen_metadata WHERE data IS NOT NULL")]
    finally:
        con.close()
    for blob in blobs:
        for _, s in _pb_strings(blob):
            if _AGY_MODEL_RE.match(s):
                return s
    return ""


def _agy_transcript(path: str, limit: int = 500) -> list:
    msgs = []
    for role, text, ts in _agy_messages(path):
        if role == "user" and not _is_real_user_text(text):
            continue
        msgs.append({"role": role, "text": text,
                     "ts": datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                     if ts else ""})
        if len(msgs) >= limit:
            break
    return msgs


def _agy_search(path: str, query_lower: str) -> bool:
    needle = query_lower.encode("utf-8")
    con = _agy_connect(path)
    try:
        for (blob,) in con.execute("SELECT step_payload FROM steps WHERE step_payload IS NOT NULL"):
            if blob and needle in blob.lower():
                return True
    finally:
        con.close()
    return False


def _agy_peek_cwd(path: str, max_lines: int = 200) -> str:
    return _agy_file_uri(_pb_strings(_read_agy_payloads(path)))


AGY = Provider(
    name="agy", label="Antigravity",
    root_fn=_agy_root,
    scan_fn=_agy_scan,
    parse_fn=_agy_parse,
    transcript_fn=_agy_transcript,
    resume_fn=lambda cwd, sid, state: ["agy", "--conversation", sid],
    available_fn=lambda: (_agy_root() / "conversations").is_dir(),
    peek_cwd_fn=_agy_peek_cwd,
    search_fn=_agy_search,
    session_id_fn=lambda p: os.path.splitext(os.path.basename(p))[0],
)

ALL = [CLAUDE, CODEX, MIMO, AGY]


def get(name: str) -> Provider:
    for p in ALL:
        if p.name == name:
            return p
    return CLAUDE
