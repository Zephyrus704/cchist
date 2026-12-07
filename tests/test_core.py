# SPDX-License-Identifier: MIT
"""core 数据层测试。"""
from cchist import core, config


def test_config_respects_env(fake_claude):
    assert config.claude_dir() == fake_claude["claude"]
    assert config.projects_dir() == fake_claude["projects"]


def test_scan_finds_all(fake_claude):
    sessions = core.scan_sessions()
    assert len(sessions) == 3


def test_parse_fields(fake_claude):
    s = next(x for x in core.scan_sessions() if x.session_id.startswith("aaaa"))
    assert s.first_msg == "如何实现快速排序"
    assert s.last_user_msg == "谢谢"
    assert s.user_turns == 2
    assert s.assistant_turns == 2
    assert s.total_turns == 4


def test_trivial_detection(fake_claude):
    sessions = {s.session_id[:4]: s for s in core.scan_sessions()}
    assert sessions["bbbb"].is_trivial      # 无用户消息
    assert not sessions["aaaa"].is_trivial   # 正常对话


def test_orphan_detection(fake_claude):
    sessions = {s.session_id[:4]: s for s in core.scan_sessions()}
    assert sessions["cccc"].is_orphan        # cwd 已删
    assert not sessions["aaaa"].is_orphan


def test_search_match(fake_claude):
    sessions = core.scan_sessions()
    hit = [s for s in sessions if core.matches(s, "快速排序")]
    assert len(hit) == 1


def test_fulltext_search(fake_claude):
    sessions = core.scan_sessions()
    # "分治" 只出现在 aaaa 会话的 assistant 正文里,轻量搜索搜不到,全文能搜到
    hit = [s for s in sessions if core.full_text_search("分治", s)]
    assert len(hit) == 1
    assert hit[0].session_id.startswith("aaaa")


def test_sort_by_project(fake_claude):
    sessions = core.sort_sessions(core.scan_sessions(), "project", reverse=False)
    labels = [s.project_label for s in sessions]
    assert labels == sorted(labels)


def test_favorite_toggle(fake_claude):
    sid = "aaaa1111-0000-0000-0000-000000000001"
    assert core.toggle_favorite(sid) is True
    assert sid in core.load_favorites()
    assert core.toggle_favorite(sid) is False
    assert sid not in core.load_favorites()


def test_trash_roundtrip(fake_claude):
    s = next(x for x in core.scan_sessions() if x.session_id.startswith("aaaa"))
    orig_path = s.path
    core.move_to_trash(s)
    assert len(core.scan_sessions()) == 2
    assert len(core.scan_trash()) == 1
    # 恢复
    ts = core.scan_trash()[0]
    restored = core.restore_from_trash(ts)
    assert restored == orig_path
    assert len(core.scan_sessions()) == 3
    assert len(core.scan_trash()) == 0


def test_permanent_delete(fake_claude):
    s = next(x for x in core.scan_sessions() if x.session_id.startswith("bbbb"))
    core.move_to_trash(s)
    ts = core.scan_trash()[0]
    core.delete_permanently(ts)
    assert len(core.scan_trash()) == 0
    assert len(core.scan_sessions()) == 2


def test_read_transcript(fake_claude):
    s = next(x for x in core.scan_sessions() if x.session_id.startswith("aaaa"))
    msgs = core.read_transcript(s)
    assert len(msgs) == 4
    assert msgs[0]["role"] == "user"
    assert msgs[0]["text"] == "如何实现快速排序"


def test_to_dict_serializable(fake_claude):
    import json
    s = core.scan_sessions()[0]
    json.dumps(s.to_dict(), ensure_ascii=False)  # 不抛异常即通过


def test_export_markdown(fake_claude):
    from cchist import core
    s = next(x for x in core.scan_sessions() if x.session_id.startswith("aaaa"))
    md = core.export_markdown(s)
    assert "如何实现快速排序" in md
    assert "🤖 Claude" in md and "🧑 用户" in md


def test_export_to_file(fake_claude, tmp_path):
    from cchist import core
    s = next(x for x in core.scan_sessions() if x.session_id.startswith("aaaa"))
    dest = tmp_path / "exports"
    path = core.export_to_file(s, str(dest))
    import os
    assert os.path.exists(path) and path.endswith(".md")


def test_cleanup_targets(fake_claude):
    from cchist import core
    targets = core.cleanup_targets()
    # bbbb(空) + cccc(孤儿) 应被选中,aaaa(正常)不选
    ids = {t.session_id[:4] for t in targets}
    assert "bbbb" in ids and "cccc" in ids and "aaaa" not in ids


def test_batch_move_to_trash(fake_claude):
    from cchist import core
    targets = core.cleanup_targets()
    n = len(targets)
    ok, errors = core.batch_move_to_trash(targets)
    assert ok == n and not errors
    assert len(core.scan_trash()) == n


def test_daily_counts(fake_claude):
    from cchist import core
    daily = core.daily_counts()
    assert isinstance(daily, list)
    assert all("date" in d and "count" in d for d in daily)


def test_codex_provider_scan(fake_codex):
    from cchist import core
    sessions = core.scan_sessions()
    assert len(sessions) == 1
    s = sessions[0]
    assert s.provider == "codex"
    assert s.provider_label == "Codex"


def test_codex_parsing(fake_codex):
    from cchist import core
    s = core.scan_sessions()[0]
    assert s.first_msg == "how to sort in python"   # developer 注入被过滤
    assert s.last_user_msg == "thanks"
    assert s.user_turns == 2
    assert s.assistant_turns == 1
    assert s.session_id == "019fd096-cbef-73a3-a24a-000000000001"


def test_codex_resume_cmd(fake_codex):
    from cchist import core, providers
    s = core.scan_sessions()[0]
    argv = providers.get(s.provider).resume_cmd(s.cwd, s.session_id, s.resume_state)
    assert argv == ["codex", "resume", s.session_id, "--dangerously-bypass-approvals-and-sandbox"]


def test_claude_resume_state_is_parsed(fake_claude):
    from cchist import core
    claude = core.scan_sessions()
    assert next(s for s in claude if s.session_id.startswith("aaaa")).resume_state == {"permission_mode": "bypassPermissions"}


def test_codex_resume_state_is_parsed(fake_codex):
    from cchist import core
    core.reset_cache()
    codex = core.scan_sessions()
    assert codex[0].resume_state == {"approval_policy": "never", "sandbox_policy": "danger-full-access", "bypass_approvals_and_sandbox": True}


def test_codex_transcript(fake_codex):
    from cchist import core
    s = core.scan_sessions()[0]
    msgs = core.read_transcript(s)
    # developer 消息应被过滤,只剩 user*2 + assistant*1
    assert len(msgs) == 3
    assert msgs[0]["text"] == "how to sort in python"


def test_codex_trash_roundtrip(fake_codex):
    from cchist import core
    s = core.scan_sessions()[0]
    core.move_to_trash(s)
    assert len(core.scan_sessions()) == 0
    assert len(core.scan_trash()) == 1
    ts = core.scan_trash()[0]
    assert ts.provider == "codex"   # 回收站保留了 provider
    core.restore_from_trash(ts)
    assert len(core.scan_sessions()) == 1


# ---- 忽略文件夹 ----
def test_ignore_add_load_remove(fake_claude):
    proj_a = str(fake_claude["tmp"] / "proj-a")
    dirs = core.add_ignored(proj_a)
    assert proj_a in dirs
    assert proj_a in core.load_ignored()
    # 重复加入不产生重复
    core.add_ignored(proj_a)
    assert core.load_ignored().count(proj_a) == 1
    # 移除后清空
    assert core.remove_ignored(proj_a) == []
    assert core.load_ignored() == []


def test_ignore_persists_to_config_file(fake_claude):
    proj_a = str(fake_claude["tmp"] / "proj-a")
    core.add_ignored(proj_a)
    # 落盘到 .cchist_config.json 的 ignored_dirs,重开(重新读文件)仍在
    assert config.config_file().exists()
    assert proj_a in core.load_ignored()


def test_ignore_filter_hides_and_restores(fake_claude):
    proj_a = str(fake_claude["tmp"] / "proj-a")
    core.add_ignored(proj_a)
    filtered = core.filter_ignored(core.scan_sessions())
    ids = {s.session_id[:4] for s in filtered}
    assert "aaaa" not in ids           # proj-a 下的会话被隐藏
    assert "bbbb" in ids and "cccc" in ids
    # 取消忽略 → 全部恢复
    core.remove_ignored(proj_a)
    assert len(core.filter_ignored(core.scan_sessions())) == 3


def test_ignore_within_no_prefix_false_match():
    # 前缀陷阱:/x/proj 不应命中同级的 /x/proj-extra
    assert core._within("/x/proj-extra", "/x/proj") is False
    assert core._within("/x/proj/sub", "/x/proj") is True
    assert core._within("/x/proj", "/x/proj") is True


def test_ignore_never_deletes_files(fake_claude):
    proj_a = str(fake_claude["tmp"] / "proj-a")
    s = next(x for x in core.scan_sessions() if x.session_id.startswith("aaaa"))
    orig_path = s.path
    core.add_ignored(proj_a)
    # 只是过滤显示,原始 jsonl 文件必须仍在
    import os
    assert os.path.exists(orig_path)


# ---- 持久化缓存 ----
def test_disk_cache_created(fake_claude):
    core.scan_sessions()
    assert config.cache_file().exists()


def test_disk_cache_avoids_reparse(fake_claude, monkeypatch):
    """模拟新进程:内存清空但磁盘缓存保留,再次扫描应全部命中、不再读文件解析。"""
    core.scan_sessions()                 # 首扫填充并落盘
    core.reset_cache()                   # 清内存 + 重置懒加载标志(磁盘文件保留)
    calls = []
    orig = core.providers.CLAUDE._parse
    monkeypatch.setattr(core.providers.CLAUDE, "_parse",
                        lambda p: (calls.append(p), orig(p))[1])
    sessions = core.scan_sessions()
    assert len(sessions) == 3
    assert calls == []                   # 命中磁盘缓存,没有任何重新解析


def test_disk_cache_invalidates_on_change(fake_claude):
    """文件内容变化(mtime/size 变)后,缓存失效并重新解析。"""
    import json, os, time
    s = next(x for x in core.scan_sessions() if x.session_id.startswith("aaaa"))
    path = s.path
    assert s.user_turns == 2
    time.sleep(0.01)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"type": "user", "cwd": s.cwd,
                            "message": {"content": "追加的新问题"}}) + "\n")
    core.reset_cache()
    s2 = next(x for x in core.scan_sessions() if x.session_id.startswith("aaaa"))
    assert s2.user_turns == 3            # 反映了新增内容,说明确实重解析了


def test_scan_skip_ignored_dirs(fake_claude):
    """skip_ignored_dirs 让被忽略目录内的会话在扫描阶段就被跳过。"""
    proj_a = str(fake_claude["tmp"] / "proj-a")
    got = core.scan_sessions(skip_ignored_dirs=[proj_a])
    ids = {s.session_id[:4] for s in got}
    assert "aaaa" not in ids             # proj-a 下的会话被跳过
    assert "bbbb" in ids and "cccc" in ids


def test_rebuild_cache_clears_and_recreates(fake_claude):
    core.scan_sessions()
    assert config.cache_file().exists()
    core.rebuild_cache()
    assert not config.cache_file().exists()
    assert len(core.scan_sessions()) == 3
    assert config.cache_file().exists()  # 重扫后自动重建


# ---- 模型名 ----
def test_claude_model_is_last_real_model(fake_claude):
    s = next(x for x in core.scan_sessions() if x.session_id.startswith("aaaa"))
    assert s.model == "claude-opus-4-8"          # 末条 <synthetic> 被跳过


def test_codex_model_is_last_turn_context(fake_codex):
    assert core.scan_sessions()[0].model == "gpt-6-astra"   # 中途换模型取最后一个


def test_model_searchable_and_sortable(fake_claude):
    sessions = core.scan_sessions()
    assert [x for x in sessions if core.matches(x, "opus-4-8")]
    out = core.sort_sessions(sessions, "model", reverse=False)
    assert [x.model for x in out] == sorted(x.model for x in out)


def test_old_cache_version_is_discarded(fake_claude):
    """旧版缓存(无 model 字段)升级后必须作废重解析,否则老会话永远显示空模型。"""
    import json
    core.scan_sessions()
    cf = config.cache_file()
    data = json.loads(cf.read_text(encoding="utf-8"))
    data["version"] = 1
    for e in data["entries"].values():
        e.pop("model", None)
    cf.write_text(json.dumps(data), encoding="utf-8")
    core.reset_cache()
    s = next(x for x in core.scan_sessions() if x.session_id.startswith("aaaa"))
    assert s.model == "claude-opus-4-8"


def test_injected_user_text_is_filtered():
    """系统/宿主注入的"用户消息"不算真人输入(回归:# AGENTS.md instructions 曾被当成首句)。"""
    from cchist.providers import _is_real_user_text as real
    assert real("帮我看看这个报错")
    assert not real("# AGENTS.md instructions for /home/u/proj")
    assert not real(">>> APPROVAL REQUEST START ...")
    assert not real("Host notice: some original assistant context is missing")
    assert not real("Reviewed Codex session id: 01a23488-6410")
    assert not real("The following is the Codex agent history added")
    assert not real("This session is being continued from a previous conversation")
    assert not real("<environment_context> ...")
    assert not real("   ")


def test_codex_injected_first_msg_not_used(fake_codex):
    """Codex 会话开头全是注入时,首句取第一条真实用户输入,注入不计轮数。"""
    import json
    sid = "019fd096-cbef-73a3-a24a-000000000009"
    day = fake_codex["sessions"] / "2026" / "08" / "06"
    path = day / f"rollout-2026-08-06T09-00-00-{sid}.jsonl"
    records = [
        {"type": "session_meta", "payload": {"session_id": sid, "cwd": str(fake_codex["tmp"] / "proj-y")}},
        {"type": "response_item", "payload": {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "# AGENTS.md instructions ..."}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": ">>> APPROVAL REQUEST START ..."}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "user",
         "content": [{"type": "input_text", "text": "帮我看看这个报错"}]}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
         "content": [{"type": "output_text", "text": "好的,我来查"}]}},
    ]
    path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
                    encoding="utf-8")
    core.reset_cache()
    s = core.find_session(sid, include_trash=False)
    assert s.first_msg == "帮我看看这个报错"
    assert s.user_turns == 1
    assert s.assistant_turns == 1
    assert not s.is_trivial


def test_host_driven_session_is_not_trivial():
    """真人输入为 0 但有大量助手产出(宿主协议驱动的自动执行)不算空对话,不能被批量清理。"""
    from cchist.core import Session
    def mk(user, assistant):
        return Session(path="x", session_id="x", project_dir="", cwd="/tmp", first_msg="",
                       last_user_msg="", last_assistant_msg="", user_turns=user,
                       assistant_turns=assistant, size=0, mtime=0, ctime=0)
    assert not mk(0, 200).is_trivial   # 自动执行会话
    assert mk(0, 1).is_trivial         # 只有一条助手消息且无用户输入
    assert mk(0, 0).is_trivial         # 什么都没有
    assert mk(1, 0).is_trivial         # 有问无答


def test_claude_meta_messages_are_skipped(fake_claude):
    """Claude 的 isMeta 注入(技能正文、安全拦截提示等)不算真人输入,按标记跳过而非猜前缀。"""
    import json
    projects = fake_claude["projects"]
    sid = "dddd4444-0000-0000-0000-000000000004"
    d = projects / "-home-u-proj-d"
    d.mkdir(exist_ok=True)
    records = [
        {"type": "user", "isMeta": True, "cwd": "/tmp",
         "message": {"content": "Base directory for this skill: /home/u/.claude/skills/x"}},
        {"type": "user", "isMeta": True, "cwd": "/tmp",
         "message": {"content": "Your response above was stopped by a safety classifier"}},
        {"type": "user", "cwd": "/tmp", "message": {"content": "真正的问题"}},
        {"type": "assistant", "cwd": "/tmp", "message": {"content": "回答", "model": "claude-opus-4-8"}},
    ]
    (d / f"{sid}.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n", encoding="utf-8")
    core.reset_cache()
    s = core.find_session(sid, include_trash=False)
    assert s.first_msg == "真正的问题"
    assert s.user_turns == 1
    assert s.assistant_turns == 1
