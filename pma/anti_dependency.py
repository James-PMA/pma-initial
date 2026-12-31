"""反依赖指标（P6 第三部分：影响日志 + 自主性度量）。

这两个指标回答的是同一个问题的两面：

- `autonomy_ratio`：**用户还需要自己做多少事**。比例高 = 这套东西没帮上忙；
  比例低 = 用户已经把判断交出去了。
- `intervention_rate`：**用户还愿不愿意反对**。比例极低 = 过度信任（提议照单全收，
  说明人已经不在环里了）；比例极高 = Agent 价值不足（提的大多不对）。

两者单独看都会误导：只看 autonomy 低就说「好」，那是把依赖当成了成功；
只看 intervention 高就说「坏」，那是把用户在环里当成了失败。所以输出里两者并列，
并各自带上样本量与口径限制。

## 口径必须先说清楚，否则数字没有意义

`autonomy_ratio` 的**日级归属**是刻意的粗糙：审计里没有「这次 delegate 服务于哪个任务」
的字段，任何更细的归属都要靠猜。所以口径是：

> 任务完成当天，若当天有任何一次 `delegate.call`，该任务计为「协助完成」；否则计为「独立完成」。

这条口径会低估自主性（一次调用会「污染」当天全部任务），正因为方向明确（偏保守），
所以它更适合当上限而不是精确值。写进 `limitations` 与报告，不用它去下强结论。

## 为什么从 `audit` 表读而不是翻 JSONL

跨天要遍历 `audit-YYYY-MM-DD.jsonl` 并逐行解析 JSON，成本随历史线性增长；
而 `audit` 表是同一份数据的镜像，一条 SQL 就能按 action 与时间聚合。
代价是镜像可能缺行（P3.5 的 `db_indexed=false`），所以这里只用它做**聚合计数**，
不用它做逐条归因 —— 逐条归因该走 `audit.read_attribution()`。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .config import API_SCHEMA_VERSION, CONFIG

# 样本量低于这个数就不给「过度信任 / 价值不足」的结论：3 次里否掉 1 次是 33%，
# 但那个数字说明不了任何事。
MIN_PROPOSALS_FOR_SIGNAL = 3


def _now() -> datetime:
    return datetime.now(timezone.utc).astimezone()


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def _delegate_days(conn, since: str) -> list[str]:
    """窗口内出现过 `delegate.call` 的日期（本地时区，YYYY-MM-DD）。"""
    rows = conn.execute(
        "SELECT DISTINCT substr(ts, 1, 10) AS day FROM audit"
        " WHERE action = 'delegate.call' AND ts >= ? ORDER BY day", (since,)).fetchall()
    return [r["day"] for r in rows]


def autonomy_ratio(conn, *, days: int | None = None) -> dict:
    """过去 N 天完成的任务里，「当天没有 delegate 调用」的比例。"""
    window = int(days or CONFIG.anti_dependency_window_days)
    cutoff = _iso(_now() - timedelta(days=window))
    rows = conn.execute(
        "SELECT id, updated_at FROM tasks WHERE status = 'done' AND updated_at >= ?",
        (cutoff,)).fetchall()
    delegate_days = set(_delegate_days(conn, cutoff))

    autonomous, assisted = [], []
    for row in rows:
        day = (row["updated_at"] or "")[:10]
        (assisted if day in delegate_days else autonomous).append(row["id"])

    total = len(rows)
    ratio = round(len(autonomous) / total, 3) if total else None
    return {
        "window_days": window,
        "since": cutoff,
        "ratio": ratio,
        "tasks_total": total,
        "autonomous": len(autonomous),
        "assisted": len(assisted),
        "delegate_days": sorted(delegate_days),
        "method": "day_level",
        "limitations": [
            "按天归属：任务完成当天只要有一次 delegate 调用，该任务即计为「协助完成」",
            "审计里没有「这次调用服务于哪个任务」的字段，更细的归属需要新增关联，本轮不做",
        ],
    }


def intervention_metrics(conn, *, days: int | None = None) -> dict:
    """用户修改或拒绝了 Agent 提议的比例。"""
    window = int(days or CONFIG.anti_dependency_window_days)
    cutoff = _iso(_now() - timedelta(days=window))

    insights_total = conn.execute(
        "SELECT COUNT(*) FROM insights WHERE created_at >= ?", (cutoff,)).fetchone()[0]
    dismissed = conn.execute(
        "SELECT COUNT(*) FROM insights WHERE status = 'dismissed' AND updated_at >= ?",
        (cutoff,)).fetchone()[0]
    edited = conn.execute(
        "SELECT COUNT(*) FROM insights WHERE status = 'adopted'"
        " AND user_feedback IS NOT NULL AND TRIM(user_feedback) <> ''"
        " AND updated_at >= ?", (cutoff,)).fetchone()[0]

    proposals_total = conn.execute(
        "SELECT COUNT(*) FROM capability_proposals WHERE created_at >= ?", (cutoff,)).fetchone()[0]
    rejected = conn.execute(
        "SELECT COUNT(*) FROM capability_proposals WHERE status = 'rejected'"
        " AND updated_at >= ?", (cutoff,)).fetchone()[0]

    proposals = insights_total + proposals_total
    interventions = dismissed + edited + rejected
    rate = round(interventions / proposals, 3) if proposals else None
    return {
        "window_days": window,
        "since": cutoff,
        "intervention_rate": rate,
        "proposals_total": proposals,
        "interventions": interventions,
        "breakdown": {
            "insights_total": insights_total,
            "insights_dismissed": dismissed,
            "insights_adopted_with_feedback": edited,
            "capability_proposals_total": proposals_total,
            "capability_proposals_rejected": rejected,
        },
        "limitations": [
            "采纳但改了口径（user_feedback 非空）计为一次干预：用户表达了不同看法",
            "能力提议的「确认」与「否决」之间没有第三种意见，强制的二选一会略高估干预",
        ],
    }


def _signals(intervention: dict) -> list[dict]:
    """把比率翻译成可执行的提醒。样本不足时明确说「不下结论」。"""
    rate = intervention["intervention_rate"]
    proposals = intervention["proposals_total"]
    if rate is None:
        return [{"code": "no_signal", "level": "info",
                 "message": "窗口内还没有任何提议，无法判断协作是否失衡"}]
    if proposals < MIN_PROPOSALS_FOR_SIGNAL:
        return [{"code": "insufficient_sample", "level": "info",
                 "message": (f"窗口内只有 {proposals} 条提议（少于 {MIN_PROPOSALS_FOR_SIGNAL}），"
                             f"干预率 {rate} 不构成结论")}]
    out = []
    if rate < CONFIG.intervention_low:
        out.append({
            "code": "over_trust",
            "level": "warn",
            "message": (f"干预率 {rate} 低于 {CONFIG.intervention_low}：提议几乎从不被反对。"
                        "需要检查用户是否还在逐条判断，还是已经默认接受"),
        })
    elif rate > CONFIG.intervention_high:
        out.append({
            "code": "agent_under_valued",
            "level": "warn",
            "message": (f"干预率 {rate} 高于 {CONFIG.intervention_high}：提议大多被否或改写。"
                        "生成规则本身可能不贴合实际判断"),
        })
    return out


def anti_dependency_report(conn, *, days: int | None = None) -> dict:
    """两个指标 + 影响日志摘要 + 信号。"""
    autonomy = autonomy_ratio(conn, days=days)
    intervention = intervention_metrics(conn, days=days)
    impacts = conn.execute(
        "SELECT action, COUNT(*) AS n FROM insight_impacts GROUP BY action").fetchall()
    return {
        "schema_version": API_SCHEMA_VERSION,
        "autonomy": autonomy,
        "dependence": intervention,
        "impact_log": {row["action"]: row["n"] for row in impacts},
        "signals": _signals(intervention),
        "note": ("autonomy 低不等于成功、intervention 高不等于失败；两者要一起看，"
                 "且都受日级归属与样本量的限制。"),
    }
