"""PMA HTTP API（只绑回环）。

写接口（POST /cards）要求 X-PMA-Token；读接口在回环上开放。
P1 是单租户本地部署，没有用户隔离 —— 该假设记在 docs/decisions.md。
"""
from __future__ import annotations

import json
import ipaddress
import os
import secrets
import time
from datetime import datetime, timedelta, timezone
from threading import Lock
from contextlib import contextmanager, asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import (agents, anti_dependency, audit, cardlist, db, digest, errors, evolution,
               guards, ingest, insights)
from . import master_agent, proactivity, topics
from .assembly import assemble, verify_plan_output
from .cards import (NotUpdatable, RuleConflict, create_card, rule_gate_coverage,
                    update_card)
from .config import API_SCHEMA_VERSION, CONFIG, DB_SCHEMA_VERSION, MCP_SCHEMA_VERSION, OLLAMA_BASE
from .expand import CardNotFound, ExposureBlocked, expand
from .extract_meta import extract_fields
from .feedback import apply_feedback
from .model_router import ModelRouter
from .objects import load_object
from .ollama_client import Embedder, EmbedError, OllamaEmbedder
from .routing import route
from .schema import (
    ValidationError,
    validate_assemble_payload,
    validate_batch_ingest_payload,
    validate_delegate_payload,
    validate_extract_payload,
    validate_insight_generate_payload,
    validate_insight_status_payload,
    validate_task_create_payload,
    validate_task_update_payload,
)
from .search import search
from .tasks import InvalidTransition, TaskNotFound, create_task, update_status

TOKEN_HEADER = "X-PMA-Token"
# 管理员凭据与业务 token **分开**（P6）：同一个 token 既能把卡写进库、又能批准一个新能力，
# 等于「能改记忆的人自动能扩权限」。两个凭据都在本机，但混成一个就没有分级可言。
ADMIN_HEADER = "X-PMA-Admin-Token"

# 跨域来源：默认不开放（单机本地服务）。需要时用 PMA_CORS_ORIGINS 环境变量配置。
UI_ALLOWED_ORIGINS = tuple(
    o.strip() for o in os.environ.get("PMA_CORS_ORIGINS", "").split(",") if o.strip()
)

# 本机信任边界（docs/decisions.md D-017 / D-021）：只接受来自回环地址的请求。
# 这层与「绑 127.0.0.1」互补：绑定地址可能被改（PMA_HOST、反代、容器端口映射），
# 客户端地址改不了，故在请求层再挡一次，把「哪天暴露到局域网」变成显式失败而不是静默放开。
#
# IPv6（P2 §0.3）：P1 只比对了 "127.0.0.1" 等字符串，`::1` 会被 403 误挡。
# 现在按地址语义判断，IPv4 / IPv6 / IPv4-mapped（::ffff:127.0.0.1）都走 is_loopback。
# "testclient" 是 Starlette TestClient 的进程内伪造地址，TCP 客户端的地址永远是数字 IP，
# 外部无法冒充，故单独放行不影响外部防护。
_INPROCESS_CLIENTS = {"testclient"}


def is_loopback_host(host: str | None) -> bool:
    """仅按地址语义判断是否回环，不做字符串白名单。

    - `127.0.0.1` / `127.x.y.z` → True（IPv4 整段 127/8 都是回环）
    - `::1` → True
    - `::ffff:127.0.0.1` → True（IPv4-mapped，is_loopback 会跟随映射判断）
    - `localhost` → True（非 IP 字面量，但语义确为回环）
    - 其余（含空、公网 IP、局域网 IP）→ False
    """
    if not host:
        return False
    if host in _INPROCESS_CLIENTS:
        return True
    literal = host.strip()
    if literal.startswith("[") and literal.endswith("]"):
        literal = literal[1:-1]
    try:
        return ipaddress.ip_address(literal).is_loopback
    except ValueError:
        return literal.lower() == "localhost"


def _load_token() -> str:
    env = os.environ.get("PMA_TOKEN")
    if env:
        return env.strip()
    path = CONFIG.token_file
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            token = fh.read().strip()
        if token:
            return token
    os.makedirs(os.path.dirname(path), exist_ok=True)
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(token + "\n")
    return token


def _load_admin_token() -> str:
    """管理员凭据只从环境变量读，**不落盘、不自动生成**。

    业务 token 会自己生成并写进 `data/pma.token`（缺了服务就起不来）；
    管理员凭据相反 —— 没配就等于「本机没有人被授权批准新能力」，
    这时审批接口应当明确拒绝，而不是悄悄造一个谁都能读到的 token 文件。
    """
    return (os.environ.get("PMA_ADMIN_TOKEN") or "").strip()


def _default_client():
    """只有配置了 DEEPSEEK_API_KEY 才建真实客户端；否则返回 None，路由一律走降级路径。"""
    from .deepseek_client import DeepSeekClient, api_key_present

    if not api_key_present():
        return None
    return DeepSeekClient(
        base_url=CONFIG.deepseek_base_url,
        model=CONFIG.chat_model,
        timeout_s=CONFIG.deepseek_timeout_s,
        max_retries=CONFIG.deepseek_max_retries,
    )


def _default_local_client():
    """按 `PMA_FALLBACK_MODEL` 构造本机 Ollama 客户端；解析不出等于「没有本地兜底」。

    只在装配期构造对象，**不探测连通性** —— 连不上由第一次调用如实记
    `local_unavailable` 并继续降级到规则，不在启动时把服务拖慢或拦死。
    """
    from .local_model import OllamaChatClient, resolve_spec

    spec = resolve_spec(CONFIG.fallback_model)
    if spec is None:
        return None
    _, name = spec
    return OllamaChatClient(
        name,
        base_url=OLLAMA_BASE,
        timeout_s=CONFIG.local_timeout_s,
        num_ctx=CONFIG.local_num_ctx,
    )


def _exposure(request: Request) -> str:
    """暴露模式由调用方声明（MCP 双实例各带一个），默认取服务配置。

    cloud 只会**更严**（过滤/拒绝 local_only），所以调用方声明 cloud 不构成提权。
    """
    raw = (request.headers.get("X-PMA-Exposure") or CONFIG.exposure).strip().lower()
    return raw if raw in ("cloud", "local") else CONFIG.exposure


def _err(status: int, code: str, message: str, *, field: str | None = None):
    body = {"error": {"code": code, "message": message}}
    if field:
        body["error"]["field"] = field
    return JSONResponse(status_code=status, content=body)


# `/proactivity/level` 的合法字段白名单（C，D-186）。写在这里而不是散在函数体里：
# 报错信息要把「合法字段有哪些」念出来，两者必须是同一份常量。
LEVEL_FIELDS = frozenset({"level", "note"})


def create_app(
    embedder: Embedder | None = None,
    db_path: str | None = None,
    router: ModelRouter | None = None,
) -> FastAPI:
    app = FastAPI(title="PMA", version=API_SCHEMA_VERSION)
    app.state.embedder = embedder or OllamaEmbedder()
    app.state.db_path = db_path or CONFIG.db_path
    app.state.token = _load_token()
    app.state.admin_token = _load_admin_token()
    # 模型路由：默认不带客户端（只有配置了 DEEPSEEK_API_KEY 才建 client），
    # 这样没配 key 的环境不会在 import 期就炸，且所有调用都会走可解释的降级路径。
    # 本地兜底只在装配期注入：单测直接 new ModelRouter() 时它是 None，行为与 P10 一致。
    app.state.router = router or ModelRouter(
        client=_default_client(), local_client=_default_local_client()
    )

    readiness_lock = Lock()
    readiness_cache = None
    readiness_at = 0.0

    def remember_readiness(degraded: bool):
        nonlocal readiness_cache, readiness_at
        readiness_cache = {
            "status": "degraded" if degraded else "ok",
            "mode": "lexical" if degraded else "hybrid",
            "reason": "embedding_unavailable" if degraded else None,
            "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "cache_ttl_seconds": 30,
        }
        readiness_at = time.monotonic()

    def memory_readiness():
        # Fixed non-personal input; bounded real probe and a cache avoid polling load.
        with readiness_lock:
            if readiness_cache is None or time.monotonic() - readiness_at >= 30:
                try:
                    if isinstance(app.state.embedder, OllamaEmbedder):
                        app.state.embedder.embed(["PMA readiness"], timeout_s=1.0)
                    else:
                        app.state.embedder.embed(["PMA readiness"])
                except EmbedError:
                    remember_readiness(True)
                else:
                    remember_readiness(False)
            return dict(readiness_cache)

    @contextmanager
    def conn_scope():
        conn = db.connect(app.state.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def deny_without_token(request: Request, label: str):
        """写接口的统一鉴权。

        P2 新增的三个写接口（/tasks、/tasks/update、/feedback）必须和 /cards 同等待遇：
        「MCP 侧要求带 token」不等于「服务端会校验 token」—— 少了这一层，
        token 就是个摆设，任何本机进程（含被注入的 MCP 子进程）都能改任务状态。
        """
        token = request.headers.get(TOKEN_HEADER, "")
        if not secrets.compare_digest(token, app.state.token):
            audit.append(
                action="http.deny",
                target=label,
                detail=f"缺少或错误的 {TOKEN_HEADER}",
                result="fail",
            )
            return _err(401, "unauthorized", f"需要有效的 {TOKEN_HEADER}")
        return None

    def require_admin(request: Request, label: str):
        """管理员审批（P6）：批准、确认、否决能力提议只认这一个凭据。

        没配 `PMA_ADMIN_TOKEN` 时**一律拒绝**，而不是退化成「本机请求放行」——
        退化的结果是任何一个本机进程都能扩能力，那正是 C10 要防的事。
        `admin_not_configured` 用 403 而不是 401：这不是「凭据错了」，是「没人被授权」，
        两种情况的处置完全不同（前者换 token，后者配 token）。
        """
        if not app.state.admin_token:
            audit.append(
                action="http.deny",
                target=label,
                detail=f"未配置管理员凭据（{ADMIN_HEADER}）",
                result="fail",
            )
            return _err(403, "admin_not_configured",
                        f"未配置管理员凭据；先设置 PMA_ADMIN_TOKEN 才能使用 {label}")
        supplied = request.headers.get(ADMIN_HEADER, "")
        if not secrets.compare_digest(supplied, app.state.admin_token):
            audit.append(
                action="http.deny",
                target=label,
                detail=f"缺少或错误的 {ADMIN_HEADER}",
                result="fail",
            )
            return _err(401, "unauthorized", f"需要有效的 {ADMIN_HEADER}")
        return None

    db.init_db(app.state.db_path).close()
    # P5：能力注册表在启动时与代码里的 AUTHORS 对齐（幂等，只在有变化时写审计）。
    # 放在这里而不是 seed 脚本：新增能力应该是「加一个类 + 重启」，
    # 漏跑 seed 的表现是「注册了但路由找不到」，很难从现象定位。
    boot = db.connect(app.state.db_path)
    try:
        agents.ensure_registry(boot)
    finally:
        boot.close()

    @app.middleware("http")
    async def loopback_only(request: Request, call_next):
        """信任边界：非回环来源一律拒绝（D-017）。

        逃生舱：`PMA_ALLOW_NON_LOOPBACK=1` 时放行，但那意味着必须已经
        接入多租户鉴权与数据隔离，不能只靠单个 token。
        """
        client_host = request.client.host if request.client else ""
        if not is_loopback_host(client_host) and os.environ.get("PMA_ALLOW_NON_LOOPBACK") != "1":
            audit.append(
                action="http.deny",
                target=f"{request.method} {request.url.path}",
                detail=f"非回环来源 {client_host!r}，已被本机信任边界拒绝",
                result="fail",
            )
            return _err(403, "non_loopback_client",
                        "PMA 只接受本机（回环）请求；对局域网开放前必须先接入多租户鉴权")
        return await call_next(request)

    # CORS 必须在回环中间件**之后**注册：Starlette 的 add_middleware 往前插，
    # 后注册的在外层。预检（OPTIONS）由 CORS 层直接答，不会落到业务路由，
    # 也就不会因为「OPTIONS 没有 token」在审计里留一条 http.deny。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(UI_ALLOWED_ORIGINS),
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=[TOKEN_HEADER, ADMIN_HEADER, "X-PMA-Exposure", "X-PMA-UI",
                       "Content-Type"],
        max_age=600,
    )

    # ---------------- P9：看板 UI（不需要鉴权） ----------------
    # 读接口在回环上一律开放（本卡之前就是这样），UI 页面同样如此：
    # 页面本身只有布局与空表格，数据全靠后续 fetch 拉；给它加 token 只会变成
    # 「iframe 打不开」—— 而它挡不住任何东西，因为同一台机器上 curl 一样能读。
    @app.post("/quality/versions")
    async def version_history(request: Request):
        if _exposure(request) != "local" or CONFIG.exposure == "cloud":
            return _err(403,"local_only_metric","仅本地可查")
        denied = deny_without_token(request, "POST /quality/versions")
        if denied is not None:
            return denied
        body = await _json_body(request)
        if not isinstance(body, dict) or not isinstance(body.get("card_id"),str):
            return _err(400,"invalid_card","请提供卡片编号")
        cid = body["card_id"]
        from .versioning import previous, restore
        with conn_scope() as conn:
            rows = conn.execute("SELECT id,saved_at,reason,actor FROM memory_versions"
                                " WHERE card_id=? ORDER BY id DESC",(cid,)).fetchall()
            if not rows:
                return _err(404,"no_history","该卡没有升级后的内容版本")
            head = rows[0]["id"]
            if body.get("action")=="restore" and "version" not in body:
                return _err(400,"invalid_version","请明确选择版本")
            version = body.get("version",head)
            if type(version) is not int:
                return _err(400,"invalid_version","版本号必须为整数")
            try:
                if body.get("action")=="restore":
                    if body.get("expected_head")!=head or body.get("confirm") is not True:
                        return _err(409,"confirm","请先刷新版本并确认")
                    with guards.write_scope(conn, allow=guards.CARD_UPDATE_ALLOW,label="restore"):
                        result=restore(conn,app.state.embedder,cid,version,head)
                    return {"status":result["status"]}
                old=previous(conn,cid,version)
                current=conn.execute("SELECT title,summary,detail FROM cards WHERE id=?",(cid,)).fetchone()
                from .cards import _read_raw
                return JSONResponse({"versions":[dict(r) for r in rows],"head":head,"selected":version,
                    "before":{k:old[k] for k in ("title","summary","detail")},
                    "raw":old["raw"][0]["text"] if old["raw"] else None,
                    "current":dict(current),"current_raw":_read_raw(conn,cid)},headers={"Cache-Control":"no-store"})
            except LookupError:
                return _err(404,"no_version","未找到指定版本")
            except (NotUpdatable,ValidationError) as exc:
                return _err(409,"restore_refused",str(exc))
            except EmbedError:
                return _err(503,"model_unavailable","向量服务不可用，未恢复")

    @app.get("/quality")
    def get_quality(request: Request):
        if _exposure(request) != "local" or CONFIG.exposure == "cloud":
            return _err(403, "local_only_metric", "记忆质量仅在本地模式可用")
        from .quality import report
        from contextlib import closing
        with closing(db.connect(app.state.db_path, readonly=True)) as conn:
            conn.execute("BEGIN")
            data = report(conn, root=os.path.dirname(os.path.dirname(app.state.db_path)))
        return JSONResponse(data, headers={"Cache-Control":"no-store"})

    @app.get("/health")
    def health():
        readiness = memory_readiness()
        with conn_scope() as conn:
            counts = {
                "cards": conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0],
                "event_index": conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE kind='event_index'"
                ).fetchone()[0],
                "event_detail": conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE kind='event_detail'"
                ).fetchone()[0],
                "raw_segments": conn.execute("SELECT COUNT(*) FROM raw_segments").fetchone()[0],
                "entities": conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0],
                "embeddings": conn.execute("SELECT COUNT(*) FROM card_embeddings").fetchone()[0],
                "tasks": conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0],
                "task_events": conn.execute("SELECT COUNT(*) FROM task_events").fetchone()[0],
                "roles": conn.execute("SELECT COUNT(*) FROM cards WHERE kind='role'").fetchone()[0],
                "skills": conn.execute("SELECT COUNT(*) FROM cards WHERE kind='skill'").fetchone()[0],
                "resource_types": conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE kind='resource_type'").fetchone()[0],
                "resource_instances": conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE kind='resource_instance'").fetchone()[0],
                "safeties": conn.execute("SELECT COUNT(*) FROM cards WHERE kind='safety'").fetchone()[0],
                "assembly_plans": conn.execute(
                    "SELECT COUNT(*) FROM assembly_plans").fetchone()[0],
                "cards_local_only": conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE sensitivity='local_only'"
                ).fetchone()[0],
                "cards_api_ok": conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE sensitivity='api_ok'"
                ).fetchone()[0],
                # P4：记忆图与软遗忘的可见度。灰化/冷却的数目单独报，
                # 否则「记忆库有 86 张卡」和「其中 30 张已经想不起来了」看起来是同一件事。
                "edges_total": conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0],
                "edges_local_only": conn.execute(
                    "SELECT COUNT(*) FROM edges WHERE sensitivity='local_only'").fetchone()[0],
                "cards_grayed": conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE state='grayed'").fetchone()[0],
                "cards_cooling": conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE state='cooling'").fetchone()[0],
                "cards_archived": conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE state='archived'").fetchone()[0],
                "cards_pinned": conn.execute(
                    "SELECT COUNT(*) FROM cards WHERE pinned=1").fetchone()[0],
                "pending_proactive": conn.execute(
                    "SELECT COUNT(*) FROM pending_proactive WHERE status='queued'").fetchone()[0],
                # P5：能力注册表与代理链路。分开报「注册了几个」和「有几个可用」——
                # disabled 的能力仍在表里，把两者混成一个数会让「路由为什么没派活」
                # 变成只能翻库才能回答的问题。
                "capabilities": conn.execute(
                    "SELECT COUNT(*) FROM capability_registry").fetchone()[0],
                "capabilities_active": conn.execute(
                    "SELECT COUNT(*) FROM capability_registry WHERE state='active'").fetchone()[0],
                "agent_traces": conn.execute("SELECT COUNT(*) FROM agent_traces").fetchone()[0],
                # P6：导师与受控自进化。pending 单独报 —— 它是「提议经人确认后尚未生效」
                # 的中间态；混进 active 会让「有几个能力能派活」变成必须翻表才能回答的问题。
                "capabilities_pending": conn.execute(
                    "SELECT COUNT(*) FROM capability_registry WHERE state='pending'").fetchone()[0],
                "insights": conn.execute("SELECT COUNT(*) FROM insights").fetchone()[0],
                "insights_pending": conn.execute(
                    "SELECT COUNT(*) FROM insights WHERE status='pending'").fetchone()[0],
                "capability_gaps": conn.execute(
                    "SELECT COUNT(*) FROM capability_gaps").fetchone()[0],
                "capability_proposals": conn.execute(
                    "SELECT COUNT(*) FROM capability_proposals").fetchone()[0],
            }
            migration = db.status(conn)
            level = proactivity.current_level(conn)
            effective, level_reason = proactivity.effective_level(conn)
            proactive_used = proactivity.daily_used(conn)
            # 建卡闸的增量覆盖率也挂在这里（2026-11-08 22:19 用户认可）：这道闸的数据
            # 原本只有 `guard.py rules` 能看，等于「过闸率」只有主动跑命令的人知道。
            # 放进 /health 的理由是它跟 db_user_version、daily_proactive_used 同类 ——
            # 都是一个回答「现在的状态对不对」的标量，不是业务数据。
            gate = rule_gate_coverage(conn)
        return {
            "status": readiness["status"],
            "api_liveness": "ok",
            "memory_search": readiness,
            "api_schema_version": API_SCHEMA_VERSION,
            "mcp_schema_version": MCP_SCHEMA_VERSION,
            "config_version": CONFIG.config_version,
            "exposure": CONFIG.exposure,
            "db": app.state.db_path,
            "db_user_version": migration["user_version"],
            "pending_migrations": migration["pending"],
            "embed_model": app.state.embedder.model,
            "embed_dim": app.state.embedder.dim,
            # 只报装配结果，不做连通探测：health 每次都被调用，探 11434 会把接口拖慢。
            # 想知道本地模型是否真的活着，看 audit 里 model.route 的 local= 字段。
            "local_model": getattr(getattr(app.state.router, "local_client", None), "model", None),
            "proactivity_level": level,
            "proactivity_effective_level": effective,
            "proactivity_level_reason": level_reason,
            "daily_proactive_used": proactive_used,
            "daily_proactive_limit": CONFIG.daily_proactive_limit,
            # 只给面板要用的几个数，不把 through_ids / 全量 bypassed 塞进健康接口：
            # 那是排查时用 guard.py 看的，健康接口只要回答「新卡有没有漏」。
            "rule_gate": {
                "since": gate["new_since"],
                "new_total": gate["new_total"],
                "new_through": gate["new_through"],
                "new_ungated": gate["new_ungated"],
                "total": gate["total"],
                "through_gate": gate["through_gate"],
                "hand_written": len(gate["hand_written"]),
                "bypassed": len(gate["bypassed"]),
            },
            "counts": counts,
        }

    @app.get("/cards")
    def get_cards(request: Request, sort: str = cardlist.DEFAULT_SORT,
                  limit: int = cardlist.DEFAULT_LIMIT, offset: int = 0,
                  kind_group: str = cardlist.DEFAULT_KIND_GROUP,
                  event_type: str | None = None,
                  include_superseded: bool = False):
        """看板默认视图：按 recent / used / all 三种口径列卡，不做检索。

        路径与 `POST /cards` 同名不同方法 —— 一个写一个读，语义上都是「卡片集合」，
        拆成 `/cards/list` 反而会让调用方猜哪个才是集合。

        `kind_group` / `event_type` 是 P9.1 加的分类筛选。**默认值刻意保持 `index`**：
        既有调用方与 28 项口径测试都按 81 张索引卡断言，改默认值会让失败原因
        从「口径变了」伪装成「功能坏了」。

        `include_superseded`（P9.3）默认 False：已被取代的状态卡不进看板。
        看板回答的是「现在我有什么」，历史快照混进来会把当前状态挤下去。
        """
        try:
            with conn_scope() as conn:
                return cardlist.list_cards(conn, sort=sort, limit=limit, offset=offset,
                                           exposure=_exposure(request),
                                           kind_group=kind_group, event_type=event_type,
                                           include_superseded=include_superseded)
        except ValueError as exc:
            return _err(400, "invalid_value", str(exc))

    @app.get("/objects/{card_id}")
    def get_object(request: Request, card_id: str):
        """对象卡详情：role / skill / resource_type / resource_instance / safety。

        存在的理由：对象卡的正文在 `content_json`（技能的 steps/tools/output_schema、
        安全规则的 rules/forbidden、角色的 capabilities/boundaries），而 `/expand`
        只按摘要拼一段文本返回 —— 对对象卡等于返回一句 16 字的简介，把结构化内容丢光。
        `load_object()` 本来就有，只是此前只被 `pma/assembly.py` 用，没有对外出口。

        口径与 `/expand` 对齐（不能一个严一个松，否则「cloud 下读不到」就成了摆设）：
        - 只读，不要 token（本机回环上的读接口一律开放，见 /ui 那段的理由）
        - cloud 暴露面下 `sensitivity != 'api_ok'` 一律 403，且不带任何正文片段
        - 未知 id 与「存在但不是对象卡」都返回 404：两者对调用方是同一件事，
          分开返回会让人能拿它探测事件卡的 id 空间
        """
        with conn_scope() as conn:
            card = load_object(conn, card_id)
            if card is None:
                return _err(404, "object_not_found", f"没有对象卡 {card_id}")
            if _exposure(request) == "cloud" and card["sensitivity"] != "api_ok":
                audit.append(
                    action="objects.deny",
                    target=card_id,
                    detail=f"exposure=cloud 拒绝读取 sensitivity={card['sensitivity']} 的对象卡",
                    result="fail",
                    card_id=card_id,
                )
                return _err(403, "exposure_blocked",
                            f"cloud 暴露模式不读取 {card['sensitivity']} 对象卡；"
                            "需切本地模式或标记 api_ok")
            return card

    @app.post("/cards")
    async def post_cards(request: Request):
        denied = deny_without_token(request, "POST /cards")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        # 规则类卡片的查重豁免必须从**原始载荷**取：`validate_card_payload` 只按白名单
        # 取卡片字段，未知键会被静默丢掉（D-189 第 2 项），拿到的永远是 False。
        allow_new_rule = bool(payload.get("allow_new_rule")) if isinstance(payload, dict) else False
        allow_new_reason = payload.get("allow_new_reason") if isinstance(payload, dict) else None
        try:
            with conn_scope() as conn:
                # 副作用闸：`POST /cards` 会顺手派生任务、写实体、写向量。
                # 之前「落卡顺手派生出两条假任务、过两天才发现」就是漏了这一层。
                # 这里如实记录它到底动了哪些表，并写进响应，不再靠事后回想。
                with guards.write_scope(conn, allow=guards.CARD_WRITE_ALLOW,
                                        label="POST /cards") as scope:
                    result = create_card(conn, app.state.embedder, payload,
                                         allow_new_rule=allow_new_rule,
                                         allow_new_reason=allow_new_reason)
                result["side_effects"] = scope.as_dict()
        except RuleConflict as exc:
            # 409 而不是 400：这不是参数写错，是库里已经有一条类似规则。
            # 把候选一并带回去，调用方不用再查一次才知道该合并到哪张。
            body = {"error": {"code": "rule_exists", "message": exc.advice}}
            body.update(exc.as_dict())
            return JSONResponse(status_code=409, content=body)
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        except Exception as exc:  # embedding 网络失败等
            audit.append(
                action="cards.create", target="POST /cards", detail=f"error={exc}", result="fail"
            )
            return _err(502, "write_failed", str(exc))
        return JSONResponse(status_code=201 if result["status"] == "created" else 200, content=result)

    @app.post("/cards/update")
    async def post_cards_update(request: Request):
        """就地更新一张状态卡（P9.3）。

        为什么需要这个端点：`POST /cards` 只能追加。项目每天推进三次，
        追加三次就是三张卡、三条 raw、三张详情卡，而三张都自称是「当前状态」。
        正确模型是「一条状态线 + 一串历史」，所以给「往前走了」一个专门的写入口。

        只对状态型卡片开放（`PMA_STATEFUL_TYPES`）。事件卡拒绝更新，理由写在
        `cards.update_card` 里：事件卡的不可变是它的价值。
        """
        denied = deny_without_token(request, "POST /cards/update")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            with conn_scope() as conn:
                with guards.write_scope(conn, allow=guards.CARD_UPDATE_ALLOW,
                                        label="POST /cards/update") as scope:
                    result = update_card(conn, app.state.embedder, payload)
                result["side_effects"] = scope.as_dict()
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        except LookupError:
            return _err(404, "card_not_found",
                        "没有找到要更新的状态卡；先用 /search 或 GET /cards?event_type=... 确认它存在")
        except NotUpdatable as exc:
            return _err(409, "not_updatable", str(exc))
        except Exception as exc:
            audit.append(action="cards.update", target="POST /cards/update",
                         detail=f"error={type(exc).__name__}: {exc}", result="fail")
            return _err(502, "write_failed", str(exc))
        return JSONResponse(status_code=200, content=result)

    @app.post("/cards/extract_test")
    async def post_extract_test(request: Request):
        """只跑提取、不写库（P6.5 §2.6）。

        不需要凭据：它不改变任何状态，只把一段文本算成 meta。给它加鉴权会逼着
        调试的人去读 token 文件，而它连一张卡都写不了。
        """
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            req = validate_extract_payload(payload)
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        res = extract_fields(req["text"])
        return {
            "schema_version": API_SCHEMA_VERSION,
            "text_chars": len(req["text"]),
            "meta": res["meta"],
            "matches": res["matches"],
            "notes": res["notes"],
        }

    @app.post("/cards/batch_ingest")
    async def post_cards_batch_ingest(request: Request):
        """批量摄入：一段段文本 → 一张张卡片（P8 §3）。

        状态码按结果分三档，不是一律 201：全部失败时给 502，调用方才能区分
        「写进去了但重复」与「一条都没写」。一律 201 会把后者伪装成成功。
        """
        denied = deny_without_token(request, "POST /cards/batch_ingest")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            req = validate_batch_ingest_payload(payload)
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)

        try:
            with conn_scope() as conn:
                result = ingest.batch_ingest(
                    conn, app.state.embedder, req["texts"], source=req["source"],
                    sensitivity=req["sensitivity"], event_type=req["event_type"],
                    event_time=req["event_time"], entities=req.get("entities"),
                    actor="agent",
                )
        except Exception as exc:
            audit.append(action="cards.batch_ingest", target="POST /cards/batch_ingest",
                         detail=f"error={type(exc).__name__}: {exc}", result="fail")
            return _err(502, "write_failed", str(exc))

        items = result.get("items") or []
        if (not result["created"] and not result["deduped"] and items
                and all(i.get("error") == "rule_conflict" for i in items)):
            # 整批都撞了规则查重闸：这是「库里已有类似规则」的状态冲突（409），
            # 不是写入失败（502）。逐条结果里带着 verdict / advice / candidates，
            # 调用方能直接看到该并入哪张卡，不用盲猜措辞重试。
            # 顶层再带一份 error（对齐 /cards 的 409 形状）：MCP 侧只看 error.message，
            # 没有这一层就只能拿整段 JSON 兜进错误文本。
            first = items[0]
            result = {**result, "error": {
                "code": "rule_exists",
                "message": (f"rule_conflict({first.get('verdict')})：{first.get('message') or '库里已有类似规则'}"),
            }}
            status = 409
        else:
            status = 201 if result["created"] else (200 if result["deduped"] else 502)
        return JSONResponse(status_code=status,
                            content={"schema_version": API_SCHEMA_VERSION, **result})

    @app.post("/search")
    async def post_search(request: Request):
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            with conn_scope() as conn:
                result = search(conn, app.state.embedder, payload, exposure=_exposure(request))
            with readiness_lock:
                remember_readiness(result["retrieval"]["degraded"])
            return result
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        except Exception as exc:
            audit.append(
                action="search.query", target="POST /search", detail=f"error={exc}", result="fail"
            )
            return _err(502, "search_failed", str(exc))

    @app.post("/expand")
    async def post_expand(request: Request):
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            with conn_scope() as conn:
                return expand(conn, payload, exposure=_exposure(request))
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        except ExposureBlocked as exc:
            return _err(403, "exposure_blocked",
                        f"cloud 暴露模式不展开 {exc.sensitivity} 卡片；需切本地模式或标记 api_ok")
        except CardNotFound as exc:
            audit.append(
                action="expand.get", target=exc.card_id, detail="卡片不存在", result="fail",
                card_id=exc.card_id,
            )
            return _err(404, "card_not_found", f"没有卡片 {exc.card_id}")

    # ---------------- P2 ----------------

    @app.post("/route")
    async def post_route(request: Request):
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            with conn_scope() as conn:
                return route(conn, app.state.router, payload)
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        except Exception as exc:
            audit.append(action="route.decide", target="POST /route",
                         detail=f"error={exc}", result="fail")
            return _err(502, "route_failed", str(exc))

    @app.post("/tasks")
    async def post_tasks(request: Request):
        denied = deny_without_token(request, "POST /tasks")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            req = validate_task_create_payload(payload)
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        try:
            with conn_scope() as conn:
                task = create_task(
                    conn,
                    card_id=req["card_id"], title=req["title"], status=req["status"],
                    deliverable=req["deliverable"], due_time=req["due_time"],
                    acceptance=req["acceptance"], confidence=req["confidence"],
                    origin=req["origin"],
                    extra_levels=[req["sensitivity"]] if req["sensitivity"] else None,
                    actor="agent",
                )
        except TaskNotFound:
            return _err(404, "card_not_found", f"没有卡片 {req['card_id']}")
        return JSONResponse(status_code=201, content={"schema_version": API_SCHEMA_VERSION,
                                                      "status": "created", "task": task})

    @app.post("/tasks/update")
    async def post_tasks_update(request: Request):
        denied = deny_without_token(request, "POST /tasks/update")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            req = validate_task_update_payload(payload)
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        try:
            with conn_scope() as conn:
                task = update_status(
                    conn, task_id=req["task_id"], to_status=req["status"],
                    actor="agent", note=req["note"], acceptance=req["acceptance"],
                )
        except TaskNotFound:
            return _err(404, "task_not_found", f"没有任务 {req['task_id']}")
        except InvalidTransition as exc:
            return _err(409, "invalid_transition",
                        f"不允许 {exc.from_status} -> {exc.to_status}", field="status")
        return {"schema_version": API_SCHEMA_VERSION, "status": "ok", "task": task}

    @app.get("/tasks")
    def list_tasks(request: Request, status: str | None = None):
        """任务列表。

        与 `/search`、`/expand`、`/objects/{id}` 一致按 `X-PMA-Exposure` 过滤：
        cloud 视角下 `sensitivity != 'api_ok'` 的任务不返回，只报隐藏条数。
        此前这个端点既不过滤也不报隐藏数，是唯一一处「云视角能读到 local_only」
        的读接口 —— 任务标题里带会议主题与人名，漏这一处等于整条过滤链有个缺口。

        `tasks` 表自带 `sensitivity` 列（派生任务时从来源卡继承），不需要回表取卡片。
        本机回环上的读接口一律不要 token（见 `/objects/{id}` 的理由），这里保持一致。
        """
        cloud = _exposure(request) == "cloud"
        clauses: list[str] = []
        params: list[str] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if cloud:
            clauses.append("sensitivity = 'api_ok'")
        sql = "SELECT * FROM tasks"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC"

        with conn_scope() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            withheld = 0
            if cloud:
                hidden_where = " WHERE sensitivity != 'api_ok'"
                hidden_params: tuple = ()
                if status:
                    hidden_where += " AND status = ?"
                    hidden_params = (status,)
                withheld = conn.execute(
                    "SELECT COUNT(*) AS n FROM tasks" + hidden_where, hidden_params
                ).fetchone()["n"]

        body = {"schema_version": API_SCHEMA_VERSION, "count": len(rows),
                "tasks": [dict(r) for r in rows]}
        if cloud:
            body["exposure"] = "cloud"
            body["withheld_local_only"] = withheld
        return body

    @app.post("/feedback")
    async def post_feedback(request: Request):
        denied = deny_without_token(request, "POST /feedback")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            with conn_scope() as conn:
                return apply_feedback(conn, app.state.embedder, payload, actor="user")
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        except LookupError:
            return _err(404, "card_not_found", "被反馈的卡片不存在")
        except Exception as exc:
            audit.append(action="feedback", target="POST /feedback",
                         detail=f"error={exc}", result="fail")
            return _err(502, "feedback_failed", str(exc))

    # ---------------- P3：装配 ----------------

    @app.post("/assemble")
    async def post_assemble(request: Request):
        # 装配会落一行 assembly_plans，属于写操作，与 /cards 同等待遇。
        denied = deny_without_token(request, "POST /assemble")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            req = validate_assemble_payload(payload)
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        try:
            with conn_scope() as conn:
                res = assemble(
                    conn,
                    task_id=req["task_id"], intent=req["intent"],
                    skill_id=req["skill_id"], resource_instance_id=req["resource_instance_id"],
                    embedder=app.state.embedder, exposure=_exposure(request),
                    lock=req["lock"], actor="agent",
                )
        except TaskNotFound:
            return _err(404, "task_not_found", f"没有任务 {req['task_id']}")
        except LookupError:
            return _err(404, "not_found", "资源实例或任务不存在")
        except Exception as exc:
            audit.append(action="assembly.plan", target="POST /assemble",
                         detail=f"error={exc}", result="fail")
            return _err(502, "assemble_failed", str(exc))
        if res["status"] == "error":
            # §2.3 第 29 条：技能与资源不匹配要「返回错误」，不是静默换一个能跑的继续。
            return _err(400, res.get("code") or "assemble_error", res.get("hint") or "")
        return res

    @app.post("/assemble/verify")
    async def post_assemble_verify(request: Request):
        """按计划里存的那份契约快照校验输出（只读，不写计划）。"""
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        if not isinstance(payload, dict):
            return _err(400, "invalid_type", "请求体必须是 object")
        plan_id = payload.get("plan_id")
        if not isinstance(plan_id, str) or not plan_id.strip():
            return _err(400, "missing_field", "plan_id 必填", field="plan_id")
        if "output" not in payload:
            return _err(400, "missing_field", "output 必填", field="output")
        try:
            with conn_scope() as conn:
                return verify_plan_output(conn, plan_id.strip(), payload["output"])
        except LookupError:
            return _err(404, "plan_not_found", f"没有计划 {plan_id}")

    # ---------------- P4：主动性 ----------------

    @app.get("/proactivity")
    def get_proactivity():
        """只读：当前级别、今天用了几次、队列里有什么、按当前级别会发什么。

        `would_emit` 是**评估**结果（不写 emit 审计、不占预算），
        与 `/proactivity/run` 的真正执行分开 —— 想先看看会发什么，不该消耗预算。
        """
        with conn_scope() as conn:
            level = proactivity.current_level(conn)
            effective, reason = proactivity.effective_level(conn)
            used = proactivity.daily_used(conn)
            queue = proactivity.pending(conn)
            dry = proactivity.run(conn, deliver=False, actor="agent")
        return {
            "schema_version": API_SCHEMA_VERSION,
            "level": level,
            "effective_level": effective,
            "level_reason": reason,
            "daily_used": used,
            "daily_limit": CONFIG.daily_proactive_limit,
            "pending": queue,
            "would_emit": dry["would_emit"],
            "would_queue": dry["would_queue"],
            "by_trigger": dry["by_trigger"],
        }

    @app.post("/proactivity/level")
    async def post_proactivity_level(request: Request):
        """用户调级别（第 28 条）。写操作，与 /cards 同等待遇。

        请求体严格校验（C，2026-11-08）：未知字段一律 422，不静默丢弃。
        这个接口以前把 `{"level":"L2","reason":"x"}` 当合法请求收下，`reason`
        既不入审计也不回显 —— 一次「以为记下了理由」的调用，事后查不到任何痕迹。
        一个以「不许静默」为哲学的系统，不能在自己的写接口上静默吞参。
        """
        denied = deny_without_token(request, "POST /proactivity/level")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        if not isinstance(payload, dict):
            return _err(400, "invalid_type", "请求体必须是 object")
        unknown = sorted(set(payload) - LEVEL_FIELDS)
        if unknown:
            return _err(
                422, "unknown_field",
                f"不认识的字段：{', '.join(unknown)}；本接口只接受 "
                f"{'、'.join(sorted(LEVEL_FIELDS))}（要写理由请用 note）",
                field=unknown[0])
        level = payload.get("level")
        if level not in ("L0", "L1", "L2", "L3"):
            return _err(400, "invalid_value", "级别只能是 L0/L1/L2/L3", field="level")
        with conn_scope() as conn:
            res = proactivity.set_level(conn, level, actor="user",
                                        note=str(payload.get("note") or ""))
        return {"schema_version": API_SCHEMA_VERSION, "status": "ok", **res}

    @app.post("/proactivity/run")
    async def post_proactivity_run(request: Request):
        """执行一次主动性评估。默认只评估（deliver=false），显式要求才记账。"""
        denied = deny_without_token(request, "POST /proactivity/run")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        deliver = bool((payload or {}).get("deliver", False)) if isinstance(payload, dict) else False
        with conn_scope() as conn:
            stats = proactivity.run(conn, deliver=deliver, actor="agent")
        return {"schema_version": API_SCHEMA_VERSION, "status": "ok", **stats}

    @app.post("/proactivity/deliver")
    async def post_proactivity_deliver(request: Request):
        """用户主动问起：按队列顺序（级别高的先）返回并入账。"""
        denied = deny_without_token(request, "POST /proactivity/deliver")
        if denied is not None:
            return denied
        with conn_scope() as conn:
            items = proactivity.deliver_pending(conn, actor="user")
        return {"schema_version": API_SCHEMA_VERSION, "count": len(items), "items": items}

    # ---------------- P5：主 Agent 代理调用 ----------------

    @app.post("/delegate")
    async def post_delegate(request: Request):
        """把意图派给专业 Agent。写操作（落 agent_traces），与 /assemble 同等待遇。"""
        denied = deny_without_token(request, "POST /delegate")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            req = validate_delegate_payload(payload)
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        try:
            with conn_scope() as conn:
                return master_agent.delegate(
                    conn, req["intent"], context=req["context"],
                    embedder=app.state.embedder, exposure=_exposure(request),
                    requested_level=req["requested_level"],
                    timeout_ms=req["timeout_ms"], action=req["action"], actor="agent",
                )
        except ValueError as exc:
            # intent 空串这类在 delegate 入口二次校验的失败
            return _err(400, "invalid_value", str(exc))
        except Exception as exc:
            audit.append(action="delegate.call", target="POST /delegate",
                         detail=f"error={type(exc).__name__}: {exc}", result="fail")
            return _err(502, "delegate_failed", str(exc))

    @app.get("/delegate/trace/{trace_id}")
    def get_delegate_trace(trace_id: str):
        """按 trace_id 查一次代理调用的完整链路（只读）。"""
        with conn_scope() as conn:
            trace = master_agent.load_trace(conn, trace_id)
        if trace is None:
            return _err(404, "trace_not_found", f"没有 trace {trace_id}")
        return {"schema_version": API_SCHEMA_VERSION, **trace}

    # ---------------- P6：洞察（导师能力） ----------------

    @app.post("/insights/generate")
    async def post_insights_generate(request: Request):
        """按 query 生成洞察。写库（insights / audit），与 /delegate 同等待遇。"""
        denied = deny_without_token(request, "POST /insights/generate")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            req = validate_insight_generate_payload(payload)
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        try:
            with conn_scope() as conn:
                return insights.generate_insights(
                    conn, query=req["query"], embedder=app.state.embedder, actor="agent",
                    exposure=_exposure(request))
        except Exception as exc:
            audit.append(action="insight.generate", target="POST /insights/generate",
                         detail=f"error={type(exc).__name__}: {exc}", result="fail")
            return _err(502, "insight_failed", str(exc))

    @app.get("/insights")
    def get_insights(request: Request, status: str | None = None, type: str | None = None,
                     limit: int = 50):
        try:
            with conn_scope() as conn:
                # 待处理列表按四因子重排（紧要程度 / 能否一句话动手 / 新鲜度 / 同规则只露一条），
                # 只对 status=pending 生效：已采纳/已忽略是历史记录，翻历史要按时间倒序（D-241）。
                return insights.list_insights(conn, status=status, type=type, limit=limit,
                                              exposure=_exposure(request),
                                              prioritize_items=(status == "pending"))
        except ValueError as exc:
            return _err(400, "invalid_value", str(exc))

    @app.get("/insights/impacts")
    def get_insight_impacts(request: Request, limit: int = 100):
        """影响日志：用户对每条洞察的采纳/忽略，以及那次动作造成的采纳率偏移。"""
        with conn_scope() as conn:
            items = insights.impact_log(conn, limit=limit, exposure=_exposure(request))
        return {"schema_version": API_SCHEMA_VERSION, "count": len(items), "items": items}

    @app.post("/insights/{insight_id}/status")
    async def post_insight_status(insight_id: str, request: Request):
        denied = deny_without_token(request, f"POST /insights/{insight_id}/status")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        try:
            req = validate_insight_status_payload(payload)
        except ValidationError as exc:
            return _err(400, exc.code, exc.message, field=exc.field)
        with conn_scope() as conn:
            try:
                return insights.set_status(conn, insight_id, req["status"],
                                           feedback=req["feedback"], actor="user",
                                           exposure=_exposure(request))
            except LookupError as exc:
                return _err(404, "insight_not_found", str(exc))
            except ValueError as exc:
                # 已经定过态的洞察不能改判：409 而不是 400，
                # 请求本身合法，是当前状态不允许这个动作。
                return _err(409, "state_conflict", str(exc))

    @app.post("/insights/{insight_id}/rule")
    async def post_insight_rule(insight_id: str, request: Request):
        """把洞察转成规则卡，或给出「不该新建」的判定（D-196）。

        `confirm=false` 是查重预检：读规则库、返回三态判定与候选卡，不写任何东西。
        前端先预检、把结果摆给人看，再带着 `confirm=true` 提交 ——
        「先查重再新建」这一步必须发生在人看见候选之后，否则等于没查。

        拒绝新建的两种情形返回 409：已有生效规则（该补强而不是复制）、
        已有但未生效（该补监督而不是复制）。这两种都不该被当成「冲突」静默放过。
        """
        denied = deny_without_token(request, f"POST /insights/{insight_id}/rule")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        title = str(payload.get("title") or "").strip()
        summary = str(payload.get("summary") or "").strip()
        if not title or not summary:
            return _err(400, "missing_field", "title 与 summary 必填（规则正文不能只有标题）")
        with conn_scope() as conn:
            try:
                return insights.promote_to_rule(
                    conn, app.state.embedder, insight_id,
                    kind=str(payload.get("kind") or "constraint"),
                    title=title, summary=summary,
                    enforcement=str(payload.get("enforcement") or "").strip(),
                    confirm=bool(payload.get("confirm")),
                    merge_into=payload.get("merge_into"),
                    allow_new=bool(payload.get("allow_new")),
                    feedback=payload.get("feedback"),
                    actor="user", exposure=_exposure(request))
            except LookupError as exc:
                return _err(404, "insight_not_found", str(exc))
            except ValueError as exc:
                code = "invalid_value" if "kind 只能" in str(exc) else "rule_conflict"
                return _err(400 if code == "invalid_value" else 409, code, str(exc))

    # ---------------- P7：错题本（只读） ----------------

    @app.get("/errors")
    def get_errors(request: Request, status: str | None = None, limit: int = 50):
        """错题本：概览 + 模式统计 + 两区清单（未处理好 / 已处理）。

        只读。写入口在 `scripts/error_card.py` 与 `pma/errors.py` —— 错题卡是**我的**
        行为记录，不该被任意 HTTP 调用批量灌进来；批量灌进来的错题本，统计就没有意义了。

        清单按 D-190 的口径二分，而不是笼统给一个「weak」：`weak_pending` 只含
        未处理好（open / text_only），`weak_handled` 只含已处理（guarded / accepted）。
        顺带返回 `weak_sort_rule`，界面直接显示这句话 —— 排序口径只有一处定义，
        免得界面写一套、代码排另一套。
        """
        try:
            with conn_scope() as conn:
                return {
                    "schema_version": API_SCHEMA_VERSION,
                    "summary": errors.summary(conn),
                    "patterns": errors.pattern_stats(conn),
                    "weak_pending": errors.weak_spots(
                        conn, limit=5, statuses=errors.PENDING_STATUSES),
                    "weak_handled": errors.weak_spots(
                        conn, limit=50, statuses=errors.HANDLED_STATUSES),
                    "weak_sort_rule": errors.WEAK_SORT_RULE,
                    "cards": errors.list_cards(conn, status=status, limit=limit),
                }
        except ValueError as exc:
            return _err(400, "invalid_value", str(exc))

    @app.get("/topics")
    def get_topics(request: Request, limit: int = 50,
                   stale_days: int = topics.TOPIC_STALE_DAYS):
        """话题线：每条讨论线有几个轮次、最后一次动是什么时候、出口是什么。

        只读。话题卡走 `POST /cards`（`event_type=event` + `meta.topic_key`），
        没有批量灌入口 —— 靠导入堆出来的「话题」，读的人一条都不会点开。

        `needs_action` 由后端算（出口仍是「进行中」且超过 `stale_days` 没动）。
        「多少天算久」只能有一处定义：界面各写一份，就会出现面板说该处置、
        CLI 说没事，然后两边都不被信。
        """
        try:
            with conn_scope() as conn:
                return {
                    "schema_version": API_SCHEMA_VERSION,
                    **topics.list_topics(conn, stale_days=stale_days, limit=limit),
                }
        except ValueError as exc:
            return _err(400, "invalid_value", str(exc))

    # ---------------- P7：每日巡检 ----------------
    @app.get("/digest")
    def get_digest(request: Request, days: int | None = None, limit: int = 20):
        """今日巡检（**只读**）。

        不生成洞察：生成是写操作（写 `insights` + 审计），而 GET 会被 MCP 与
        前端反复调用。要「顺手扫一遍」用 `POST /digest/scan`。
        """
        with conn_scope() as conn:
            return digest.daily_digest(conn, exposure=_exposure(request),
                                       horizon_days=days, limit=limit)

    @app.post("/digest/scan")
    async def post_digest_scan(request: Request, days: int | None = None, limit: int = 20):
        """先跑一次全库扫描再出巡检（写操作，需要业务 token）。"""
        denied = deny_without_token(request, "POST /digest/scan")
        if denied is not None:
            return denied
        with conn_scope() as conn:
            return digest.daily_digest(conn, exposure=_exposure(request), scan=True,
                                       horizon_days=days, limit=limit, actor="agent")

    # ---------------- P6：能力缺口与提议（受控自进化） ----------------

    @app.get("/gaps")
    def get_gaps(status: str | None = None, limit: int = 50):
        try:
            with conn_scope() as conn:
                return evolution.list_gaps(conn, status=status, limit=limit)
        except ValueError as exc:
            return _err(400, "invalid_value", str(exc))

    @app.post("/gaps/{gap_id}/propose")
    async def post_gap_propose(gap_id: str, request: Request):
        """为一个缺口生成能力提议。**只写 proposals，不写注册表**（C10）。"""
        denied = deny_without_token(request, f"POST /gaps/{gap_id}/propose")
        if denied is not None:
            return denied
        with conn_scope() as conn:
            try:
                return evolution.propose_extension(conn, gap_id, actor="agent")
            except LookupError as exc:
                return _err(404, "gap_not_found", str(exc))
            except ValueError as exc:
                return _err(409, "state_conflict", str(exc))

    @app.get("/proposals")
    def get_proposals(status: str | None = None, limit: int = 50):
        try:
            with conn_scope() as conn:
                return evolution.list_proposals(conn, status=status, limit=limit)
        except ValueError as exc:
            return _err(400, "invalid_value", str(exc))

    @app.post("/proposals/{proposal_id}/approve")
    async def post_proposal_approve(proposal_id: str, request: Request):
        """批准进入沙箱。管理员凭据，不是业务 token。"""
        denied = require_admin(request, f"POST /proposals/{proposal_id}/approve")
        if denied is not None:
            return denied
        with conn_scope() as conn:
            try:
                return evolution.approve_proposal(conn, proposal_id,
                                                  approved_by="admin", actor="user")
            except LookupError as exc:
                return _err(404, "proposal_not_found", str(exc))
            except ValueError as exc:
                return _err(409, "state_conflict", str(exc))

    @app.post("/proposals/{proposal_id}/confirm")
    async def post_proposal_confirm(proposal_id: str, request: Request):
        """人工最终确认 —— 全系统唯一会往 capability_registry 写 active 新能力的入口。"""
        denied = require_admin(request, f"POST /proposals/{proposal_id}/confirm")
        if denied is not None:
            return denied
        with conn_scope() as conn:
            try:
                return evolution.confirm_proposal(conn, proposal_id,
                                                  confirmed_by="admin", actor="user")
            except LookupError as exc:
                return _err(404, "proposal_not_found", str(exc))
            except ValueError as exc:
                return _err(409, "state_conflict", str(exc))

    @app.post("/proposals/{proposal_id}/reject")
    async def post_proposal_reject(proposal_id: str, request: Request):
        denied = require_admin(request, f"POST /proposals/{proposal_id}/reject")
        if denied is not None:
            return denied
        payload = await _json_body(request)
        if isinstance(payload, JSONResponse):
            return payload
        reason = payload.get("reason") if isinstance(payload, dict) else None
        if reason is not None and not isinstance(reason, str):
            return _err(400, "invalid_type", "reason 期望 string", field="reason")
        with conn_scope() as conn:
            try:
                return evolution.reject_proposal(conn, proposal_id,
                                                 reason=(reason or "")[:500], actor="user")
            except LookupError as exc:
                return _err(404, "proposal_not_found", str(exc))
            except ValueError as exc:
                return _err(409, "state_conflict", str(exc))

    # ---------------- P6：反依赖指标 ----------------

    @app.get("/metrics/anti-dependency")
    def get_anti_dependency(request: Request, days: int | None = None):
        """自主性与干预率。两者必须一起看：单独看任一个都会得出相反的结论。

        只对本地视角开放（D-086）。这个指标的分子分母会数到 `local_only` 洞察，
        「有几条本机洞察被忽略」本身就是本机内容的一部分；而且它衡量的是
        用户整体的行为，按视角切开会得出两套互相矛盾的数字。
        """
        if _exposure(request) == "cloud":
            return _err(403, "local_only_metric",
                        "反依赖指标只对本地视角开放：它统计的包含 local_only 洞察")
        with conn_scope() as conn:
            return anti_dependency.anti_dependency_report(conn, days=days)

    return app


async def _json_body(request: Request):
    raw = await request.body()
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return _err(400, "invalid_json", "请求体不是合法 JSON")


def main() -> None:
    import logging

    import uvicorn

    app = create_app()
    # 启动即打印三个版本：DSH 侧 schema 不匹配时，第一现场在这里能看到（§2.4 第 33 条）
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.info(
        "PMA 启动 api_schema_version=%s mcp_schema_version=%s db_schema_version=%d "
        "config_version=%s exposure=%s db=%s",
        API_SCHEMA_VERSION, MCP_SCHEMA_VERSION, DB_SCHEMA_VERSION, CONFIG.config_version,
        CONFIG.exposure, CONFIG.db_path,
    )
    # workers 固定 1：sqlite 单写者，多进程会放大锁竞争且无收益
    uvicorn.run(app, host=CONFIG.host, port=CONFIG.port, log_level="info", workers=1)


if __name__ == "__main__":
    main()
