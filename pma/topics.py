"""话题线：头脑风暴的落脚点，必须带出口。

为什么不是第 13 种卡类型：类型固定 12 种（`config.CARD_TYPES`），
而「记聊天」的内部类型 `conversation` 早就存在、库里 0 张 ——
缺的从来不是位置，是回看的理由。

话题卡真正会死的形态是垃圾桶：记录多、结论少、没人再点开。所以这里只认三件事：

- **一条线，不是一堆碎片**：靠 `meta.topic_key` 归组，同一个键的多张 event 卡
  是同一条话题的不同轮次。event 卡不可变（11-04 那天到底聊了什么，不该被 11-05
  的判断覆盖），所以线是「多张卡 + 一个键」，不是「一张卡反复改」。
- **正文只写三段**：在聊什么 / 现在的判断 / 出口。细节进 raw，卡要能一眼看完。
- **出口三态**：`derived`（已衍生，有 `derived_from` 边指出去）/ `held`（主动搁置，
  写清为什么停）/ `open`（还在聊）。超过 30 天没动且仍是 `open` → 进待处置。

出口不能靠自觉写：`derived` 从边算，`held` 才读 `meta.topic_exit`。这样「我以为
它已经衍生出项目了」会被库直接否掉 —— 没有那条边就还是 `open`。
"""
from __future__ import annotations

import json
from datetime import datetime

TOPIC_PREFIX = "topic:"
TOPIC_STALE_DAYS = 30

# 出口的中文标签只在这里写一份（D-190 单语单源）：前端直接显示 `exit_label`，
# 自己不维护第二份映射 —— 两份映射迟早一处改一处忘，界面上就出现中英混排。
TOPIC_EXIT_LABELS = {
    "derived": "已衍生",
    "held": "主动搁置",
    "open": "进行中",
}

# 待处置的唯一动作集。写在这里是为了让界面、CLI、文档说的是同一组词 ——
# 「继续 / 归档 / 停掉」，没有第四种「以后再说」，那等于不处置。
TOPIC_ACTIONS = ("继续", "归档", "停掉")


def normalize_key(raw: str) -> str:
    """把用户写的名字变成稳定的归组键：`话题:AI 记忆` 与 `AI 记忆` 是同一条线。

    只做去空白 + 补前缀，不做小写化：中文没有大小写，而英文专名（`PMA`、
    `Retrieval`）被强制小写之后，从键上就再也认不出原来写的是什么。
    """
    text = " ".join((raw or "").split())
    for prefix in (TOPIC_PREFIX, "话题:"):
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    if not text:
        raise ValueError("话题名不能为空")
    return TOPIC_PREFIX + text


def _days_since(stamp: str | None, now: datetime) -> float | None:
    if not stamp:
        return None
    try:
        then = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    if then.tzinfo is None:
        then = then.astimezone()
    return round((now - then).total_seconds() / 86400, 1)


def _meta(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _derived_targets(conn, card_ids: list[str]) -> list[dict]:
    """哪些卡是从这条话题线衍生出来的（`derived_from` 指向话题卡）。

    方向：`from_id` 是衍生物，`to_id` 是被衍生的来源（库里现有 2 条边都是
    `sk_… derived_from ec_…`）。所以「话题衍生出项目」= 项目卡 → 话题卡。
    """
    if not card_ids:
        return []
    placeholders = ",".join("?" * len(card_ids))
    rows = conn.execute(
        "SELECT e.from_id AS card_id, c.title AS title, c.event_type AS event_type"
        "  FROM edges e LEFT JOIN cards c ON c.id = e.from_id"
        f" WHERE e.type = 'derived_from' AND e.to_id IN ({placeholders})"
        "   AND e.state != 'archived'",
        card_ids,
    ).fetchall()
    return [{"card_id": row["card_id"], "title": row["title"] or "",
             "event_type": row["event_type"] or ""} for row in rows]


def list_topics(conn, *, now: datetime | None = None,
                stale_days: int = TOPIC_STALE_DAYS, limit: int = 50) -> dict:
    """按 `meta.topic_key` 归组，给每条线算出「最后一次动」和「出口」。

    只收 `event_type='event'` 的索引卡：话题是讨论，不是任务也不是规矩；
    任务卡混进来会让「出口」失真（任务自己有 done，不需要话题的出口）。
    """
    if stale_days <= 0:
        raise ValueError("stale_days 必须是正数")
    now = now or datetime.now().astimezone()
    rows = conn.execute(
        "SELECT id, title, summary, updated_at, meta_json"
        "  FROM cards"
        " WHERE kind = 'event_index' AND parent_id IS NULL AND event_type = 'event'"
        "   AND json_extract(meta_json, '$.topic_key') LIKE ?"
        # 同一秒内连建两轮时 updated_at 完全相同，只按时间排是随机的 ——
        # 那么「这条线现在算什么」会随机取到上一轮。rowid 兜底成插入顺序。
        " ORDER BY updated_at DESC, rowid DESC",
        (TOPIC_PREFIX + "%",),
    ).fetchall()

    groups: dict[str, list] = {}
    for row in rows:
        key = _meta(row["meta_json"]).get("topic_key")
        if isinstance(key, str) and key.startswith(TOPIC_PREFIX):
            groups.setdefault(key, []).append(row)

    items = []
    for key, cards in groups.items():
        latest = cards[0]                     # 已按 updated_at DESC 排序
        latest_meta = _meta(latest["meta_json"])
        days = _days_since(latest["updated_at"], now)
        derived = _derived_targets(conn, [c["id"] for c in cards])

        if derived:
            exit_kind, exit_note = "derived", "有 derived_from 边指出去"
        elif latest_meta.get("topic_exit") == "held":
            exit_kind = "held"
            exit_note = latest_meta.get("topic_exit_note") or "标了主动搁置，但没写为什么"
        elif latest_meta.get("topic_exit") == "derived":
            # 卡上自称「已衍生」但库里没有边：不许当成已衍生，这正是要抓的假象。
            exit_kind = "open"
            exit_note = "卡上写了「已衍生」，但库里没有 derived_from 边 —— 按进行中算"
        else:
            exit_kind, exit_note = "open", ""

        items.append({
            "topic_key": key,
            "name": key[len(TOPIC_PREFIX):],
            "card_id": latest["id"],
            "title": latest["title"] or "",
            "summary": (latest["summary"] or "")[:400],
            "cards": len(cards),
            "last_updated": latest["updated_at"],
            "days_since_update": days,
            "exit": exit_kind,
            "exit_label": TOPIC_EXIT_LABELS[exit_kind],
            "exit_note": exit_note,
            "derived_to": derived,
            "needs_action": exit_kind == "open" and days is not None and days >= stale_days,
        })

    # 待处置的排前面、越久越前：这张表的意义就是让人先看该收拾的那几条。
    items.sort(key=lambda x: (not x["needs_action"], -(x["days_since_update"] or 0)))
    return {
        "count": len(items),
        "needs_action": sum(1 for x in items if x["needs_action"]),
        "stale_after_days": stale_days,
        "items": items[:limit],
        "exit_labels": dict(TOPIC_EXIT_LABELS),
        "actions": list(TOPIC_ACTIONS),
    }
