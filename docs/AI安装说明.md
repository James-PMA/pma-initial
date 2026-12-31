# AI 安装说明（给代装的 AI 助手）

> 你是被主人叫来安装 PMA 初始版（纯净版）的 AI。按本文按顺序执行，每一步都有可验证的输出。
> 核心要求：**装完之后第一步，是让主人给它起一个名字** —— 没有名字之前，挂载端拿不到身份。

## 0. 先确认三件事

1. 解压后的包目录 `pma-initial/` 已放在主人指定的位置，记为 `$PMA_HOME`；
2. 机器有 Python 3.10+（`python3 --version`）；
3. 这台机器是 macOS / Linux（Windows 请用 WSL）。

这个包是纯净的：`data/` 下没有数据库、没有卡片、没有凭据、没有旧身份。**不要**从任何别处复制
`pma.db`、`identity-approval.json`、`pma.token` 进来。

## 1. 安装并启动

在 `$PMA_HOME` 下执行：

```bash
bash scripts/install.sh
```

期望输出依次包含：

- `[3/4] 初始化空库 ... 空库就绪：data/pma.db（0 张卡）`
- `[4/4] 后台启动服务（http://127.0.0.1:8077）... 服务已就绪`
- 末尾提示「还差最后一步 —— 给它起个名字」

如果 8077 被占用或你想换端口，用 `PMA_PORT=8090 bash scripts/install.sh`（之后所有命令也带 `PMA_PORT=8090`）。

## 2. 第一步：问主人名字，然后起名

**先问主人**：「给这位新伙伴起个什么名字？」得到名字后再执行：

```bash
.venv/bin/python scripts/set_name.py --name "主人给的名字" --owner "主人的称呼"
```

- 名字只能起一次；如果主人想连性格一起定，问完后可以写一份身份 JSON 用
  `--identity-file 身份.json` 传入（字段见 `docs/使用手册.md` 第 3 节），否则其余字段先用默认模板。
- 不要替主人自己编一个名字去起名；没有主人授意，不得跳过这一步。

期望输出：`"status": "ok"`，带 `card_id`、`revision: 1`、`sha256`。

## 3. 验证（每一项都真跑）

```bash
# ① 服务健康
curl -s http://127.0.0.1:8077/health
#   期望："status":"ok" 或 "degraded"（没有 Ollama 时 degraded 属正常），"api_liveness":"ok"

# ② 已起名
.venv/bin/python scripts/mount_cli.py status
#   期望："named": true，identity.name 是主人给的名字

# ③ 身份块可取、可校验
.venv/bin/python scripts/mount_cli.py identity
#   期望：有 card_id / revision / sha256 / block（block 以 <pma-identity 开头）

# ④ 记忆端口可读写（写入一条测试卡，确认 created=1）
.venv/bin/python - <<'PY'
import json, subprocess, sys
req = {"operation": "memory.create", "exposure": "cloud", "payload": {
  "sensitivity": "api_ok", "raw": "安装自检：这是一条测试记忆。",
  "event": {"title": "安装自检", "summary": "安装自检", "event_type": "event",
            "importance": 0.3, "event_time": "2026-01-01T00:00:00+00:00"}}}
out = subprocess.run([sys.executable, "scripts/mount_cli.py", "call"], input=json.dumps(req),
                     capture_output=True, text=True)
print(out.stdout[:300])
PY
```

（测试卡会留在库里；如不想留，之后在宿主里用 `pma_feedback`/或者接受它即可。）

## 4. 把 PMA 挂到宿主（自动配置）

先问清主人用哪个宿主（WorkBuddy / Codex / DSH / 其他），然后：

```bash
# 自动探测本机已安装的宿主并写入 MCP 配置（写前备份、写后回读；可先加 --dry-run 看计划）
.venv/bin/python scripts/autoconfig.py --client auto

# 只配指定的：--client workbuddy | codex | dsh | all
# 其他 MCP 宿主：输出通用 JSON，贴进宿主配置
.venv/bin/python scripts/autoconfig.py --print
```

期望输出每个宿主一行 `[workbuddy] updated: ...`（已配好则是 `unchanged`，没装是 `skipped`）。
**配完提醒主人重启宿主**，再在宿主里说一句「记住：安装自检」确认它调用了 `pma_batch_ingest`。

宿主不支持 MCP 时，用 `scripts/mount_cli.py call` 的 HTTP 端口方式（见 `docs/挂载手册.md` 第 3 节）。
手工配置的 JSON / TOML / YAML 写法见 `docs/挂载手册.md` 第 2 节。

然后把这一句放进宿主的系统提示（并注入身份块，细节见 `docs/挂载手册.md` 第 4 节）：

> 你的长期记忆与身份由本机 PMA 服务提供：检索用 `pma_search`，展开用 `pma_expand`，写入用 `pma_batch_ingest`，
> 纠错用 `pma_feedback`；没有查到就如实说，不要编造记忆。

## 5. 异常处理

| 现象 | 原因与处理 |
|---|---|
| `bash: python3: command not found` 或版本 <3.10 | 让主人装 Python 3.10+，或 `PMA_PYTHON=/path/python3 bash scripts/install.sh` |
| pip 安装失败 | 检查网络/镜像；重跑 `install.sh` 是幂等的 |
| 服务没起来 | 看 `tail -50 logs/pma.log`；端口占用换 `PMA_PORT` |
| `set_name.py` 报连不上服务 | 先 `bash scripts/start_pma.sh &` 再起名 |
| `mount_cli.py status` 里 `named: false` | 还没起名，回到第 2 步 |
| 起名报 `status_line_exists` | 已经起过名字了，改名用 `--force` |
| `status: degraded`、`memory_search.mode=lexical` | 本机没有 Ollama 向量服务，不影响使用（关键词检索照常）；装了 Ollama 并 `ollama pull nomic-embed-text` 后自动转 hybrid |

## 6. 红线

- 不得复制任何其他 PMA 实例的数据、卡片或身份文件进这个包；
- 不得修改 `pma/identity.py` 去跳过批准指纹校验；
- 不得把 `data/pma.token` 写进提示词、日志或对外消息；
- 监听地址默认只许 `127.0.0.1`，不要改成对外暴露；确需远程访问，先加 HTTPS 与鉴权并征得主人同意。
