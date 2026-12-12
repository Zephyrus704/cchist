# cchist

![Python](https://img.shields.io/badge/python-3.9+-blue) ![License](https://img.shields.io/badge/license-MIT-green)

> 一处浏览、搜索、**回溯**你所有的 AI 编程会话 —— 同时支持 Claude Code、Codex、MiMoCode 和 Antigravity。

[English →](README.md)

Claude Code 和 Codex 会把每次对话散落在各自的项目目录里
（`~/.claude/projects/…`、`~/.codex/sessions/…`），MiMoCode 集中存在本地数据库中，
Antigravity 每个会话一个数据库文件。
时间一长就无从翻起：`--resume` 只显示自动生成的标题，会话又分散在十几个目录中。

**cchist** 把它们全部拉平到一个界面：按标题或全文搜索、看首末句和轮数、
一键回到任意会话（自动切回原目录并 resume）、安全清理临时对话。

一套核心，两种前端：

- **终端 TUI**（默认）—— 键盘操作，回车即无缝 resume
- **网页**（`cchist web`）—— 更适合阅读长对话、导出、看统计

---

## 特性

| | |
|---|---|
| 🔀 **多 agent** | 统一管理 **Claude Code**、**Codex**、**MiMoCode** 和 **Antigravity** 的会话 |
| 🗂 **跨项目** | 所有目录拉平到一处，按时间/来源/项目/轮数/大小排序 |
| 🔍 **搜索** | 过滤标题/路径/首末句，或全文检索对话正文 |
| ↩️ **无缝回溯** | 回车在原目录执行 `claude --resume` / `codex resume` / `mimo --session` / `agy --conversation` |
| 🗑 **安全删除** | 先进回收站可恢复；空对话/孤儿会话自动标记。MiMoCode 会话无回收站，走 `mimo session delete` 硬删除(双重确认) |
| 🧹 **批量清理** | 一键把所有空/孤儿会话移入回收站 |
| ⬇️ **导出** | 把对话导出为 Markdown |
| 📊 **统计** | 网页端概览：每日对话量趋势、项目分布 |
| ⭐ **收藏** | 重要对话打星，可一键**只看收藏**(`F`) |
| 🙈 **忽略目录** | 隐藏指定文件夹下的对话(`i` / `I`)；退出重开仍生效，从不删文件，随时可恢复 |
| ⚡ **海量对话不卡** | 持久化解析缓存——上千个会话/数 GB 记录，首次扫描后再打开都在一秒内加载 |
| 🌐 **中英双语** | 界面自动识别语言，或设 `CCHIST_LANG=zh/en` |
| 🔧 **可移植** | 路径可用环境变量覆盖；Linux/macOS/Windows；Python 3.9+ |

---

## 安装

```bash
pip install --user "cchist[web]"     # 从 PyPI 安装(含网页端)
# 或从源码:
git clone https://github.com/Zephyrus704/cchist.git && cd cchist && pip install --user ".[web]"
```

> 若提示 `cchist: command not found`，把 `~/.local/bin` 加入 PATH:
> `export PATH="$HOME/.local/bin:$PATH"`。

## 使用

```bash
cchist              # 终端界面(默认)
cchist web          # 网页界面(自动开浏览器)
cchist --rebuild-cache   # 清空并重建解析缓存(列表看起来不对时用)
cchist weekly --project os-animation-autotest --project flash-test-model --project tace_agent
cchist --help
```

`cchist weekly` 只读取本机 Claude/Codex/MiMoCode/Antigravity 会话，按上一完整工作周整理证据、每日材料和
`总结提示词.md`，不调用模型、不自动推算工时。生成目录后，把提示词交给 Claude 或 Codex
继续生成 `每日填报.md` 和 `证据说明.md`；可重复 `--project`，也可用 `--week YYYY-MM-DD`。

### TUI 快捷键

| 键 | 功能 |
|---|---|
| `↑/↓` | 移动 |
| `Enter` | 打开(切目录 + resume) |
| `o` | 速览:当前终端打开,退出对话自动回到列表 |
| `O` | 新开系统终端窗口打开,列表保持打开 |
| `/` | 搜索 |
| `g` | 全文搜索 |
| 点表头 / `s` | 按列排序，再点翻转 |
| `e` | 导出为 Markdown |
| `f` | 收藏 |
| `F` | 只看收藏(开关) |
| `i` | 忽略当前会话所在目录 —— 隐藏其下所有对话(可恢复) |
| `I` | 管理忽略的目录(取消忽略即恢复) |
| `d` | 删除(进回收站) |
| `c` | 批量清理空/孤儿 |
| `t` | 回收站 |
| `r` | 恢复 |
| `Ctrl+D` | 清空回收站 |
| `q` | 退出 |

### 网页端说明

`cchist web` 会在终端启动本地服务器（默认 `http://127.0.0.1:8770`）。

- **停止**：回终端按 `Ctrl+C`，或点右上角「⏻ 停止服务器」。
  ⚠️ 只关浏览器标签页不会停止服务器。
- 只绑定 `127.0.0.1`，请勿用 `--host 0.0.0.0` 对外暴露。

## 工作原理

各工具把会话存成 JSONL，记录工作目录和逐条消息：

- **Claude Code** — `~/.claude/projects/<目录>/<session-id>.jsonl`
- **Codex** — `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl`
- **MiMoCode** — `~/.local/share/mimocode/mimocode.db`(SQLite,会话集中在库里)
- **Antigravity** — `~/.gemini/antigravity-cli/conversations/*.db`(每会话一个 SQLite 文件)

cchist 只读它们。`providers.py` 里的 `Provider` 抽象封装了每个工具的
存储位置、格式和 resume 命令，其余(回收站/搜索/排序/导出/UI)全部与工具无关。
可用 `CLAUDE_CONFIG_DIR`、`CODEX_HOME`、`MIMOCODE_DB` 覆盖存储位置。
MiMoCode 的库型会话没有单个文件可移动，因此不进回收站:删除走官方
`mimo session delete`,是不可恢复的硬删除,界面上会双重确认。

cchist **不修改**任何对话文件(对 MiMoCode 库严格只读,删除也是通过官方 CLI),
删除 Claude/Codex 会话先进回收站。

已解析的会话元数据会缓存到 `~/.claude/.cchist_cache.json`(按文件 mtime + 大小做键)，
之后启动只重读新增/变动的会话——数 GB 记录从 11 秒启动降到一秒内。被忽略的目录
在读取(往往很大的)文件全文前就跳过。若列表看起来不对，运行 `cchist --rebuild-cache`
或在命令面板选「重建缓存」。

## License

MIT
