# SPDX-License-Identifier: MIT
"""Antigravity (agy) provider 测试:手工编码 protobuf 造出会话库,不依赖真实会话数据。"""
import sqlite3

import pytest


# ---- 最小 protobuf 编码器(与 providers 的 _pb_parse 对偶) ----
def _varint(v: int) -> bytes:
    out = bytearray()
    while True:
        b = v & 0x7F
        v >>= 7
        out.append(b | 0x80 if v else b)
        if not v:
            return bytes(out)


def _f_varint(field, v):
    return _varint((field << 3) | 0) + _varint(v)


def _f_str(field, s):
    b = s.encode("utf-8")
    return _varint((field << 3) | 2) + _varint(len(b)) + b


def _f_msg(field, body):
    return _varint((field << 3) | 2) + _varint(len(body)) + body


SCHEMA = """
CREATE TABLE steps (idx integer PRIMARY KEY, step_type integer, status integer,
  has_subtrajectory numeric, metadata blob, error_details blob, permissions blob,
  task_details blob, render_info blob, step_payload blob, step_format integer);
CREATE TABLE executor_metadata (idx integer PRIMARY KEY, data blob);
CREATE TABLE gen_metadata (idx integer PRIMARY KEY, data blob, size integer);
"""


def _user_payload(text, cwd):
    return _f_msg(19, _f_str(2, text) + _f_str(3, text) + _f_msg(12, _f_str(12, f"file://{cwd}")))


def _assistant_payload(text):
    return _f_msg(20, _f_str(1, text) + _f_str(8, text))


def _tool_call_payload(tool="read_file", args='{"Path":"/x"}'):
    """助手的工具调用步:只有 f7 调用信封,没有 f1/f8 正文。"""
    return _f_msg(20, _f_str(6, "chatcmpl_abc") +
                  _f_msg(7, _f_str(1, "call_1") + _f_str(2, tool) + _f_str(3, args)))


def _meta(sec, nsec):
    return _f_msg(1, _f_varint(1, sec) + _f_varint(2, nsec))


def _make_db(db_path, steps, cwd="/work/demo", model="gemini-4-argon", base=1797047722):
    """steps: [(step_type, text|None, 秒偏移)];text 为 None 表示工具调用步。"""
    con = sqlite3.connect(db_path)
    con.executescript(SCHEMA)
    for i, (step_type, text, offset) in enumerate(steps):
        if text is None:
            payload = _tool_call_payload()
        elif step_type == 14:
            payload = _user_payload(text, cwd)
        else:
            payload = _assistant_payload(text)
        con.execute("INSERT INTO steps VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (i, step_type, 3, 0, _meta(base + offset, 123456789), None,
                     None, None, None, payload, 0))
    con.execute("INSERT INTO executor_metadata VALUES (?,?)",
                (0, _f_str(28, model) + _f_str(12, f"file://{cwd}")))
    con.commit()
    con.close()


@pytest.fixture
def fake_agy(tmp_path, monkeypatch, _isolate_external_sources):
    """隔离的 AGY_HOME + 空的其它来源目录,只让扫描看到合成的 agy 会话。"""
    root = tmp_path / "antigravity-cli"
    convs = root / "conversations"
    convs.mkdir(parents=True)
    monkeypatch.setenv("AGY_HOME", str(root))
    (tmp_path / ".claude-empty").mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude-empty"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex-empty"))

    proj = tmp_path / "proj-a"
    proj.mkdir()
    _make_db(convs / "019fd096-cbef-73a3-a24a-000000000001.db",
             [(14, "帮我看看这个报错", 0), (15, "好的,我来查", 1),
              (14, "谢谢", 2), (15, "不客气", 3)], cwd=str(proj))

    from cchist import core
    core.reset_cache()
    return {"root": root, "convs": convs, "tmp": tmp_path, "proj": proj}


def test_scan_and_parse(fake_agy):
    from cchist import core
    sessions = core.scan_sessions()
    assert len(sessions) == 1
    s = sessions[0]
    assert s.provider == "agy"
    assert s.session_id == "019fd096-cbef-73a3-a24a-000000000001"   # 文件名 stem,无 .db
    assert s.cwd == str(fake_agy["proj"])
    assert s.first_msg == "帮我看看这个报错"
    assert s.last_user_msg == "谢谢"
    assert s.last_assistant_msg == "不客气"
    assert (s.user_turns, s.assistant_turns) == (2, 2)
    assert s.model == "gemini-4-argon"


def test_transcript(fake_agy):
    from cchist import core
    s = core.scan_sessions()[0]
    msgs = core.read_transcript(s)
    assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"]
    assert msgs[0]["text"] == "帮我看看这个报错"
    assert msgs[0]["ts"].endswith("Z")


def test_full_text_search(fake_agy):
    from cchist import core
    s = core.scan_sessions()[0]
    assert core.full_text_search("报错", s)
    assert core.full_text_search("FILE://", s)   # ASCII 大小写不敏感
    assert not core.full_text_search("不存在词xyz", s)


def test_trash_roundtrip(fake_agy):
    """agy 会话是 .db 文件:进回收站后要能被扫出来并恢复(回归:回收站曾硬编码 .jsonl)。"""
    from cchist import core
    s = core.scan_sessions()[0]
    orig = s.path
    core.move_to_trash(s)
    assert core.scan_sessions() == []
    trashed = core.scan_trash()
    assert len(trashed) == 1 and trashed[0].provider == "agy"
    assert trashed[0].first_msg == "帮我看看这个报错"
    restored = core.restore_from_trash(trashed[0])
    assert restored == orig
    assert len(core.scan_sessions()) == 1


def test_resume_cmd(fake_agy):
    from cchist import core, providers
    s = core.scan_sessions()[0]
    argv = providers.get(s.provider).resume_cmd(s.cwd, s.session_id, s.resume_state)
    assert argv == ["agy", "--conversation", "019fd096-cbef-73a3-a24a-000000000001"]


def test_unknown_field_falls_back_to_prose(fake_agy):
    """字段号变了(agy 升级改 schema)时,降级为最长正文启发式仍能取出内容。"""
    from cchist import providers
    path = str(fake_agy["convs"] / "019fd096-cbef-73a3-a24a-000000000001.db")
    payload = _f_str(42, "换个位置藏的正文内容") + _f_str(7, "chatcmpl_abc123")
    assert providers._agy_text(payload, "assistant") == "换个位置藏的正文内容"
    assert providers._agy_text(_f_str(9, "xyz"), "user") == "xyz"


def test_orphan_detection(fake_agy):
    from cchist import core
    s = core.scan_sessions()[0]
    assert not s.is_orphan


def test_tool_call_steps_are_skipped(fake_agy):
    """工具调用步(f20 只有调用信封)不算对话轮数、不进转写(回归:曾被当助手正文)。"""
    from cchist import core, providers
    convs = fake_agy["convs"]
    db = convs / "019fd096-cbef-73a3-a24a-000000000009.db"
    _make_db(db, [(14, "问题", 0), (15, None, 1), (15, "回答", 2)],
             cwd=str(fake_agy["proj"]))
    core.reset_cache()
    s = core.find_session("019fd096-cbef-73a3-a24a-000000000009", include_trash=False)
    assert (s.user_turns, s.assistant_turns) == (1, 1)
    assert s.last_assistant_msg == "回答"
    msgs = core.read_transcript(s)
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert providers._agy_text(_tool_call_payload(), "assistant") == ""
