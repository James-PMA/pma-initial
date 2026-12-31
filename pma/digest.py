"""每日巡检（P7 第二部分）。

一次巡检回答三件事：**有没有该看的洞察、有没有快到期的任务、以及「没什么可说」本身
是不是可信的**。第三件最容易被忽略——一份「今日无事」如果只是因为它什么都没查，
那比不巡检更坏。所以返回体里必须带上扫描规模与解析失败的条目数。

## 读与写分开

`daily_digest(scan=False)` **只读**：汇总库里已有的 `pending` 洞察 + 任务到期情况，
不生成、不写库、不写审计。生成走 `scan=True`（对应 `POST /digest/scan`）。

理由不是洁癖：这个函数会被 `GET /digest` 与 MCP 工具每天调用多次，而生成洞察会
往 `insights` 表写入并落审计。让 GET 带写副作用，等于「看一眼」就改变了系统状态，
而且去重键（`rule` + `topic_key`）会让第二次调用静默返回 0 条——看起来像「今天没有
新问题」，其实是「今天已经生成过了」。

## 到期判断

`tasks.due_time` 存的是用户原话（`周五`/`月底`/`明天上午十点`），交给 `duetime.resolve`
解析成具体日期。解析不出的（`越快越好`）进 `tasks.unknown_time`，**不算到期**：
拿不到日期就报「快到期」等于编一个时间出来（与 P4 同一条理由）。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from . import audit, cards, duetime, insights, status
from .audit import DEFAULT_ACTOR
from .config import API_SCHEMA_VERSION, CONFIG
from .proactivity import CLOSED_TASK_STATUSES

# 规则 → 用户能看懂的说法。没登记的规则退回规则名本身：宁可显示 `some_new_rule`，
# 也不要猜它的中文含义后把「算出来的判断」说成另一件事。
RULE_LABELS = {
    "budget_balance_conflict": "预算余额冲突",
    "budget_execution_conflict": "预算执行冲突",
    "cloud_blind_spot": "盲区提示",
    "duplicate_record": "重复记录",
}

# headline 的「预算冲突」桶：两条规则都是钱对不上，合成一个数才符合用户口中的
# 「发现几条预算冲突」；分开报会让同一件事在句子里出现两遍。
_BUDGET_RULES = ("budget_balance_conflict", "budget_execution_conflict")

def _now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _iso(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


def _recent_cards(conn, *, limit: int) -> list[dict]:
    """巡检的扫描池：最近 `limit` 张事件索引卡。

    用 `event_time` 排序而不是 `created_at`：补录一张上个月的会议记录时，
    它该按「会议发生在什么时候」进窗口，而不是按「什么时候被录进来」。
    跳过转述副本（`cards.IS_NOT_COPY_SQL`）——副本与正本讲同一件事，
    两张一起进规则会把同一句话当成两个来源。
    """
    rows = conn.execute(
        f"""
        SELECT c.id, c.title, c.summary, c.sensitivity, c.state,
               c.event_time, c.meta_json, c.source
          FROM cards c
         WHERE c.kind = 'event_index' AND {cards.IS_NOT_COPY_SQL}
         ORDER BY c.event_time DESC, c.created_at DESC
         LIMIT ?
        """,
        (max(1, int(limit)),),
    ).fetchall()
    out = []
    for row in rows:
        try:
            meta = json.loads(row["meta_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        out.append({
            "card_id": row["id"],
            "kind": "event_index",
            "title": row["title"],
            "summary": row["summary"],
            "sensitivity": row["sensitivity"],
            "state": row["state"],
            "event_time": row["event_time"],
            "meta": meta if isinstance(meta, dict) else {},
            "geo": (meta or {}).get("geo") if isinstance(meta, dict) else None,
        })
    return out


def _window_for(precision: str, *, horizon_days: int, month_horizon_days: int) -> int:
    """该条目的到期窗口（天）。

    月精度单独放宽（P7.1 / P3）：「月底」解析成月末那天，若也按 3 天窗口，它只会在
    最后三天才出现 —— 而「月底前提交评审材料」需要提前准备，提前 7 天提醒才有用。
    日/周精度维持原窗口：周精度已经自带「到周末」的余量，再放宽会和「本月内」混在一起。

    取 `max` 而不是直接换值：调用方显式把通用窗口开大（如排查时传 30 天）时，
    月精度不该反而更窄 —— 那会让「都给我列出来」变成「月度事项只到 7 天」。
    """
    if precision == "month":
        return max(horizon_days, month_horizon_days)
    return horizon_days


def _task_outlook(conn, *, now: datetime, horizon_days: int, month_horizon_days: int,
                  exposure: str) -> dict:
    """任务到期情况：`due` 是能算出日期的，`unknown_time` 是算不出日期的。

    两类分开报的原因见模块 docstring：把「解析不出」混进「到期」会让提醒变成噪声，
    彻底不报又会让用户以为「没有待办」。
    """
    placeholders = ",".join("?" for _ in CLOSED_TASK_STATUSES)
    rows = conn.execute(
        f"""
        SELECT t.id, t.title, t.status, t.due_time, t.card_id, t.sensitivity
          FROM tasks t
         WHERE t.due_time IS NOT NULL AND t.due_time != ''
           AND t.status NOT IN ({placeholders})
         ORDER BY t.due_time, t.id
        """,
        CLOSED_TASK_STATUSES,
    ).fetchall()

    due, unknown = [], []
    withheld = 0
    for task in rows:
        # 云视角只看得到 api_ok 的任务：任务标题里常带客户名与承诺内容，
        # 与卡片的敏感级口径保持一致（D-085）。
        if exposure == "cloud" and task["sensitivity"] != "api_ok":
            withheld += 1
            continue
        resolved = duetime.resolve(task["due_time"], now=now)
        if resolved is None:
            unknown.append({
                "task_id": task["id"],
                "title": task["title"],
                "status": task["status"],
                "due_time": task["due_time"],
                "reason": "due_time 无法解析成日期，不判断是否到期",
            })
            continue
        left = duetime.days_until(resolved, now=now)
        window = _window_for(resolved["precision"], horizon_days=horizon_days,
                             month_horizon_days=month_horizon_days)
        if left > window:
            continue
        due.append({
            "task_id": task["id"],
            "title": task["title"],
            "status": task["status"],
            "due_time": task["due_time"],
            "due_date": resolved["date"],
            "precision": resolved["precision"],
            "matched": resolved["matched"],
            "days_left": left,
            "window_days": window,
            "bucket": "overdue" if left < 0 else ("today" if left == 0 else "soon"),
            "card_id": task["card_id"],
        })

    # 按剩余天数排，同一天按标题：用户按列表从上往下做，同一天内按标题比按 id 稳定。
    due.sort(key=lambda item: (item["days_left"], item["title"], item["task_id"]))

    # 计数按「精度 × 剩余天数」分桶，五种互斥、相加等于 len(due)：
    # today 只认日精度 —— 「本周」在周日算出来也是 0 天，混进「今天到期」会让一句话
    # 里同时出现 5 项而其中 4 项其实是「本周内」（实测 2026-11-01 踩到）。
    today = sum(1 for i in due if i["days_left"] == 0 and i["precision"] == "day")
    period_week = sum(1 for i in due
                      if i["days_left"] == 0 and i["precision"] == "week")
    period_month = sum(1 for i in due
                       if i["days_left"] == 0 and i["precision"] == "month")
    month_soon = sum(1 for i in due
                     if 0 < i["days_left"] <= i["window_days"]
                     and i["precision"] == "month")
    # `soon` 只数日/周精度：月精度有自己的条目，合成一个数会让「N 项 3 天内到期」
    # 这句话说谎（实际可能是 7 天内的月底任务）。
    # 判据用条目自己的 `window_days` 而不是配置值：调用方显式开大窗口时，
    # 有效窗口就是开大后的值，拿配置值数会把已列入 `due` 的条目算成 0（实测踩过）。
    soon = sum(1 for i in due
               if 0 < i["days_left"] <= i["window_days"] and i["precision"] != "month")

    counts = {
        "overdue": sum(1 for item in due if item["bucket"] == "overdue"),
        "today": today,
        "period_end_week": period_week,
        "period_end_month": period_month,
        "soon": soon,
        "month_soon": month_soon,
        "unknown_time": len(unknown),
        "scanned": len(rows),
        # 被视角挡下的条目数。不报这个数的话，云视角会看到「没有临近到期的任务」，
        # 而那只是「你看不到」—— 把「看不见」说成「没有」是另一种假信息。
        "withheld_local_only": withheld,
    }
    return {"due": due, "unknown_time": unknown, "counts": counts,
            "windows": {"day": horizon_days, "week": horizon_days,
                        "month": month_horizon_days}}


def _pending(conn, *, exposure: str, limit: int) -> dict:
    """待处理洞察的汇总与条目。

    **计数与条目分开查**：`list_insights` 的 `count` 是这一页的条数（`limit` 之后），
    拿它当总数会让 headline 在洞察多于 `limit` 时少报——「发现 1 条冲突」而实际有 5 条，
    比不报更误导。所以总数与按规则分布都走独立的聚合查询，`items` 只管展示。
    """
    scope = " AND sensitivity = 'api_ok'" if exposure == "cloud" else ""
    total = conn.execute(
        f"SELECT COUNT(*) FROM insights WHERE status = 'pending'{scope}").fetchone()[0]
    by_rule = {row["rule"]: row["n"] for row in conn.execute(
        f"SELECT rule, COUNT(*) AS n FROM insights WHERE status = 'pending'{scope}"
        f" GROUP BY rule").fetchall()}
    by_claim = {row["claim_kind"]: row["n"] for row in conn.execute(
        f"SELECT claim_kind, COUNT(*) AS n FROM insights WHERE status = 'pending'{scope}"
        f" GROUP BY claim_kind").fetchall()}
    page = insights.list_insights(conn, status="pending", limit=limit,
                                  exposure=exposure, prioritize_items=True)
    return {
        "count": total,
        "by_rule": by_rule,
        "by_claim_kind": {kind: by_claim.get(kind, 0) for kind in insights.CLAIM_KINDS},
        "items": page["items"],
        "shown": len(page["items"]),
        # 四因子重排的统计：折叠了几条、几条超过 30 天。必须随条目一起返回，
        # 否则「只露 3 条」会被读成「只有 3 条」（D-241）。
        "priority": page.get("priority"),
        "filtered_local_only": page.get("filtered_local_only", 0),
    }


def _task_clause(counts: dict, *, horizon_days: int, month_horizon_days: int) -> str:
    """把互斥的几桶拼成一句话。桶之间不重叠，所以加总等于「列入到期的条数」。"""
    tail = []
    if counts["today"]:
        tail.append(f"{counts['today']} 项今天到期")
    if counts["period_end_week"]:
        tail.append(f"{counts['period_end_week']} 项本周内到期（今天就是本周最后一天）")
    if counts["period_end_month"]:
        tail.append(f"{counts['period_end_month']} 项本月内到期（今天就是本月最后一天）")
    if counts["soon"]:
        tail.append(f"{counts['soon']} 项 {horizon_days} 天内到期")
    if counts["month_soon"]:
        tail.append(f"{counts['month_soon']} 项 {month_horizon_days} 天内到期的月度事项")
    return "、".join(tail)


def _headline(*, pending: dict, tasks: dict, scan: dict | None,
              horizon_days: int, month_horizon_days: int,
              status_block: dict | None = None) -> str:
    by_rule = pending["by_rule"]
    budget = sum(by_rule.get(rule, 0) for rule in _BUDGET_RULES)
    blind = by_rule.get("cloud_blind_spot", 0)
    # 重复记录单独报，不并进「其他提醒」：它是一条可执行的建议（合并或改名），
    # 而「其他提醒」是个筐，放进去用户就不知道该做什么。
    dup = by_rule.get("duplicate_record", 0)
    others = pending["count"] - budget - blind - dup

    parts = [f"今日导师提醒：发现 {budget} 条预算冲突，{blind} 条盲区提示"]
    if dup:
        parts.append(f"{dup} 对疑似重复记录")
    if others > 0:
        parts.append(f"{others} 条其他提醒")
    text = "，".join(parts) + "。"
    # 折叠与过期要说出来，但只说数字、不再复述内容：一句「另有 4 条同规则已折叠」
    # 既解释了为什么条目比计数少，也不把同一句话换成五个主语再念一遍（D-241）。
    priority = pending.get("priority") or {}
    folded, expired = priority.get("collapsed_same_rule", 0), priority.get("expired", 0)
    if folded or expired:
        bits = []
        if folded:
            bits.append(f"{folded} 条同规则已折叠")
        if expired:
            bits.append(f"{expired} 条超过 {priority.get('expire_days', 30)} 天不再默认列出")
        text += "（" + "，".join(bits) + "）。"

    counts = tasks["counts"]
    clause = _task_clause(counts, horizon_days=horizon_days,
                          month_horizon_days=month_horizon_days)
    if counts["overdue"]:
        text += f"任务里有 {counts['overdue']} 项已逾期"
        text += ("，" + clause if clause else "") + "。"
    elif clause:
        text += f"任务里有 {clause}。"
    else:
        text += "没有临近到期的任务。"

    if counts["unknown_time"]:
        text += f"另有 {counts['unknown_time']} 项任务的时间说法解析不出，未计入到期。"
    if counts["withheld_local_only"]:
        text += f"另有 {counts['withheld_local_only']} 项任务仅在本机可见，未列出。"

    if scan is not None:
        text += (f"本次扫描了最近 {scan['cards_scanned']} 张事件卡"
                 f"（不含转述副本），新增 {scan['generated']} 条洞察。")
    # P9.3：过期状态卡单独说一句。它不属于「任务到期」，也不属于「洞察」——
    # 它是「这条记忆可能已经不是事实了」，是三类里最容易被误信的。
    if status_block and status_block.get("count"):
        oldest = status_block["items"][0]
        text += (f"另有 {status_block['count']} 张状态卡超过 "
                 f"{status_block['stale_after_days']:g} 天未更新"
                 f"（最久：{oldest['title'][:30]}，{oldest['days_since_update']:.1f} 天），"
                 "引用前先核对。")
    return text


def daily_digest(conn, *, now: datetime | None = None, exposure: str = "local",
                 scan: bool = False, scan_limit: int | None = None,
                 horizon_days: int | None = None, month_horizon_days: int | None = None,
                 limit: int = 20, actor: str = DEFAULT_ACTOR) -> dict:
    """生成一份巡检。`scan=False` 时全程只读。"""
    now = now or _now()
    horizon = CONFIG.digest_due_horizon_days if horizon_days is None else int(horizon_days)
    month_horizon = (CONFIG.digest_month_horizon_days if month_horizon_days is None
                     else int(month_horizon_days))
    pool_limit = CONFIG.digest_scan_limit if scan_limit is None else int(scan_limit)

    scan_info = None
    if scan:
        pool = _recent_cards(conn, limit=pool_limit)
        res = insights.generate_insights(conn, cards=pool, actor=actor, exposure=exposure)
        scan_info = {
            "cards_scanned": len(pool),
            "cards_considered": res["cards_considered"],
            "generated": res["generated"],
            "skipped": res["skipped"],
            "rules_fired": res["rules_fired"],
            "withheld_local_only": res.get("withheld_local_only", 0),
            "pool_limit": pool_limit,
        }
        audit.append(
            action="digest.scan",
            target=f"digest/{now.date().isoformat()}",
            detail=(f"exposure={exposure} pool={len(pool)}/{pool_limit} "
                    f"generated={res['generated']} skipped={res['skipped']} "
                    f"rules={res['rules_fired'] or '-'}"),
            actor=actor,
        )

    pending = _pending(conn, exposure=exposure, limit=limit)
    tasks = _task_outlook(conn, now=now, horizon_days=horizon,
                          month_horizon_days=month_horizon, exposure=exposure)
    status_block = status.stale_cards(conn, now=now, exposure=exposure)

    limitations = [
        "到期判断只依据 tasks.due_time 的原文解析；解析不出的条目列在 "
        "tasks.unknown_time，不当作到期，也不当作没有。",
        f"窗口按精度分档：日/周精度 {horizon} 天，月精度 {month_horizon} 天"
        "（「月底」解析成月末那天，按 3 天窗口只会在最后三天出现）。"
        "「今天到期」只算日精度的条目，周/月精度另计——它们在期末当天算出 0 天，"
        "但原文说的是「本周内」「本月内」。",
        f"扫描池是最近 {pool_limit} 张事件卡（按 event_time 倒序，排除转述副本），"
        "不是全库全量。",
        "不读日历：节假日与调休不参与判断，「下周」按自然周算。",
    ]
    if not scan:
        limitations.append(
            "本次未跑生成（scan=false）：只汇总已有 pending 洞察，"
            "「没有新洞察」不等于「没有新问题」。")

    return {
        "schema_version": API_SCHEMA_VERSION,
        "generated_at": _iso(now),
        "date": now.date().isoformat(),
        "exposure": exposure,
        "text": _headline(pending=pending, tasks=tasks, scan=scan_info,
                          horizon_days=horizon, month_horizon_days=month_horizon,
                          status_block=status_block),
        "scan": scan_info,
        "insights": pending,
        "tasks": tasks,
        # P9.3：状态卡陈旧清单。单独一段而不是塞进 insights：
        # 它的解法是「去更新那张卡」，不是「处理一条洞察」。
        "status_cards": status_block,
        "rule_labels": RULE_LABELS,
        "limitations": limitations,
    }


# 精度标签：「月底」解析成 11-30，但原文说的是「这个月内」，显示时要说回原文的意思，
# 否则用户会以为系统认定了某一天到期。
_PRECISION_LABEL = {"day": "当天", "week": "当周末", "month": "当月内"}


def as_text(digest: dict) -> str:
    """把巡检渲染成给人看的几行字（MCP 与命令行共用）。"""
    lines = [digest["text"]]
    if digest["insights"]["items"]:
        lines.append("\n待处理洞察：")
        for item in digest["insights"]["items"][:5]:
            label = RULE_LABELS.get(item["rule"], item["rule"])
            lines.append(f"- [{label}/{item['claim_kind']}] {item['content'][:80]}")
    if digest["tasks"]["due"]:
        lines.append("\n到期任务：")
        for task in digest["tasks"]["due"][:5]:
            sign = "逾期" if task["days_left"] < 0 else "剩余"
            days = abs(task["days_left"])
            lines.append(f"- {task['title'][:40]}"
                         f"（{task['due_date']} {_PRECISION_LABEL.get(task['precision'], '')}"
                         f"，{sign} {days} 天）")
    if digest["tasks"]["unknown_time"]:
        lines.append(f"\n时间不明：{len(digest['tasks']['unknown_time'])} 项"
                     f"（例：{digest['tasks']['unknown_time'][0]['due_time']}）")
    status_block = digest.get("status_cards") or {}
    if status_block.get("count"):
        lines.append("\n状态卡过期（引用前先核对）：")
        for item in status_block["items"][:5]:
            lines.append(f"- {item['title'][:40]}"
                         f"（{item['days_since_update']:.1f} 天未更新，"
                         f"上次 {item['updated_at'][:10]}）")
    return "\n".join(lines)
