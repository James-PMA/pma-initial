"""主动性分级与打扰预算（P4 第 27–32 条）。

分级语义（决定「发不发」而不是「说什么」）：

    L0  只回答        —— 任何主动建议都不发，全部入队
    L1  被问时补充视角 —— 只在被问到时给，不主动推
    L2  低打扰提示     —— 可以主动发 L1/L2 级的建议
    L3  高价值主动建议 —— 可以主动发全部级别

三条硬规则：

1. **无依据不主动**（第 30 条）。每条建议必须带 `evidence`：引用哪张卡、哪条边、
   什么置信度。证据为空的建议在生成阶段就被丢掉并留审计 ——
   所谓「AI 主动提醒你」，如果说不清凭什么是这条，那就是噪声。

2. **预算用尽不是丢弃，是入队**（第 31 条）。超预算的低优先级建议进
   `pending_proactive`，用户主动问起时按级别从高到低返回。

3. **夜间降级到 L0**（第 28 条）。降级只影响「发不发」，不影响「算什么」——
   夜里生成的建议照样入队，第二天可以直接看到，而不是白跑一趟。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone

from . import audit
from .audit import DEFAULT_ACTOR
from .config import CONFIG, PROACTIVITY_LEVELS

_RANK = {level: idx for idx, level in enumerate(PROACTIVITY_LEVELS)}

# 触发条件 → 该触发的级别（第 29 条，按优先级从高到低）
TRIGGERS = {
    "commitment_due": "L3",     # 承诺到期
    "task_blocked": "L2",       # 未完成任务阻塞
    "memory_conflict": "L2",    # 新旧记忆冲突
    "grayed_revive": "L1",      # 灰化强线索复活
    "blind_spot": "L1",         # 盲区提示（P6 才实现，P4 只留接口）
}
TRIGGER_ORDER = ("commitment_due", "task_blocked", "memory_conflict",
                 "grayed_revive", "blind_spot")

CLOSED_TASK_STATUSES = ("done", "cancelled", "failed")

# 主动推送至少需要 L2：L0/L1 是「回答时的形态」，不是「主动出声的许可」。
PUSH_MIN_RANK = _RANK["L2"]


def _now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _iso(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


def _parse(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def rank(level: str) -> int:
    return _RANK.get(level, 0)


# ---------------------------------------------------------------- 级别读写


def current_level(conn) -> str:
    """用户当前级别。库里没有就取配置默认（L1）。"""
    try:
        row = conn.execute(
            "SELECT value FROM runtime_settings WHERE key = 'proactivity_level'").fetchone()
    except sqlite3.Error:
        row = None
    level = row["value"] if row else CONFIG.proactivity_level
    return level if level in PROACTIVITY_LEVELS else CONFIG.proactivity_level


def set_level(conn, level: str, *, actor: str = "user", note: str = "") -> dict:
    """用户调级别（第 28 条）。只允许从高往低调？不 —— 允许任意调整，但要留审计。"""
    if level not in PROACTIVITY_LEVELS:
        raise ValueError(f"级别只能是 {PROACTIVITY_LEVELS}，收到 {level!r}")
    before = current_level(conn)
    now = _iso(_now())
    conn.execute(
        "INSERT INTO runtime_settings(key, value, updated_at) VALUES ('proactivity_level', ?, ?)"
        " ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (level, now),
    )
    conn.commit()
    audit.append(
        action="proactivity.level_change",
        target="runtime_settings/proactivity_level",
        detail=f"{before} -> {level} note={note or '-'}",
        actor=actor,
    )
    return {"level": level, "previous": before}


def is_night(now: datetime | None = None) -> bool:
    """夜间判定：跨零点区间（22:00–次日 07:00）也要成立。

    小时数按**本地时区**取。传进来的 now 可能是带 UTC 时区的绝对时刻（脚本与测试常这么传），
    直接读 `.hour` 会拿到 UTC 的小时，等于把免打扰窗口整体平移一个时区差。
    """
    hour = (now or _now()).astimezone().hour
    start, end = CONFIG.night_start_hour, CONFIG.night_end_hour
    if start == end:
        return False
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


def effective_level(conn, now: datetime | None = None) -> tuple[str, str]:
    """(生效级别, 原因)。夜间一律降到 L0（第 28 条）。"""
    level = current_level(conn)
    if is_night(now):
        return "L0", "night_downgrade"
    return level, "user_setting"


# ---------------------------------------------------------------- 预算


def daily_used(conn, now: datetime | None = None) -> int:
    """今天已经主动发出几条。事实来源是审计（JSONL 与镜像表取较大值，二者同源）。"""
    now = now or _now()
    prefix = now.strftime("%Y-%m-%d")
    counted = 0
    try:
        counted = conn.execute(
            "SELECT COUNT(*) FROM audit WHERE action = 'proactive.emit' AND ts LIKE ?",
            (prefix + "%",),
        ).fetchone()[0]
    except sqlite3.Error:
        counted = 0
    from_file = sum(1 for r in audit.read_all() if r.get("action") == "proactive.emit"
                    and str(r.get("ts", "")).startswith(prefix))
    return max(counted, from_file)


# ---------------------------------------------------------------- 候选生成


def _suggestion_id(trigger: str, key: str) -> str:
    return "pg_" + hashlib.sha256(f"{trigger}|{key}".encode()).hexdigest()[:16]


def _ev_card(card_id: str, *, confidence: float, detail: str,
             edge_id: str | None = None, kind: str = "card") -> dict:
    item = {"card_id": card_id, "kind": kind, "confidence": round(float(confidence), 4),
            "detail": detail}
    if edge_id:
        item["edge_id"] = edge_id
    return item


def _commitment_due(conn, now: datetime) -> list[dict]:
    horizon = now + timedelta(hours=CONFIG.commitment_due_hours)
    placeholders = ",".join("?" for _ in CLOSED_TASK_STATUSES)
    rows = conn.execute(
        f"SELECT * FROM tasks WHERE due_time IS NOT NULL AND due_time != ''"
        f"   AND status NOT IN ({placeholders})",
        CLOSED_TASK_STATUSES,
    ).fetchall()
    out = []
    for task in rows:
        due = _parse(task["due_time"])
        # due_time 只存了「周五前」这类自然语言时解析不出来，此时不主动提醒 ——
        # 拿不到准确时刻就报「快到期」等于编一个时间出来。
        if due is None or due > horizon:
            continue
        evidence = [_ev_card(task["card_id"], confidence=task["confidence"],
                             detail=f"task={task['id']} due={task['due_time']}",
                             kind="task")]
        edge = conn.execute(
            "SELECT id, confidence FROM edges WHERE from_id = ? AND confidence >= ? LIMIT 1",
            (task["card_id"], CONFIG.edge_min_confidence)).fetchone()
        if edge is not None:
            evidence.append(_ev_card(task["card_id"], confidence=edge["confidence"],
                                     edge_id=edge["id"], detail="支撑边"))
        out.append({
            "id": _suggestion_id("commitment_due", task["id"]),
            "trigger": "commitment_due",
            "level": TRIGGERS["commitment_due"],
            "title": f"承诺快到期：{task['title'][:40]}",
            "body": f"due_time={task['due_time']} status={task['status']}",
            "evidence": evidence,
            "key": task["id"],
        })
    return out


def _task_blocked(conn, now: datetime) -> list[dict]:
    rows = conn.execute("SELECT * FROM tasks WHERE status = 'blocked'").fetchall()
    out = []
    for task in rows:
        out.append({
            "id": _suggestion_id("task_blocked", task["id"]),
            "trigger": "task_blocked",
            "level": TRIGGERS["task_blocked"],
            "title": f"任务卡住了：{task['title'][:40]}",
            "body": f"status=blocked since={task['updated_at']}",
            "evidence": [_ev_card(task["card_id"], confidence=task["confidence"],
                                  detail=f"task={task['id']} status=blocked", kind="task")],
            "key": task["id"],
        })
    return out


def _memory_conflict(conn, now: datetime) -> list[dict]:
    """新旧记忆冲突：P2 的纠错卡（event_type=correction）仍在 active 就是未处理的冲突。"""
    rows = conn.execute(
        "SELECT * FROM cards WHERE event_type = 'correction' AND state = 'active'"
    ).fetchall()
    out = []
    for card in rows:
        evidence = [_ev_card(card["id"], confidence=card["confidence"], detail="纠错卡")]
        edge = conn.execute(
            "SELECT id, to_id, confidence FROM edges WHERE from_id = ? AND type = 'belongs_to'"
            " LIMIT 1", (card["id"],)).fetchone()
        if edge is not None:
            evidence.append(_ev_card(edge["to_id"], confidence=edge["confidence"],
                                     edge_id=edge["id"], detail="被纠正的记忆"))
        out.append({
            "id": _suggestion_id("memory_conflict", card["id"]),
            "trigger": "memory_conflict",
            "level": TRIGGERS["memory_conflict"],
            "title": f"记忆有冲突未处理：{card['title'][:40]}",
            "body": f"correction card={card['id']}",
            "evidence": evidence,
            "key": card["id"],
        })
    return out


def _grayed_revive(conn, now: datetime) -> list[dict]:
    """最近 24 小时内被复活的卡（第 29 条 L1）。依据来自审计里的 card.revive。"""
    since = _iso(now - timedelta(hours=24))
    try:
        rows = conn.execute(
            "SELECT target, detail, ts FROM audit WHERE action = 'card.revive' AND ts >= ?"
            " ORDER BY id DESC LIMIT 20", (since,)).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for row in rows:
        card = conn.execute("SELECT * FROM cards WHERE id = ?", (row["target"],)).fetchone()
        if card is None:
            continue
        out.append({
            "id": _suggestion_id("grayed_revive", row["target"]),
            "trigger": "grayed_revive",
            "level": TRIGGERS["grayed_revive"],
            "title": f"想起一条旧记忆：{card['title'][:40]}",
            "body": f"revived_at={row['ts']} {row['detail'][:80]}",
            "evidence": [_ev_card(card["id"], confidence=card["confidence"],
                                  detail="灰化后由强线索复活")],
            "key": row["target"],
        })
    return out


def _blind_spot(conn, now: datetime) -> list[dict]:
    """盲区提示：P4 只留接口（第 29 条明确写 P6 才实现）。

    这里返回空列表而不是编一条：占位实现返回假数据，会让「主动性」在验收时
    看起来是通的，而实际上 P6 之后才能真正判断盲区。
    """
    return []


GENERATORS = {
    "commitment_due": _commitment_due,
    "task_blocked": _task_blocked,
    "memory_conflict": _memory_conflict,
    "grayed_revive": _grayed_revive,
    "blind_spot": _blind_spot,
}


def suggestions(conn, now: datetime | None = None) -> list[dict]:
    """所有候选建议，已按触发优先级排序，且**只保留带证据的**。"""
    now = now or _now()
    out: list[dict] = []
    for trigger in TRIGGER_ORDER:
        for item in GENERATORS[trigger](conn, now):
            if not item.get("evidence"):
                # 第 30 条：无依据不主动。丢掉并留痕，别让它悄悄消失。
                audit.append(
                    action="proactive.skip",
                    target=item.get("id") or trigger,
                    detail=f"reason=no_evidence trigger={trigger}",
                    result="skip",
                )
                continue
            out.append(item)
    out.sort(key=lambda item: (_RANK[item["level"]], item["trigger"]), reverse=True)
    return out


# ---------------------------------------------------------------- 出队 / 入队


def _queue(conn, item: dict, now: datetime) -> dict:
    evidence = json.dumps(item["evidence"], ensure_ascii=False)
    conn.execute(
        """
        INSERT INTO pending_proactive(id, created_at, level, trigger, title, body,
                                      evidence_json, status)
        VALUES (?,?,?,?,?,?,?, 'queued')
        ON CONFLICT(id) DO NOTHING
        """,
        (item["id"], _iso(now), item["level"], item["trigger"],
         item["title"], item["body"], evidence),
    )
    conn.commit()
    return item


def emit(conn, item: dict, *, now: datetime | None = None, actor: str = "agent") -> dict:
    """真正「发出去」一条建议。发出去必须留审计，否则预算无从统计。"""
    now = now or _now()
    audit.append(
        action="proactive.emit",
        target=item["id"],
        detail=(f"level={item['level']} trigger={item['trigger']} title={item['title'][:50]} "
                f"evidence={[e['card_id'] for e in item['evidence']][:3]} "
                f"confidence={[e['confidence'] for e in item['evidence']][:3]}"),
        actor=actor,
        card_id=item["evidence"][0]["card_id"] if item["evidence"] else None,
    )
    return item


def pending(conn, *, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM pending_proactive WHERE status = 'queued'"
        " ORDER BY level DESC, created_at ASC LIMIT ?", (int(limit),)).fetchall()
    return [dict(r) | {"evidence": json.loads(r["evidence_json"] or "[]")} for r in rows]


def deliver_pending(conn, *, limit: int = 20, now: datetime | None = None,
                    actor: str = "agent") -> list[dict]:
    """用户主动问起时，按队列顺序（级别高的先）返回并入账。"""
    now = now or _now()
    items = pending(conn, limit=limit)
    for item in items:
        conn.execute("UPDATE pending_proactive SET status = 'delivered', delivered_at = ?"
                     " WHERE id = ?", (_iso(now), item["id"]))
        emit(conn, {**item, "title": item["title"]}, now=now, actor=actor)
    conn.commit()
    return items


def _seen_ids(conn, now: datetime) -> set[str]:
    """今天已经发过的、以及还在队列里排着的建议 id。

    没有这一步，同一条「任务卡住了」会在一天里的每次评估中重复发出，
    直到预算耗光 —— 预算被重复内容吃掉，等于既没提醒到新东西，又把额度用完了。
    这里只挡「今天已发」与「仍在队列」，不挡昨天发过的：事情还没解决的话，
    第二天重新提醒一次是对的。
    """
    prefix = now.strftime("%Y-%m-%d")
    seen: set[str] = set()
    try:
        seen |= {row[0] for row in conn.execute(
            "SELECT target FROM audit WHERE action = 'proactive.emit' AND ts LIKE ?",
            (prefix + "%",))}
    except sqlite3.Error:
        pass
    try:
        seen |= {row[0] for row in conn.execute(
            "SELECT id FROM pending_proactive WHERE status = 'queued'")}
    except sqlite3.Error:
        pass
    return seen


def run(conn, *, now: datetime | None = None, actor: str = "agent",
        deliver: bool = True) -> dict:
    """一次主动性评估：能发的发，超预算/级别不够的入队。

    `deliver=True`（默认）时，「发」的定义是**写一条 `proactive.emit` 审计并计预算**。
    P4 没有推送通道（没有 UI、没有 IM），所以「发出去」在这里等于
    「进了会话侧下一轮要读的那本账」；报告 §5 写明这一点，不含糊成「已通知用户」。

    `deliver=False` 是**纯评估**：不写库、不入队、不占预算，只回 `would_emit` /
    `would_queue`。给 `/proactivity` 这类「先看看会发什么」的只读入口用 ——
    一个 GET 请求顺手把队列改了，是说不清的行为。

    同一条建议在一天内不重复发出（见 `_seen_ids`）：预算要花在新内容上，
    而不是反复提醒同一件事。
    """
    now = now or _now()
    level, level_reason = effective_level(conn, now)
    used = daily_used(conn, now)
    limit = max(0, CONFIG.daily_proactive_limit)
    seen = _seen_ids(conn, now)
    stats = {"level": level, "level_reason": level_reason, "used_before": used, "limit": limit,
             "dry_run": not deliver, "candidates": 0, "emitted": [], "would_emit": [],
             "queued": [], "would_queue": [], "by_trigger": {}, "skipped_duplicate": 0}

    for item in suggestions(conn, now):
        stats["candidates"] += 1
        stats["by_trigger"][item["trigger"]] = stats["by_trigger"].get(item["trigger"], 0) + 1
        if item["id"] in seen:
            stats["skipped_duplicate"] += 1
            continue
        gate_reason = None
        if rank(level) < PUSH_MIN_RANK or rank(item["level"]) > rank(level):
            gate_reason = "level_gated"      # 含夜间降级到 L0：入队，不丢
        elif used >= limit:
            gate_reason = "budget_exhausted"
        if gate_reason:
            entry = {"id": item["id"], "trigger": item["trigger"],
                     "level": item["level"], "reason": gate_reason}
            if deliver:
                _queue(conn, item, now)
                stats["queued"].append(entry)
            else:
                stats["would_queue"].append(entry)
            continue
        if not deliver:
            stats["would_emit"].append({"id": item["id"], "trigger": item["trigger"],
                                        "level": item["level"]})
            continue
        emit(conn, item, now=now, actor=actor)
        used += 1
        stats["emitted"].append({"id": item["id"], "trigger": item["trigger"],
                                 "level": item["level"]})

    stats["used_after"] = used
    if deliver and stats["queued"]:
        audit.append(
            action="proactive.queue",
            target="pending_proactive",
            detail=(f"queued={len(stats['queued'])} level={level} used={used}/{limit} "
                    f"reasons={[q['reason'] for q in stats['queued']]}"),
            actor=actor,
        )
    return stats
