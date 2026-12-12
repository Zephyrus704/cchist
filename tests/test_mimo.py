# SPDX-License-Identifier: MIT
"""MiMoCode provider 测试:用临时 SQLite 库模拟 mimocode.db,全程只在测试库里写。"""
import json
import sqlite3

import pytest

SCHEMA = """
CREATE TABLE session (
  id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT,
  directory TEXT, title TEXT,
  time_created INTEGER, time_updated INTEGER
);
CREATE TABLE message (
  id TEXT PRIMARY KEY, session_id TEXT, agent_id TEXT DEFAULT 'main',
  time_created INTEGER, time_updated INTEGER, data TEXT
);
CREATE TABLE part (
  id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,
  time_created INTEGER, time_updated INTEGER, data TEXT
);
"""


def _add_message(db, sid, msg_id, role, texts, ts, agent="main", model=None, synthetic_texts=()):
    con = sqlite3.connect(db)
    data = {"role": role}
    if model:
        data["model"] = {"providerID": "mify", "modelID": model}
    con.execute("INSERT INTO message VALUES (?,?,?,?,?,?)",
                (msg_id, sid, agent, ts, ts, json.dumps(data, ensure_ascii=False)))
    n = 0
    for txt in texts:
        n += 1
        part = {"type": "text", "text": txt}
        con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                    (f"{msg_id}-p{n}", msg_id, sid, ts, ts, json.dumps(part, ensure_ascii=False)))
    for txt in synthetic_texts:
        n += 1
        part = {"type": "text", "synthetic": True, "text": txt}
        con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                    (f"{msg_id}-p{n}", msg_id, sid, ts, ts, json.dumps(part, ensure_ascii=False)))
    n += 1   # 工具调用 part,不应算作对话文本
    con.execute("INSERT INTO part VALUES (?,?,?,?,?,?)",
                (f"{msg_id}-p{n}", msg_id, sid, ts, ts,
                 json.dumps({"type": "tool", "tool": "bash", "state": {"status": "completed"}})))
    con.commit()
    con.close()


@pytest.fixture
def fake_mimo(tmp_path, monkeypatch, _isolate_external_sources):
    """隔离的 MiMoCode 库 + 空的 claude/codex 目录,只让扫描看到 MiMo 会话。"""
    db = tmp_path / "mimocode.db"
    monkeypatch.setenv("MIMOCODE_DB", str(db))
    (tmp_path / ".claude-empty").mkdir()   # 配置目录需存在,解析缓存要写在下面
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude-empty"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex-empty"))

    con = sqlite3.connect(db)
    con.executescript(SCHEMA)
    now = 1796610000000

    def add_session(sid, directory, parent=None):
        con.execute("INSERT INTO session VALUES (?,?,?,?,?,?,?)",
                    (sid, "proj-1", parent, directory, "标题", now, now + 1000))

    proj = tmp_path / "proj-a"
    proj.mkdir()
    add_session("ses_main", str(proj))
    add_session("ses_child", str(proj), parent="ses_main")   # 子代理会话,不应出现在列表
    add_session("ses_gone", str(tmp_path / "no-such-dir"))   # 孤儿会话
    con.commit()
    con.close()

    _add_message(db, "ses_main", "m1", "user",
                 ["如何实现快速排序"], ts=now + 1, synthetic_texts=["<system-reminder>注入内容</system-reminder>"])
    _add_message(db, "ses_main", "m2", "assistant",
                 ["可以用分治,选 pivot 分区"], ts=now + 2, model="mimo-v2.6-pro")
    _add_message(db, "ses_main", "m3", "user", ["谢谢"], ts=now + 3)
    _add_message(db, "ses_main", "m4", "assistant", ["不客气"], ts=now + 4)
    _add_message(db, "ses_child", "m5", "user", ["子代理任务"], ts=now + 5)

    from cchist import core
    core.reset_cache()
    return {"db": db, "tmp": tmp_path, "proj": proj}


def test_scan_lists_top_level_sessions_only(fake_mimo):
    from cchist import core
    sessions = core.scan_sessions()
    ids = {s.session_id for s in sessions}
    assert ids == {"ses_main", "ses_gone"}
    assert all(s.provider == "mimo" for s in sessions)


def test_parse_extracts_conversation(fake_mimo):
    from cchist import core
    s = core.find_session("ses_main", include_trash=False)
    assert s is not None
    assert s.cwd == str(fake_mimo["proj"])
    assert s.first_msg == "如何实现快速排序"
    assert s.last_user_msg == "谢谢"
    assert s.last_assistant_msg == "不客气"
    assert (s.user_turns, s.assistant_turns) == (2, 2)   # synthetic 注入不计轮数
    assert s.model == "mimo-v2.6-pro"


def test_orphan_flag(fake_mimo):
    from cchist import core
    s = core.find_session("ses_gone", include_trash=False)
    assert s.is_orphan and not s.cwd_exists


def test_transcript_skips_synthetic(fake_mimo):
    from cchist import core
    s = core.find_session("ses_main", include_trash=False)
    msgs = core.read_transcript(s)
    assert [m["role"] for m in msgs] == ["user", "assistant", "user", "assistant"]
    assert all("注入" not in m["text"] for m in msgs)
    assert msgs[0]["ts"].endswith("Z")


def test_full_text_search(fake_mimo):
    from cchist import core
    s = core.find_session("ses_main", include_trash=False)
    assert core.full_text_search("分治", s)
    assert not core.full_text_search("不存在的词xyz", s)
    assert not core.full_text_search("%", s)   # LIKE 通配符按字面转义,不匹配所有


def test_cache_invalidates_on_new_message(fake_mimo):
    from cchist import core
    s1 = core.find_session("ses_main", include_trash=False)
    assert s1.user_turns == 2
    _add_message(fake_mimo["db"], "ses_main", "m6", "user", ["再问一个问题"], ts=1796610009000)
    core.reset_cache()   # 模拟重启进程:内存缓存清空,只留磁盘缓存
    s2 = core.find_session("ses_main", include_trash=False)
    assert s2.user_turns == 3
    assert s2.last_user_msg == "再问一个问题"


def test_disk_cache_keeps_db_sessions(fake_mimo):
    """回归:磁盘缓存落盘时不能把库型会话(无实体文件)当陈旧条目清掉。"""
    from cchist import core, config
    core.scan_sessions()
    core._flush_disk_cache()
    data = json.loads(config.cache_file().read_text(encoding="utf-8"))
    assert any(p.startswith("mimo://") for p in data["entries"])


def test_resume_cmd(fake_mimo):
    from cchist import core, providers
    s = core.find_session("ses_main", include_trash=False)
    argv = providers.get(s.provider).resume_cmd(s.cwd, s.session_id, s.resume_state)
    assert argv == ["mimo", "--session", "ses_main"]


def test_hard_delete_goes_through_cli(fake_mimo, monkeypatch):
    from cchist import core, providers
    s = core.find_session("ses_main", include_trash=False)
    called = {}
    monkeypatch.setattr(providers.shutil, "which", lambda name: "/usr/bin/mimo")

    class Result:
        returncode = 0
        stdout = stderr = ""

    def fake_run(argv, **kw):
        called["argv"] = argv
        con = sqlite3.connect(fake_mimo["db"])   # 模拟 CLI 真的把会话删了
        con.execute("DELETE FROM session WHERE id=?", (argv[-1],))
        con.commit()
        con.close()
        return Result()

    monkeypatch.setattr(providers.subprocess, "run", fake_run)
    core.delete_external(s)
    assert called["argv"] == ["/usr/bin/mimo", "session", "delete", "ses_main"]
    assert core.find_session("ses_main", include_trash=False) is None   # 库里已删,列表不再出现


def test_trash_and_cleanup_reject_db_sessions(fake_mimo):
    from cchist import core
    s = core.find_session("ses_main", include_trash=False)
    with pytest.raises(RuntimeError):
        core.move_to_trash(s)
    assert s not in core.cleanup_targets([s])   # 硬删除不进批量清理


def test_delete_unsupported_provider_raises(fake_mimo):
    from cchist import core, providers
    s = core.find_session("ses_main", include_trash=False)
    with pytest.raises(RuntimeError):
        providers.CLAUDE.delete(s)   # 无 delete_fn 的 provider 不支持硬删除
