"""主 Agent 的代理调用机制（P5 第二部分）。

`delegate(intent, context)` 做四件事，顺序不能换：

1. **路由** —— 查 `capability_registry` 决定交给谁。零命中就返回 `no_capability_match`，
   不猜、不按相似度兜底。能力集合一旦变多，「猜最像的那个」等于随机派活，
   而随机派活的失败是静默的（调用方只看到一条像模像样的结论）。
2. **最小授权** —— 按每个能力的 `permissions_json` 从检索结果里裁出 1~3 张卡片片段。
   裁决发生在**分发之前**：不是把全部记忆发给所有 Agent、再指望它们只看该看的。
3. **并行 + 降级** —— 多候选并行跑，各自按 `sla.timeout_ms` 计时；超时的那个
   降级成「暂时不可用」并写进 `degraded`，不影响其它候选的结论。
4. **冲突裁决** —— 同一条 `verdict` 键上取值不同即视为冲突，把双方结论、`confidence`
   与 `evidence` 一并呈现，**不替用户选一个**。选一个意味着替用户判断哪份证据更可信，
   而那正是本轮做不到的事。

链路持久化（D7）：每次调用写一条 `agent_traces` + 若干 `agent_trace_steps`，
`trace_id` 同时写进审计。审计回答「谁在什么时候调用了什么」，trace 回答
「这一次是怎么得出结论的」—— 两件不同的事，都存在。
"""
from __future__ import annotations

import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from datetime import datetime, timezone

from . import audit, agents, evolution
from .agents.base import LEVEL_RANK, AgentResult, PermissionDenied, authorize
from .config import API_SCHEMA_VERSION, CONFIG
from .sensitivity import LOCAL_ONLY, max_sensitivity
from .search import search

TRACE_PREFIX = "tr_"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def new_trace_id() -> str:
    """trace 是**运行实例**，不是内容派生物，所以不用内容 hash。

    用 hash 会让「同一句话问两次」共用一个 trace_id，链路一查就串在一起，
    D7 的「通过 trace_id 查到完整链路」立刻失效。
    """
    return TRACE_PREFIX + uuid.uuid4().hex[:16]


# ---------------------------------------------------------------- 记忆检索与规范化


def normalize_card(item: dict) -> dict:
    """把 `search()` 的结果整理成授权层需要的形状。

    补 `kind`：search 结果里只有 `source.card_kind`（恒为 event_index），
    而 `memory_kinds` 是按卡片 kind 过滤的，所以在这里对齐一次，
    而不是让每个 Agent 自己去理解两套字段。

    P6 起对外公开（原名 `_normalize`）：洞察生成器也要读同一份形状，
    两处各写一遍迟早会漂移出「同一张卡在两个模块里敏感级不同」这类差异。
    """
    meta = item.get("meta") or {}
    return {
        "card_id": item["card_id"],
        "kind": (item.get("source") or {}).get("card_kind") or item.get("kind") or "event_index",
        "title": item.get("title") or "",
        "summary": item.get("summary") or "",
        "sensitivity": item.get("sensitivity") or LOCAL_ONLY,
        "state": item.get("state"),
        "event_time": item.get("event_time"),
        "meta": meta,
        "geo": meta.get("geo"),
    }


def _retrieve(conn, embedder, intent: str, *, exposure: str) -> tuple[list[dict], dict]:
    """检索候选记忆。走的是和 `/search` 同一条实现，不另写一套查库逻辑。

    `exposure="cloud"` 时由 search 内部过滤 local_only —— 主 Agent 不再自己判一遍
    （两处判断口径迟早会漂移）。
    """
    res = search(conn, embedder, {"query": intent, "top_k": CONFIG.delegate_retrieve_k},
                 actor="agent", exposure=exposure)
    cards = [normalize_card(item) for item in res.get("results", [])]
    return cards, {"status": res.get("status"), "candidates": res.get("candidates"),
                   "filtered_local_only": res.get("filtered_local_only")}


# ---------------------------------------------------------------- 执行与超时


def _run_one(spec, cards: list[dict], *, intent: str, context: dict | None,
             requested_level: str | None, timeout_ms: int,
             action: str | None = None) -> tuple[AgentResult, dict]:
    """跑一个能力。授权在**进入线程之前**做，拒绝就不起线程。

    `action` 原样转给能力，由能力自己决定认不认。**不在这里按 action 过滤能力**：
    一个意图可能同时派给 finance 和 doc，filter 掉 finance 就意味着「用户说要存文件，
    于是财务口径的结论消失了」—— 而用户没说过不要它。
    """
    try:
        payload, report = authorize(spec, cards, requested_level=requested_level)
    except PermissionDenied as exc:
        return AgentResult(
            agent_id=spec.agent_id, capability=spec.capability, status="denied",
            confidence=0.0, conclusion="越权请求已被拦截，未调用该能力",
            evidence=[], limitations=["该能力不允许读取卡片正文，请求在分发前被拒绝"],
            error=str(exc),
        ), {"authorize": {"denied": str(exc)}, "timeout_ms": timeout_ms, "fed": []}

    # fed 是「实际投喂了哪几张卡、各自什么敏感级」，trace 的敏感级由它算出来。
    fed = [{"card_id": p.get("card_id"), "sensitivity": p.get("sensitivity")} for p in payload]

    agent = agents.get_agent(spec.agent_id)
    if agent is None:
        return AgentResult(
            agent_id=spec.agent_id, capability=spec.capability, status="error",
            conclusion="注册表里有该能力，但当前进程没有对应实现",
            error="agent_not_implemented",
        ), {"authorize": report, "timeout_ms": timeout_ms, "fed": fed}

    started = time.monotonic()
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"agent-{spec.agent_id}")
    future = pool.submit(agent.run, payload, intent=intent, context=context,
                         action=action)
    try:
        result = future.result(timeout=timeout_ms / 1000.0)
        result.latency_ms = int((time.monotonic() - started) * 1000)
    except FutureTimeout:
        result = AgentResult(
            agent_id=spec.agent_id, capability=spec.capability, status="timeout",
            confidence=0.0,
            conclusion=f"{spec.agent_id} 分析暂时不可用（超时 {timeout_ms}ms）",
            limitations=["该能力本次未返回结果，结论不含它的意见"],
            error="timeout",
            latency_ms=int((time.monotonic() - started) * 1000),
        )
    except PermissionDenied as exc:
        # 第二道防线：Agent 自己收到了正文而拒绝
        result = AgentResult(
            agent_id=spec.agent_id, capability=spec.capability, status="denied",
            conclusion="越权请求已被该能力拒绝", error=str(exc),
            latency_ms=int((time.monotonic() - started) * 1000),
        )
    except Exception as exc:  # Agent 内部错误不该拖垮整次调用
        result = AgentResult(
            agent_id=spec.agent_id, capability=spec.capability, status="error",
            conclusion=f"{spec.agent_id} 执行失败：{type(exc).__name__}",
            error=str(exc), latency_ms=int((time.monotonic() - started) * 1000),
        )
    finally:
        # 超时的 future 不会被取消（Python 杀不掉线程），显式 shutdown 避免线程常驻。
        pool.shutdown(wait=False)
    return result, {"authorize": report, "timeout_ms": timeout_ms, "fed": fed}


# ---------------------------------------------------------------- 冲突裁决


def _find_conflicts(results: list[AgentResult]) -> list[dict]:
    """同一条 verdict 键上取值不同 = 冲突。只比结构化 verdict，不比结论文字。

    比文字无法回答「这两句是不是在说同一件事」——「预算充足」与「预算已超」
    字面不同、语义相反；而「预算充足」与「资金够用」字面不同、语义相同。

    `unknown` 一类的不算结论：一边「有判断」、另一边「不知道」不是分歧，
    把它们算成冲突会让「冲突」在信息不全时恒真，真正的分歧反而被淹没。
    """
    by_key: dict[str, list[dict]] = {}
    for res in results:
        if res.status != "ok":
            continue
        for key, value in (res.verdict or {}).items():
            if value in (None, "", "unknown"):
                continue
            by_key.setdefault(key, []).append({
                "agent_id": res.agent_id,
                "capability": res.capability,
                "value": value,
                "confidence": round(float(res.confidence), 3),
                "conclusion": res.conclusion,
                "evidence": res.evidence,
            })
    conflicts = []
    for key, entries in by_key.items():
        if len(entries) > 1 and len({e["value"] for e in entries}) > 1:
            conflicts.append({"key": key, "values": entries})
    return conflicts


def _compose(results: list[AgentResult], conflicts: list[dict],
             degraded: list[dict]) -> tuple[str, list[str]]:
    """整合输出。有冲突时呈现分歧，不替用户裁决。"""
    ok = [r for r in results if r.status == "ok"]
    limitations: list[str] = []
    for res in results:
        limitations.extend(f"[{res.agent_id}] {x}" for x in res.limitations)

    if conflicts:
        parts = []
        for conflict in conflicts:
            rendered = "；".join(
                f"{e['agent_id']} 认为 {e['value']}（confidence={e['confidence']}）"
                for e in conflict["values"]
            )
            parts.append(f"关于 {conflict['key']} 存在分歧：{rendered}")
        answer = "；".join(parts) + "。两条结论各自有记忆依据，未替你取其一，请核对证据后判断。"
        limitations.append("存在冲突结论：本答复只呈现分歧与双方证据，不做裁决")
        return answer, limitations

    if not ok:
        if degraded:
            return ("所有可用能力本次都没有返回结果：" +
                    "；".join(d["message"] for d in degraded) + "。不要据此推测内容。"), limitations
        return "没有任何能力给出结论。", limitations

    best = max(ok, key=lambda r: r.confidence)
    answer = best.conclusion
    if degraded:
        answer += "（部分能力未返回：" + "；".join(d["message"] for d in degraded) + "）"
    return answer, limitations


# ---------------------------------------------------------------- trace 落库


def _save_trace(conn, *, trace_id: str, intent: str, status: str, matched: int,
                sensitivity: str, summary: str, payload: dict,
                steps: list[dict]) -> None:
    now = _now_iso()
    conn.execute(
        "INSERT INTO agent_traces(id, intent, status, matched, sensitivity, summary,"
        " trace_json, created_at) VALUES (?,?,?,?,?,?,?,?)",
        (trace_id, intent, status, matched, sensitivity, summary,
         json.dumps(payload, ensure_ascii=False), now),
    )
    for seq, step in enumerate(steps):
        conn.execute(
            "INSERT INTO agent_trace_steps(trace_id, seq, agent_id, capability, status,"
            " confidence, latency_ms, detail_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (trace_id, seq, step["agent_id"], step["capability"], step["status"],
             step.get("confidence"), step.get("latency_ms", 0),
             json.dumps(step, ensure_ascii=False), now),
        )
    conn.commit()


# ---------------------------------------------------------------- 主入口


def delegate(
    conn,
    intent: str,
    *,
    context: dict | None = None,
    embedder=None,
    exposure: str = "local",
    actor: str = "agent",
    requested_level: str | None = None,
    timeout_ms: int | None = None,
    action: str | None = None,
) -> dict:
    """把一次意图派给专业 Agent，返回整合结果（始终带 `trace_id`）。

    `requested_level` 是调用方要求的内容级别。它**不是**用来放宽权限的：
    比某个能力声明的级别更高时，那个能力会被记为 `denied`，而不是被降级投喂。

    `action`（P8）是请求级动作（`save_file` / `launch_maps`），原样转给每个被派到的
    能力。它同样不放宽权限：Driving 不会因为 `action=save_file` 就看到正文。
    """
    if not isinstance(intent, str) or not intent.strip():
        raise ValueError("intent 必须是非空字符串")
    if requested_level is not None and requested_level not in LEVEL_RANK:
        raise ValueError(f"requested_level 只能是 {list(LEVEL_RANK)}，收到 {requested_level!r}")

    intent = intent.strip()
    trace_id = new_trace_id()
    candidates = agents.route_candidates(conn, intent)
    chosen = candidates[:int(CONFIG.delegate_max_agents)]

    base = {
        "schema_version": API_SCHEMA_VERSION,
        "trace_id": trace_id,
        "intent": intent,
        "requested_level": requested_level,
        "exposure": exposure,
        "action": action,
        "matched_capabilities": [
            {"agent_id": c["spec"].agent_id, "capability": c["spec"].capability,
             "matched_keywords": c["matched_keywords"], "version": c["spec"].version}
            for c in chosen
        ],
        "truncated_capabilities": max(0, len(candidates) - len(chosen)),
    }

    if not chosen:
        payload = {**base, "status": "no_capability_match", "results": [], "conflicts": [],
                   "degraded": [], "limitations": [], "capability_gap": None,
                   "answer": ("没有能力匹配这个意图（注册表里没有命中的 capability）；"
                              "不要据此推测内容。")}
        _save_trace(conn, trace_id=trace_id, intent=intent, status="no_capability_match",
                    matched=0, sensitivity=LOCAL_ONLY, summary=payload["answer"],
                    payload=payload, steps=[])
        # P6：缺口捕获。**只记录，不提议** —— 提议是 append-only 的另一个动作，
        # 由人触发（`POST /gaps/{id}/propose`）。让「没匹配上」自动长出一个新能力，
        # 等于把「自进化」变成「自授权」的第一步。
        try:
            gap = evolution.detect_gap(conn, intent, trace_id=trace_id, actor=actor)
            payload["capability_gap"] = gap.get("id")
        except Exception as exc:
            # 缺口记录是附着功能，失败不该拖垮主链路；但也不能静默 —— 留一条 fail 审计。
            audit.append(action="evolution.gap_failed", target="pma://delegate",
                         detail=f"{type(exc).__name__}: {exc}", result="fail", actor=actor)
        audit.append(action="delegate.call", target=f"pma://delegate?trace={trace_id}",
                     detail=(f"intent={intent[:60]} status=no_capability_match matched=0 "
                             f"gap={payload['capability_gap'] or '-'}"),
                     actor=actor)
        return payload

    cards, retrieval = _retrieve(conn, embedder, intent, exposure=exposure)

    results: list[AgentResult] = []
    reports: list[dict] = []
    with ThreadPoolExecutor(max_workers=len(chosen),
                            thread_name_prefix="delegate") as pool:
        futures = []
        for cand in chosen:
            spec = cand["spec"]
            budget = spec.timeout_ms if timeout_ms is None else min(spec.timeout_ms, timeout_ms)
            futures.append((cand, pool.submit(
                _run_one, spec, cards, intent=intent, context=context,
                requested_level=requested_level, timeout_ms=budget, action=action)))
        for cand, future in futures:
            result, report = future.result()
            results.append(result)
            reports.append({
                "agent_id": cand["spec"].agent_id,
                "capability": cand["spec"].capability,
                "matched_keywords": cand["matched_keywords"],
                **report,
                "result": result.as_dict(),
            })

    fed = []
    for report in reports:
        fed.extend(report.get("fed") or [])
    sensitivities = [r["sensitivity"] for r in fed if r.get("sensitivity")]
    # 没投喂任何卡片时按 local_only：缺信息选严的一侧（trace 里没有卡片内容也一样，
    # 但这条口径不该因为「这次恰好没检索到东西」而松动）。
    sensitivity_max = max_sensitivity(sensitivities) if sensitivities else LOCAL_ONLY

    conflicts = _find_conflicts(results)
    degraded = [
        {"agent_id": r.agent_id, "reason": r.error or r.status,
         "message": f"{r.agent_id} 分析暂时不可用（{r.status}）"}
        for r in results if r.status in ("timeout", "error", "denied")
    ]
    answer, limitations = _compose(results, conflicts, degraded)

    ok_count = sum(1 for r in results if r.status == "ok")
    if conflicts:
        status = "conflict"
    elif ok_count == 0:
        status = "denied" if any(r.status == "denied" for r in results) else "failed"
    elif ok_count < len(results):
        status = "partial"
    else:
        status = "ok"

    payload = {
        **base,
        "status": status,
        "retrieval": retrieval,
        "results": [r.as_dict() for r in results],
        "agents": reports,
        "results_count": len(results),
        "ok_count": ok_count,
        "conflicts": conflicts,
        "degraded": degraded,
        "limitations": limitations,
        "answer": answer,
    }

    steps = [{
        "agent_id": r.agent_id,
        "capability": r.capability,
        "status": r.status,
        "confidence": r.confidence,
        "latency_ms": r.latency_ms,
        "conclusion": r.conclusion,
        "error": r.error,
        "authorize": next((x["authorize"] for x in reports
                           if x["agent_id"] == r.agent_id), None),
    } for r in results]

    _save_trace(conn, trace_id=trace_id, intent=intent, status=status,
                matched=len(chosen), sensitivity=sensitivity_max,
                summary=answer[:400], payload=payload, steps=steps)

    audit.append(
        action="delegate.call",
        target=f"pma://delegate?trace={trace_id}",
        detail=(f"intent={intent[:60]} status={status} matched={len(chosen)} "
                f"ok={ok_count} action={action or '-'} "
                f"conflicts={[c['key'] for c in conflicts] or '-'} "
                f"degraded={[d['agent_id'] + ':' + d['reason'] for d in degraded] or '-'} "
                f"agents={[(r.agent_id, r.status) for r in results]} "
                f"sensitivity={sensitivity_max} exposure={exposure}"),
        actor=actor,
    )
    return payload


# ---------------------------------------------------------------- trace 查询


def load_trace(conn, trace_id: str) -> dict | None:
    """按 trace_id 取完整链路（D7 的查询入口）。"""
    row = conn.execute("SELECT * FROM agent_traces WHERE id = ?", (trace_id,)).fetchone()
    if row is None:
        return None
    steps = conn.execute(
        "SELECT * FROM agent_trace_steps WHERE trace_id = ? ORDER BY seq", (trace_id,)
    ).fetchall()
    payload = {}
    try:
        payload = json.loads(row["trace_json"])
    except (json.JSONDecodeError, TypeError):
        payload = {}
    return {
        "trace_id": row["id"],
        "intent": row["intent"],
        "status": row["status"],
        "matched": row["matched"],
        "sensitivity": row["sensitivity"],
        "summary": row["summary"],
        "created_at": row["created_at"],
        "result": payload,
        "steps": [{
            "seq": s["seq"],
            "agent_id": s["agent_id"],
            "capability": s["capability"],
            "status": s["status"],
            "confidence": s["confidence"],
            "latency_ms": s["latency_ms"],
            "detail": json.loads(s["detail_json"] or "{}"),
        } for s in steps],
    }
