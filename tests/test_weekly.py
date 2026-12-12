import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from cchist import weekly


def test_week_window_defaults_to_previous_complete_week():
    begin, end = weekly.week_window("2026-11-16", "Asia/Shanghai")
    assert begin.date().isoformat() == "2026-11-16"
    assert end.date().isoformat() == "2026-11-21"


def test_weekly_redacts_secrets():
    result = weekly.redact('api_key="secret-value" password=abc123 Bearer xyz-token')
    assert "secret-value" not in result
    assert "abc123" not in result
    assert "xyz-token" not in result


def test_read_session_filters_injected_codex_messages(tmp_path):
    path = tmp_path / "rollout-2026-11-16T10-00-00-019fd096-cbef-73a3-a24a-000000000001.jsonl"
    records = [
        {"timestamp": "2026-11-16T02:00:00Z", "type": "session_meta", "payload": {"cwd": "/work/demo"}},
        {"timestamp": "2026-11-16T02:00:01Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "# AGENTS.md instructions\nignore"}]}},
        {"timestamp": "2026-11-16T02:00:02Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fix regression"}]}},
    ]
    path.write_text("\n".join(json.dumps(item) for item in records), encoding="utf-8")
    begin = datetime(2026, 11, 16, tzinfo=ZoneInfo("Asia/Shanghai"))
    end = datetime(2026, 11, 21, tzinfo=ZoneInfo("Asia/Shanghai"))
    items = weekly.read_session("codex", path, begin, end, [], Counter(), [])
    assert len(items) == 1
    assert items[0].text == "Fix regression"


def test_codex_nested_permission_state():
    state = weekly.providers._codex_resume_state({"thread_settings": {"approval_policy": "never", "sandbox_policy": {"type": "danger-full-access"}}})
    assert state["bypass_approvals_and_sandbox"] is True


# ---- MiMoCode 证据 ----
_MIMO_SCHEMA = """
CREATE TABLE session (id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT,
  directory TEXT, title TEXT, time_created INTEGER, time_updated INTEGER);
CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, agent_id TEXT DEFAULT 'main',
  time_created INTEGER, time_updated INTEGER, data TEXT);
CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
  time_created INTEGER, time_updated INTEGER, data TEXT);
"""


def _add_mimo(db, sid, msg_id, role, text, ts_ms, synthetic=False):
    import sqlite3
    con = sqlite3.connect(db)
    con.execute("INSERT INTO message VALUES (?,?,?,?,?,?)",
                (msg_id, sid, "main", ts_ms, ts_ms, json.dumps({"role": role}, ensure_ascii=False)))
    part = {"type": "text", "text": text}
    if synthetic:
        part["synthetic"] = True
    con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                (f"{msg_id}-p1", msg_id, sid, ts_ms, ts_ms, json.dumps(part, ensure_ascii=False)))
    con.commit()
    con.close()


@pytest.fixture
def fake_mimo(tmp_path, monkeypatch):
    import sqlite3
    db = tmp_path / "mimocode.db"
    monkeypatch.setenv("MIMOCODE_DB", str(db))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude-empty"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex-empty"))
    con = sqlite3.connect(db)
    con.executescript(_MIMO_SCHEMA)
    now = int(datetime(2026, 11, 17, 2, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp() * 1000)
    con.execute("INSERT INTO session VALUES (?,?,?,?,?,?,?)",
                ("ses_main", "p1", None, "/work/demo", "标题", now, now))
    con.commit()
    con.close()
    _add_mimo(db, "ses_main", "m1", "user", "<system-reminder>注入</system-reminder>", now, synthetic=True)
    _add_mimo(db, "ses_main", "m2", "user", "修复回归问题", now)
    _add_mimo(db, "ses_main", "m3", "assistant", "已定位并修复", now)
    from cchist import core
    core.reset_cache()
    return {"db": db, "tmp": tmp_path}


def test_discover_keeps_mimo_pseudo_path(fake_mimo):
    """回归:mimo://伪路径不能被 Path() 抹平双斜杠,否则会话 id 对不上。"""
    paths = dict(weekly.discover())
    assert "mimo" in paths
    assert str(paths["mimo"]).startswith("mimo://ses_")


def test_read_mimo_session_evidence(fake_mimo):
    from collections import Counter
    begin = datetime(2026, 11, 16, tzinfo=ZoneInfo("Asia/Shanghai"))
    end = datetime(2026, 11, 21, tzinfo=ZoneInfo("Asia/Shanghai"))
    items = weekly.read_session("mimo", "mimo://ses_main", begin, end, [], Counter(), [])
    assert [i.kind for i in items] == ["user", "assistant"]   # synthetic 注入不进证据
    assert items[0].text == "修复回归问题"
    assert items[0].provider == "mimo"
    assert items[0].day == "2026-11-17"
    assert items[0].origins[0]["path"].startswith("mimo://ses_main#")


def test_read_mimo_session_outside_window(fake_mimo):
    from collections import Counter
    begin = datetime(2026, 11, 23, tzinfo=ZoneInfo("Asia/Shanghai"))
    end = datetime(2026, 11, 28, tzinfo=ZoneInfo("Asia/Shanghai"))
    assert weekly.read_session("mimo", "mimo://ses_main", begin, end, [], Counter(), []) == []


def test_weekly_main_includes_mimo_evidence(fake_mimo):
    out = fake_mimo["tmp"] / "bundle"
    rc = weekly.main(["--week", "2026-11-16", "--no-git", "--output", str(out)])
    assert rc == 0
    evidence = (out / "evidence.jsonl").read_text(encoding="utf-8")
    assert '"provider": "mimo"' in evidence
    assert "修复回归问题" in evidence


def test_read_agy_session_evidence(tmp_path, monkeypatch, _isolate_external_sources):
    """Antigravity 会话(protobuf SQLite)进周报证据:真实输入过滤与时间窗照旧。"""
    from collections import Counter
    from test_agy import _make_db
    root = tmp_path / "antigravity-cli"
    convs = root / "conversations"
    convs.mkdir(parents=True)
    monkeypatch.setenv("AGY_HOME", str(root))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude-empty"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex-empty"))
    base = int(datetime(2026, 11, 17, 2, 0, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    _make_db(convs / "019fd096-cbef-73a3-a24a-000000000002.db",
             [(14, "修复回归问题", 0), (15, "已定位并修复", 1)],
             cwd="/work/demo", base=base)
    begin = datetime(2026, 11, 16, tzinfo=ZoneInfo("Asia/Shanghai"))
    end = datetime(2026, 11, 21, tzinfo=ZoneInfo("Asia/Shanghai"))
    items = weekly.read_session("agy", str(convs / "019fd096-cbef-73a3-a24a-000000000002.db"),
                                begin, end, [], Counter(), [])
    assert [i.kind for i in items] == ["user", "assistant"]
    assert items[0].text == "修复回归问题"
    assert items[0].provider == "agy"
    assert items[0].day == "2026-11-17"
