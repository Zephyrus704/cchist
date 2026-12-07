import json
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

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
