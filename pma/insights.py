"""洞察生成器（P6 第一部分：导师能力）。

三条规矩，按重要性排序：

1. **无依据不生成**。每条洞察必须带 `evidence`，且 `insights.evidence_json` 上有
   `json_array_length(...) > 0` 的 CHECK —— 这是数据层的硬约束，不是调用方约定。
   生成器自己还有一道自检（evidence 为空直接丢弃），两道都过不了就写不进库。
2. **必须区分这是事实还是推论**。`fact` 的内容必须是卡片里直接可读的字段值；
   `inference` 是由字段算出来的判断。混为一谈的后果是：用户分不清
   「记录里写着超支」和「我算出来超支」，而这两件事的可反驳程度完全不同。
3. **不推测**。P6 的生成器是规则驱动的，没有推测能力，所以它**不产生** `speculation`。
   保留这个枚举值是为了将来接 LLM 生成时能如实标注，而不是让 P6 假装自己能推测。

## 为什么矛盾检测只做两种口径

「两张卡片冲突」这句话要落到可执行的判定上，必须有明确的比较对象。P6 取两种：

- **余额极性**：同主题两张卡的 `meta.budget_delta` 一正一负；
- **执行口径**：同主题两张卡各自的 `spent`/`planned` 算出的「是否超支」相反。

两者都是**结构化字段上的布尔/符号判断**，可复算、可反驳。不做的那些（比如「摘要文字
语义相反」）需要语义模型，而一旦引入语义模型，「为什么判成冲突」就变成不可复核的断言 ——
宁可少两种规则，也不要一个说不清依据的洞察。

## 为什么「同一主题」先看实体、再退回标题

同一主题必须能从数据里算出来，不能靠人工标注。P7.1 起优先用**结构化判据**：
两卡共享一个非地点实体，且 `event_time` 同月（`pair_reason`）。实体来自 `card_entities`，
判对了能指出是哪个实体、判错了也能指出是哪两个标题、相似度多少。

为什么不是纯标题：字符二元组只认字面重合，「Q4 品牌推广启动会记录」与
「Q4 品牌推广复盘（第二版）」的相似度会掉到阈值以下，同一件事被当成两件事（实撞一次）。

为什么不干脆全用实体：库里 48 张正本卡只有 18 张带实体（任务型卡都没有），
全用实体等于让六成卡片永久退出判定。所以任一侧缺实体或缺 `event_time` 时退回标题
Jaccard（阈值 0.5，在 P6 的语料上是「保主题词重合、不混不同主题」，语料变了要重扫，
与 P2 的 `similar_min_cos=0.92` 同类风险，已记入已知限制）。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from . import audit, duetime
from .cards import RULE_EVENT_TYPES
from .config import API_SCHEMA_VERSION, CONFIG
from .master_agent import normalize_card
from .search import search
from .schema import DOMAIN_ALIASES
from .sensitivity import API_OK, LOCAL_ONLY, max_sensitivity

INSIGHT_TYPES = ("observation", "advice", "risk", "opportunity")
CLAIM_KINDS = ("fact", "inference", "speculation")
INSIGHT_STATUSES = ("pending", "adopted", "dismissed")

# 标题字符二元组 Jaccard 达到这个值即视为「说的是同一主题」。
TOPIC_SIMILARITY = 0.5

# 「同一件事的两次落库」比「同一主题」要求更严：0.5 允许措辞不同但话题相同，
# 0.6 才接近「同一句话的两种写法」。见 `_duplicate_records` 的说明。
DUPLICATE_SIMILARITY = 0.6

# 一次扫描最多报几对重复。N² 里可能有几十对，全报出来等于把看板变成噪音。
DUPLICATE_MAX_PER_SCAN = 5

# 洞察 id 前缀。与 trace 的 `tr_` 一样，前缀让「这是什么东西的 id」在日志里一眼可辨。
INSIGHT_PREFIX = "in_"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _new_id() -> str:
    return INSIGHT_PREFIX + uuid.uuid4().hex[:16]


def _num(card: dict, key: str) -> float | None:
    """取卡片 meta 里的数值。

    `bool` 要单独挡掉：Python 里 `True` 是 `int` 的子类，不挡的话
    `meta["budget_delta"] = True` 会被当成 1 参与符号判断。
    """
    value = (card.get("meta") or {}).get(key)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _bigrams(text: str) -> set[str]:
    compact = "".join(ch for ch in (text or "") if not ch.isspace())
    return {compact[i:i + 2] for i in range(len(compact) - 1)}


# 参与「数值是否互斥」判断的金额字段。与两条预算规则的取值面一致：
# `budget_delta` 供规则一，`spent` / `planned` 供规则二。
NUMERIC_FIELDS = ("budget_delta", "spent", "planned")


def _disagree_on_numbers(a: dict, b: dict) -> bool:
    """两卡在同一金额字段上都有值且不相等。

    这是「重复」与「矛盾」的分界线。同一个金额字段给出两个不同的数，说明至少
    有一条记录写的是另一次的口径 —— 那是修订或冲突，本身值得单独立案，不该被
    「你记了两遍」这句话盖过去。`(rule, topic_key)` 是洞察的去重键，两条同时出
    不会互相顶掉，用户会在一对卡上看到两条提示，只挑一条处理，另一条永远挂着。
    """
    for key in NUMERIC_FIELDS:
        va, vb = _num(a, key), _num(b, key)
        if va is not None and vb is not None and va != vb:
            return True
    return False


def same_topic(a: str, b: str, *, threshold: float = TOPIC_SIMILARITY) -> bool:
    """两个标题是否在说同一件事（字符二元组 Jaccard）。"""
    x, y = _bigrams(a), _bigrams(b)
    if not x or not y:
        return False
    return len(x & y) / len(x | y) >= threshold


def _entity_map(conn, card_ids: list[str]) -> dict[str, dict[str, set[str]]]:
    """按卡片取实体集合：`{"all": {...}, "non_place": {...}}`。

    实体来自 `card_entities`（建卡时写入），不需要再抽一遍。`non_place` 单独留一份，
    因为**共享一个地点不等于同一件事**：「林岚谈到上海徐汇的雷达回波」与
    「周牧说起上海徐汇的库存周转」共享地点但主题无关，按地点配对就会造出假冲突。
    """
    out: dict[str, dict[str, set[str]]] = {}
    if not card_ids:
        return out
    marks = ",".join("?" for _ in card_ids)
    rows = conn.execute(
        f"SELECT ce.card_id, e.norm_name, e.kind"
        f"  FROM card_entities ce JOIN entities e ON e.id = ce.entity_id"
        f" WHERE ce.card_id IN ({marks})",
        tuple(card_ids)).fetchall()
    for row in rows:
        slot = out.setdefault(row["card_id"], {"all": set(), "non_place": set()})
        slot["all"].add(row["norm_name"])
        if row["kind"] != "place":
            slot["non_place"].add(row["norm_name"])
    return out


def _month_of(card: dict) -> str | None:
    """`event_time` 的 `YYYY-MM`；取不到返回 None。"""
    value = card.get("event_time") or ""
    return value[:7] if len(value) >= 7 else None


def pair_reason(a: dict, b: dict, *,
                entities: dict[str, dict[str, set[str]]] | None = None,
                threshold: float = TOPIC_SIMILARITY) -> str | None:
    """两张卡为什么算「同一主题」；不算则返回 None。

    判据分两路（P7.1 / P1，见 D-100）：

    1. **结构化优先**：两卡都有实体、有 event_time 时，以结构化判据为准，**不再看标题**：
       要求「共享实体里至少一个不是地点」且两者同月。同月冻结了「同一件事的两次记录」
       这个时间前提；跨月再谈同一主题通常是新一轮事情，不该互相裁决。
       注意这里是**替换**而不是叠加：两卡都有实体但没共享实体时判 False，不退回标题，
       否则「换成结构化判据」等于没换。
    2. **退回标题**：任一侧缺实体或缺 `event_time` 时，用原来的字符二元组 Jaccard。
       库里 48 张正本卡只有 18 张带实体（任务型卡都没有），不退回就等于让 30 张卡
       永久退出判定。

    返回字符串（`entity:气象数据@2026-10` / `title:0.62`）而不是 bool，是为了让
    「为什么把这两张判成同主题」这句话在审计里可读——判错了能直接指着说错在哪。
    """
    slot_a = (entities or {}).get(a.get("card_id")) or {}
    slot_b = (entities or {}).get(b.get("card_id")) or {}
    ents_a, ents_b = slot_a.get("all") or set(), slot_b.get("all") or set()
    month_a, month_b = _month_of(a), _month_of(b)

    if ents_a and ents_b and month_a and month_b:
        # 只有地点重合不算：那说明它们发生在同一个地方，不说明在说同一件事。
        shared = ents_a & ents_b & (slot_a.get("non_place") or set())
        if shared and month_a == month_b:
            return f"entity:{'/'.join(sorted(shared))}@{month_a}"
        return None

    ta, tb = a.get("title", ""), b.get("title", "")
    x, y = _bigrams(ta), _bigrams(tb)
    if not x or not y:
        return None
    score = len(x & y) / len(x | y)
    return f"title:{score:.2f}" if score >= threshold else None


def same_topic_cards(a: dict, b: dict, *,
                     entities: dict[str, dict[str, set[str]]] | None = None,
                     threshold: float = TOPIC_SIMILARITY) -> bool:
    """两张卡片是否在说同一件事。`True`/`False` 包装，判据见 `pair_reason`。"""
    return pair_reason(a, b, entities=entities, threshold=threshold) is not None


def _pair_key(*card_ids: str) -> str:
    """一对卡片的稳定标识，用作去重键。

    不用内容 hash：内容里的数字稍有变化（同一对卡的余额被更正）就会变成一条新洞察，
    于是「同一件事」在库里堆成好几条。用卡对做键，重复生成直接命中 UNIQUE 被跳过。
    """
    joined = "|".join(sorted(card_ids))
    return "pair:" + hashlib.sha256(joined.encode()).hexdigest()[:12]


def _query_key(query: str) -> str:
    return "q:" + hashlib.sha256(query.strip().encode()).hexdigest()[:12]


@dataclass
class Insight:
    """一条待写入的洞察。字段与 `insights` 表一一对应。"""

    type: str
    claim_kind: str
    content: str
    evidence: list[dict]
    confidence: float
    rule: str
    topic_key: str
    sensitivity: str = LOCAL_ONLY
    id: str = field(default_factory=_new_id)
    # 「为什么判成同主题」的判据串（`entity:气象数据@2026-10` / `title:0.62`）。
    # 只进审计、不进内容：内容里的字要能顺着证据复核，判据串是给人看的口径。
    pair_reason: str = ""

    def as_row(self) -> dict:
        return {
            "id": self.id,
            "type": self.type,
            "claim_kind": self.claim_kind,
            "content": self.content,
            "evidence_json": json.dumps(self.evidence, ensure_ascii=False),
            "confidence": round(float(self.confidence), 3),
            "rule": self.rule,
            "topic_key": self.topic_key,
            "sensitivity": self.sensitivity,
        }


# ---------------------------------------------------------------- 一致性校验


class InsightInconsistencyError(Exception):
    """`content` 里出现了证据支撑不了的数字。

    单独一个异常类型，是为了让上层能区分「这条洞察错了」与「生成过程崩了」：
    前者应当拒绝落库并留审计，后者是故障。
    """

    def __init__(self, message: str, *, rule: str = "", numbers: list[float] | None = None):
        super().__init__(message)
        self.rule = rule
        self.numbers = numbers or []


# 校验豁免：`cloud_blind_spot` 的数字是「检索命中了几张」，不是对卡片字段的断言。
# 它天然没有对应的 meta，`content` 里还会引用用户 query 原文（query 里也可能有数字，
# 例如「2025 年的预算」）—— 那不是被断言的事实，是用户的输入。
# 豁免是**白名单制**：新增规则默认纳入校验，要豁免必须在这里显式登记理由。
CONSISTENCY_EXEMPT_RULES = {"cloud_blind_spot", "capability_gap_repeat"}
# `capability_gap_repeat` 豁免的理由与上一条同类：它引用的「意图」是用户当初的原话，
# 原话里的数字（例如「2026 年的方案」）属于用户输入，不是对任何卡片字段的断言。
# 该规则唯一的断言是「出现了 N 次」，N 已写进 evidence 的 value。

# 引号内是引用（卡片标题、用户 query），不是断言。先把它们剥掉再提数字，
# 否则标题里的「2025 年推广预算复盘」会把年份当成一个需要被证据支撑的数字。
_QUOTED_RE = re.compile(r"「[^」]*」|『[^』]*』|“[^”]*”|\"[^\"]*\"")

_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")

# content 里的金额一律按 `.0f` 格式化，与 meta 里的原值允许半个单位的舍入差。
_NUMBER_TOLERANCE = 0.5 + 1e-9


def numbers_in_content(content: str) -> list[float]:
    """取 `content` 里所有数字（剥掉引号内的引用文本后）。"""
    plain = _QUOTED_RE.sub(" ", content or "")
    out: list[float] = []
    for m in _NUMBER_RE.finditer(plain):
        try:
            out.append(float(m.group()))
        except ValueError:
            continue
    return out


def _collect_numbers(value, out: set[float]) -> None:
    """把 evidence 里出现的数值摊平。`bool` 要挡掉（它是 int 的子类）。"""
    if isinstance(value, bool):
        return
    if isinstance(value, (int, float)):
        out.add(float(value))
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_numbers(item, out)
    elif isinstance(value, str):
        # 提取器写进 meta 的值一定是数字，但历史数据/人工写入可能是 "9000"。
        # 只接受**整串就是数字**的字符串，避免把 "2026-01-02" 这种拆成一堆数。
        try:
            out.add(float(value))
        except ValueError:
            return


def _meta_numbers(card_metas: dict[str, dict], card_ids: list[str]) -> set[float]:
    out: set[float] = set()
    for cid in card_ids:
        meta = card_metas.get(cid) or {}
        for value in meta.values():
            _collect_numbers(value, out)
    return out


def validate_insight_consistency(content: str, evidence: list[dict] | None, *,
                                 card_metas: dict[str, dict] | None = None,
                                 conn=None, rule: str = "") -> None:
    """`content` 里的每个数字都必须能在证据里找到，否则抛 `InsightInconsistencyError`。

    允许的来源有两处：evidence 里直接写的值，以及 evidence 指向的卡片的 `meta`
    全部数值。后者是必需的——`content` 里的「花费 9000」通常来自 meta 而不是
    evidence 的 `value` 字段（evidence 只存 `spent/planned` 这种字段名与副本）。

    没有数字的 `content`（纯定性描述，「这处记录已经超支」）直接通过：
    这条规则管的是**数字保真**，不是「必须给数字」。
    """
    numbers = numbers_in_content(content)
    if not numbers:
        return

    allowed: set[float] = set()
    card_ids: list[str] = []
    for ev in evidence or []:
        for key, value in ev.items():
            if key == "card_id" and isinstance(value, str):
                card_ids.append(value)
            elif key in ("value", "numbers"):
                _collect_numbers(value, allowed)
    if card_metas:
        allowed |= _meta_numbers(card_metas, card_ids)
    if conn is not None and card_ids:
        allowed |= _meta_numbers_from_db(conn, card_ids)

    missing = [n for n in numbers
               if not any(abs(n - a) <= _NUMBER_TOLERANCE for a in allowed)]
    if missing:
        raise InsightInconsistencyError(
            f"洞察内容里的数字没有证据支撑：{sorted(set(missing))}；"
            f"可用数值 {sorted(allowed) or '（空）'}；规则 {rule or '-'}",
            rule=rule,
            numbers=sorted(set(missing)),
        )


def _meta_numbers_from_db(conn, card_ids: list[str]) -> set[float]:
    """从库里读这些卡的 `meta_json`。库是权威来源：调用方传进来的 cards 可能被裁剪过。"""
    if not card_ids:
        return set()
    marks = ",".join("?" for _ in card_ids)
    rows = conn.execute(
        f"SELECT meta_json FROM cards WHERE id IN ({marks})", tuple(card_ids)).fetchall()
    out: set[float] = set()
    for row in rows:
        if not row["meta_json"]:
            continue
        try:
            meta = json.loads(row["meta_json"])
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(meta, dict):
            for value in meta.values():
                _collect_numbers(value, out)
    return out


# ---------------------------------------------------------------- 规则


def _balance_conflicts(cards: list[dict], entities=None) -> list[Insight]:
    """规则一：同主题两张 api_ok 卡的预算差额一正一负。

    只认**原文写明的**差额：`meta.budget_delta_from` 存在表示这个差额是从
    `spent`/`planned` 算出来的（P6.5 的提取器会给这种卡打标记）。用派生值产出
    `claim_kind=fact` 的洞察，等于把「我算的」说成「记录里写的」，与 fact/inference
    分离直接冲突；派生口径本来就已经由规则二覆盖。
    """
    pool = [c for c in cards
            if c.get("sensitivity") == API_OK
            and _num(c, "budget_delta") is not None
            and not (c.get("meta") or {}).get("budget_delta_from")]
    out: list[Insight] = []
    for i, a in enumerate(pool):
        for b in pool[i + 1:]:
            va, vb = _num(a, "budget_delta"), _num(b, "budget_delta")
            # 同号（含 0 与正、0 与负）不算相反：0 表示刚好用完，不是「超支」。
            if va * vb >= 0:
                continue
            reason = pair_reason(a, b, entities=entities)
            if reason is None:
                continue
            out.append(Insight(
                type="risk",
                claim_kind="fact",       # 两个差额都是卡片里的原值，可直接核对
                rule="budget_balance_conflict",
                topic_key=_pair_key(a["card_id"], b["card_id"]),
                pair_reason=reason,
                confidence=0.75,
                sensitivity=max_sensitivity([a.get("sensitivity"), b.get("sensitivity")]),
                content=(f"两处记录对同一主题的预算给出相反结论：「{a.get('title')}」记差额 "
                         f"{va:+.0f}，「{b.get('title')}」记 {vb:+.0f}。"
                         "一正一负意味着其中一处认为尚有余额、另一处认为已经超支。"),
                evidence=[
                    {"kind": "card", "card_id": a["card_id"], "field": "budget_delta", "value": va},
                    {"kind": "card", "card_id": b["card_id"], "field": "budget_delta", "value": vb},
                ],
            ))
    return out


def _overrun_of(card: dict) -> bool | None:
    """该卡声称「已超支」还是「未超支」。字段不全返回 None（不参与判定）。"""
    spent, planned = _num(card, "spent"), _num(card, "planned")
    if spent is None or planned is None or planned <= 0:
        return None
    return spent > planned


def _execution_conflicts(cards: list[dict], entities=None) -> list[Insight]:
    """规则二：同主题两张卡由 spent/planned 算出的「是否超支」相反。"""
    pool = [c for c in cards if _overrun_of(c) is not None]
    out: list[Insight] = []
    for i, a in enumerate(pool):
        for b in pool[i + 1:]:
            oa, ob = _overrun_of(a), _overrun_of(b)
            if oa == ob:
                continue
            reason = pair_reason(a, b, entities=entities)
            if reason is None:
                continue
            out.append(Insight(
                type="risk",
                claim_kind="inference",  # 「是否超支」是算出来的，不是卡片上写着的一句话
                rule="budget_execution_conflict",
                topic_key=_pair_key(a["card_id"], b["card_id"]),
                pair_reason=reason,
                confidence=0.65,
                sensitivity=max_sensitivity([a.get("sensitivity"), b.get("sensitivity")]),
                content=(f"同一主题两处记录的口径对不上：「{a.get('title')}」"
                         f"花费 {_num(a, 'spent'):.0f} / 计划 {_num(a, 'planned'):.0f}"
                         f"（{'已超支' if oa else '未超支'}），「{b.get('title')}」"
                         f"花费 {_num(b, 'spent'):.0f} / 计划 {_num(b, 'planned'):.0f}"
                         f"（{'已超支' if ob else '未超支'}）。"),
                evidence=[
                    {"kind": "card", "card_id": a["card_id"], "field": "spent/planned",
                     "value": [_num(a, "spent"), _num(a, "planned")]},
                    {"kind": "card", "card_id": b["card_id"], "field": "spent/planned",
                     "value": [_num(b, "spent"), _num(b, "planned")]},
                ],
            ))
    return out


def _blind_spot(cards: list[dict], query: str | None) -> Insight | None:
    """规则三：相关记忆全是 local_only —— 云视角下等于什么都没有。

    证据只给 card_id 与敏感级，**不给标题**：这条洞察经常要被推送到云会话里
    （它讲的正是「云看不见这些」），带上标题等于把 local_only 的内容送出去。
    """
    if not query:
        return None
    local = [c for c in cards if c.get("sensitivity") != API_OK]
    cloud_ok = [c for c in cards if c.get("sensitivity") == API_OK]
    if not local or cloud_ok:
        return None
    return Insight(
        type="observation",
        claim_kind="inference",
        rule="cloud_blind_spot",
        topic_key=_query_key(query),
        confidence=0.6,
        sensitivity=LOCAL_ONLY,
        content=(f"关于「{query}」检索到的 {len(local)} 张相关记忆全部是本机可见"
                 "（local_only）；云视角下这些内容一条也不可见，云端答复因此缺少依据。"),
        evidence=[{"kind": "card", "card_id": c["card_id"], "sensitivity": c.get("sensitivity")}
                  for c in local],
    )


def _derivation_map(conn, card_ids: list[str]) -> dict[str, tuple[str | None, str | None]]:
    """{card_id: (parent_id, source_event_id)}。

    用来排除「同一件事的两次落库」，判据与 `edges._derived_pair_rows` 同源：
    详情卡（`parent_id`）与从事件卡派生的任务卡（`meta.source_event_id`）。

    这一步不能省。实测当前库标题相似度最高的两对是 0.943 / 0.936，**四对里两对
    全是 meeting ↔ 它自己的任务卡**（标题只差一个「任务：」前缀）。不排除的话，
    这条规则一上线就先报两条假重复，而假重复的害处是让人开始不信所有洞察。
    """
    out: dict[str, tuple[str | None, str | None]] = {}
    if not card_ids:
        return out
    marks = ",".join("?" for _ in card_ids)
    for row in conn.execute(
            f"SELECT id, parent_id, meta_json FROM cards WHERE id IN ({marks})",
            tuple(card_ids)).fetchall():
        try:
            meta = json.loads(row["meta_json"] or "{}")
        except (TypeError, ValueError):
            meta = {}
        out[row["id"]] = (row["parent_id"], meta.get("source_event_id"))
    return out


def _is_derived_pair(a_id: str, b_id: str,
                     deriv: dict[str, tuple[str | None, str | None]]) -> bool:
    pa, sa = deriv.get(a_id, (None, None))
    pb, sb = deriv.get(b_id, (None, None))
    return pa == b_id or pb == a_id or sa == b_id or sb == a_id


def _duplicate_records(cards: list[dict], deriv) -> list[Insight]:
    """规则四：两条记录看起来是同一件事的两次落库。

    **只用标题相似度，不用共享实体**。共享实体 + 同月只能说明「在同一段时间谈同一个
    话题」，那正是 `pair_reason` 给矛盾规则用的口径；把它拿来做重复判定，会把
    「同一个月的两次不同会议」报成重复。重复是措辞层面的判断，就用措辞判。

    阈值比 `TOPIC_SIMILARITY`（0.5）高：0.5 的意思是「同一主题」，0.6 才接近
    「同一句话的两种写法」。宁可漏一条重复，也不要让用户去核对两条本来就不同的事。

    排除两类对：
    - **派生对**（任务卡与它的事件卡）：标题只差「任务：」前缀，相似度 0.9 以上。
    - **数值互斥对**（`_disagree_on_numbers`）：同一金额字段给出不同的数，那是
      修订或矛盾，归两条预算规则管。实测踩过：`p6_conflicts` 那 4 张卡为了测矛盾
      而刻意写成标题高度相似（0.667 / 0.833）、数值相反，第一版规则把两对全抓了，
      于是每对卡多出一条「疑似重复」。

    代价是不报「同一件事记了两次但其中一次金额写错」这种混合情形。这种情形被
    矛盾规则接住（数值相反）或干脆漏过；相比让用户在一对卡上处理两条互相矛盾的
    提示，漏过是较轻的错。
    """
    pool = [c for c in cards if c.get("card_id") and c.get("title")]
    scored: list[tuple[float, dict, dict]] = []
    for i, a in enumerate(pool):
        for b in pool[i + 1:]:
            if _is_derived_pair(a["card_id"], b["card_id"], deriv):
                continue
            if _disagree_on_numbers(a, b):
                continue
            x, y = _bigrams(a["title"]), _bigrams(b["title"])
            if not x or not y:
                continue
            score = len(x & y) / len(x | y)
            if score >= DUPLICATE_SIMILARITY:
                scored.append((score, a, b))
    scored.sort(key=lambda item: item[0], reverse=True)

    out: list[Insight] = []
    for score, a, b in scored[:DUPLICATE_MAX_PER_SCAN]:
        out.append(Insight(
            type="observation",
            claim_kind="inference",   # 「看起来是同一件事」是判断，不是卡片上写着的
            rule="duplicate_record",
            topic_key=_pair_key(a["card_id"], b["card_id"]),
            confidence=0.6,
            sensitivity=max_sensitivity([a.get("sensitivity"), b.get("sensitivity")]),
            content=(f"「{a.get('title')}」与「{b.get('title')}」标题高度重合，"
                     "可能是同一件事被记了两次。若确实是同一件事，建议合并或留一条作正本；"
                     "若是两件不同的事，说明标题需要区分——否则以后检索会反复同时命中它们。"),
            evidence=[
                {"kind": "card", "card_id": a["card_id"], "field": "title", "value": a["title"]},
                {"kind": "card", "card_id": b["card_id"], "field": "title", "value": b["title"]},
                {"kind": "pair", "field": "title_bigram_jaccard", "value": round(score, 3)},
            ],
        ))
    return out


# ---------------------------------------------------------------- 规则五～八：工作台结构

# 任务标题里出现这些词，说明这条「任务」记的是一件已经做完的事，不是待办。
# 判据只能是措辞：`tasks.status` 曾长期全部停在 `pending_confirm`，从状态上分不出这个差别。
_DONE_MARKERS = ("完成", "通过", "已定", "定下", "上线", "生效", "已建", "已装", "已交付")

# 「还算在办」的状态。`done` / `cancelled` 一律不进统计 —— 一条做完的任务
# 不该继续算在逾期里，这正是第一版 `WHERE status <> 'cancelled'` 踩的坑：
# 状态纠正后逾期数从 19 掉到 5，但只要 done 还留在结果集里，报出来的仍是 19。
_ACTIVE_STATUSES = ("pending_confirm", "todo", "in_progress", "blocked")


def _task_facts(conn) -> dict:
    """工作台结构的聚合事实。只算结构化字段与措辞，不推断语义。

    前四条规则比对的是**卡片之间**的矛盾，至少要有两张卡才可能触发；这几条看的是
    **工作台本身**有没有在流转，一张卡都不需要。任务表不在检索池里，这正是旧规则
    在「项目推进到哪了」「有什么风险」这类问题上一条都扫不出来的原因。
    """
    marks = ",".join("?" for _ in _ACTIVE_STATUSES)
    rows = conn.execute(
        f"SELECT id, title, status, due_time FROM tasks WHERE status IN ({marks})",
        _ACTIVE_STATUSES,
    ).fetchall()
    today_d = datetime.now().astimezone().date()
    today = today_d.isoformat()
    pending = [r for r in rows if r["status"] == "pending_confirm"]
    done_marked = [r for r in pending
                   if any(m in (r["title"] or "") for m in _DONE_MARKERS)]

    by_day: dict[str, int] = {}
    overdue = 0
    for r in rows:
        resolved = duetime.resolve(r["due_time"], now=today_d)
        if not resolved or resolved["date"] >= today:
            continue
        overdue += 1
        by_day[resolved["date"]] = by_day.get(resolved["date"], 0) + 1
    peak_day, peak_n = (max(by_day.items(), key=lambda kv: kv[1]) if by_day else ("", 0))

    return {"today": today, "total": len(rows), "pending_confirm": len(pending),
            "done_marked": len(done_marked), "overdue": overdue,
            "peak_day": peak_day, "peak_day_n": peak_n}


def _task_pipeline_stalled(facts: dict) -> list[Insight]:
    """规则五：所有任务都停在待确认，没有一条进入待办或进行中。

    阈值取 8 条起、占比 0.8：样本太小时「全都在待确认」可能只是刚建库，报出来是噪音，
    而噪音的代价是让人开始不信所有洞察。这两个数是判据不是配置，改它要同时改这段注释。
    """
    total, pending = facts["total"], facts["pending_confirm"]
    if total < 8 or pending / total < 0.8:
        return []
    return [Insight(
        type="risk",
        claim_kind="inference",
        rule="task_pipeline_stalled",
        # 状态签名做去重键：数字没变就不重复生成，变了就是一条新洞察。
        # 不用日期 —— 日期会让同一条昨天的状态每天再报一次。
        topic_key=f"global:task_pipeline:{total}:{pending}",
        confidence=0.85,
        content=(f"{total} 条任务里有 {pending} 条停在「待确认」，没有一条进入待办或进行中。"
                 "任务系统只进不出，记下来就等于做完了。这不是执行慢，是状态从来没有被推进过。"),
        evidence=[{"kind": "aggregate", "field": "tasks_not_cancelled", "value": total},
                  {"kind": "aggregate", "field": "tasks_pending_confirm", "value": pending}],
    )]


def _task_log_not_todo(facts: dict) -> list[Insight]:
    """规则六：待确认任务里，标题本身就写着「已完成」的占了一大块。

    这是任务表被当成进展流水账用的直接证据：条目记的不是「要做」，是「做过」。
    后果是逾期判断整体失真 —— 它提醒的不是欠账，是已经做完的事。
    """
    pending, marked = facts["pending_confirm"], facts["done_marked"]
    if marked < 3 or pending < 5 or marked / pending < 0.2:
        return []
    return [Insight(
        type="risk",
        claim_kind="inference",
        rule="task_log_not_todo",
        topic_key=f"global:task_log:{pending}:{marked}",
        confidence=0.7,
        content=(f"{pending} 条待确认里，有 {marked} 条标题本身就写着已完成"
                 "（完成、通过、上线、生效、定下）。任务表被当成进展流水账在用，"
                 "逾期提醒因此失真：它提醒的不是欠账，是已经做完的事。"),
        evidence=[{"kind": "aggregate", "field": "tasks_pending_confirm", "value": pending},
                  {"kind": "aggregate", "field": "titles_marked_done", "value": marked}],
    )]


def _overdue_cluster(facts: dict) -> list[Insight]:
    """规则七：逾期任务集中压在同一天到期。

    单看「有 N 条逾期」只能得到一个数字；看它们压在几天上，才能分出
    「排期没排开」与「一批决定写下来之后没人回头」。后者才是要处理的问题。
    """
    overdue, peak_n = facts["overdue"], facts["peak_day_n"]
    if overdue < 5 or peak_n < 3 or peak_n / overdue < 0.4:
        return []
    return [Insight(
        type="risk",
        claim_kind="inference",
        rule="overdue_cluster",
        topic_key=f"time:overdue_peak:{facts['peak_day']}:{overdue}",
        confidence=0.75,
        content=(f"有 {overdue} 条任务已过到期日仍未完成，其中 {peak_n} 条压在同一天到期。"
                 "集中爆发通常不是排期失误，而是一批决定在同一时间被写下来、之后没人再回头处理。"),
        evidence=[{"kind": "aggregate", "field": "overdue_open_tasks", "value": overdue},
                  {"kind": "aggregate", "field": "overdue_on_peak_day", "value": peak_n},
                  {"kind": "aggregate", "field": "peak_day", "value": facts["peak_day"]}],
    )]


def _capability_gap_repeat(conn) -> list[Insight]:
    """规则八：同一诉求反复出现，注册表里始终没有能力承接。

    这条是「要不要长一个新能力」的入口：缺口次数是唯一能证明「这不是偶发」的量。
    只出 `advice`，不自行提议 —— 提议必须由人显式触发（`POST /gaps/{id}/propose`），
    代码里没有任何一条路径会在生成洞察时顺手把能力建出来。
    """
    try:
        rows = conn.execute(
            "SELECT id, intent, occurrences FROM capability_gaps WHERE status = 'open'"
            " ORDER BY occurrences DESC, last_seen DESC LIMIT 3").fetchall()
    except Exception:
        return []
    out: list[Insight] = []
    for r in rows:
        n = int(r["occurrences"])
        if n < 2:
            continue
        intent = (r["intent"] or "")[:40]
        out.append(Insight(
            type="advice",
            claim_kind="inference",
            rule="capability_gap_repeat",
            topic_key=f"gap:{r['id']}",
            confidence=0.7,
            content=(f"「{intent}」这类诉求已经出现 {n} 次，注册表里没有能力承接。"
                     "若这不是一次性需求，值得决定是新增一个工位，还是把它并进现有能力的关键词。"),
            evidence=[{"kind": "capability_gap", "field": "gap_id", "value": r["id"]},
                      {"kind": "capability_gap", "field": "intent", "value": intent},
                      {"kind": "capability_gap", "field": "occurrences", "value": n}],
        ))
    return out


def _error_pattern_repeat(conn) -> list[Insight]:
    """规则九：同一类错出现第二次以上。

    这是错题本唯一值得报警的信号。第一次记下来只需要归档；第二次说明上一次加的
    措施**已经被现实证伪**，此时重复同类措施（再加一条注释、再提醒自己一次）是可
    预期的无效劳动。所以这里只出 `advice`，且措辞指向「换机制」而不是「更小心」。

    只出**一条**汇总洞察，不按模式各出一条：三类错各出三条，读起来像三个独立问题，
    实际是同一个结论「我的拦截在退化」。汇总之后 topic_key 带上总数，总数变化才重报。
    """
    try:
        rows = conn.execute(
            "SELECT pattern_key, label, cards, recurrences, occurrences"
            " FROM v_error_pattern_stats WHERE occurrences >= 2"
            " ORDER BY occurrences DESC, last_at DESC LIMIT 5").fetchall()
    except Exception:
        return []
    if not rows:
        return []
    parts = [f"{(r['label'] or r['pattern_key'])[:14]} {int(r['occurrences'])} 次" for r in rows]
    total = sum(int(r["occurrences"]) for r in rows)
    evidence = [{"kind": "error_pattern", "field": "repeated_pattern_count", "value": len(rows)},
                {"kind": "error_pattern", "field": "occurrences_sum", "value": total}]
    evidence += [{"kind": "error_pattern", "field": r["pattern_key"],
                  "value": int(r["occurrences"])} for r in rows]
    return [Insight(
        type="advice",
        claim_kind="inference",
        rule="error_pattern_repeat",
        topic_key=f"error:repeat:{len(rows)}:{total}",
        confidence=0.8,
        content=(f"共 {len(rows)} 类错已经出现两次以上：" + "、".join(parts) + "。"
                 "同一类错第二次出现，等于上一轮的措施被现实证伪；"
                 "再写一条文字规矩通常也不会生效，该换成机械校验，或交给能驳回我的人来判。"),
        evidence=evidence,
    )]


def _error_guard_debt(conn) -> list[Insight]:
    """规则十：错题本在变长，但拦截没变强。

    只记不拦的错题本会退化成日记：写完心里舒服，行为不变。判据取「6 条以上且七成
    以上只有文字规矩」——条数太少时可能只是刚开始记，比例不满七成时说明至少有几条
    真的装上了闸，不值得报。
    """
    try:
        rows = conn.execute(
            "SELECT COUNT(*) AS total,"
            " SUM(CASE WHEN status IN ('open','text_only') THEN 1 ELSE 0 END) AS unguarded"
            " FROM error_cards").fetchone()
    except Exception:
        return []
    total = int(rows["total"] or 0)
    unguarded = int(rows["unguarded"] or 0)
    if total < 6 or unguarded / total < 0.7:
        return []
    return [Insight(
        type="risk",
        claim_kind="inference",
        rule="error_guard_debt",
        topic_key=f"error:guard_debt:{total}:{unguarded}",
        confidence=0.75,
        content=(f"错题本 {total} 条里，{unguarded} 条只有文字规矩，没有一条能真正拦得住。"
                 "记下来不等于不会再犯；这个比例长期不动，说明加的是态度，不是机制。"),
        evidence=[{"kind": "error_book", "field": "total_cards", "value": total},
                  {"kind": "error_book", "field": "unguarded_cards", "value": unguarded}],
    )]


# ---------------------------------------------------------------- 规则十一～十三：导师线（面向用户）
#
# 上面十条回答的是「系统里有没有矛盾/欠账」，主语是记忆库和我自己。这三条的主语是
# **用户**：他的项目还动不动、他的活什么时候到期、他哪一摊子事已经不记了。
#
# 两条共同的实现约束（D-180 记了理由）：
# 1. **全部直扫表**（cards / tasks），不走 `search()`、不走图扩展。检索会把 archived
#    卡端进结果（P0-1 未修），而这三条的证据一旦出现归档卡，洞察本身就成了污染源。
# 2. **不进 CONSISTENCY_EXEMPT_RULES**。每条 content 里的数字都在 evidence 里有一份，
#    数字对不上就拒绝落库——这是这三条唯一的防编造手段。

# 域（§五）：`domain` 是字段不是卡种，五个取值里只有 life/work/learn 属于「用户自己的生活」。
# ops（系统运维）与 global（跨域通用）不参与盲区判断：那是系统自己的记录，不是人的生活。
# 两张表分工明确：`_DOMAIN_CODES` 把库里的值（可能是英文码，也可能是历史手写的中文）
# 统一成规范码；`_DOMAIN_CN` 只管显示。合成一张双向表会出过一次错 —— 按英文码查回来
# 拿到的是中文标签，计数与会话键对不上，规则永远静默。
#
# 2026-11-17 起 `_DOMAIN_CODES` 直接引用 `schema.DOMAIN_ALIASES`，不再各写一份：
# 那天查出一条 `domain=personal` 的卡，是写卡时手填的，这张表认不出、规则当它不存在。
# 两份映射的必然结局就是写入方造出一个下游读不懂的值，而没人报错。
_DOMAIN_CODES = DOMAIN_ALIASES
_DOMAIN_CN = {"life": "生活", "work": "工作", "learn": "学习"}
_DOMAIN_ORDER = ("life", "work", "learn")

_TASK_STATUS_CN = {"todo": "待办", "in_progress": "进行中", "blocked": "阻塞"}


def _parse_ts(text: str | None) -> datetime | None:
    """ISO 时间串 → 带时区的 datetime。解析不出返回 None（按「不知道」跳过，不猜）。"""
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone()
    except ValueError:
        return None


def _card_subject(row) -> str:
    """状态卡的「主体」：优先 subject_key（结构化），退回 meta.subject，再退回标题。

    主体是去重键，不是文案：同一个主体的两张状态卡（理论上 409 已挡住，历史上可能有）
    必须归成一条，否则用户会收到两条说的是同一件事的提醒。
    """
    if row["subject_key"]:
        return row["subject_key"].strip()
    try:
        meta = json.loads(row["meta_json"] or "{}")
    except (json.JSONDecodeError, TypeError):
        meta = {}
    subject = (meta.get("subject") or "").strip() if isinstance(meta, dict) else ""
    return subject or (row["title"] or row["id"]).strip()


def _activity_probe(meta_json, card_updated, *, now: datetime):
    """状态卡自带的活动探针：探针文件的 mtime 比卡新，就说明「事在动、卡没跟上」。

    为什么需要这一层：规则十一只能看见卡没更新，看不见事有没有动，所以措辞只能
    把「推进中/已完成/搁置」三种可能全摆出来让用户选。这条在实战中失灵过 ——
    同一批「已经 3 天没有更新」里，有些状态卡背后的事每天都在动、审计日志逐日有
    记录，事一点没停，只是没人去改那几张卡。
    问「是停了还是完成了」不仅没用，还会让人以为盘挂了。

    做法：卡片 meta_json 里可选写 `activity_probe`（一个文件路径，通常是账本/审计
    日志）。有它就 stat 一下 mtime，mtime 严格晚于卡片 updated_at 才算「在动」。
    没写、文件不存在、mtime 比卡旧，都算「探不到」，退回原来的三种可能措辞 ——
    探不到就不许说「事在动」，这是这条规则不能越过的边界。
    """
    try:
        meta = json.loads(meta_json or "{}")
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(meta, dict):
        return None
    probe = str(meta.get("activity_probe") or "").strip()
    if not probe:
        return None
    try:
        stamp = os.path.getmtime(probe)
    except OSError:
        return None
    moved = datetime.fromtimestamp(stamp, tz=now.tzinfo)
    if moved <= card_updated:
        return None
    return {"path": probe, "moved_at": moved}


def _last_nudged_at(conn, topic_key: str):
    """同一主体上一次被提醒是什么时候（只读 insights 表，不猜）。"""
    row = conn.execute(
        "SELECT created_at FROM insights WHERE topic_key = ?"
        " ORDER BY created_at DESC LIMIT 1",
        (topic_key,),
    ).fetchone()
    return _parse_ts(row["created_at"]) if row else None


def _status_stale_nudge(conn, *, now: datetime | None = None) -> list[Insight]:
    """规则十一：活跃状态卡超过 `PMA_STALE_STATUS_DAYS` 没更新。

    为什么盯这块：状态卡是「这件事现在到哪了」的唯一出口，一旦停更，检索命中的就是
    过期现状 —— AGENTS.md 里那句「拿一张过期状态卡当现状回答，比答不确定更糟」。

    2026-11-17 起改三处（D-241），都是当天复盘的实测结论：

    1. **先探活动，再问三种可能**。卡上挂了 `activity_probe` 且探针文件比卡新的，
       措辞改成「卡没跟上，事在动」，不再问「是不是停了」——问错的问题比不问更糟。
    2. **单轮上限 `stale_nudge_limit`**，无探针的排前面（那是真不知道的事），
       同类按停滞天数降序。11-16 一天 9 条平铺把面板占满，人看一眼就滑过去了。
    3. **同主体冷却 `stale_nudge_cooldown_days`**。卡没更新这件事不会因为被提醒一次
       就改变，没有冷却期等于每轮重报同一条。

    去重键只带主体、不带天数：带天数就等于每天报一次同一条提醒，那是噪音，
    不是提醒。主体状态真的变了（更新了卡），就不再满足 stale 条件，自然消失。
    """
    now = now or datetime.now().astimezone()
    rows = conn.execute(
        "SELECT id, title, updated_at, sensitivity, subject_key, meta_json"
        "  FROM cards"
        " WHERE event_type = 'status' AND state = 'active' AND kind = 'event_index'"
    ).fetchall()

    threshold = CONFIG.stale_status_days
    cooldown = CONFIG.stale_nudge_cooldown_days
    picked: dict[str, dict] = {}
    for row in rows:
        updated = _parse_ts(row["updated_at"])
        if updated is None:
            continue
        days = (now - updated).total_seconds() / 86400
        if days <= threshold:
            continue
        subject = _card_subject(row)
        slot = {"card_id": row["id"], "subject": subject, "days": int(days),
                "sensitivity": row["sensitivity"],
                "probe": _activity_probe(row["meta_json"], updated, now=now)}
        prev = picked.get(subject)
        # 同一主体多张卡时取最久没动的那张：它才是「停更」这件事的代表。
        if prev is None or slot["days"] > prev["days"]:
            picked[subject] = slot

    out: list[Insight] = []
    for slot in picked.values():
        topic_key = f"status:stale:{slot['subject']}"
        last = _last_nudged_at(conn, topic_key)
        if last is not None and (now - last) < timedelta(days=cooldown):
            continue          # 冷却期内，不重报同一个主体
        probe = slot["probe"]
        if probe:
            # 内容里只留「停更天数」这一个数字：一致性校验要求 content 的每个数字
            # 都能在证据里找到，写时间点会把 11-17 07:20 拆成四个无凭据的数字。
            content = (f"「{slot['subject']}」的状态卡停在 {slot['days']} 天前，"
                       "但探针显示这件事最近仍在更新 —— 是卡没跟上，不是事停了。"
                       "要补的是这张卡。")
            evidence = [
                {"kind": "status_card", "card_id": slot["card_id"],
                 "field": "days_since_update", "value": slot["days"]},
                {"kind": "status_card", "card_id": slot["card_id"],
                 "field": "subject", "value": slot["subject"]},
                {"kind": "file_probe", "path": probe["path"],
                 "value": probe["moved_at"].isoformat(timespec="seconds")},
                {"kind": "aggregate", "field": "stale_threshold_days", "value": threshold},
            ]
        else:
            content = (f"「{slot['subject']}」已经 {slot['days']} 天没有更新，"
                       "是还在推进、已完成、还是搁置了？")
            evidence = [
                {"kind": "status_card", "card_id": slot["card_id"],
                 "field": "days_since_update", "value": slot["days"]},
                {"kind": "status_card", "card_id": slot["card_id"],
                 "field": "subject", "value": slot["subject"]},
                {"kind": "aggregate", "field": "stale_threshold_days", "value": threshold},
            ]
        out.append(Insight(
            type="advice",
            claim_kind="inference",
            rule="status_stale_nudge",
            topic_key=topic_key,
            # 探到活动的是「卡该补」，比「不知道事停没停」轻一档，置信度低一点，
            # 排序时也靠后 —— 它不该抢真异常的位置。
            confidence=0.55 if probe else 0.7,
            sensitivity=max_sensitivity([slot["sensitivity"]]),
            content=content,
            evidence=evidence,
        ))

    # 排序：真不知道事停没停的排前面，同类按停滞天数降序。
    out.sort(key=lambda i: (any(e["kind"] == "file_probe" for e in i.evidence),
                            -next(e["value"] for e in i.evidence
                                  if e["field"] == "days_since_update")))
    limit = max(1, CONFIG.stale_nudge_limit)
    if limit < 2:
        return out[:limit]
    # 上限按两类分名额：只让无探针的占满，「卡没跟上」那一类就永远轮不到 ——
    # 而它恰恰是最容易动手的一条（去把卡补上就行）。所以给有探针的留一条位置。
    blind = [i for i in out if not any(e["kind"] == "file_probe" for e in i.evidence)]
    behind = [i for i in out if any(e["kind"] == "file_probe" for e in i.evidence)]
    quota_behind = max(1, limit // 3)
    picked = blind[: limit - quota_behind] + behind[:quota_behind]
    if len(picked) < limit:
        # 某一类不够时名额不能浪费：按原排序把剩下的补满。
        taken = {id(i) for i in picked}
        picked += [i for i in out if id(i) not in taken][: limit - len(picked)]
        picked.sort(key=lambda i: any(e["kind"] == "file_probe" for e in i.evidence))
    return picked


def _commitment_due_soon(conn, *, now: datetime | None = None) -> list[Insight]:
    """规则十二：在办任务 48 小时内到期（展示层）。

    与 `proactivity.commitment_due` 的分工（D-180，陷阱 1）：那条是**推送层**——
    L3 才发，是通道；这条是**展示层**——只进 digest 与洞察页签，用户主动看才看到。
    两者共用同一个 `duetime.resolve`（同一句「周五」不能在两处得出两个日期），
    但一个是「到点喊你」，一个是「你翻的时候它在」，不构成重复提醒。

    只算还没到期的（`days_left >= 0`）：已经逾期的是 `overdue_cluster` 的地盘，
    两处都报会让「逾期」这件事看起来有两个不同的数。解析不出的（「越快越好」）
    一律跳过 —— 与 duetime 的第三条自我约束一致，不猜时间。
    """
    now = now or datetime.now().astimezone()
    today = now.date()
    marks = ",".join("?" for _ in ("todo", "in_progress", "blocked"))
    rows = conn.execute(
        f"SELECT id, title, status, due_time, sensitivity FROM tasks"
        f" WHERE status IN ({marks})", ("todo", "in_progress", "blocked")).fetchall()

    out: list[Insight] = []
    for row in rows:
        resolved = duetime.resolve(row["due_time"], now=today)
        if not resolved:
            continue
        due = datetime.strptime(resolved["date"], "%Y-%m-%d").date()
        days_left = (due - today).days
        # 48 小时按日历日算 2 天：库里的 due_time 多是「周五」「月底」这种日精度说法，
        # 拿小时去卡 48 会把「后天到期」算成 49 小时而漏掉，那是精度假装成精度。
        if days_left < 0 or days_left > 2:
            continue
        status_cn = _TASK_STATUS_CN.get(row["status"], row["status"])
        content = (f"「{row['title']}」就是今天到期，当前状态是{status_cn}。"
                   if days_left == 0 else
                   f"「{row['title']}」将在「{due.isoformat()}」到期"
                   f"（{days_left} 天后），当前状态是{status_cn}。")
        out.append(Insight(
            type="advice",
            claim_kind="fact",
            rule="commitment_due_soon",
            topic_key=f"task:due:{row['id']}",
            confidence=0.8,
            sensitivity=max_sensitivity([row["sensitivity"]]),
            content=content,
            evidence=[
                {"kind": "task", "field": "task_id", "value": row["id"]},
                {"kind": "task", "field": "due_date", "value": due.isoformat()},
                {"kind": "task", "field": "days_left", "value": days_left},
                {"kind": "task", "field": "status", "value": row["status"]},
            ],
        ))
    return out


def _domain_index(conn) -> dict[str, set[str]]:
    """{card_id: 域集合} —— 自身 + 一跳 belongs_to 两端。

    为什么要看子卡：任务挂在项目卡上，域写在子卡上。任务卡的 `card_id` 可能指向
    一张 `project` 事件卡 —— `meta.domain` 历史上没人写、现在也改不了
    （`409 not_updatable`）。真正的域在挂在它下面的节奏卡上（一条 `belongs_to`）。
    只看「任务卡片自身」的话，这条线永远解析不出域，判据改了等于没改。
    """
    meta_of: dict[str, str | None] = {}
    for card_id, meta_json in conn.execute("SELECT id, meta_json FROM cards"):
        try:
            meta = json.loads(meta_json or "{}")
        except (json.JSONDecodeError, TypeError):
            meta = {}
        meta_of[card_id] = meta.get("domain") if isinstance(meta, dict) else None

    neighbours: dict[str, set[str]] = {}
    for from_id, to_id in conn.execute(
        "SELECT from_id, to_id FROM edges WHERE type = 'belongs_to'"
    ):
        neighbours.setdefault(from_id, set()).add(to_id)
        neighbours.setdefault(to_id, set()).add(from_id)

    out: dict[str, set[str]] = {}
    for card_id, raw in meta_of.items():
        domains: set[str] = set()
        for cid in (card_id, *neighbours.get(card_id, ())):
            code = _DOMAIN_CODES.get((meta_of.get(cid) or "").strip().lower())
            if code:
                domains.add(code)
        out[card_id] = domains
    return out


def _task_domain_activity(conn, cutoff: datetime) -> tuple[dict[str, int], dict[str, int]]:
    """近 7 天「任务在动」的域计数：(全部, 近 7 天)。

    「在动」只认三种信号，刻意**不含 `tasks.updated_at`**：改一个截止日期、
    补一句验收，都会把 updated_at 推新，可那只是改计划，不是往前走。
    拿它当推进，等于「把日历翻一页就当干了活」。
      - `task_events` 有状态流转（todo→in_progress→done 才有记录）
      - 任务本身是近 7 天新建的（这件事开始了）
      - `dispatch_reports` 有派单进展（有人交了东西）
    """
    domain_of = _domain_index(conn)

    moved: set[str] = set()
    for task_id, ts in conn.execute("SELECT task_id, created_at FROM task_events"):
        stamp = _parse_ts(ts)
        if stamp is not None and stamp >= cutoff:
            moved.add(task_id)
    for task_id, ts in conn.execute(
        "SELECT o.task_id, r.created_at FROM dispatch_reports r"
        " JOIN dispatch_orders o ON o.id = r.order_id"
    ):
        stamp = _parse_ts(ts)
        if stamp is not None and stamp >= cutoff:
            moved.add(task_id)

    all_time: dict[str, int] = {}
    recent: dict[str, int] = {}
    for task_id, card_id, created_at in conn.execute(
        "SELECT id, card_id, created_at FROM tasks"
    ):
        domains = domain_of.get(card_id or "", set())
        if not domains:
            continue
        for domain in domains:
            all_time[domain] = all_time.get(domain, 0) + 1
        created = _parse_ts(created_at)
        if task_id in moved or (created is not None and created >= cutoff):
            for domain in domains:
                recent[domain] = recent.get(domain, 0) + 1
    return all_time, recent


def _domain_blind_spot_weekly(conn, *, now: datetime | None = None) -> list[Insight]:
    """规则十三：过去 7 天某个用过的域一条记录都没有。

    判据分两步，缺一步都会报错东西：
    1. **只用「用过的域」**。库里从没出现过的域不报 —— 那不是盲区，是这个人不这么分类。
    2. **三个域全零不报**。全零说明这几天压根没记东西（或者换了工具），
       逐域报三条就变成指鼻子；真正值得说的是「某一摊停了，别的还在动」。

    只统计 `state` 不在 archived/superseded 的卡：归档是「收起来了」，不是「没记录」。
    去重键带 ISO 周：一周最多问一次，下周还空着就再问一次 —— 这是提醒，不是催债。
    """
    now = now or datetime.now().astimezone()
    cutoff = now - timedelta(days=7)
    rows = conn.execute(
        "SELECT meta_json, created_at FROM cards"
        " WHERE state NOT IN ('archived', 'superseded')"
    ).fetchall()

    # 两个来源分开数，绝不合成一个「近期活动数」（错题本 mis_93759a95a6cc 就是口径漂移）：
    # 卡片数是「记了几条」，任务数是「几件事在动」，两个数的含义不同，合成一个之后
    # 洞察里写「没有任何记录」而实际有任务在动，就是拿一个数冒充另一个数。
    card_all_time: dict[str, int] = {}
    card_recent: dict[str, int] = {}
    for row in rows:
        try:
            meta = json.loads(row["meta_json"] or "{}")
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(meta, dict):
            continue
        domain = _DOMAIN_CODES.get((meta.get("domain") or "").strip())
        if domain is None:
            continue
        card_all_time[domain] = card_all_time.get(domain, 0) + 1
        created = _parse_ts(row["created_at"])
        if created is not None and created >= cutoff:
            card_recent[domain] = card_recent.get(domain, 0) + 1

    # 任务也算「这个域在动」。原先只数新卡，于是「每天在练但不每天建卡」
    # 的事会被报成断档 —— 有些线就是这种：卡只在定节奏时建一次，之后每天的动作
    # 都落在任务与 task_events 上。只数卡，等于只有「记了」才算做过。
    task_all_time, task_recent = _task_domain_activity(conn, cutoff)

    def _total(*maps: dict[str, int]) -> dict[str, int]:
        out: dict[str, int] = {}
        for m in maps:
            for domain, n in m.items():
                out[domain] = out.get(domain, 0) + n
        return out

    all_time = _total(card_all_time, task_all_time)
    recent = _total(card_recent, task_recent)

    if sum(recent.values()) == 0:
        return []

    year, week, _ = now.isocalendar()
    out: list[Insight] = []
    for domain in _DOMAIN_ORDER:
        used = all_time.get(domain, 0)
        if used < 1 or recent.get(domain, 0) > 0:
            continue
        label = _DOMAIN_CN[domain]
        out.append(Insight(
            type="observation",
            claim_kind="inference",
            rule="domain_blind_spot_weekly",
            topic_key=f"domain:blind:{domain}:{year}-W{week:02d}",
            confidence=0.6,
            sensitivity=LOCAL_ONLY,
            content=(f"过去 7 天你在「{label}」方面既没有新记录，也没有任务在动。"
                     "是这一块真停着，还是做了没沉淀？"),
            evidence=[
                {"kind": "domain", "field": "domain", "value": domain},
                {"kind": "domain", "field": "cards_last_7d", "value": card_recent.get(domain, 0)},
                {"kind": "domain", "field": "cards_all_time", "value": card_all_time.get(domain, 0)},
                {"kind": "domain", "field": "tasks_last_7d", "value": task_recent.get(domain, 0)},
                {"kind": "domain", "field": "tasks_all_time", "value": task_all_time.get(domain, 0)},
                {"kind": "aggregate", "field": "window_days", "value": 7},
            ],
        ))
    return out


# ---------------------------------------------------------------- 读写
def _row_to_dict(row) -> dict:
    try:
        evidence = json.loads(row["evidence_json"])
    except (json.JSONDecodeError, TypeError):
        evidence = []
    return {
        "id": row["id"],
        "type": row["type"],
        "claim_kind": row["claim_kind"],
        "content": row["content"],
        "evidence": evidence,
        "evidence_count": len(evidence),
        "confidence": row["confidence"],
        "status": row["status"],
        "user_feedback": row["user_feedback"],
        "rule": row["rule"],
        "topic_key": row["topic_key"],
        "sensitivity": row["sensitivity"],
        # 迁移 014 之前建的行没有这一列（只读副本 / 旧测试夹具），缺就按「没转过」算。
        "rule_card_id": row["rule_card_id"] if "rule_card_id" in row.keys() else None,
        # converted = 这条自己按过；snapshot = 同一条规则的旧快照（迁移 015）。
        # 两种都要能分得出来，否则界面上「已转规则」会盖到没转过的行头上（D-197 补记三）。
        "rule_link": row["rule_link"] if "rule_link" in row.keys() else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def generate_insights(conn, *, query: str | None = None, cards: list[dict] | None = None,
                      embedder=None, actor: str = "agent",
                      exposure: str = "local") -> dict:
    """生成洞察并落库。返回本次新增的洞察与候选规模。

    `cards` 与 `query` 至少要给一组：
    - 给 `cards` 时直接用（测试与「已知这批卡」的场景）；
    - 只给 `query` 时走 `search()`（与 `/search`、`delegate` 同一条实现），
      检索**始终按本地视角**做 —— 本机服务本来就看得见全部记忆，
      而规则三要讲的正是「用户在另一个视角下缺什么」。若按调用方视角检索，
      云视角下 local_only 结果已被过滤干净，规则三永远没有证据可依。

    `exposure` 只作用于**返回体**，不作用于检索与落库：规则三经常要从云会话触发，
    它需要看见被云过滤掉的卡才能说「云看不见这些」；但这条洞察本身是
    `local_only`，不能顺着同一个响应发回云会话。落库照旧（库在本机），
    云视角下只是看不到它，数量记在 `withheld_local_only` 里。
    """
    if cards is None:
        if not query or embedder is None:
            raise ValueError("cards 与 query+embedder 至少要给一组")
        res = search(conn, embedder, {"query": query, "top_k": CONFIG.insight_retrieve_k},
                     actor="agent", exposure="local")
        cards = [normalize_card(item) for item in res.get("results", [])]
        # 检索层的三个数分开留：`candidates` 是候选池大小，`results` 是过阈值后的条数，
        # 而 `cards_considered` 才是真正进了规则判定的卡数。合成一个数之后，
        # 「生成了 0 条」到底是因为「没检索到」还是「检索到但没冲突」就分不出来了。
        retrieval = {"status": res.get("status"), "pool": res.get("candidates"),
                     "results": len(cards),
                     "filtered_local_only": res.get("filtered_local_only")}
    else:
        retrieval = None

    candidates: list[Insight] = []
    # 实体表按本次进入判定的卡批量取一次：逐对查库会把「配对」变成 N² 次往返。
    card_ids = [c["card_id"] for c in cards if c.get("card_id")]
    entities = _entity_map(conn, card_ids)
    deriv = _derivation_map(conn, card_ids)
    candidates.extend(_balance_conflicts(cards, entities))
    candidates.extend(_execution_conflicts(cards, entities))
    candidates.extend(_duplicate_records(cards, deriv))
    spot = _blind_spot(cards, query)
    if spot is not None:
        candidates.append(spot)

    # 工作台结构规则：不依赖检索结果，每次生成都看一遍任务表的整体状态。
    # 它们回答的是「事情有没有在流转」，与 query 无关；靠 topic_key 去重，
    # 状态没变就不会重复生成 —— 被 dismiss 过的也不会再回来。
    facts = _task_facts(conn)
    candidates.extend(_task_pipeline_stalled(facts))
    candidates.extend(_task_log_not_todo(facts))
    candidates.extend(_overdue_cluster(facts))
    candidates.extend(_capability_gap_repeat(conn))
    # 错题本规则：这两条看的是我自己的行为记录，与用户的卡片无关，故不依赖检索。
    # 它们的价值在于「同一类错第二次出现时不许静默」——不报出来，错题本就只是档案。
    candidates.extend(_error_pattern_repeat(conn))
    candidates.extend(_error_guard_debt(conn))

    # 导师线（D-180）：这三条问的是「用户那边」的事，不是库里的矛盾，也不是我的错题。
    # 三条都直扫 cards/tasks，不碰 search()——证据里出现 archived 卡即为验收不通过
    # （P0-1：图扩展会把归档卡端进结果，未修）。
    candidates.extend(_status_stale_nudge(conn))
    candidates.extend(_commitment_due_soon(conn))
    candidates.extend(_domain_blind_spot_weekly(conn))

    now = _now()
    created: list[str] = []
    skipped: list[str] = []
    # 卡片的 meta 按 card_id 建索引，供一致性校验查「这个数字有没有出处」
    card_metas = {c.get("card_id"): (c.get("meta") or {}) for c in cards if c.get("card_id")}
    for ins in candidates:
        # 生成器的最后一道自检：宁可少一条洞察，也不要一条没有依据的。
        # 库里的 CHECK 会拦，但那时表现为 IntegrityError，看不出是哪条规则出的问题。
        if not ins.evidence:
            continue
        # P6.5 第 1 部分：内容里的每个数字都必须能在证据里找到。
        # 豁免规则见 CONSISTENCY_EXEMPT_RULES（白名单制，新增规则默认纳入）。
        if ins.rule not in CONSISTENCY_EXEMPT_RULES:
            try:
                validate_insight_consistency(
                    ins.content, ins.evidence, card_metas=card_metas, conn=conn, rule=ins.rule)
            except InsightInconsistencyError as exc:
                audit.append(
                    action="insight.rejected_inconsistent",
                    target=f"insight/{ins.id}",
                    detail=(f"rule={ins.rule} numbers={exc.numbers} "
                            f"content={(ins.content or '')[:80]}"),
                    result="fail",
                    actor=actor,
                )
                raise
        row = ins.as_row()
        cur = conn.execute(
            "INSERT INTO insights(id, type, claim_kind, content, evidence_json, confidence,"
            " status, rule, topic_key, sensitivity, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,'pending',?,?,?,?,?)"
            " ON CONFLICT(rule, topic_key) DO NOTHING",
            (row["id"], row["type"], row["claim_kind"], row["content"], row["evidence_json"],
             row["confidence"], row["rule"], row["topic_key"], row["sensitivity"], now, now),
        )
        if cur.rowcount:
            created.append(row["id"])
            audit.append(
                action="insight.create",
                target=f"insight/{row['id']}",
                detail=(f"type={row['type']} claim_kind={row['claim_kind']} rule={row['rule']}"
                        f" confidence={row['confidence']} evidence={len(ins.evidence)}"
                        f" sensitivity={row['sensitivity']} topic={row['topic_key']}"
                        f" pair={ins.pair_reason or '-'}"),
                actor=actor,
            )
        else:
            skipped.append(row["topic_key"])
    conn.commit()

    audit.append(
        action="insight.generate",
        target=f"pma://insights?query={(query or '')[:60]}",
        detail=(f"cards={len(cards)} rules={[i.rule for i in candidates] or '-'} "
                f"created={len(created)} skipped={len(skipped)} "
                f"retrieval={(retrieval or {}).get('status', '-')}"),
        actor=actor,
    )
    limitations = []
    if not cards:
        limitations.append(
            "没有可判定的记忆：本次没有卡片进入规则判定"
            + (f"（检索状态 {retrieval['status']}，候选池 {retrieval['pool']} 条全部低于相似度阈值）"
               if retrieval else "（cards 为空）")
            + "。这不是「没有冲突」，是「没有比较对象」。")
    items = [get_insight(conn, i) for i in created]
    local_only_items = [i for i in items if i and i["sensitivity"] != API_OK]
    if exposure == "cloud":
        withheld = len(local_only_items)
        items = [i for i in items if i and i["sensitivity"] == API_OK]
    else:
        withheld = 0
    return {
        "schema_version": API_SCHEMA_VERSION,
        "query": query,
        "retrieval": retrieval,
        "cards_considered": len(cards),
        "rules_fired": sorted({i.rule for i in candidates}),
        "generated": len(created),
        "skipped": len(skipped),
        "insights": items,
        "withheld_local_only": withheld,
        "limitations": limitations,
    }


def get_insight(conn, insight_id: str, *, exposure: str = "local") -> dict | None:
    """读一条洞察。云视角下 `local_only` 的当作不存在（返回 None，不是报越权）。

    不区分「不存在」与「存在但你看不到」是故意的：报越权等于确认了这个 id 存在，
    而洞察 id 是可以出现在对话里的字符串。
    """
    row = conn.execute("SELECT * FROM insights WHERE id = ?", (insight_id,)).fetchone()
    if row is None:
        return None
    if exposure == "cloud" and row["sensitivity"] != API_OK:
        return None
    return _row_to_dict(row)


# ---------------------------------------------------------------- 露几条、按什么顺序露（D-241）

# 一条洞察放 30 天还没人动，说明它本来就不紧要：退成 expired，而不是继续占着「待处理」的名额。
# 为什么是 30 天而不是 7 天：周会、月度复盘这类节奏本身就是月级，7 天会把正常周期判成过期。
PRIORITY_EXPIRE_DAYS = 30

# 紧要程度按规则定级，不按措辞定级。措辞是模板，分级要看「不做会怎样」。
# 0.9 以上 = 今天不动会出事或已经过期；0.5-0.9 = 该处理但可以排后；0.5 以下 = 观察类。
_RULE_URGENCY = {
    "budget_execution_conflict": 0.95,   # 钱和计划对不上
    "budget_balance_conflict": 0.95,
    "overdue_cluster": 0.92,             # 已经逾期，欠着
    "commitment_due_soon": 0.88,         # 今天/三天内到期
    "task_pipeline_stalled": 0.72,       # 卡在管道里不动
    "error_guard_debt": 0.70,            # 同一类错反复出现且没拦住
    "error_pattern_repeat": 0.66,
    "task_log_not_todo": 0.55,           # 状态与事实不一致
    "capability_gap_repeat": 0.50,
    "duplicate_record": 0.42,            # 重复可以慢慢合
    "domain_blind_spot_weekly": 0.40,
    "cloud_blind_spot": 0.38,
    "status_stale_nudge": 0.30,          # 只是提醒卡没跟上
}

# 「能不能一句话动手」的判据：evidence 里点名了具体的 task_id / card_id。
# 只有聚合数的（「12 张卡超过 3 天」）看完也只能继续问，所以不算能动手。
_ACTIONABLE_EVIDENCE_FIELDS = ("task_id", "card_id")


def _rule_urgency(rule: str | None) -> float:
    return _RULE_URGENCY.get(rule or "", 0.5)


def _actionable(evidence: list[dict] | None) -> bool:
    for item in evidence or []:
        if isinstance(item, dict) and item.get("field") in _ACTIONABLE_EVIDENCE_FIELDS:
            if item.get("value"):
                return True
    return False


def _age_days(created_at: str | None, *, now: datetime) -> float | None:
    stamp = _parse_ts(created_at)
    if stamp is None:
        return None
    return max(0.0, (now - stamp).total_seconds() / 86400)


def priority_score(item: dict, *, now: datetime) -> float:
    """四因子合成一个 0-1 的分，只用来排序，不用来下结论。

    权重说明：紧要程度 0.45 最重（不做会出事的事必须排前面），能否动手 0.35
    （看完能立刻做的比只能继续问的有用），新鲜度 0.20（同样是紧要的事，昨天的排在
    上周的前面）。新鲜度按 30 天线性衰减到 0，与过期线同一条时间尺。
    """
    age = _age_days(item.get("created_at"), now=now)
    freshness = 1.0 if age is None else max(0.0, 1.0 - age / PRIORITY_EXPIRE_DAYS)
    return round(0.45 * _rule_urgency(item.get("rule")) +
                 0.35 * (1.0 if _actionable(item.get("evidence")) else 0.0) +
                 0.20 * freshness, 4)


def prioritize(items: list[dict], *, now: datetime | None = None) -> tuple[list[dict], dict]:
    """按「紧要程度 / 能否一句话动手 / 新鲜度 / 同规则只露一条」重排一遍。

    返回 (按分排序后的条目, 统计)。统计里三件事必须分开写，因为它们含义不同：
    `expired` 是超过 30 天没人动（不是删了，是不再默认露出），`collapsed_same_rule`
    是同规则被折叠掉的条数，`scored` 是参与打分的条数。把三件事合成一个「隐藏 N 条」
    会让人以为这些都被丢掉了。
    """
    now = now or datetime.now(timezone.utc).astimezone()
    kept, expired = [], 0
    for item in items:
        age = _age_days(item.get("created_at"), now=now)
        if age is not None and age > PRIORITY_EXPIRE_DAYS:
            expired += 1
            continue
        enriched = dict(item)
        enriched["priority"] = priority_score(item, now=now)
        kept.append(enriched)

    kept.sort(key=lambda i: (i["priority"], i.get("created_at") or ""), reverse=True)

    # 同规则只露一条：从高分往下走，这条规则的坑已经有人站了就不再加人。
    # 规则字段为空的（历史遗留行）不参与折叠 —— 空规则不等于「同一类」。
    shown, seen_rules, collapsed = [], set(), 0
    for item in kept:
        rule = item.get("rule")
        if rule and rule in seen_rules:
            collapsed += 1
            continue
        if rule:
            seen_rules.add(rule)
        shown.append(item)

    return shown, {"expired": expired, "collapsed_same_rule": collapsed,
                   "scored": len(kept), "expire_days": PRIORITY_EXPIRE_DAYS}


def list_insights(conn, *, status: str | None = None, type: str | None = None,
                  limit: int = 50, exposure: str = "local",
                  prioritize_items: bool = False) -> dict:
    """按状态/类型列洞察。`limit` 上限 200，避免一次把整张表读进内存。

    云视角下 `local_only` 的行不进结果，也不进 `summary` 的计数 ——
    否则「有 3 条待处理」这句话本身就把本机内容的存在说出去了。
    被挡掉多少记在 `filtered_local_only`，让调用方能区分「本来就没有」与「被挡住」。
    """
    cloud = exposure == "cloud"
    page_size = max(1, min(int(limit), 200))
    # 要重排就得先多取一些：只取 limit 条再排序，等于在截断后的样本里挑第一，
    # 真正紧要的那条可能根本没进这一页。所以重排模式取到上限 200，排完再截。
    fetch = 200 if prioritize_items else page_size
    where, params = [], []
    if status:
        if status not in INSIGHT_STATUSES:
            raise ValueError(f"status 只能是 {list(INSIGHT_STATUSES)}")
        where.append("status = ?")
        params.append(status)
    if type:
        if type not in INSIGHT_TYPES:
            raise ValueError(f"type 只能是 {list(INSIGHT_TYPES)}")
        where.append("type = ?")
        params.append(type)
    sql = "SELECT * FROM insights"
    clause = list(where)
    if cloud:
        clause.append("sensitivity = ?")
    if clause:
        sql += " WHERE " + " AND ".join(clause)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    items = [_row_to_dict(r) for r in
             conn.execute(sql, params + ([API_OK] if cloud else []) +
                          [fetch]).fetchall()]

    priority_stats = None
    if prioritize_items:
        items, priority_stats = prioritize(items)
        items = items[:page_size]

    filtered = 0
    if cloud:
        filtered = conn.execute(
            "SELECT COUNT(*) FROM insights WHERE sensitivity <> ?", (API_OK,)).fetchone()[0]

    summary = {
        "by_status": {s: conn.execute(
            "SELECT COUNT(*) FROM insights WHERE status = ?" + (" AND sensitivity = ?" if cloud else ""),
            ((s, API_OK) if cloud else (s,))).fetchone()[0]
            for s in INSIGHT_STATUSES},
        "by_claim_kind": {k: conn.execute(
            "SELECT COUNT(*) FROM insights WHERE claim_kind = ?" + (" AND sensitivity = ?" if cloud else ""),
            ((k, API_OK) if cloud else (k,))).fetchone()[0]
            for k in CLAIM_KINDS},
    }
    result = {"schema_version": API_SCHEMA_VERSION, "count": len(items),
              "items": items, "summary": summary,
              "exposure": exposure, "filtered_local_only": filtered}
    if priority_stats is not None:
        # 重排过的页必须带统计：否则「只露了 3 条」看起来像「只有 3 条」，
        # 而实际可能是 7 条、其中 4 条被同规则折叠或超过 30 天。
        result["priority"] = priority_stats
    return result


def adoption_ratio(conn, insight_type: str) -> float | None:
    """某类洞察里「被采纳」的比例。没有定过态的返回 None（不是 0）。"""
    row = conn.execute(
        "SELECT SUM(CASE WHEN status = 'adopted' THEN 1 ELSE 0 END) AS adopted,"
        " SUM(CASE WHEN status IN ('adopted', 'dismissed') THEN 1 ELSE 0 END) AS decided"
        " FROM insights WHERE type = ?", (insight_type,)).fetchone()
    decided = row["decided"] or 0
    if decided == 0:
        return None
    return round((row["adopted"] or 0) / decided, 3)


def set_status(conn, insight_id: str, status: str, *, feedback: str | None = None,
               actor: str = "user", exposure: str = "local") -> dict:
    """采纳 / 忽略一条洞察，并记录这次动作造成的偏好偏移。

    只允许从 `pending` 转到终态。允许改判会让 `adoption_ratio` 变成
    「最后一次点的是哪个」而不是「用户当时的判断」，指标就失去意义。

    云视角下 `local_only` 的洞察也不可改判（报 `LookupError`，与「不存在」同一个出口）：
    看不见的东西不该能操作，否则「先猜 id 再改判」就是绕过读过滤的另一条路。
    """
    if status not in ("adopted", "dismissed"):
        raise ValueError("status 只能是 adopted 或 dismissed")
    row = conn.execute("SELECT * FROM insights WHERE id = ?", (insight_id,)).fetchone()
    if row is None:
        raise LookupError(f"没有洞察 {insight_id}")
    if exposure == "cloud" and row["sensitivity"] != API_OK:
        raise LookupError(f"没有洞察 {insight_id}")
    if row["status"] != "pending":
        raise ValueError(f"洞察已经是 {row['status']}，不能再次标记")

    before = adoption_ratio(conn, row["type"])
    now = _now()
    conn.execute("UPDATE insights SET status = ?, user_feedback = ?, updated_at = ? WHERE id = ?",
                 (status, feedback, now, insight_id))
    after = adoption_ratio(conn, row["type"])
    shift = {
        "dimension": f"adoption_ratio:{row['type']}",
        "before": before,
        "after": after,
        "direction": ("init" if before is None
                      else "up" if after > before
                      else "down" if after < before else "flat"),
    }
    # 影响日志记**动作**（adopt/dismiss），洞察记**状态**（adopted/dismissed）：
    # 两者词性不同，混用会让「按 action 聚合影响日志」查不到东西。
    action = "adopt" if status == "adopted" else "dismiss"
    conn.execute(
        "INSERT INTO insight_impacts(insight_id, action, actor, feedback, shift_json, created_at)"
        " VALUES (?,?,?,?,?,?)",
        (insight_id, action, actor, feedback, json.dumps(shift, ensure_ascii=False), now),
    )
    conn.commit()
    audit.append(
        action=f"insight.{action}",
        target=f"insight/{insight_id}",
        detail=(f"type={row['type']} rule={row['rule']} "
                f"shift={shift['dimension']}:{shift['before']}->{shift['after']}"
                f" feedback={(feedback or '-')[:60]}"),
        actor=actor,
    )
    result = get_insight(conn, insight_id) or {}
    return {**result, "shift": shift}


def impact_log(conn, *, limit: int = 100, exposure: str = "local") -> list[dict]:
    """影响日志（第 7 条：用户对洞察的采纳/忽略历史）。

    云视角下只列 `api_ok` 洞察的影响记录：`feedback` 是用户自己写的话，
    「这条本机内容被忽略了」本身就是本机内容的一部分。
    """
    cloud = exposure == "cloud"
    rows = conn.execute(
        "SELECT i.id, i.insight_id, i.action, i.actor, i.feedback, i.shift_json, i.created_at,"
        " s.type, s.rule FROM insight_impacts i"
        " LEFT JOIN insights s ON s.id = i.insight_id"
        + (" WHERE s.sensitivity = ?" if cloud else "")
        + " ORDER BY i.id DESC LIMIT ?",
        ((API_OK, max(1, min(int(limit), 500))) if cloud
         else (max(1, min(int(limit), 500)),))).fetchall()
    out = []
    for row in rows:
        try:
            shift = json.loads(row["shift_json"])
        except (json.JSONDecodeError, TypeError):
            shift = {}
        out.append({
            "id": row["id"],
            "insight_id": row["insight_id"],
            "action": row["action"],
            "actor": row["actor"],
            "feedback": row["feedback"],
            "shift": shift,
            "insight_type": row["type"],
            "rule": row["rule"],
            "created_at": row["created_at"],
        })
    return out


# ---------------------------------------------------------------- 洞察转成规则

# 规则库只有这两类。event 卡不进查重：它是「发生过什么」，不是「以后该怎么办」，
# 混进来会让「已有类似规则」变成噪声（用户 2026-11-08 的三态判据要求先判「是否已存在」）。
# 规则库 = 这两类卡。唯一口径在 `cards.RULE_EVENT_TYPES`（建卡闸按它判查重），
# 这里只是别名：两处各写一份的话，某天一边加了 `policy`，另一边就悄悄不查了。
RULE_KINDS = RULE_EVENT_TYPES

# 两档覆盖阈值：>= SAME 认为说的是同一件事（不应新建）；>= MERGEABLE 认为可以合并；
# 低于 MERGEABLE 当作新规则。数值按现有 27 张规则卡量级定，语料变了要重扫。
RULE_SAME_TOPIC = 0.6
RULE_MERGEABLE = 0.25


def _card_meta(raw) -> dict:
    try:
        return json.loads(raw or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}


def _rule_effectiveness(row) -> tuple[str, str | None]:
    """一条已有规则是否「已生效」。只认能被执行的监督措施，不认文字写得好。

    为什么必须分开：用户 2026-11-08 的第 1 条 ——「存在但未生效时，要给的是让它生效的
    优化，而不是再建一条同样的规则」。如果不分这两种，界面就会把「已有但没人查」
    显示成「已存在」，于是人以为覆盖过了，实际那条规矩一直在空转。
    """
    if row["state"] == "archived":
        return "inactive", "已归档"
    if row["state"] == "superseded":
        return "inactive", "已被取代"
    enforcement = str(_card_meta(row["meta_json"]).get("enforcement") or "").strip()
    if not enforcement:
        return "inactive", "没有监督措施（meta.enforcement 为空）"
    return "active", None


# 监督措施的草稿按「这条规则将来会怎么被违反」分包。给空白格子让人从零写，
# 等于把「想清楚怎么守」这件事推回给人 —— 而人点开这个表单时想的是「我说的话有没有被记住」。
# 三档都必须是能跑的东西（脚本、退出码、测试、时点）；写一句「要注意」不算监督（D-196）。
ENFORCEMENT_BUCKETS = (
    ("error", ("错题", "复发", "同类", "第二次出现", "没回读", "副作用", "证据不足")),
    ("ui", ("界面", "文案", "列表", "排序", "显示", "页签", "面板", "默认露", "标签")),
    ("gate", ("提交", "落卡", "决策", "闸", "钩子", "pre-commit", "收尾")),
)

ENFORCEMENT_OPTIONS = {
    "error": [
        {"text": "错题闸：每新增一类同类错，就把判据加进 `scripts/guard.py` 对应子命令，"
                 "命中非 0 退出；反例钉在 `tests/test_guards.py`，删了即红。",
         "why": "复发类规矩只有能自动拒，才算生效"},
        {"text": "回读：交付前跑 `python scripts/guard.py readback`，与卡正文不一致即非 0，"
                 "不许口头宣布完成。",
         "why": "「没回读就宣布完成」靠声明挡不住"},
        {"text": "复核时点：每周复盘错题本「待处理」区，同类连续两周为 0 才降为每月。",
         "why": "没有时点的检查会随时间失效"},
    ],
    "ui": [
        {"text": "钉测试：这条口径写进 `tests/test_ui.py` 的断言（默认露 2 条、标签只用中文），"
                 "被改就红。",
         "why": "界面口径靠肉眼守不住"},
        {"text": "无头渲染核对：改完跑 `node scripts/shot_pma_panel_tabs.mjs`，逐项比对区序与条数，"
                 "不对视为未完成。",
         "why": "只读代码看不出顺序错位"},
        {"text": "复核时点：每月按页签走一遍（概览→模式→待处理），与卡里写的条数逐项对数。",
         "why": "数字漂移是慢慢发生的"},
    ],
    "gate": [
        {"text": "机闸：`python scripts/guard.py rules --staged` 挂在 pre-commit，命中非 0 即拒提交。",
         "why": "落卡闸必须挡在提交前"},
        {"text": "钉测试：`tests/test_guards.py` 里缺卡/缺监督的反例必须留着，删了即红。",
         "why": "闸的测试被删＝闸失效而无人知"},
        {"text": "复核时点：每次改规矩先跑 `guard.py rules --file docs/decisions.md`，"
                 "缺卡或缺监督当场补。",
         "why": "规矩的生命周期比一次提交长"},
    ],
    "default": [
        {"text": "机闸：把这条判据加进 `scripts/guard.py`，命中即非 0 退出；"
                 "反例钉在 `tests/test_guards.py`。",
         "why": "能被程序拒绝的规矩不会走样"},
        {"text": "钉测试：`tests/test_insight_rules.py` 加一条反例，违反即红，收尾跑 pytest 全量。",
         "why": "被测住的行为改不掉"},
        {"text": "复核时点：每月对照卡正文核对一次是否仍成立，不成立就就地改，不另建卡。",
         "why": "定期复核是最低成本的兜底"},
    ],
}


def suggest_enforcement(content: str, *, rule: str = "", kind: str = "constraint") -> dict:
    """给这条洞察先草拟监督措施：人只做「接受 / 改一处」，不从空白格开始。

    为什么由后端出草稿而不是前端写死：草稿要用到「这条规则会怎么被违反」的判断，
    而判断依据就是洞察正文和 rule（错题聚合 / 界面口径 / 落卡闸）；前端只负责展示与回填。
    """
    text = f"{rule} {content or ''}"
    bucket = "default"
    hits = []
    for name, keys in ENFORCEMENT_BUCKETS:
        n = sum(1 for k in keys if k in text)
        if n:
            hits.append((n, name))
    if hits:
        hits.sort(reverse=True)
        bucket = hits[0][1]
    options = ENFORCEMENT_OPTIONS[bucket]
    return {
        "bucket": bucket,
        # 默认取第一条（机闸优先）：它不依赖人记得，这是「生效」最便宜的形态。
        "text": options[0]["text"],
        "options": [dict(o) for o in options],
        "hint": "这是按这条洞察给的草稿：接受就不动；做不到就改成真能跑的东西"
                "（脚本名 / 退出码 / 测试文件 / 复核周期）。",
    }


def _topic_base(topic_key: str) -> str:
    """主题键去掉末尾的纯数字段：`error:repeat:4:9` → `error:repeat`。

    为什么需要它：有些规则是**重复重报**的（`error_pattern_repeat` 把「几类错、共几次」
    塞进 topic_key，数字一变就是新一行）。这些行说的是同一件事的不同快照，
    转规则时只该落一张卡，其余快照跟着指向那张卡，否则面板上会同时躺着三条
    「看着一样、只有一条能转」（2026-11-08 用户当场问的就是这个）。
    按后缀剥数字而不是按前缀截断：`status:stale:某某项目` 这类没有数字尾，
    原样返回，不会把不同主体的洞察错并到一起。
    """
    parts = (topic_key or "").split(":")
    while len(parts) > 1 and parts[-1].isdigit():
        parts.pop()
    return ":".join(parts)


def find_rule_duplicates(conn, content: str, *, limit: int = 5) -> dict:
    """建规则前查重：三态判定 + 候选卡。

    覆盖率的算法是「新规则有多少字被已有卡覆盖」，不是 Jaccard：
    新规则写一句话，已有卡是一大段，Jaccard 会被长度稀释到看不见重叠。
    """
    base = _bigrams(content)
    rows = conn.execute(
        "SELECT id, title, summary, event_type, state, meta_json, updated_at FROM cards"
        " WHERE kind = 'event_index' AND event_type IN ('constraint', 'preference')"
        " ORDER BY updated_at DESC").fetchall()
    candidates = []
    for row in rows:
        other = _bigrams(f"{row['title']} {row['summary']}")
        if not base or not other:
            continue
        coverage = len(base & other) / len(base)
        if coverage < RULE_MERGEABLE:
            continue
        status, reason = _rule_effectiveness(row)
        candidates.append({
            "card_id": row["id"], "title": row["title"],
            "event_type": row["event_type"], "state": row["state"],
            "coverage": round(coverage, 3), "status": status, "reason": reason,
            "enforcement": _card_meta(row["meta_json"]).get("enforcement") or "",
        })
    candidates.sort(key=lambda c: -c["coverage"])
    candidates = candidates[:limit]

    top = candidates[0] if candidates else None
    if top is None:
        return {"verdict": "new", "candidates": [],
                "advice": "规则库里没有类似条目，可以新建；新建时必须同时写监督措施。"}
    if top["coverage"] >= RULE_SAME_TOPIC and top["status"] == "active":
        return {"verdict": "exists_active", "candidates": candidates,
                "advice": (f"已有生效规则 {top['card_id']}，不要新建。"
                           "该做的是让它执行得更死（补检查点 / 复核时点），或只并入差异部分。")}
    if top["coverage"] >= RULE_SAME_TOPIC:
        return {"verdict": "exists_inactive", "candidates": candidates,
                "advice": (f"已有同主题规则 {top['card_id']}，但没生效（{top['reason']}）。"
                           "先给它补监督措施，不要另建一条一样的。")}
    return {"verdict": "mergeable", "candidates": candidates,
            "advice": (f"与 {top['card_id']} 部分重叠（覆盖 {int(top['coverage'] * 100)}%）。"
                       "能合并就更新那张卡，只把差异部分建新卡。")}


def _append_enforcement(conn, card_id: str, enforcement: str, note: str) -> dict:
    """给已有规则补监督措施：就地改 meta + 在正文末尾留一行，旧值进 revisions。

    为什么不新建一张「补充说明」卡：同一件事两张卡，下次查重会命中错的那张，
    然后人又要判断「以哪张为准」—— 这正是「新建规则前先查重」想避免的循环。
    """
    row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
    if row is None:
        raise LookupError(f"没有卡片 {card_id}")
    meta = _card_meta(row["meta_json"])
    meta["enforcement"] = enforcement
    revisions = meta.get("revisions") or []
    revisions.append({"at": _now(), "changed": ["summary", "meta.enforcement"],
                      "note": note})
    meta["revisions"] = revisions[-20:]
    summary = (row["summary"] or "") + f"\n监督（{_now()[:10]} 补）：{enforcement}\n"
    conn.execute("UPDATE cards SET summary = ?, meta_json = ?, updated_at = ? WHERE id = ?",
                 (summary, json.dumps(meta, ensure_ascii=False), _now(), card_id))
    return {"card_id": card_id, "title": row["title"], "updated": True}


def promote_to_rule(conn, embedder, insight_id: str, *, kind: str, title: str,
                    summary: str, enforcement: str | None, confirm: bool = False,
                    merge_into: str | None = None, allow_new: bool = False,
                    feedback: str | None = None,
                    actor: str = "user", exposure: str = "local") -> dict:
    """把一条洞察转成规则卡，或给出「不该新建」的判定与优化建议。

    `confirm=False` 是查重预检（不写任何东西）；`confirm=True` 才落库。
    四条出口对应三种情况：
      - new            → 建卡（必须有 enforcement）
      - exists_active  → 拒绝新建，返回那张卡，让人去补强它
      - exists_inactive→ 就地给那张卡补 enforcement（这就是「让它生效」的优化）
      - mergeable      → 需要 `merge_into` 指明并入哪张；未指明则拒绝
    """
    from .cards import create_card

    if kind not in RULE_KINDS:
        raise ValueError(f"kind 只能是 {' 或 '.join(RULE_KINDS)}")
    row = conn.execute("SELECT * FROM insights WHERE id = ?", (insight_id,)).fetchone()
    if row is None:
        raise LookupError(f"没有洞察 {insight_id}")
    if exposure == "cloud" and row["sensitivity"] != API_OK:
        raise LookupError(f"没有洞察 {insight_id}")
    if row["status"] != "adopted":
        raise ValueError(f"洞察还是 {row['status']}，先采纳再转规则")

    dup = find_rule_duplicates(conn, f"{title}\n{summary}")
    verdict = dup["verdict"]
    result = {"insight_id": insight_id, "verdict": verdict, "advice": dup["advice"],
              "candidates": dup["candidates"], "card": None,
              # 监督措施由后端先给草稿：面板上那一格不该是空白的（D-197）。
              "enforcement_suggestion": suggest_enforcement(
                  f"{title}\n{summary}", rule=row["rule"] or "", kind=kind)}

    if not confirm:
        return result

    if merge_into:
        target = next((c for c in dup["candidates"] if c["card_id"] == merge_into), None)
        if target is None:
            raise ValueError(f"{merge_into} 不在候选里，先查重再合并")
        merged = _append_enforcement(
            conn, merge_into, enforcement or "（合并时未写监督，需补）",
            f"由洞察 {insight_id} 合并：{title}")
        result.update(verdict="merged", card=merged)
    elif verdict == "exists_active":
        raise ValueError(
            f"已有生效规则 {dup['candidates'][0]['card_id']}，不新建；"
            "需要的话给它补检查点或并入差异部分")
    elif verdict == "exists_inactive":
        if not (enforcement or "").strip():
            raise ValueError("这条已有规则但没生效，补监督措施比新建更有用：请填写 enforcement")
        target = dup["candidates"][0]["card_id"]
        result.update(verdict="enforced",
                      card=_append_enforcement(conn, target, enforcement,
                                               f"由洞察 {insight_id} 转为生效"))
    else:
        # mergeable 也走这里，但必须先由人明确表态「合并不了」：
        # 部分重叠时默默建卡，等于把「能合并就合并」这条规矩交给程序猜。
        if verdict == "mergeable" and not allow_new:
            top = dup["candidates"][0]
            raise ValueError(
                f"与 {top['card_id']} 重叠 {int(top['coverage'] * 100)}%："
                "先选并入那张（merge_into），或用 allow_new 明确表示「确实合不了，另立一条」")
        if not (enforcement or "").strip():
            raise ValueError("建规则必须带监督措施（enforcement 为空等同于没启用）")
        payload = {
            "schema_version": "p2.0",
            "source": f"insight:{insight_id}",
            "event": {
                "title": title, "summary": summary, "event_type": kind,
                "state": "active", "importance": 0.9, "confidence": 0.9,
                "event_time": _now(), "entities": [],
            },
            "raw": f"由洞察 {insight_id} 转成规则。监督：{enforcement}",
            "meta": {"enforcement": enforcement, "insight_id": insight_id,
                     "rule_kind": kind},
        }
        # 这里已经按 D-196 查过重并做过裁决，交给 create_card 的查重闸只会重复拒绝
        # 一次（它看到的还是同一批卡）。所以显式传 allow_new_rule，并把这一轮的判定
        # 写进理由 —— 豁免必须留痕，否则下一次查重的人看到的就是「两条重复规则，
        # 不知道哪条是被允许的」（2026-11-08 我自己从 POST /cards 绕过闸的教训）。
        card = create_card(conn, embedder, payload, actor=actor, allow_new_rule=True,
                           allow_new_reason=f"promote_to_rule 已按 D-196 查重，"
                                            f"verdict={verdict}")
        # create_card 的返回里没有 title（它给的是 id / 敏感级 / 派生任务），
        # 标题用入参回显，别去猜返回结构（猜错会被 except LookupError 吞成 404）。
        result.update(verdict="created",
                      card={"card_id": card["card_id"], "title": title})

    # 去向写回洞察本身（迁移 014）：面板上的「已转规则」标签只认这一列，
    # 不从审计反查 —— 审计是历史，历史被清理或裁剪后标签就撒谎。
    target_card = (result["card"] or {}).get("card_id")
    linked: list[str] = []
    if target_card:
        conn.execute("UPDATE insights SET rule_card_id = ?, rule_link = 'converted',"
                     " updated_at = ? WHERE id = ?",
                     (target_card, _now(), insight_id))
        # 同一条规则的其它快照一起指向这张卡：`error_pattern_repeat` 每次数字变化就重报一行，
        # 三条「看着一样」的洞察里只有一条能转，剩下两条会变成点不动的死按钮。
        # 它们是同一件事的旧快照，不该各占一个「待转」位置（2026-11-08 用户当场问的）。
        # 但来源必须写清楚是 `snapshot`：用户没按过那两条，界面不许说成「已转规则」。
        base = _topic_base(row["topic_key"])
        siblings = [r["id"] for r in conn.execute(
            "SELECT id, topic_key FROM insights WHERE rule = ? AND id <> ?",
            (row["rule"], insight_id)).fetchall()
            if _topic_base(r["topic_key"]) == base]
        if siblings:
            conn.execute(
                "UPDATE insights SET rule_card_id = ?, rule_link = 'snapshot', updated_at = ?"
                " WHERE id IN (%s)" % ",".join("?" * len(siblings)),
                (target_card, _now(), *siblings))
            linked = siblings
            result["linked"] = linked

    # 不写 insight_impacts：那张表的 action 有 CHECK('adopt','dismiss')，
    # 加 'to_rule' 需要对生产库做十二步 ALTER 重建表。为了一行历史去动别人的表
    # 不划算 —— 审计行已记下 insight.to_rule（含 verdict 与卡号），可追溯，
    # 影响日志继续只表示「采纳/忽略」这两个动作，语义也不被稀释。
    conn.commit()
    audit.append(action="insight.to_rule", target=f"insight/{insight_id}",
                 detail=f"verdict={result['verdict']} kind={kind} "
                        f"card={(result['card'] or {}).get('card_id', '-')} "
                        f"linked={len(linked)} "
                        f"enforcement={(enforcement or '-')[:60]} "
                        f"feedback={(feedback or '-')[:60]}",
                 actor=actor)
    return result
