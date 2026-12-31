"""MCP Server：把 PMA 的检索/展开/任务/纠错能力暴露给模型。

职责边界：本层只做「参数校验 + HTTP 转发 + 审计」，不直接碰数据库
（与约束 7 一致：上层只走 PMA HTTP API）。

双模式（P2 §D.12）：
  PMA_EXPOSURE=cloud  云模型会话用。检索过滤 local_only、展开拒绝 local_only。
  PMA_EXPOSURE=local  本地模型会话用。可返回 local_only。
模式随每个请求以 `X-PMA-Exposure` 传给 PMA，由服务端统一执行过滤/拒绝 ——
这样 MCP 层不必也不允许自己读库。

写工具的凭据（P2 §0.2）：**每次调用前重新读 `data/pma.token`，不缓存**。
理由：MCP 进程是长驻的，若在启动时缓存 token，轮换 token 就得重启 MCP（进而重启 DSH），
而「轮换凭据」本该是一个可以随时做、不需要停机的操作。
"""
from __future__ import annotations

import asyncio
import json
import ipaddress
import os
import sys
from urllib.parse import urlsplit

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

if __package__ in (None, ""):  # 允许 python pma/mcp_server.py 直接跑
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pma import audit, localtoken  # noqa: E402
from pma.config import CONFIG, MCP_SCHEMA_VERSION  # noqa: E402
from pma.schema import (  # noqa: E402
    ValidationError,
    validate_assemble_payload,
    validate_batch_ingest_payload,
    validate_delegate_payload,
    validate_expand_payload,
    validate_feedback_payload,
    validate_route_payload,
    validate_search_payload,
    validate_task_create_payload,
    validate_task_update_payload,
)

PMA_BASE = os.environ.get("PMA_BASE_URL", f"http://{CONFIG.host}:{CONFIG.port}").rstrip("/")
TIMEOUT_S = float(os.environ.get("PMA_MCP_TIMEOUT", "120"))
# 错误文本回传上限（2026-12-23 放宽）：以前 200 字，闸冲突/4xx 正文的
# items 结构刚开头就被切掉，verdict、撞的卡号、覆盖率全看不见。
# 放宽到 4000：足够容纳一条 batch_ingest 的完整 items，分批 200 条时仍会截断。
ERROR_TEXT_MAX = int(os.environ.get("PMA_MCP_ERROR_TEXT_MAX", "4000"))
EXPOSURE = (os.environ.get("PMA_EXPOSURE") or CONFIG.exposure).strip().lower()
if EXPOSURE not in ("cloud", "local"):
    EXPOSURE = "local"

_ONLY_API_OK = "（本实例为 cloud 暴露模式，仅返回 sensitivity=api_ok 的内容）"


class TokenUnavailable(RuntimeError):
    def __init__(self, reason: str, detail: str = ""):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _token_path() -> str:
    return os.environ.get("PMA_TOKEN_FILE") or CONFIG.token_file


def read_token_strict() -> str:
    """每次调用都重新读，不缓存（§0.2）。

    检查逻辑在 `pma.localtoken`（脚本也用它），这里只做异常类型转换：
    MCP 侧要的是 `TokenUnavailable`，把它换成 `TokenError` 抛出去会让
    `_request` 里那条 `except TokenUnavailable` 漏掉，表现为「token 读不到但请求照发」。
    """
    try:
        return localtoken.read_token(_token_path())
    except localtoken.TokenError as exc:
        raise TokenUnavailable(exc.reason, exc.detail) from exc


server = MCPServer(
    name="pma",
    version=MCP_SCHEMA_VERSION,
    instructions=(
        "PMA 是长期记忆库。要回答「上次/之前/我和某人聊过什么」这类需要回忆的问题时，"
        "先调用 pma_search 检索索引卡；只有在需要细节时才用 pma_expand 展开 detail 或 raw。"
        "pma_search 返回 status=no_result 表示记忆库中确实没有相关记录，"
        "此时应如实告诉用户没有找到，不得自行推测内容。"
        "用户表达了「要去做某事」时，用 pma_route 判断意图，再 pma_task_create 记成任务；"
        "用户说「记错了/不对」时用 pma_feedback action=wrong 写纠错。"
        "要动手做事时先用 pma_assemble 生成装配计划，按计划里的角色/技能/资源/安全约束执行；"
        "计划 status=blocked 说明有硬约束挡住，必须如实说明原因，不得绕开。"
        "需要专业能力（财务/文档/出行）时用 pma_delegate；它的 status=conflict 表示多个专业"
        "Agent 结论相反，此时必须把双方结论与依据一并转述，不要自己裁决。"
        "用户要「看看我的报告」「有什么要提醒我的」时，用 pma_insights action=list 读已有洞察"
        "（不要 generate，不要自己总结）；需要主动指出矛盾、盲区或值得留意的地方时也用 pma_insights："
        "每条洞察带 claim_kind，fact 是卡片里直接可读的事实、inference 是算出来的判断，"
        "转述时不能把后者说成前者。"
        "用户给了「一堆笔记 / 聊天记录 / 会议纪要」并希望系统记住时，用 pma_batch_ingest "
        "一次摄入，不要一条一条调用写卡工具；它会返回逐条结果，失败的条目要如实转述。"
        + (_ONLY_API_OK if EXPOSURE == "cloud" else "")
    ),
)


def _token() -> str | None:
    """读接口不需要凭据；保留旧入口给兼容用。"""
    try:
        return read_token_strict()
    except TokenUnavailable:
        return None


def _trust_environment_proxy(base_url: str) -> bool:
    """Local PMA must remain reachable regardless of host proxy/NO_PROXY settings.

    Keep environment proxy and certificate configuration for remote deployments.
    Classify literal hosts only; never resolve arbitrary remote names here.
    """
    host = (urlsplit(base_url).hostname or "").lower().rstrip(".")
    if host == "localhost":
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


async def _request(method: str, path: str, *, payload: dict | None = None,
                   params: dict | None = None, auth: bool = False, tool: str = "-") -> dict:
    """POST / GET 共用一条请求路径。

    错误处理只写一份：把「HTTP 错误怎么转成 ToolError、怎么记审计」复制成两套，
    迟早会出现「POST 失败记 mcp.upstream_error、GET 失败什么都没记」这种差异。
    """
    headers = {"Content-Type": "application/json", "X-PMA-Exposure": EXPOSURE}
    if auth:
        try:
            headers["X-PMA-Token"] = read_token_strict()
        except TokenUnavailable as exc:
            audit.append(
                action="mcp.token_unavailable",
                target=tool,
                detail=f"reason={exc.reason} detail={exc.detail}",
                result="fail",
            )
            raise ToolError(
                f"token_unavailable：无法读取写接口凭据（{exc.reason}）。"
                f"{exc.detail}。写操作已拒绝，未发出任何请求。"
            ) from exc

    url = f"{PMA_BASE}{path}"
    try:
        async with httpx.AsyncClient(
            timeout=TIMEOUT_S, trust_env=_trust_environment_proxy(PMA_BASE)
        ) as client:
            if method == "GET":
                resp = await client.get(url, params=params or {}, headers=headers)
            else:
                # POST 也接受查询串：`/digest/scan?days=3` 这类参数走 URL 比塞进
                # 请求体更贴近它在 API 侧的定义（Query 而非 Body）。
                resp = await client.post(url, params=params or {}, json=payload or {},
                                         headers=headers)
    except httpx.HTTPError as exc:
        audit.append(
            action="mcp.http_error", target=url, detail=f"{type(exc).__name__}: {exc}", result="fail"
        )
        raise ToolError(f"PMA 服务不可达（{url}）：{exc}") from exc

    try:
        data = resp.json()
    except Exception:
        raise ToolError(f"PMA 返回非 JSON（HTTP {resp.status_code}）：{resp.text[:ERROR_TEXT_MAX]}")

    if resp.status_code >= 400:
        err = data.get("error", {}) if isinstance(data, dict) else {}
        code = err.get("code", f"http_{resp.status_code}")
        message = err.get("message") or resp.text[:ERROR_TEXT_MAX]
        audit.append(
            action="mcp.upstream_error",
            target=url,
            detail=f"status={resp.status_code} code={code} msg={message}",
            result="fail",
        )
        raise ToolError(f"PMA 拒绝请求（{code}）：{message}")
    return data


async def _post(path: str, payload: dict | None, *, params: dict | None = None,
                auth: bool = False, tool: str = "-") -> dict:
    return await _request("POST", path, payload=payload, params=params, auth=auth, tool=tool)


async def _get(path: str, params: dict | None = None, *, tool: str = "-") -> dict:
    return await _request("GET", path, params=params, tool=tool)


def _dumps(data: dict) -> str:
    return json.dumps(data, ensure_ascii=False)


def _invalid(exc: ValidationError, tool: str) -> ToolError:
    audit.append(
        action="mcp.invalid_args",
        target=tool,
        detail=f"code={exc.code} field={exc.field} msg={exc.message}",
        result="fail",
    )
    return ToolError(f"参数不合法 [{exc.code}] {exc.field}: {exc.message}")


# ---------------------------------------------------------------- 读工具


@server.tool(
    name="pma_search",
    description=(
        "检索长期记忆的索引卡。用于回答「上次/之前/我和谁聊过什么」等需要回忆的问题。"
        "channel=task 时只查任务卡，按结构化信号（祈使句/交付物/时间）匹配，"
        "channel=event（默认）查普通事件卡。"
        "返回 top_k 张索引卡（含标题、摘要、时间、敏感级、来源、可否展开）。"
        "graph_expand=1hop/2hop 会沿记忆图补充相关卡（默认 off）："
        "结果里 rank_group=seed 的是直接命中，rank_group=expanded 的是图扩展补进来的，"
        "后者永远排在种子之后，且带 seed_card_id 说明它是从哪条命中延伸出来的。"
        "status=no_result 表示没有相关记忆，不要凭空编造。"
        + (_ONLY_API_OK if EXPOSURE == "cloud" else "")
    ),
)
async def pma_search(
    query: str,
    top_k: int = 5,
    person: str | None = None,
    time_from: str | None = None,
    time_to: str | None = None,
    event_type: str | None = None,
    state: str | None = None,
    channel: str = "event",
    graph_expand: str = "off",
) -> str:
    """query 为自然语言检索意图；channel=event|task；graph_expand=off|1hop|2hop。"""
    raw = {"query": query, "top_k": top_k, "channel": channel, "filters": {},
           "graph_expand": graph_expand}
    for key, value in (
        ("person", person),
        ("time_from", time_from),
        ("time_to", time_to),
        ("event_type", event_type),
        ("state", state),
    ):
        if value is not None:
            raw["filters"][key] = value
    try:
        req = validate_search_payload(
            raw, max_top_k=CONFIG.max_top_k, default_top_k=CONFIG.default_top_k
        )
    except ValidationError as exc:
        raise _invalid(exc, "pma_search") from exc

    data = await _post("/search", {"query": req["query"], "top_k": req["top_k"],
                                   "filters": req["filters"], "channel": req["channel"],
                                   "graph_expand": req["graph_expand"]},
                       tool="pma_search")
    graph = data.get("graph") or {}
    audit.append(
        action="mcp.tool_call",
        target="pma_search",
        detail=(
            f"exposure={EXPOSURE} query={req['query'][:60]} channel={req['channel']} "
            f"top_k={req['top_k']} filters={req['filters'] or '-'} "
            f"graph_expand={req['graph_expand']} "
            f"-> status={data.get('status')} "
            f"hits={data.get('count')} seeds={data.get('seed_count')} "
            f"filtered_local_only={data.get('filtered_local_only')} "
            f"graph_filtered={graph.get('filtered_local_only')} "
            f"ids={[r['card_id'] for r in data.get('results', [])][:3]}"
        ),
    )
    return _dumps(data)


@server.tool(
    name="pma_expand",
    description=(
        "展开某张记忆卡的详情或原始记录。mode=detail 返回结构化详情，mode=raw 返回原始记录"
        "（服务端有字数上限，超长会 truncated=true）。card_id 必须来自 pma_search 的结果。"
        + ("本实例为 cloud 模式：local_only 卡片会被拒绝（exposure_blocked）。"
           if EXPOSURE == "cloud" else "")
    ),
)
async def pma_expand(card_id: str, mode: str = "detail", max_chars: int | None = None) -> str:
    """mode 只能是 detail 或 raw；max_chars 只能要求更短，不能超过服务端上限。"""
    try:
        req = validate_expand_payload({"card_id": card_id, "mode": mode, "max_chars": max_chars})
    except ValidationError as exc:
        raise _invalid(exc, "pma_expand") from exc

    body = {"card_id": req["card_id"], "mode": req["mode"]}
    if req["max_chars"] is not None:
        body["max_chars"] = req["max_chars"]
    data = await _post("/expand", body, tool="pma_expand")
    audit.append(
        action="mcp.tool_call",
        target="pma_expand",
        detail=(
            f"exposure={EXPOSURE} card_id={req['card_id']} mode={req['mode']} "
            f"-> status={data.get('status')} origin={data.get('origin')} "
            f"sensitivity={data.get('sensitivity')} chars={data.get('returned_chars')} "
            f"truncated={data.get('truncated')}"
        ),
        card_id=req["card_id"],
    )
    return _dumps(data)


# ---------------------------------------------------------------- 写工具（需 token）


@server.tool(
    name="pma_route",
    description=(
        "判断用户这句话属于 task（要去做）/ memory（要回忆）/ chat（普通对话）之一，"
        "返回 mode、confidence。confidence<0.6 时 status=need_confirm，应把话术转述给用户确认，"
        "不要自行执行。"
    ),
)
async def pma_route(text: str, card_ids: list[str] | None = None) -> str:
    """card_ids 传入这次要用到的卡片 id 时，会让敏感级 guard 参与判断。"""
    try:
        req = validate_route_payload({"text": text, "card_ids": card_ids or []})
    except ValidationError as exc:
        raise _invalid(exc, "pma_route") from exc
    data = await _post("/route", {"text": req["text"], "card_ids": req["card_ids"]},
                       tool="pma_route")
    audit.append(
        action="mcp.tool_call",
        target="pma_route",
        detail=(f"exposure={EXPOSURE} text={req['text'][:40]} -> status={data.get('status')} "
                f"mode={data.get('mode')} confidence={data.get('confidence')} "
                f"provider={data.get('provider')} fallback={data.get('fallback_reason')}"),
    )
    return _dumps(data)


@server.tool(
    name="pma_task_create",
    description=(
        "把一件要去做的事记成任务。需要提供来源卡 card_id（来自 pma_search/pma_route 的结果）。"
        "新建任务默认 status=pending_confirm（等用户确认），不要直接建成 todo。"
    ),
)
async def pma_task_create(
    card_id: str,
    title: str,
    status: str = "pending_confirm",
    deliverable: str | None = None,
    due_time: str | None = None,
    confidence: float = 0.5,
) -> str:
    try:
        req = validate_task_create_payload({
            "card_id": card_id, "title": title, "status": status,
            "deliverable": deliverable, "due_time": due_time, "confidence": confidence,
        })
    except ValidationError as exc:
        raise _invalid(exc, "pma_task_create") from exc

    data = await _post("/tasks", {
        "card_id": req["card_id"], "title": req["title"], "status": req["status"],
        "deliverable": req["deliverable"], "due_time": req["due_time"],
        "confidence": req["confidence"], "origin": "mcp",
    }, auth=True, tool="pma_task_create")
    task = data.get("task", {})
    audit.append(
        action="mcp.tool_call",
        target="pma_task_create",
        detail=(f"exposure={EXPOSURE} task={task.get('id')} card={req['card_id']} "
                f"status={task.get('status')} sensitivity={task.get('sensitivity')}"),
        card_id=req["card_id"],
    )
    return _dumps(data)


@server.tool(
    name="pma_task_update",
    description=(
        "更新任务状态。允许 pending_confirm→todo/cancelled、todo→in_progress/blocked/cancelled、"
        "in_progress→blocked/done/cancelled/failed、blocked→in_progress/cancelled/failed、"
        "failed→in_progress。done 必须带 acceptance（验收记录），否则会被拒绝。"
    ),
)
async def pma_task_update(task_id: str, status: str, note: str | None = None,
                          acceptance: str | None = None) -> str:
    try:
        req = validate_task_update_payload({
            "task_id": task_id, "status": status, "note": note, "acceptance": acceptance,
        })
    except ValidationError as exc:
        raise _invalid(exc, "pma_task_update") from exc

    data = await _post("/tasks/update", {
        "task_id": req["task_id"], "status": req["status"],
        "note": req["note"], "acceptance": req["acceptance"],
    }, auth=True, tool="pma_task_update")
    task = data.get("task", {})
    audit.append(
        action="mcp.tool_call",
        target="pma_task_update",
        detail=f"exposure={EXPOSURE} task={req['task_id']} status={task.get('status')}",
    )
    return _dumps(data)


@server.tool(
    name="pma_card_update",
    description=(
        "更新一张状态型卡片（project_status / progress）的当前内容，就地改，不新建卡。"
        "**同一件事往前走了就用它**：项目有新进展、任务进度变了、学习打卡更新。"
        "新建卡会让上一张变成历史快照，而历史快照默认不再出现在检索里，"
        "于是「最新进展」只能靠谁的分高来赌。"
        "定位方式二选一：card_id，或 subject + event_type（不用先查 id）。"
        "可改 title / summary / detail / event_time / state / importance / confidence / raw / next_step。"
        "**next_step 写「接下来做什么」**：只写「做到哪了」，下次接手还得重新判断一遍。"
        "**换了一件事**（新阶段、新结论）才新建卡，旧卡会被自动标为已被取代。"
        "事件卡不可就地更新：要更正请用 pma_feedback(action=wrong)。"
    ),
)
async def pma_card_update(card_id: str | None = None, subject: str | None = None,
                          event_type: str | None = None, summary: str | None = None,
                          detail: str | None = None, event_time: str | None = None,
                          state: str | None = None, note: str | None = None,
                          next_step: str | None = None) -> str:
    """就地更新状态卡；旧值进 meta.revisions，摘要变了会重算向量。"""
    fields: dict = {}
    for key, value in (("summary", summary), ("detail", detail),
                       ("event_time", event_time), ("state", state),
                       ("next_step", next_step)):
        if value is not None:
            fields[key] = value
    if not fields:
        raise ToolError(
            "参数不合法 [missing_field] fields: 至少要改一个字段"
            "（summary / detail / event_time / state / next_step）"
        )

    data = await _post("/cards/update", {
        "card_id": card_id, "subject": subject, "event_type": event_type,
        "fields": fields, "note": note,
    }, auth=True, tool="pma_card_update")
    audit.append(
        action="mcp.tool_call",
        target="pma_card_update",
        detail=(f"exposure={EXPOSURE} card={data.get('card_id')} "
                f"subject={subject or '-'} changed={data.get('changed_fields')} "
                f"revision={data.get('revision_count')}"),
        card_id=data.get("card_id"),
    )
    return _dumps(data)


@server.tool(
    name="pma_feedback",
    description=(
        "对一条记忆给反馈。action=adopt（采纳，写偏好卡）/ ignore（忽略）/ "
        "wrong（记错了，必须给 right 正确内容）/ already_known（已知，提升置信度）。"
        "用户说「不对/记错了」时用 wrong。"
    ),
)
async def pma_feedback(
    card_id: str,
    action: str,
    wrong: str | None = None,
    right: str | None = None,
    schedule_scope: str = "self",
    note: str | None = None,
) -> str:
    """schedule_scope 对应纠错范围 self|scope|global（P2 只记录，不跨卡传播）。"""
    try:
        req = validate_feedback_payload({
            "card_id": card_id, "action": action, "wrong": wrong, "right": right,
            "scope": schedule_scope, "note": note,
        })
    except ValidationError as exc:
        raise _invalid(exc, "pma_feedback") from exc

    data = await _post("/feedback", {
        "card_id": req["card_id"], "action": req["action"], "wrong": req["wrong"],
        "right": req["right"], "scope": req["scope"], "note": req["note"],
    }, auth=True, tool="pma_feedback")
    audit.append(
        action="mcp.tool_call",
        target="pma_feedback",
        detail=(f"exposure={EXPOSURE} card={req['card_id']} action={req['action']} "
                f"effects={data.get('effects')}"),
        card_id=req["card_id"],
    )
    return _dumps(data)


@server.tool(
    name="pma_assemble",
    description=(
        "为一件要做的事生成装配计划：角色 → 技能 → 资源类型 → 资源实例 → 安全规则，"
        "返回 plan（含 tool_chain、output_schema_version、sensitivity_max）与 hash。"
        "task_id 与 intent 二选一。status=ready 才能执行；status=blocked 会给出 reason"
        "（如 local_only_requires_cloud_skill / permission_denied / resource_status_maintenance），"
        "此时不得绕开约束自行执行。lock=true 会把计划锁死，之后同样的输入会命中同一份计划。"
        + (_ONLY_API_OK if EXPOSURE == "cloud" else "")
    ),
)
async def pma_assemble(
    task_id: str | None = None,
    intent: str | None = None,
    skill_id: str | None = None,
    resource_instance_id: str | None = None,
    lock: bool = False,
) -> str:
    """task_id / intent 二选一；skill_id、resource_instance_id 用于显式指定，通常不用给。"""
    try:
        req = validate_assemble_payload({
            "task_id": task_id, "intent": intent, "skill_id": skill_id,
            "resource_instance_id": resource_instance_id, "lock": lock,
        })
    except ValidationError as exc:
        raise _invalid(exc, "pma_assemble") from exc

    data = await _post("/assemble", {
        "task_id": req["task_id"], "intent": req["intent"], "skill_id": req["skill_id"],
        "resource_instance_id": req["resource_instance_id"], "lock": req["lock"],
    }, auth=True, tool="pma_assemble")
    plan = data.get("plan") or {}
    audit.append(
        action="mcp.tool_call",
        target="pma_assemble",
        detail=(f"exposure={EXPOSURE} task={req['task_id'] or '-'} intent={(req['intent'] or '-')[:40]} "
                f"-> status={data.get('status')} plan={data.get('plan_id')} "
                f"hash={(data.get('hash') or '-')[:16]} reason={data.get('reason')} "
                f"role={plan.get('role_id')} skill={plan.get('skill_ids')} "
                f"ri={plan.get('resource_instance_ids')} "
                f"filtered_local_only={data.get('filtered_local_only')}"),
    )
    return _dumps(data)


@server.tool(
    name="pma_delegate",
    description=(
        "把需要专业能力的事派给专业 Agent（财务 cap:finance / 文档 cap:doc / 出行 cap:driving），"
        "返回 trace_id 与每个 Agent 的 conclusion、confidence、evidence、limitations。"
        "status=conflict 表示多个 Agent 的结论互相矛盾：必须把双方结论、confidence 与证据"
        "一并转述给用户，不要自己挑一个；status=no_capability_match 表示没有能力匹配，"
        "如实说明即可；degraded 里的能力本次没返回结果（超时/被拒），不要替它推测。"
        "requested_level 只能填 coords 或 snippet：要求超出某个能力授权的内容时，"
        "该能力会被记为 denied —— 这是设计如此，不要换个说法重试去套正文。"
        "context 是可选对象（如 {\"city\": \"杭州\"}），只透传给专业 Agent，不参与路由。"
        "action 是要真实执行的动作，只有两个值：save_file（把整理结果写进 workspace/docs/）"
        "与 launch_maps（拉起地图 App，必须在 context 里带 confirmed=true —— 用户明确同意后"
        "才填，不要自己替用户同意）。真实执行需要服务端开了 PMA_ALLOW_REAL_EXEC=1；"
        "launch_maps 还额外需要 PMA_ALLOW_MAPS_LAUNCH=1（专用闸，默认关，两把都开才会弹窗）。"
        "没开时结论里会明说「未写入/未拉起」并给出是哪一个开关，此时**必须如实转述没有发生**，"
        "不能说成已完成。"
    ),
)
async def pma_delegate(
    intent: str,
    context: dict | None = None,
    requested_level: str | None = None,
    timeout_ms: int | None = None,
    action: str | None = None,
) -> str:
    """intent 是一句自然语言意图；context 是可选的结构化上下文。"""
    raw = {"intent": intent, "context": context,
           "requested_level": requested_level, "timeout_ms": timeout_ms,
           "action": action}
    try:
        req = validate_delegate_payload(raw)
    except ValidationError as exc:
        raise _invalid(exc, "pma_delegate") from exc

    body = {"intent": req["intent"], "context": req["context"],
            "requested_level": req["requested_level"], "timeout_ms": req["timeout_ms"],
            "action": req["action"]}
    data = await _post("/delegate", body, auth=True, tool="pma_delegate")
    audit.append(
        action="mcp.tool_call",
        target="pma_delegate",
        detail=(f"exposure={EXPOSURE} intent={req['intent'][:60]} "
                f"requested_level={req['requested_level'] or '-'} "
                f"action={req['action'] or '-'} "
                f"-> status={data.get('status')} trace={data.get('trace_id')} "
                f"matched={[c.get('agent_id') for c in data.get('matched_capabilities') or []]} "
                f"agents={[(r.get('agent_id'), r.get('status')) for r in data.get('results') or []]} "
                f"conflicts={[c.get('key') for c in data.get('conflicts') or []] or '-'} "
                f"degraded={[d.get('agent_id') for d in data.get('degraded') or []] or '-'}"),
    )
    return _dumps(data)


INSIGHT_ACTIONS = ("list", "generate", "adopt", "dismiss")


@server.tool(
    name="pma_insights",
    description=(
        "导师洞察卡：列出、生成、采纳或忽略。"
        "**用户说「看看我的报告」「有什么要提醒我的」「最近有什么值得注意的」这类话时，"
        "调用 action=list 把已有洞察读出来**，不要凭空总结，也不要 regenerate 覆盖已有结论；"
        "只有当用户明确要「再找找/分析一下」时才用 action=generate。"
        "action=list 列出洞察（可用 status=pending|adopted|dismissed、insight_type 过滤）；"
        "action=generate 按 query 现场生成新洞察；"
        "action=adopt / dismiss 标记一条洞察为采纳或忽略（需要 insight_id，可带 feedback）。"
        "每条洞察都带 type（observation/advice/risk/opportunity）、"
        "claim_kind 与 evidence：claim_kind=fact 表示内容直接来自卡片字段（可逐字核对），"
        "claim_kind=inference 表示是由字段算出来的判断（可被数据变化推翻）。"
        "转述时必须保留这个区分，不要把 inference 说成事实。"
        "evidence 恒非空 —— 没有依据的洞察不会生成；所以不要在 evidence 之外补原因。"
        "采纳/忽略是不可撤销的（不能改判），不确定时先 list 看清楚再说。"
    ),
)
async def pma_insights(
    action: str = "list",
    query: str | None = None,
    insight_id: str | None = None,
    status: str | None = None,
    insight_type: str | None = None,
    feedback: str | None = None,
    limit: int = 20,
) -> str:
    """action=list|generate|adopt|dismiss；后三个分别对应查询、生成、标记。"""
    if action not in INSIGHT_ACTIONS:
        raise ToolError(f"action 只能是 {list(INSIGHT_ACTIONS)}，收到 {action!r}")

    if action == "list":
        params = {"limit": max(1, min(int(limit), 200))}
        if status:
            params["status"] = status
        if insight_type:
            params["type"] = insight_type
        data = await _get("/insights", params, tool="pma_insights")
    elif action == "generate":
        if not query or not query.strip():
            raise ToolError("action=generate 需要 query（要就什么话题生成洞察）")
        data = await _post("/insights/generate", {"query": query.strip()},
                           auth=True, tool="pma_insights")
    else:
        if not insight_id:
            raise ToolError(f"action={action} 需要 insight_id")
        target = "adopted" if action == "adopt" else "dismissed"
        body = {"status": target}
        if feedback:
            body["feedback"] = feedback
        data = await _post(f"/insights/{insight_id}/status", body,
                           auth=True, tool="pma_insights")

    audit.append(
        action="mcp.tool_call",
        target="pma_insights",
        detail=(f"exposure={EXPOSURE} action={action} insight={insight_id or '-'} "
                f"query={(query or '')[:60] or '-'} status_filter={status or '-'} "
                f"-> count={data.get('count', data.get('generated', '-'))}"),
    )
    return _dumps(data)


DIGEST_ACTIONS = ("list", "scan")


@server.tool(
    name="pma_digest",
    description=(
        "今日巡检报告：导师这几天的提醒 + 任务到期情况。"
        "**当用户说「早安」「今天有什么安排」「有什么要提醒我的」时，优先调用本工具**"
        "（默认 action=list）—— 它把已有洞察与到期任务一次读出来，"
        "比逐个查 pma_insights 与任务列表省事，也不会因为反复生成而改变库里的状态。"
        "action=list 只读汇总（不生成）；action=scan 先跑一次全库扫描再汇总，"
        "会写入新洞察与审计，只在用户明确要「再查一遍/重新分析」时使用。"
        "返回的 text 是可以直接转述给用户的一段话；tasks.unknown_time 是"
        "「时间说法解析不出、因此没计入到期」的条目，不要把它说成已到期。"
        "insights 里 claim_kind=fact 是卡片字段原样，inference 是算出来的判断，"
        "转述时保留这个区分。"
    ),
)
async def pma_digest(action: str = "list", days: int | None = None, limit: int = 20) -> str:
    """action=list 只读巡检；action=scan 先扫描再巡检。"""
    if action not in DIGEST_ACTIONS:
        raise ToolError(f"action 只能是 {list(DIGEST_ACTIONS)}，收到 {action!r}")

    params: dict = {"limit": max(1, min(int(limit), 50))}
    if days is not None:
        params["days"] = max(0, min(int(days), 365))
    if action == "scan":
        data = await _post("/digest/scan", None, params=params, auth=True, tool="pma_digest")
    else:
        data = await _get("/digest", params, tool="pma_digest")

    tasks = data.get("tasks") or {}
    counts = tasks.get("counts") or {}
    audit.append(
        action="mcp.tool_call",
        target="pma_digest",
        detail=(f"exposure={EXPOSURE} action={action} "
                f"pending={((data.get('insights') or {}).get('count'))} "
                f"overdue={counts.get('overdue')} today={counts.get('today')} "
                f"soon={counts.get('soon')} unknown_time={counts.get('unknown_time')} "
                f"scan={(data.get('scan') or {}).get('generated', '-')}"),
    )
    return _dumps(data)


@server.tool(
    name="pma_batch_ingest",
    description=(
        "把一批原始文本批量写入长期记忆。用户说「把这些笔记存起来」「导入我的聊天记录」"
        "「我有一堆会议纪要要录进去」时使用。每条文本会自动识别标题、显式日期（2026-10-15 /"
        " 10月15日）、金额与工期，含任务信号的条目会派生任务。"
        "相对时间（「明天」「上周五」）不解析成事件时间 —— 一篇旧笔记里的「明天」指的是"
        "当时那天，按现在算会写进错误的时间。"
        "返回 total/created/deduped/failed 与逐条结果；单条写入失败不影响其它条目，"
        "但要如实报出来。单批上限 200 条。"
        "**entities 强烈建议给**：与 texts 等长的数组，每项是该条要挂的实体列表"
        "（如 [{\"name\":\"张三\",\"kind\":\"person\",\"role\":\"subject\"}]），"
        "kind 取 person/place/org/topic/other。不给的话这些卡在实体表里是空的，"
        "人物/地点检索过滤与图扩展对它们不生效，事后只能靠 backfill 脚本补。"
    ),
)
async def pma_batch_ingest(texts: list[str], source: str = "mcp_batch_ingest",
                           sensitivity: str | None = None,
                           event_type: str = "event",
                           entities: list | None = None) -> str:
    try:
        req = validate_batch_ingest_payload({
            "texts": texts, "source": source, "sensitivity": sensitivity,
            "event_type": event_type, "entities": entities,
        })
    except ValidationError as exc:
        raise _invalid(exc, "pma_batch_ingest") from exc

    body = {
        "texts": req["texts"], "source": req["source"],
        "sensitivity": req["sensitivity"], "event_type": req["event_type"],
    }
    if req.get("entities") is not None:
        body["entities"] = req["entities"]
    data = await _post("/cards/batch_ingest", body, auth=True, tool="pma_batch_ingest")

    items = data.get("items") or []
    audit.append(
        action="mcp.tool_call",
        target="pma_batch_ingest",
        detail=(f"exposure={EXPOSURE} total={data.get('total')} "
                f"created={data.get('created')} deduped={data.get('deduped')} "
                f"failed={data.get('failed')} "
                f"entities_given={sum(1 for g in (entities or []) if g)} "
                f"with_meta={sum(1 for i in items if i.get('meta_extracted'))} "
                f"cards={[i.get('card_id') for i in items if i.get('card_id')]}"),
    )
    return _dumps(data)


def main() -> None:
    audit.append(
        action="mcp.server_start",
        target=f"stdio://pma (upstream {PMA_BASE})",
        detail=(f"exposure={EXPOSURE} mcp_schema_version={MCP_SCHEMA_VERSION} "
                f"tools=pma_search,pma_expand,pma_route,pma_task_create,pma_task_update,"
                f"pma_feedback,pma_assemble,pma_delegate,pma_insights,pma_digest,"
                f"pma_batch_ingest "
                f"pid={os.getpid()}"),
    )
    asyncio.run(server.run_stdio_async())


if __name__ == "__main__":
    main()
