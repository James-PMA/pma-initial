"""软遗忘：active → cooling → grayed → archived，以及复活。

设计取舍（都记在 docs/decisions.md）：

1. **只作用于事件卡**（`kind='event_index'`）。对象卡（角色/技能/资源/安全规则）是配置
   而不是记忆，灰化它们会让装配随机失败 —— 那不是「遗忘」，那是「系统最近有点不对劲」。

2. **状态时长从 `state_changed_at` 算，不从 `last_accessed` 算**。
   两个阈值若都以「最后一次访问」为起点，就会耦合成一个旋钮：
   把 cooling_after_days 调大，grayed 也跟着一起推后。第 18 条写的是
   「cooling 超过 grayed_after_days」，只有记下进入 cooling 的时刻才能照字面实现。

3. **灰化不改 `sensitivity`**（第 19 条）。灰化是「这条记忆不该再被优先想起」，
   不是「这条记忆可以给别人看」；两件事不能互相抵消，所以状态机一个字段都不碰敏感级。
   注意 P4 的边界：灰化只体现在状态、边状态（`edges_of_node` 默认不返回 grayed/archived 边，
   于是图扩展走不到它）与主动性提示上，**不改主检索的排序罚分**。理由见 D-041 ——
   排序口径是 P3 标定过的，动它要连 holdout 基线一起重标，不属于 P4 范围。

4. **archived 保留索引卡与 raw，删详情卡**（第 26 条）。
   索引卡是「这里曾经有过一条记忆」的凭证，raw 是唯一不可再生的原文；
   详情卡是派生出来的冗余正文，删掉不损失信息（`expand` 能由 raw 现组）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import audit, edges
from .audit import DEFAULT_ACTOR
from .config import CONFIG, FORGETTING_STATES, SUPERSEDED_STATE

# 任务里算「已了结」的状态：这些不算「未完成任务」
TASK_CLOSED_STATUSES = ("done", "cancelled", "failed")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


def _parse(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)
    except ValueError:
        return None


def _days_between(start: str | None, now: datetime) -> float | None:
    dt = _parse(start)
    if dt is None:
        return None
    return max(0.0, (now - dt).total_seconds() / 86400.0)


@dataclass
class Decision:
    card_id: str
    from_state: str
    to_state: str
    reason: str
    evidence: dict = field(default_factory=dict)

    @property
    def changes(self) -> bool:
        return self.to_state != self.from_state

    def as_dict(self) -> dict:
        return {"card_id": self.card_id, "from": self.from_state, "to": self.to_state,
                "reason": self.reason, "evidence": self.evidence}


# ---------------------------------------------------------------- 例外（第 18 条）


def open_task_ids(conn, card_id: str) -> list[str]:
    """这张卡关联的未完成任务。两个方向都算：
    - `tasks.card_id`（任务卡自己）
    - `tasks.source_event_id`（派生任务卡的那条原始事件）
    """
    placeholders = ",".join("?" for _ in TASK_CLOSED_STATUSES)
    rows = conn.execute(
        f"""
        SELECT id FROM tasks
         WHERE (card_id = ? OR source_event_id = ?)
           AND status NOT IN ({placeholders})
        """,
        (card_id, card_id, *TASK_CLOSED_STATUSES),
    ).fetchall()
    return [r["id"] for r in rows]


def open_promise_cards(conn, card_id: str) -> list[str]:
    """第 18 条「未履行承诺关联的卡片」。

    P4 里「承诺」是一种卡片：`event_type='promise'` 且状态不是 resolved/archived。
    与承诺的连接用 `belongs_to` 边表达（承诺卡 ↔ 它承诺的事）。
    没有承诺这个概念时，这条例外的实际效果是：任何被一条未履行承诺指向的卡都不灰化。
    """
    rows = conn.execute(
        """
        SELECT DISTINCT p.id
          FROM edges e
          JOIN cards p ON p.id = CASE WHEN e.from_id = ? THEN e.to_id ELSE e.from_id END
         WHERE (e.from_id = ? OR e.to_id = ?)
           AND e.type = 'belongs_to'
           AND p.event_type = 'promise'
           AND p.state NOT IN ('resolved', 'archived')
        """,
        (card_id, card_id, card_id),
    ).fetchall()
    return [r["id"] for r in rows]


def protection(conn, card, now: datetime) -> tuple[str | None, dict]:
    """返回 (保护原因 | None, 证据)。原因非空就永不灰化。"""
    evidence: dict = {
        "pinned": bool(card["pinned"]),
        "importance": card["importance"],
        "access_count": card["access_count"],
        "last_accessed": card["last_accessed"],
        "task_linked": False,
        "promise_linked": False,
    }
    if card["pinned"]:
        return "pinned", evidence

    tasks = open_task_ids(conn, card["id"])
    evidence["task_linked"] = bool(tasks)
    evidence["open_tasks"] = tasks
    if tasks:
        return "open_task", evidence

    promises = open_promise_cards(conn, card["id"])
    evidence["promise_linked"] = bool(promises)
    evidence["open_promises"] = promises
    if promises:
        return "open_promise", evidence

    if card["importance"] >= CONFIG.pinned_importance_threshold:
        return "importance", evidence
    return None, evidence


# ---------------------------------------------------------------- 判定


def _later_of(a: str | None, b: str | None) -> str | None:
    """两个 ISO 时间取较晚者。谁为空就取另一个；都空返回 None。

    D-169 的计时锚点：活跃 = 阅读或更新任一发生，锚点必须取两者里更近的
    那个 —— 取早了会把活跃卡误判成闲置，取晚了只会让遗忘慢一点，方向上
    宁慢勿错（遗忘是降权，不是删除；慢的代价是库大一点，错的代价是丢线索）。
    """
    if a is None:
        return b
    if b is None:
        return a
    da, db = _parse(a), _parse(b)
    if da is None:
        return b
    if db is None:
        return a
    return a if da >= db else b


def decide(conn, card, *, now: datetime | None = None) -> Decision:
    now = now or _now()
    # P9.3：已被取代的状态卡不在遗忘状态机里。「过期」与「该忘」是两件事 ——
    # 前者是「有一条更新的」，后者是「没人在乎了」。把 superseded 当 active 处理，
    # 会让它在 14 天后变成 cooling，再被检索命中复活成 active，
    # 于是同一主体同时有两张 active 卡，绕了一圈又回到原点。
    if card["state"] == SUPERSEDED_STATE:
        return Decision(card["id"], card["state"], card["state"],
                        "superseded_is_not_forgetting", {"state": card["state"]})
    state = card["state"] if card["state"] in FORGETTING_STATES else "active"
    reason_protect, evidence = protection(conn, card, now)
    evidence["state"] = state
    evidence["days_since_state_change"] = _days_between(card["state_changed_at"], now)
    # D-169（2026-11-07）：活跃 = 阅读或更新任一发生。只认 last_accessed 会误伤
    # 「天天被 update 但没人展开看」的活跃状态卡（它们的遗忘计时器永远不走）；
    # 所以锚点取 last_accessed 与 updated_at 的较晚者。updated_at 建卡时即创建
    # 时间，从未动过的卡自动从创建时间起算（这条兜底 D-169 之前就有，用的是
    # created_at，行为不变）。
    anchor = _later_of(card["last_accessed"], card["updated_at"])
    evidence["days_since_access"] = _days_between(anchor, now)

    if reason_protect:
        return Decision(card["id"], state, state, f"protected:{reason_protect}", evidence)

    if state == "active":
        idle = evidence["days_since_access"]
        if idle is not None and idle >= CONFIG.cooling_after_days:
            evidence["threshold_days"] = CONFIG.cooling_after_days
            return Decision(card["id"], state, "cooling", "idle_over_cooling_after_days", evidence)
        return Decision(card["id"], state, state, "recently_accessed", evidence)

    if state == "cooling":
        stayed = evidence["days_since_state_change"]
        if stayed is not None and stayed >= CONFIG.grayed_after_days:
            evidence["threshold_days"] = CONFIG.grayed_after_days
            return Decision(card["id"], state, "grayed", "cooling_over_grayed_after_days", evidence)
        return Decision(card["id"], state, state, "cooling_not_long_enough", evidence)

    if state == "grayed":
        stayed = evidence["days_since_state_change"]
        if stayed is not None and stayed >= CONFIG.archived_after_days:
            evidence["threshold_days"] = CONFIG.archived_after_days
            return Decision(card["id"], state, "archived", "grayed_over_archived_after_days", evidence)
        return Decision(card["id"], state, state, "grayed_not_long_enough", evidence)

    return Decision(card["id"], state, state, "archived_is_terminal", evidence)


ACTION_FOR_STATE = {"cooling": "card.cool", "grayed": "card.gray", "archived": "card.archive"}


def apply(conn, decision: Decision, *, now: datetime | None = None,
          dry_run: bool = False, actor: str = DEFAULT_ACTOR) -> dict:
    """落地一个判定。dry_run 时不写库、不写审计，只返回「会做什么」。"""
    if not decision.changes or dry_run:
        return {"card_id": decision.card_id, "applied": False, "dry_run": dry_run,
                "to": decision.to_state}

    now = now or _now()
    stamp = _iso(now)
    deleted_details: list[str] = []

    conn.execute("UPDATE cards SET state = ?, state_changed_at = ?, updated_at = ? WHERE id = ?",
                 (decision.to_state, stamp, stamp, decision.card_id))

    if decision.to_state == "archived":
        # 第 26 条：详情卡物理删除，raw_segments 与索引卡保留。
        rows = conn.execute(
            "SELECT id FROM cards WHERE parent_id = ? AND kind = 'event_detail'",
            (decision.card_id,),
        ).fetchall()
        deleted_details = [r["id"] for r in rows]
        for detail_id in deleted_details:
            conn.execute("DELETE FROM cards WHERE id = ?", (detail_id,))
            conn.execute("DELETE FROM cards_fts WHERE card_id = ?", (detail_id,))

    conn.commit()

    action = ACTION_FOR_STATE[decision.to_state]
    detail = (
        f"from={decision.from_state} to={decision.to_state} reason={decision.reason} "
        f"last_accessed={decision.evidence.get('last_accessed')} "
        f"access_count={decision.evidence.get('access_count')} "
        f"importance={decision.evidence.get('importance')} "
        f"pinned={int(decision.evidence.get('pinned') or 0)} "
        f"task_linked={int(decision.evidence.get('task_linked') or 0)} "
        f"promise_linked={int(decision.evidence.get('promise_linked') or 0)} "
        f"days_since_access={_round(decision.evidence.get('days_since_access'))}"
    )
    if deleted_details:
        detail += f" deleted_details={len(deleted_details)}"
    audit.append(action=action, target=decision.card_id, detail=detail,
                 actor=actor, card_id=decision.card_id)

    # 第 22 条：边随两端节点联动
    edges.sync_edge_states(conn, [decision.card_id], actor=actor)
    return {"card_id": decision.card_id, "applied": True, "from": decision.from_state,
            "to": decision.to_state, "reason": decision.reason,
            "deleted_details": deleted_details}


def _round(value) -> str:
    return "-" if value is None else f"{float(value):.1f}"


def sweep(conn, *, dry_run: bool = False, now: datetime | None = None,
          actor: str = DEFAULT_ACTOR, limit: int | None = None) -> dict:
    """第 23/24 条：批量灰化。`--dry-run` 只出判定，不改库、不写审计。"""
    now = now or _now()
    sql = ("SELECT * FROM cards WHERE kind = 'event_index' AND state != ?"
           " ORDER BY COALESCE(last_accessed, created_at) ASC")
    params: list = [SUPERSEDED_STATE]
    if limit:
        sql += f" LIMIT {int(limit)}"
    cards = conn.execute(sql, params).fetchall()

    stats = {"scanned": len(cards), "cooling": 0, "grayed": 0, "archived": 0,
             "kept": 0, "protected": 0, "dry_run": dry_run, "decisions": []}
    changed: list[str] = []
    for card in cards:
        decision = decide(conn, card, now=now)
        protection_reason = decision.reason.startswith("protected:")
        if not decision.changes:
            stats["kept"] += 1
            if protection_reason:
                stats["protected"] += 1
            continue
        applied = apply(conn, decision, now=now, dry_run=dry_run, actor=actor)
        stats[decision.to_state] += 1
        changed.append(decision.card_id)
        stats["decisions"].append(applied | {"evidence": decision.evidence})

    stats["changed"] = len(changed)
    if not dry_run:
        # 边界：一次 sweep 里状态都已经落库，这里再统一同步一次边状态，
        # 覆盖「A、B 同批灰化、它们之间的边也该灰」这种只有批量才出现的情形。
        if changed:
            edges.sync_edge_states(conn, changed, actor=actor)
        audit.append(
            action="forgetting.sweep",
            target="cards/event_index",
            detail=(f"scanned={stats['scanned']} cooling={stats['cooling']} "
                    f"grayed={stats['grayed']} archived={stats['archived']} "
                    f"kept={stats['kept']} protected={stats['protected']}"),
            actor=actor,
        )
    return stats


# ---------------------------------------------------------------- 复活（第 20/21 条）


def revive(conn, card_id: str, *, reason: str, evidence: dict | None = None,
           now: datetime | None = None, actor: str = DEFAULT_ACTOR) -> dict:
    """灰化卡复活回 active。敏感级原样继承（第 21 条），access_count 不重置。"""
    row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
    if row is None:
        raise LookupError(card_id)
    if row["state"] != "grayed":
        return {"card_id": card_id, "revived": False, "state": row["state"],
                "reason": "not_grayed"}

    now = now or _now()
    stamp = _iso(now)
    conn.execute("UPDATE cards SET state = 'active', state_changed_at = ?, updated_at = ?"
                 " WHERE id = ?", (stamp, stamp, card_id))
    conn.commit()
    edges.sync_edge_states(conn, [card_id], actor=actor)
    detail = (f"reason={reason} sensitivity={row['sensitivity']}(unchanged) "
              f"access_count={row['access_count']}(unchanged)")
    if evidence:
        detail += " " + " ".join(f"{k}={v}" for k, v in evidence.items())
    audit.append(action="card.revive", target=card_id, detail=detail,
                 actor=actor, card_id=card_id)
    return {"card_id": card_id, "revived": True, "state": "active",
            "sensitivity": row["sensitivity"], "access_count": row["access_count"]}


def strong_clue(conn, card_id: str, *, query: str, coverage: float,
                cos: float | None) -> tuple[bool, str]:
    """第 20 条的「强线索」判定。三条路径任一成立即可，返回可审计的理由。

    弱命中不复活：检索本身就有门槛（覆盖 ≥ 0.45 或余弦 ≥ 0.80），
    若「命中即复活」，灰化状态实际上一天就会被日常检索擦干净。
    """
    if coverage >= CONFIG.revive_min_char_coverage:
        return True, f"coverage={coverage:.3f}>=[{CONFIG.revive_min_char_coverage}]"
    if cos is not None and cos >= CONFIG.revive_min_cos:
        return True, f"cos={cos:.3f}>=[{CONFIG.revive_min_cos}]"

    # 实体命中 + 边的置信度足够高
    for entity in conn.execute("SELECT id, name FROM entities ORDER BY LENGTH(name) DESC"):
        if not entity["name"] or entity["name"] not in (query or ""):
            continue
        edge = conn.execute(
            "SELECT confidence, type FROM edges WHERE from_id = ? AND to_id = ?"
            "   AND type != 'similar'",
            (card_id, entity["id"]),
        ).fetchone()
        if edge and edge["confidence"] >= CONFIG.revive_min_edge_confidence:
            return True, (f"entity={entity['name']} edge={edge['type']} "
                          f"confidence={edge['confidence']}>="
                          f"[{CONFIG.revive_min_edge_confidence}]")
    return False, "clue_too_weak"


def revive_on_search(conn, cards: list[dict], *, query: str, now: datetime | None = None,
                     actor: str = DEFAULT_ACTOR) -> list[dict]:
    """检索命中后调用：只对 state=grayed 的卡判强线索，够了就复活。

    `cards` 是检索结果（含 state / components.char_coverage / components.cos）。
    """
    revived: list[dict] = []
    for card in cards:
        if card.get("state") != "grayed":
            continue
        comp = card.get("components") or {}
        ok, reason = strong_clue(conn, card["card_id"], query=query,
                                 coverage=float(comp.get("char_coverage") or 0.0),
                                 cos=comp.get("cos"))
        if not ok:
            continue
        res = revive(conn, card["card_id"], reason="search_strong_clue",
                     evidence={"clue": reason, "query": query[:40]}, now=now, actor=actor)
        if res.get("revived"):
            card["state"] = "active"
            card["revived"] = reason
            revived.append(res)
    return revived
