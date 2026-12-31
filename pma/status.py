"""状态型卡片：主体识别、滚动替代、新鲜度。

## 这个模块治的是什么

`cards` 是 append-only 的事件表。对「当时发生了什么」这是对的：事件不可变。
但 `project_status` / `progress` 记的不是事件，是**当前状态**。用 append-only
存状态，结果是一堆互相矛盾的快照，而没有任何一张被标成「当前」：

    2026-11-04  status  装修计划：水电还没改
    2026-11-05  status  装修计划：水电已改完，进入瓦工

系统两张都留着、两张都是 `active`、检索时谁分高谁在前。用户问「装修计划
现在怎么样」，答对答错取决于余弦，跟事实无关。这不是检索精度问题，是
**同一条状态存了两份，没有任何机制保证它们不打架**。

## 三件事，各治一个环节

1. **主体（subject）** —— 这张状态卡说的是谁。没有它，「更新到最新」连比较
   的对象都没有，只能靠标题相似度猜，而猜错就是把两个项目串成一条线。
   主体必须能从卡片本身确定：显式 `event.subject`，或标题里的
   `主体 · 细节` / `【主体 · 细节】` 前缀。**推导不出就拒绝写入** ——
   静默建一张追踪不上的状态卡，就是当前这个病的成因。

2. **滚动替代（supersede）** —— 同一主体建了新状态卡，旧卡立刻标成
   `superseded` 并留下 `superseded_by` 单向指针。内容原样保留（历史要能回溯），
   变的是「它还是不是当前」。读取侧默认不返回它：默认可见就等于默认可信。

3. **新鲜度（freshness）** —— 没被取代 ≠ 是新的。一张 10 天没动过的状态卡，
   内容可能早就变了，只是没人记。系统不知道项目到底动没动，所以不降权、不隐藏，
   只在这张卡旁边挂一句「已 N 天未更新」。把话说在明面上，读的人自己判断。

## 为什么不在 cards 表上加 CHECK

`superseded` 是系统态，只由「同主体建了新卡」产生，调用方不能显式写。
payload 校验仍只认 `CARD_STATES` 那六个值 —— 拦住它的位置在 schema 层，
不在数据库（重建 cards 表要连带重建 FTS/外键/索引，代价远大于收益）。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone

from .config import (
    CONFIG,
    HIDDEN_BY_DEFAULT_STATES,
    SOFT_STATEFUL_EVENT_TYPES,
    STATEFUL_EVENT_TYPES,
    SUPERSEDED_STATE,
)

# 标题里分隔「主体」与「细节」的字符。只用这几个：
# 中文标题里 `·` 是最常见的分隔，`｜`/`|` 次之。**不用 `：`/`:`** ——
# 「PMA 系统状态快照（2026-11-03 09:10）：服务 8077 运行中」这种，冒号前是
# 事件名不是主体，按冒号切会把一次性事件错认成一条会滚动的状态主线。
_SUBJECT_SEPARATORS = ("·", "｜", "|")

# 前缀里出现这些形式就不算主体：「2026-11-05」「11-04」「第 3 周」这类是时间标记。
_TIME_PREFIX_RE = re.compile(r"^(19|20)\d{2}[-/.]?\d{0,2}|^\d{1,2}[-/.]\d{1,2}|^第\s*\d+\s*[周轮天期]")

_BRACKETS = (("【", "】"), ("[", "]"), ("《", "》"))


def is_stateful(event_type: str) -> bool:
    """硬状态型：必须给主体，否则拒写。见 config.STATEFUL_EVENT_TYPES。"""
    return event_type in STATEFUL_EVENT_TYPES


def is_soft_stateful(event_type: str) -> bool:
    """软状态型：带了主体就滚动，不带就并存；可就地更新；不参与陈旧闸。"""
    return event_type in SOFT_STATEFUL_EVENT_TYPES


def allows_update(event_type: str) -> bool:
    """能不能就地更新。

    判据不是「是不是状态卡」，而是「这张卡描述的是当前值还是当时发生的事」。
    软状态型（preference）描述的也是当前值 —— 偏好改了，旧的那句就成了错话，
    只是它不需要强制主体而已。
    """
    return is_stateful(event_type) or is_soft_stateful(event_type)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def _strip_brackets(title: str) -> str:
    for left, right in _BRACKETS:
        if title.startswith(left):
            end = title.find(right)
            if end > 0:
                return title[len(left):end]
    return title


def _first_segment(text: str) -> str | None:
    for sep in _SUBJECT_SEPARATORS:
        if sep in text:
            seg = text.split(sep, 1)[0].strip()
            return seg or None
    return None


def derive_subject(card) -> tuple[str, str, str] | None:
    """返回 `(subject_key, 原值, 来源)`，推导不出返回 None。

    来源取值：`explicit`（event.subject）/ `meta` / `title`。
    **显式优先，推导只作兜底**：调用方知道自己说的是哪个项目，标题前缀只是
    「恰好在同一个位置写了同一个名字」的巧合，不能反过来覆盖显式声明。
    """
    for raw, origin in ((getattr(card, "subject", None), "explicit"),
                        ((card.meta or {}).get("subject"), "meta")):
        if isinstance(raw, str) and raw.strip():
            value = raw.strip()
            return normalize_subject(value), value, origin

    title = (card.title or "").strip()
    if not title:
        return None
    inner = _strip_brackets(title)
    segment = _first_segment(inner)
    if not segment:
        return None
    # 括号内第一段也可能是「2026-11-05 · 今日进展」，时间标记不主体。
    if _TIME_PREFIX_RE.match(segment):
        rest = inner.split(segment, 1)[1].lstrip("".join(_SUBJECT_SEPARATORS)).strip()
        segment = _first_segment(rest) or None
        if not segment:
            return None
    if not 2 <= len(segment) <= 40:
        return None
    return normalize_subject(segment), segment, "title"


def normalize_subject(value: str) -> str:
    """主体键：去空白、去括号、全半角折叠、小写。

    复用 `text.normalize_name` 会把标点全去掉 —— 对主体名正好：
    「装修计划」「装修计划。」「装修 计划」是同一个项目，
    而不是三个。
    """
    from .text import normalize_name

    cleaned = value.strip().strip("【】[]《》（）() ").strip()
    return normalize_name(cleaned) or cleaned.lower()


def attach_subject(card, *, optional: bool = False) -> tuple[str, str] | None:
    """把主体写回 `card.meta`，返回 `(subject_key, 原值)`；推导不出且可容忍时返回 None。

    主体进 meta 而不是只在列里：meta 随卡返回，调用方与看板都能读到
    「这条状态说的是谁」，不必再查一次库。

    `optional=True` 只给软状态型用（preference）：推不出主体就当作「一张独立的
    偏好」放行，不滚动、不报错。硬状态型必须显式传 False，否则那条「拒写」的
    设计就漏了 —— 详见 config.SOFT_STATEFUL_EVENT_TYPES 的注释。
    """
    derived = derive_subject(card)
    if derived is None:
        if optional:
            return None
        from .schema import ValidationError

        raise ValidationError(
            "missing_subject",
            "event.subject",
            f"event_type={card.event_type} 是状态型卡片，必须说明主体（项目名/任务名/"
            "学习目标）：传 event.subject，或在标题里写成「主体 · 细节」。"
            "没有主体的状态卡无法随进展滚动，会变成一条永远不会更新的旧快照。",
        )
    key, value, origin = derived
    card.meta = dict(card.meta or {})
    card.meta["subject"] = value
    card.meta["subject_key"] = key
    card.meta["subject_source"] = origin
    return key, value


def find_current(conn, *, subject_key: str, event_type: str):
    """同一主体 + 同一类型的当前卡（冷却和灰化不等于失效）。"""
    return conn.execute(
        "SELECT * FROM cards"
        " WHERE subject_key = ? AND event_type = ? AND state IN ('active','cooling','grayed')"
        "   AND kind = 'event_index' AND parent_id IS NULL"
        " ORDER BY (state='active') DESC, updated_at DESC LIMIT 1",
        (subject_key, event_type),
    ).fetchone()


def snippet(text: str | None) -> str:
    return (text or "").strip().replace("\n", " ")[: CONFIG.status_snippet_chars]


def carry_history(conn, card, *, subject_key: str) -> dict | None:
    """把上一张当前卡的信息承接进新卡的 meta，并返回被取代的那一行。

    只在**建卡事务内部**调用：读旧卡 + 标 superseded 必须与新卡插入同一个事务，
    否则中途失败会留下两张 active（读的人又要开始猜哪张是真的）。
    """
    prev = find_current(conn, subject_key=subject_key, event_type=card.event_type)
    if prev is None:
        card.meta = dict(card.meta or {})
        card.meta.setdefault("revision", 1)
        card.meta.setdefault("history", [])
        return None

    prev_meta: dict = {}
    if prev["meta_json"]:
        try:
            prev_meta = json.loads(prev["meta_json"]) or {}
        except (json.JSONDecodeError, TypeError):
            prev_meta = {}

    history = list(prev_meta.get("history") or [])
    history.append(
        {
            "at": prev["updated_at"],
            "event_time": prev["event_time"],
            "card_id": prev["id"],
            "title": prev["title"][:120],
            "summary": snippet(prev["summary"]),
        }
    )
    history = history[-CONFIG.status_history_keep:]

    card.meta = dict(card.meta or {})
    card.meta["revision"] = int(prev_meta.get("revision") or 1) + 1
    card.meta["supersedes"] = prev["id"]
    card.meta["history"] = history
    return prev


def mark_superseded(conn, prev_id: str, new_id: str, *, now: str) -> None:
    conn.execute(
        "UPDATE cards"
        "   SET state = ?, superseded_by = ?, superseded_at = ?,"
        "       state_changed_at = ?, updated_at = ?"
        " WHERE id = ?",
        (SUPERSEDED_STATE, new_id, now, now, now, prev_id),
    )


def market_age(meta, title, then, now):
    """状态卡的陈旧判定口径。默认按项目状态的天数阈值；可按需扩展。"""
    return "项目状态", CONFIG.stale_status_days, None


def freshness(row, *, now: datetime | None = None) -> dict | None:
    """状态卡的新鲜度。非状态卡返回 None —— 事件卡的 updated_at 恒等于
    created_at，「多久没更新」对它没有意义，报出来只会让每张旧卡都像在报警。
    """
    event_type = row["event_type"] if "event_type" in row.keys() else None
    if not event_type or not is_stateful(event_type):
        return None
    updated_at = row["updated_at"] if "updated_at" in row.keys() else None
    if not updated_at:
        return None
    now = now or _now()
    days = max(0.0, (now - _parse_dt(updated_at)).total_seconds() / 86400.0)
    limit = CONFIG.stale_status_days
    meta: dict = {}
    if "meta_json" in row.keys() and row["meta_json"]:
        try:
            meta = json.loads(row["meta_json"]) or {}
        except (json.JSONDecodeError, TypeError):
            meta = {}
    policy, limit, sessions = market_age(meta, row["title"] if "title" in row.keys() else "",
                                          _parse_dt(updated_at), now)
    stale = days >= limit if sessions is None else sessions != 0
    return {
        "policy": policy, "sessions_elapsed": sessions,
        "subject": meta.get("subject"),
        "revision": meta.get("revision"),
        "updated_at": updated_at,
        "days_since_update": round(days, 2),
        "stale_after_days": limit,
        "is_stale": stale,
        # 过期只报警、不隐藏。这句话是给读卡的人看的，不是给程序看的。
        "note": (f"这张状态卡已 {days:.1f} 天未更新，可能不是最新进展"
                 if stale else None),
    }


def stale_cards(conn, *, now: datetime | None = None, exposure: str = "local",
                limit: int = 10) -> dict:
    """列出「当前状态卡里已经很久没动」的那些。

    只报 state=active 的：被取代的卡天然是旧的，把它算进来等于每天报一遍
    同一件已知的事，真正需要核对的卡会被淹掉。
    """
    if not STATEFUL_EVENT_TYPES:
        return {"count": 0, "items": [], "stale_after_days": CONFIG.stale_status_days,
                "types": []}
    now = now or _now()
    placeholders = ",".join("?" for _ in STATEFUL_EVENT_TYPES)
    sql = (
        "SELECT id, title, summary, event_type, state, updated_at, event_time, meta_json"
        "  FROM cards"
        " WHERE kind = 'event_index' AND parent_id IS NULL"
        f"   AND state = 'active' AND event_type IN ({placeholders})"
    )
    params: list = list(STATEFUL_EVENT_TYPES)
    if exposure == "cloud":
        sql += " AND sensitivity = 'api_ok'"
    sql += " ORDER BY updated_at ASC"
    items = []
    for row in conn.execute(sql, params):
        info = freshness(row, now=now)
        if info is None or not info["is_stale"]:
            continue
        items.append(
            {
                "card_id": row["id"],
                "title": row["title"],
                "event_type": row["event_type"],
                "subject": info["subject"],
                "revision": info["revision"],
                "updated_at": info["updated_at"],
                "days_since_update": info["days_since_update"],
            }
        )
    return {
        "count": len(items),
        "items": items[:limit],
        "stale_after_days": CONFIG.stale_status_days,
        "types": list(STATEFUL_EVENT_TYPES),
    }


def hidden_state_sql(column: str = "c.state") -> str:
    """读取侧的默认隐藏条件。集中在 status 里，免得 search / cardlist 各写一份
    —— 两处写法一旦漂移，「检索里查不到但看板上还在」会变成新的记忆失效。"""
    if not HIDDEN_BY_DEFAULT_STATES:
        return ""
    placeholders = ",".join("?" for _ in HIDDEN_BY_DEFAULT_STATES)
    return f"{column} NOT IN ({placeholders})"


def hidden_state_params() -> tuple:
    return tuple(HIDDEN_BY_DEFAULT_STATES)
