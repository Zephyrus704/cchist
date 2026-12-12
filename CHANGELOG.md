# Changelog

## [0.7.1] - 2026-12-12

### Fixed
- **Declare `tzdata` as a dependency** — `cchist weekly` selects dates via IANA time zones, which minimal Linux containers and Windows don't ship; without the `tzdata` package `ZoneInfo("Asia/Shanghai")` raises `ZoneInfoNotFoundError`. This was also the root cause of the recurring CI failure since the weekly feature landed.

## [0.7.0] - 2026-12-12

### Added
- **Antigravity (`agy`) support** — scans `~/.gemini/antigravity-cli/conversations/*.db` (one SQLite file per conversation; `AGY_HOME` overridable) and unifies them with Claude Code, Codex and MiMoCode. Resume runs `agy --conversation <id>`. Transcripts decode the protobuf-encoded `steps` store (user text `f19`, assistant text `f20`), falling back to a longest-prose heuristic if the layout ever changes; tool-call steps are recognized and excluded from previews, transcripts and turn counts. Deleted sessions go to the recoverable trash as usual.
- `cchist weekly` evidence now includes Antigravity conversations.

### Fixed
- Trash preserves each session's original file extension and can recover any session file type (it previously assumed `.jsonl`).

## [0.6.1] - 2026-12-07

### Added
- **`cchist weekly` now covers MiMoCode sessions** — the work-week evidence bundle collects from `mimocode.db` (read-only) alongside Claude and Codex, with the same real-user-input filtering, time-window selection and project filters. Evidence origins are recorded as `mimo://<session-id>#<n>`, so every line stays traceable back to the database record.

## [0.6.0] - 2026-12-07

MiMoCode sessions join the list, and injected noise no longer pollutes previews and turn counts.

### Added
- **MiMoCode support** — scans `~/.local/share/mimocode/mimocode.db` (SQLite, opened read-only; `MIMOCODE_DB` overridable) and unifies those sessions with Claude Code and Codex in one list. Resume runs `mimo --session <id>` in the original directory; export / search / favorites work as usual.
- `Provider` hooks for DB-backed sessions (`stat` / `exists` / `peek_cwd` / `search` / `session_id` / `delete`), so the core layer no longer assumes one session = one file. File-based providers keep the old defaults.
- **Hard delete for sessions without a trashable file** — `d` on a MiMoCode session calls `mimo session delete` behind a double confirmation (TUI and web; the web API refuses without an explicit `confirm`). Such sessions never enter batch cleanup.
- **Weekly work-log bundle** (previously unreleased) — `cchist weekly` collects the last full work week from Claude/Codex transcripts into a local, traceable evidence bundle for timesheet reporting; no model calls, secrets redacted. See `docs/weekly-report-prompt.zh-CN.md`.
- **Permission-state replay on resume** (previously unreleased) — a session's Claude `permissionMode` / Codex approval & sandbox policy is restored when you resume it (`--permission-mode`, `--sandbox`, …).

### Fixed
- **First / last message no longer shows injected system text** — `# AGENTS.md instructions`, Codex host-protocol markers (`>>> …`, `Host notice:`, `Reviewed Codex session id:`, …) and Claude `isMeta` / `isCompactSummary` records (skill bodies, safety-classifier notices) are excluded from previews, turn counts and transcripts.
- Sessions driven by host protocols (no real user input but substantial assistant output) are no longer flagged as empty conversations and swept by batch cleanup.

## [0.5.0] - 2026-09-29

Performance: stay fast on huge histories (thousands of sessions / multiple GB).

### Added
- **Persistent parse cache** — parsed session metadata is cached to `~/.claude/.cchist_cache.json` (keyed by file mtime + size). After the first scan, later launches only re-read new or changed sessions. On a ~4000-session / 4.8 GB history this turns an ~11.5s cold start into ~0.1s.
- **Ignore folders now skip parsing** — sessions under an ignored folder are detected by a cheap header probe (real `cwd`, not the ambiguous dir slug) and skipped before their (often huge) files are read in full. Cold scan with the big project ignored drops from ~11.5s to ~0.6s.
- **Rebuild cache** — `cchist --rebuild-cache` and a "Rebuild cache" command-palette entry, for when the cache looks stale or corrupt.
- **Cold-scan progress** — the first (uncached) scan runs in a background thread and shows `Scanning… x/N` instead of a frozen screen.

### Changed
- Preview/search text fields are capped at 1000 chars in the parse layer (display truncates at 300; deep full-text search still reads the original file), keeping the cache small (~14 MB instead of ~64 MB on 4000 sessions).

## [0.4.0] - 2026-09-23

Two organizing features for large session collections.

### Added
- **Favorites-only view** — press `F` in the TUI (or the toolbar toggle in the web UI) to list starred sessions only
- **Ignore folders** — press `i` to hide all sessions under the current session's folder, `I` to manage the ignore list. Persists across restarts, never deletes files, and un-ignore restores them anytime. Stored in `~/.claude/.cchist_config.json`; the web UI exposes `/api/ignored`.

## [0.3.0] - 2026-08-07

Multi-agent support and public release.

### Added
- **Codex support** — scans `~/.codex/sessions`, parses transcripts, resumes via `codex resume`
- `Provider` abstraction (`providers.py`) so more tools can be added later
- **Bilingual UI** (English / 中文), auto-detected or via `CCHIST_LANG`
- Provider column in TUI, provider badge in the web UI
- GitHub Actions CI across Python 3.9 / 3.11 / 3.13

### Changed
- English README as the primary doc; Chinese README at `README.zh-CN.md`
- Packaging metadata prepared for PyPI

## [0.2.0] - 2026-08-06

新增导出、批量清理、统计与网页停止能力，并提升跨平台健壮性。

### 新增
- **导出对话**：TUI 按 `e`、网页点「导出」把对话存为 Markdown
- **批量清理**：TUI 按 `c`、网页点「🧹 清理」一键把空/孤儿会话移入回收站
- **网页统计页**：每日对话量趋势 + 项目分布图（纯 CSS/SVG，无图表库）
- **网页优雅停止**：右上角「⏻ 停止服务器」按钮；启动横幅明确提示停止方式
- **空列表友好提示**：扫不到会话时提示扫描目录与 `CLAUDE_CONFIG_DIR` 设置

### 改进
- 跨平台/版本健壮性：显式支持 Python 3.9–3.13，补 `from __future__ import annotations`
- README 加「快速开始」一行安装、PATH 提示、网页停止说明
- 测试增至 28 个

## [0.1.0] - 2026-08-06

首个版本。

### 新增
- 终端 TUI:跨项目统一列表、搜索(含全文)、首末句+轮数+大小+路径展示
- 无缝 resume:回车自动切回原工作目录并进入 `claude --resume`
- 回收站:删除先进回收站,可恢复/彻底删除/清空;空对话与孤儿会话自动标记
- 收藏、点击表头排序、全中文命令面板
- 网页端(`cchist web`):FastAPI 后端 + 免构建前端,完整对话正文阅读、一键复制 resume 命令、统计概览
- 支持 `CLAUDE_CONFIG_DIR` 环境变量,跨平台
