# PMA 初始版 · PMA Initial

**给 AI 一副可替换身体之外的记忆与身份。**  
*Memory and identity for any AI host — a local-first, mountable personal memory system.*

> 作者 / Author：**阿布（Abu）** · 许可 / License：MIT

PMA（Persistent Memory & Identity Assistant）是一个跑在本机的小型长期记忆与身份服务：  
记忆存成本机 SQLite 里的卡片，身份存成一张由所有者批准的卡；任何支持 MCP 的 AI 宿主（WorkBuddy、Codex、DSH、Claude Desktop……）挂上它就能用——**宿主只是壳，模型可以换，身份和记忆归 PMA 所有**。

*PMA is a small local-first service that gives any MCP-capable AI host persistent, structured memory and an owner-approved identity. The host is just a shell; swap the model, keep the identity and memory.*

本仓库是**纯净初始版**：只有程序，不含任何既有用户的数据、卡片、记忆或身份设定。装好之后第一步，由你给它起名字。

*This is the clean initial edition: code only — no bundled data, cards, memories or identities. The very first step after install is naming it.*

---

## 中文

### 能做什么

- **记忆**：卡片式长期记忆（检索、展开、就地更新、纠错反馈、任务、每日摘要），支持关键词与向量（Ollama，可选）混合检索
- **身份**：名字、性格、边界、工作方式存成身份卡，生成批准指纹；宿主每次取到的是同一份、可校验的身份块
- **挂载**：12 个 MCP 工具（`pma_search` / `pma_expand` / `pma_batch_ingest` / `pma_card_update` / `pma_feedback` / `pma_task_*` …），也提供 HTTP 与命令行端口
- **本机优先**：默认只监听 `127.0.0.1`，写接口需本机 token；没有大模型、没有向量服务也能跑（自动降级为关键词检索）

### 三步上手

```bash
# ① 安装并启动（Python 3.10+，macOS / Linux / WSL）
bash scripts/install.sh

# ② 第一步：给它起名字（只能起一次；之后改名加 --force）
.venv/bin/python scripts/set_name.py --name "小满" --owner "你的称呼"

# ③ 确认就绪：看到 "named": true 即可
.venv/bin/python scripts/mount_cli.py status
```

### 让本机 AI 自己挂上

```bash
# 自动探测并写入本机 WorkBuddy / Codex / DSH 的 MCP 配置（会先备份；可加 --dry-run 预览）
.venv/bin/python scripts/autoconfig.py --client auto

# 只配某一个：--client workbuddy | codex | dsh | all
# 其他 MCP 宿主：打印通用 JSON 片段，自己贴进配置
.venv/bin/python scripts/autoconfig.py --print
```

| 宿主 | 配置文件 | 写入内容 |
|---|---|---|
| WorkBuddy | `~/.workbuddy/mcp.json` | `mcpServers.pma`（JSON） |
| Codex | `~/.codex/config.toml` | `[mcp_servers.pma]`（TOML） |
| DSH | `~/.dsh/profiles/desktop/cordis.patch.yml` | `@deepseek-ai/dsh-mcp-client` 的 `insert` 项（YAML） |

配好后重启宿主，在对话里说「记住：……」或「上次说的……是什么」，确认它调用了 `pma_batch_ingest` / `pma_search`。

### 文档

| 文件 | 给谁看 | 内容 |
|---|---|---|
| `docs/使用手册.md` | 使用者本人 | 安装、起名、日常使用、备份、常见问题 |
| `docs/挂载手册.md` | 宿主 AI / 适配器 | 挂载协议 `pma.mount.v1`、工具清单、身份块注入与校验 |
| `docs/AI安装说明.md` | 代装的 AI 助手 | 一步步代主人装好、起名、验证、挂载 |
| `DESCRIPTION.md` | 任何人 | 中英双语的用途简介（一段话版本，可作仓库简介） |

### 目录

```
pma/          核心程序（HTTP 服务 + MCP 服务端 + 身份/挂载层 + 数据库迁移）
scripts/      install.sh · start_pma.sh · set_name.py · mount_cli.py · pma_mcp.py · autoconfig.py
docs/         使用手册 · 挂载手册 · AI 安装说明
data/ logs/ audit/   空目录；首次启动后生成数据库、凭据、批准指纹
```

### 边界

- 默认只监听回环地址；对外暴露需自行加 HTTPS 与鉴权
- 写接口需要 `data/pma.token`（0600 自动生成），不要写进提示词或提交到仓库
- 敏感级两档：`api_ok`（云端模型可见）与 `local_only`（仅本机 / 本地模型可见）
- 不依赖大模型或向量服务；`degraded` 状态（无 Ollama）属正常

---

## English

### What it does

- **Memory** — card-based long-term memory: search, expand, in-place update, corrective feedback, tasks, daily digest. Hybrid keyword + vector search (Ollama optional).
- **Identity** — name, character, boundaries and working style are stored as one identity card with an owner-approved fingerprint; every host reads the same verifiable identity block.
- **Mountable** — 12 MCP tools (`pma_search`, `pma_expand`, `pma_batch_ingest`, `pma_card_update`, `pma_feedback`, `pma_task_*`, …), plus an HTTP API and a CLI.
- **Local-first** — binds to `127.0.0.1` only; write endpoints require a locally generated token. Works without any LLM or embedding service (falls back to keyword search).

### Quick start

```bash
bash scripts/install.sh                                             # 1. install & start (Python 3.10+)
.venv/bin/python scripts/set_name.py --name "Mia" --owner "You"     # 2. name it — the mandatory first step
.venv/bin/python scripts/mount_cli.py status                        # 3. expect "named": true
```

### Mount it into your local AI host

```bash
.venv/bin/python scripts/autoconfig.py --client auto    # detect & write WorkBuddy / Codex / DSH config (backs up first)
.venv/bin/python scripts/autoconfig.py --print          # generic MCP JSON snippet for any other host
```

| Host | Config file | Written entry |
|---|---|---|
| WorkBuddy | `~/.workbuddy/mcp.json` | `mcpServers.pma` (JSON) |
| Codex | `~/.codex/config.toml` | `[mcp_servers.pma]` (TOML) |
| DSH | `~/.dsh/profiles/desktop/cordis.patch.yml` | `@deepseek-ai/dsh-mcp-client` insert entry (YAML) |

Restart the host, then ask it to remember something and to recall it — you should see `pma_batch_ingest` and `pma_search` being called.

### Docs

`docs/使用手册.md` (user manual), `docs/挂载手册.md` (mount protocol & adapter duties), `docs/AI安装说明.md` (step-by-step install guide written for an AI assistant) — all in Chinese.

### License

MIT © 2026 阿布 (Abu)
