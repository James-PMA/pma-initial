"""把自然语言的时间说法解析成具体日期（P7 第二部分）。

**为什么单独一层**：`tasks.due_time` 存的是用户原话（「周五」「月底」「明天上午十点」），
而 P4 的 `proactivity._parse` 只认 ISO 字符串 —— 解析不出来就跳过。结果是
「到期提醒」这条在真实语料上恒为空：24 条待确认任务的 `due_time` 全都是自然语言。
把解析单独拆出来，是为了让「提取器写 meta」与「Digest 判到期」用同一套规则，
否则同一句「下周一」在两个地方会得出两个日期。

**三条自我约束**：

1. **精度要标出来**。`月底` 解析成当月最后一天，但它不是「那一天到期」，
   是「这个月内」。所以返回值带 `precision`（`day` / `week` / `month`），
   调用方可以据此决定说「11 月 30 日」还是「本月底」。
2. **解析不出就返回 None**，绝不猜。`越快越好`、`近期` 这类没有日历含义的说法
   返回 None，由调用方归到「时间不明」，而不是塞一个默认值 ——
   与 P4「拿不到准确时刻就报快到期，等于编一个时间出来」同一条理由。
3. **只向前看**。裸写的「周五」按「下一个周五」算（今天是周五就算今天），
   而不是「本周五」—— 用户说「周五给我」时，若今天已是周六，他指的是下周五。
   要表达「本周五」必须显式写「本周五」，此时即使已过去也照算（那就是逾期）。
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

# 中文星期 → Monday=0 的下标
_WEEKDAY = {"一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "日": 6, "天": 6}

# 精确日：ISO 日期。先于其它规则，因为「2026-11-05」里也含数字，不该被当成相对说法。
_ISO_RE = re.compile(r"(?<!\d)(\d{4})[-/](\d{1,2})[-/](\d{1,2})(?!\d)")

# 「12月5日」「12月5号」。不带年份，所以按「今年还没到就是今年，过了就是明年」算。
_MONTH_DAY_RE = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")

# 「下个月 5 号」：光有「下个月」只有月精度，带上日就是精确日。
_NEXT_MONTH_DAY_RE = re.compile(r"下个?月\s*(\d{1,2})\s*[日号]")

# 「3 天后」「3 天内」「5 个工作日」不处理——工作日要排节假日，本机没有这份数据。
_REL_DAYS_RE = re.compile(r"(?<!\d)(\d{1,2})\s*天(?:之?[后内])")

# 顺序即优先级：先长后短、先特指后泛称。
_NEXT_NEXT_WEEK_RE = re.compile(r"下下周\s*([一二三四五六日天])?")
_NEXT_WEEK_RE = re.compile(r"下周\s*([一二三四五六日天])?")
_THIS_WEEK_RE = re.compile(r"(?:本周|这周|本星期|这星期)\s*([一二三四五六日天])?")
_WEEKEND_RE = re.compile(r"周末")
_MONTH_END_RE = re.compile(r"(?:月底|月末)")
_NEXT_MONTH_RE = re.compile(r"(?:下个?月)")
_YEAR_END_RE = re.compile(r"年底")
_DAY_OFFSET = (
    ("大后天", 3),
    ("后天", 2),
    ("明天", 1),
    ("明日", 1),
    ("今天", 0),
    ("今日", 0),
)
_BARE_WEEKDAY_RE = re.compile(r"(?:周|星期|礼拜)\s*([一二三四五六日天])")


def _month_end(day: date) -> date:
    """当月最后一天。用下月 1 号减一天算，闰年与大小月都不用自己判。"""
    if day.month == 12:
        first_next = date(day.year + 1, 1, 1)
    else:
        first_next = date(day.year, day.month + 1, 1)
    return first_next - timedelta(days=1)


def _month_start(day: date) -> date:
    return date(day.year, day.month, 1)


def _parse_iso(text: str) -> dict | None:
    m = _ISO_RE.search(text)
    if not m:
        return None
    try:
        got = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None  # 「2026-02-31」这类不合法日期按没解析出来处理
    return {"date": got.isoformat(), "precision": "day", "matched": m.group(0), "rule": "iso"}


def _weekday_in_week(monday: date, weekday: int | None) -> date:
    """周内某天。`weekday is None` 表示只说了「本周/下周」，取该周周日。"""
    return monday + timedelta(days=6 if weekday is None else weekday)


def resolve(text: str | None, *, now: datetime | date | None = None) -> dict | None:
    """把一句自然语言的到期说法解析成 `{date, precision, matched, rule}`。

    解析不出返回 `None`。`now` 只在测试与回放时传，正常调用取本机当天。
    """
    if not text or not isinstance(text, str):
        return None
    if isinstance(now, datetime):
        today = now.date()
    elif isinstance(now, date):
        today = now
    else:
        today = datetime.now().date()

    iso = _parse_iso(text)
    if iso is not None:
        return iso

    m = _NEXT_MONTH_DAY_RE.search(text)
    if m:
        nxt = _month_start(_month_end(today) + timedelta(days=1))
        try:
            got = nxt.replace(day=int(m.group(1)))
        except ValueError:  # 「下个月 31 号」而那个月只有 30 天：解析不出比给个错日子好
            return None
        return {"date": got.isoformat(), "precision": "day",
                "matched": m.group(0), "rule": "next_month_day"}

    m = _MONTH_DAY_RE.search(text)
    if m:
        try:
            got = date(today.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
        if got < today:  # 只向前看：今年的 3 月 5 日已经过了，指的就是明年那天
            try:
                got = got.replace(year=got.year + 1)
            except ValueError:  # 2 月 29 日
                return None
        return {"date": got.isoformat(), "precision": "day",
                "matched": m.group(0), "rule": "month_day"}

    monday = today - timedelta(days=today.weekday())

    m = _NEXT_NEXT_WEEK_RE.search(text)
    if m:
        wd = _WEEKDAY.get(m.group(1)) if m.group(1) else None
        return {"date": _weekday_in_week(monday + timedelta(days=14), wd).isoformat(),
                "precision": "week" if wd is None else "day",
                "matched": m.group(0), "rule": "next_next_week"}

    m = _NEXT_WEEK_RE.search(text)
    if m:
        wd = _WEEKDAY.get(m.group(1)) if m.group(1) else None
        return {"date": _weekday_in_week(monday + timedelta(days=7), wd).isoformat(),
                "precision": "week" if wd is None else "day",
                "matched": m.group(0), "rule": "next_week"}

    m = _THIS_WEEK_RE.search(text)
    if m:
        wd = _WEEKDAY.get(m.group(1)) if m.group(1) else None
        return {"date": _weekday_in_week(monday, wd).isoformat(),
                "precision": "week" if wd is None else "day",
                "matched": m.group(0), "rule": "this_week"}

    m = _WEEKEND_RE.search(text)
    if m:
        # 「周末」= 本周的周日；今天就是周日则算今天。
        return {"date": _weekday_in_week(monday, 6).isoformat(),
                "precision": "day", "matched": m.group(0), "rule": "weekend"}

    m = _MONTH_END_RE.search(text)
    if m:
        return {"date": _month_end(today).isoformat(), "precision": "month",
                "matched": m.group(0), "rule": "month_end"}

    m = _YEAR_END_RE.search(text)
    if m:
        return {"date": date(today.year, 12, 31).isoformat(), "precision": "month",
                "matched": m.group(0), "rule": "year_end"}

    m = _NEXT_MONTH_RE.search(text)
    if m:
        # 「下个月」没说日，取下月 1 号之前的那一天没有意义，取同月同日更贴用户原意，
        # 但 31 号会溢出，夹到当月最后一天。精度标 month，调用方不该说成某一天到期。
        nxt = _month_start(_month_end(today) + timedelta(days=1))
        try:
            got = nxt.replace(day=min(today.day, _month_end(nxt).day))
        except ValueError:
            got = nxt
        return {"date": got.isoformat(), "precision": "month",
                "matched": m.group(0), "rule": "next_month"}

    for word, offset in _DAY_OFFSET:
        if word in text:
            return {"date": (today + timedelta(days=offset)).isoformat(),
                    "precision": "day", "matched": word, "rule": "relative_day"}

    m = _REL_DAYS_RE.search(text)
    if m:
        return {"date": (today + timedelta(days=int(m.group(1)))).isoformat(),
                "precision": "day", "matched": m.group(0), "rule": "n_days_later"}

    m = _BARE_WEEKDAY_RE.search(text)
    if m:
        got = _weekday_in_week(monday, _WEEKDAY[m.group(1)])
        if got < today:  # 裸写的「周五」指下一个周五，不是已经过去的那个
            got += timedelta(days=7)
        return {"date": got.isoformat(), "precision": "day",
                "matched": m.group(0), "rule": "next_weekday"}

    return None


def days_until(resolved: dict | None, *, now: datetime | date | None = None) -> int | None:
    """离到期还有几天（负数=已逾期）。解析不出返回 None，不返回 0。"""
    if not resolved:
        return None
    if isinstance(now, datetime):
        today = now.date()
    elif isinstance(now, date):
        today = now
    else:
        today = datetime.now().date()
    try:
        target = date.fromisoformat(resolved["date"])
    except (KeyError, ValueError):
        return None
    return (target - today).days
