"""从原始文本里提取结构化字段（P6.5 第二部分）。

**为什么需要这一层**：P6 的两条矛盾规则判的是 `meta.budget_delta` 与
`meta.spent`/`planned`，而真实库里这四个键一张卡都没有（104 张卡的 meta 只有
`derived_tasks`/`seed_key`/`source_event_id`）。规则本身是有效的，缺的是上游字段。

**这里只做规则，不调模型**：提取结果要能被人工复核——「为什么这张卡有
`spent=9000`」必须能顺着正则指回原文的哪几个字。用模型提取的话，同样的输入
两次可能给出不同的数，而 `insights` 的一致性校验（第 1 部分）正是拿这些数去比对
`content` 里的数字，上游不稳，下游的校验就成了随机失败。

**故意的窄**：只认「预算/计划/花费/差额/超支/工期」这几类明确句式。宁可漏，
不要错——错一个数字会让下游产出一条 `claim_kind=fact` 的错误洞察，而漏只是不产出。

## 金额单位

`k`/`K`/`千` 乘 1000，`w`/`W`/`万` 乘 10000。单位只跟数字紧邻时生效，
所以「5000 元的预算」与「5000 元的预算，3k 的杂费」都按各自邻近的单位算。

## 写入策略

调用方显式给了的键**不会被提取值覆盖**（`cards.create_card` 里做合并）。
理由是同一段文本的「结构化解读」有主观成分，调用方既然写明了，就以调用方为准；
提取只负责填空。
"""
from __future__ import annotations

import re

# 金额单位 → 倍数。键都转成小写做查表，中文单位单独列出。
_UNIT_SCALE = {
    "k": 1000,
    "千": 1000,
    "w": 10000,
    "万": 10000,
}

# 提到的「预算 / 计划」金额 → planned
# `(?<!出)` 与中间夹字的排除是一起用的：
#   「超出预算 2000」 → 预算前面是「出」，不是「预算 2000」，是超支额 2000；
#   「预算差额 5000」 → 预算与数字之间夹着「差额」，它是差额不是预算额。
# 这两条都是实测出来的误提取，不是假想。
# 第三个 lookbehind 是 P8 批量摄入时发现的：「比计划多 3000」里的「计划 3000」
# 不是计划额，是一次比较。放进 planned 会把一次只有 3000 的差额记成计划额。
_PLANNED_RE = re.compile(
    r"(?<!出)(?<!比)(?:预算|计划(?:金额)?|planned)[^\d\-差额超出]{0,6}"
    r"(\d+(?:\.\d+)?)\s*([kKwW千万])?")

# 提到的「实际花费」→ spent
_SPENT_RE = re.compile(r"(?:实际花[费了]?|花了|花费|支出|用了|已花)[^\d\-]{0,6}(\d+(?:\.\d+)?)\s*([kKwW千万])?")

# 显式差额：「差额 +5000」「差额-3000」
_DELTA_RE = re.compile(r"差额[^\d+\-]{0,6}([+\-]?\d+(?:\.\d+)?)\s*([kKwW千万])?")

# 「超支 5000」→ budget_delta = -5000（超出部分要取负，与「尚有余额为正」一致）
# 「比计划多 3000」同一件事的另一种说法，一起收（P8 批量摄入实测到）。
_OVER_RE = re.compile(r"(?:超支|超出|比计划多)[^\d\-]{0,6}(\d+(?:\.\d+)?)\s*([kKwW千万])?")

# 工期：「3天」「2 周」「1个月」。三条限制都是实测出来的：
#   1. 前面的字符不能是「年/月/日」或数字 —— 否则「2026年3月」会被算成 3 个月；
#   2. 只认 `个月`，不认裸的 `N月` —— 中文里裸「10月」几乎总是月份，不是工期
#      （实测：「10月20日 客户访谈记录」被提取成 duration=10月/300 天）；
#   3. 后面不能紧跟「日/号」—— 否则「10月20日」的「10月」仍会漏进去。
_DURATION_RE = re.compile(r"(?<![年月日\d])(\d+)\s*(个月|周|天|日)(?!\s*\d{1,2}\s*[日号])")

# 不含具体数字的时间说法，只作为原文片段记进 duration
_VAGUE_TIME_RE = re.compile(r"(下周[一二三四五六日天]?|下个月|下季度|月底|年底|明天|后天|本周[一二三四五六日天]?)")

_UNIT_DAYS = {"天": 1, "日": 1, "周": 7, "月": 30, "个月": 30}

# 金额上限：超过一亿的「金额」几乎一定是误匹配（年份、编号、手机号），直接丢弃。
_MAX_AMOUNT = 100_000_000.0


def _amount(num: str, unit: str | None) -> float | None:
    """把「9000」「1.5」「3」+「万」这类组合换算成绝对值。"""
    try:
        value = float(num)
    except (TypeError, ValueError):
        return None
    if unit:
        value *= _UNIT_SCALE.get(unit.lower(), 1)
    if value <= 0 or value > _MAX_AMOUNT:
        return None
    return float(round(value, 2))


def _first(pattern: re.Pattern[str], text: str) -> tuple[float, str] | None:
    """取第一个命中，返回（换算后的金额，命中原文）。只看第一处：

    同一句话里出现两个「预算」时，第二个往往是否定或对比（「预算 5000，
    但那个预算是另一回事」），取第一个比拼接更保守。
    """
    for m in pattern.finditer(text):
        value = _amount(m.group(1), m.group(2) if m.lastindex and m.lastindex >= 2 else None)
        if value is not None:
            return value, m.group(0).strip()
    return None


def _signed_delta(text: str) -> tuple[float, str] | None:
    """显式差额。**不能复用 `_amount`**：它把非正数当作误匹配丢掉，
    而「差额-3000」本身就是负数，正是这里要的东西。
    """
    for m in _DELTA_RE.finditer(text):
        unit = m.group(2) if m.lastindex and m.lastindex >= 2 else None
        try:
            value = float(m.group(1)) * (_UNIT_SCALE.get(unit.lower(), 1) if unit else 1)
        except (TypeError, ValueError):
            continue
        if value == 0 or abs(value) > _MAX_AMOUNT:
            continue
        return float(round(value, 2)), m.group(0).strip()
    return None


def extract_fields(text: str) -> dict:
    """从一段文本里提取结构化字段。

    返回 `{"meta": {...}, "matches": [{"field", "value", "source"}], "notes": [...]}`。
    `matches` 是给人看的对账凭据：每个提取值都能指回原文片段。
    """
    if not isinstance(text, str) or not text.strip():
        return {"meta": {}, "matches": [], "notes": ["输入为空"]}

    meta: dict = {}
    matches: list[dict] = []
    notes: list[str] = []

    def put(field: str, value, source: str) -> None:
        if field in meta:
            return
        meta[field] = value
        matches.append({"field": field, "value": value, "source": source})

    planned = _first(_PLANNED_RE, text)
    spent = _first(_SPENT_RE, text)
    delta = _signed_delta(text)
    over = _first(_OVER_RE, text)

    if planned:
        put("planned", planned[0], planned[1])
    if spent:
        put("spent", spent[0], spent[1])

    # 两个都有时才算差额：只有预算没有实际花费，算不出差额。
    # `budget_delta_from` 标记这个差额是**算出来的**还是原文写着的 —— 下游的余额规则
    # 只认后者，否则「我算的」会被当成「记录里写的」输出成 claim_kind=fact。
    if "planned" in meta and "spent" in meta:
        put("budget_delta", round(meta["planned"] - meta["spent"], 2),
            f"{planned[1]} - {spent[1]}")
        meta["budget_delta_from"] = "spent_planned"
    if delta:
        # 显式写了差额就以它为准（覆盖上面按 planned-spent 算出来的）。
        # 同时摘掉 `budget_delta_from` 标记：这个差额现在来自原文，不再是算出来的。
        # 不摘的话，一张「预算 12000、花了 15000、差额 -3000」的卡会被下游当成
        # 「差额是提取器算的」而排除在余额规则外——而它其实是原文写明的。
        meta["budget_delta"] = delta[0]
        meta.pop("budget_delta_from", None)
        matches = [m for m in matches if m["field"] != "budget_delta"]
        matches.append({"field": "budget_delta", "value": delta[0], "source": delta[1]})
    elif over and "budget_delta" not in meta:
        # 「超支 5000」= 差额 -5000（超出部分为负，与「尚有余额为正」一致）
        put("budget_delta", -over[0], over[1])

    dur = _DURATION_RE.search(text)
    if dur:
        days = int(dur.group(1)) * _UNIT_DAYS.get(dur.group(2), 1)
        put("duration", dur.group(0).strip(), dur.group(0).strip())
        put("duration_days", days, dur.group(0).strip())
    else:
        vague = _VAGUE_TIME_RE.search(text)
        if vague:
            put("duration", vague.group(0), vague.group(0))
            notes.append("工期是不含数字的说法，只记原文，未换算成天数")

    if not meta:
        notes.append("未匹配到金额或工期字段")
    return {"meta": meta, "matches": matches, "notes": notes}


def merge_meta(current: dict | None, extracted: dict) -> dict:
    """把提取结果合并进已有 meta，并修掉「派生差额」在合并后才暴露的不一致。

    合并规则是**已有值优先**（调用方写明了就以调用方为准，D-091）。但这里有个坑：
    提取器算出的 `budget_delta` 是按**它自己**的 `planned`/`spent` 算的。若调用方
    显式给了 `planned=8000` 而提取器按文本读到 `planned=5000, spent=9000`，
    直接合并会得到 `planned=8000, budget_delta=-4000` —— 差额与两个分量对不上，
    而它会被下游当成「这张卡记着 -4000」读走。

    所以：带 `budget_delta_from` 标记的派生差额，合并后按**最终的** planned/spent
    重算一次；调用方显式给了 `budget_delta` 时则以调用方为准，并摘掉派生标记
    （那个标记此时是假的，留着会让余额规则错误地把它排除在外）。
    """
    current = dict(current or {})
    merged = {**extracted, **current}
    if "budget_delta" in current:
        merged.pop("budget_delta_from", None)
    elif merged.get("budget_delta_from") == "spent_planned":
        merged["budget_delta"] = round(merged["planned"] - merged["spent"], 2)
    return merged


def extract_meta(text: str) -> dict:
    """只要 meta，给 `cards.create_card` 用。"""
    return extract_fields(text)["meta"]


def extraction_source(card) -> str:
    """决定从哪段文本里提取：原文优先，没有原文才退回标题+摘要。

    原文是用户真正写下的字，结构化字段应当来自它；标题是加工过的短句，
    「推广预算复盘」这类标题里没有数字，从标题提取等于永远提取不到。
    """
    raw = (getattr(card, "raw", "") or "").strip()
    if raw:
        return raw
    return " ".join(p for p in (getattr(card, "title", ""), getattr(card, "summary", "")) if p)
