"""批量摄入：把「一段一段的文本」变成卡片（P8 第三部分）。

## 为什么需要这个入口

P1–P7 的所有卡片都来自一次一次的手工 `POST /cards`，结果是「系统能用，但库里
只有一百来张卡」—— 检索、冲突检测、巡检全都在同一小撮种子上空转。
用户手里真正有的是聊天记录和工作笔记，它们的形状是「一次一批」，
不是一个已经切成标题/摘要/事件时间的结构化载荷。

所以这个模块只做一件事：**猜出最小可用的结构，剩下的交给 `create_card`**。

## 猜的边界

- **标题**取第一行非空文本，去掉 Markdown 前缀，截到 60 字。猜错的代价很小
  （标题是检索的提示，不是唯一依据），猜不出来的代价很大（整条被拒），所以宁可截断。
- **事件时间**只认**显式日期**（`2026-10-15` / `10月15日` / `2026年10月15日`），
  不认「明天」「上周五」这类相对词。理由：一条写在三个月前的笔记里出现「明天」，
  它指的是那天的明天，而相对词解析只能按「现在」算 —— 猜出来的时间是错的，
  而错的时间会直接污染「同月同主题」这个判据（D-100）。
  猜不出就用调用方给的默认值，并在结果里标 `event_time_source`。
- **meta**不在本模块提取：`create_card` 已经在写入时跑一遍 `extract_meta`，
  在这里再跑一遍就是两套口径。
"""
from __future__ import annotations

import json
import re
from datetime import datetime, time, timedelta, timezone

from . import audit
from .cards import RuleConflict, create_card
from .config import CONFIG
from .schema import ValidationError

# 单批上限放在 config（`batch_ingest_max_items`）：校验层要用同一个数字，
# 两处各写一个 200 的那天，就是「校验放过了 250 条、写入层按 200 截断」的那天。
TITLE_SOFT_MAX = 60

_MD_PREFIX = re.compile(r"^[#>\-*+\s]+")
_DATE_FULL = re.compile(r"(?<!\d)(20\d{2})\s*[-/年]\s*(\d{1,2})\s*[-/月]\s*(\d{1,2})\s*[日号]?")
_DATE_MONTH_DAY = re.compile(r"(?<!\d)(\d{1,2})\s*月\s*(\d{1,2})\s*[日号]")


def _local_tz() -> timezone:
    fixed = datetime.now().astimezone().tzinfo
    return fixed if fixed is not None else timezone(timedelta(hours=8))


def title_of(text: str, index: int) -> str:
    """取第一条非空行当标题；取不到就给一个带序号的兜底名（不拒绝整条）。"""
    for line in text.splitlines():
        cleaned = _MD_PREFIX.sub("", line).strip()
        if cleaned:
            return cleaned[:min(TITLE_SOFT_MAX, CONFIG.max_title_chars)]
    return f"批量摄入第 {index + 1} 条"


def event_time_of(text: str, fallback: str, *, now: datetime | None = None) -> tuple[str, str]:
    """返回 `(ISO 时间, 来源)`。来源只有三种：`default` / `text_date` / `now`。

    显式日期只用来定**日期**，时辰统一记 10:00 —— 原文没写到几点，
    编一个更细的时间会让「几点开的会」这类问题得到假答案。
    """
    now = now or datetime.now(_local_tz())

    match = _DATE_FULL.search(text) or _DATE_MONTH_DAY.search(text)
    if match:
        groups = match.groups()
        try:
            if len(groups) == 3:
                year, month, day = (int(x) for x in groups)
            else:
                month, day = (int(x) for x in groups)
                year = now.year
            stamp = datetime.combine(datetime(year, month, day).date(),
                                     time(10, 0), tzinfo=_local_tz())
        except ValueError:
            # 2 月 30 日这种：认不出来就退回默认，不静默改用另一个日期
            pass
        else:
            return stamp.isoformat(), "text_date"

    if fallback:
        return fallback, "default"
    return now.isoformat(), "now"


def build_payload(text: str, *, index: int, source: str, sensitivity: str | None,
                  event_type: str, event_time: str | None,
                  now: datetime | None = None) -> tuple[dict, str]:
    """拼一张卡的载荷，并返回 `event_time_source`。"""
    stamp, source_of_time = event_time_of(text, event_time or "", now=now)
    payload = {
        "schema_version": "p3.0",
        "source": source,
        "event": {
            "title": title_of(text, index),
            # 摘要就是原文本身（截到上限）：这些笔记没有「摘要」，硬造一句
            # 概括等于让模型替用户写一段可能会错的内容。原文才是可核对的东西。
            "summary": text[:CONFIG.max_summary_chars],
            "event_type": event_type,
            "state": "active",
            "importance": 0.6,
            "confidence": 0.6,
            "event_time": stamp,
        },
        "raw": text,
    }
    if sensitivity:
        payload["sensitivity"] = sensitivity
    return payload, source_of_time


def batch_ingest(conn, embedder, texts: list[str], *, source: str = "batch_ingest",
                 sensitivity: str | None = None, event_type: str = "event",
                 event_time: str | None = None, actor: str = "agent",
                 entities: list[list[dict] | None] | None = None,
                 now: datetime | None = None) -> dict:
    """逐条建卡。单条失败不中断整批 —— 但失败的那条必须带着原因出现在结果里。

    「不中断」是有代价的：调用方会拿到 `created=7 failed=3` 而不是一个异常。
    代价换来的东西是「8 条写进去了」，而中断换来的只是「一条都没写，然后你重试
    整批、重复的那 7 条走一遍去重」。既然去重是幂等的，这里就选前者。

    `entities` 与 `texts` 等长（形状已由 `validate_batch_ingest_payload` 校验）。
    不传就等价于每条都没有实体 —— 那样这些卡在 `card_entities` 里是空的，
    `edges.ENTITY_EDGES` 的整条链路（人物/地点过滤、图扩展）对它们不生效。

    形状错误（空串、超长、类型不对）不在这里处理：那是**请求**的错误，
    由 `validate_batch_ingest_payload` 在写任何东西之前一次性拒掉。
    """
    items: list[dict] = []

    for index, text in enumerate(texts):
        payload, time_source = build_payload(
            text, index=index, source=source, sensitivity=sensitivity,
            event_type=event_type, event_time=event_time, now=now,
        )
        group = (entities[index] if entities else None) or []
        if group:
            payload["event"]["entities"] = group
        entry = {
            "index": index,
            "title": payload["event"]["title"],
            "chars": len(text),
            "event_time": payload["event"]["event_time"],
            "event_time_source": time_source,
        }
        try:
            result = create_card(conn, embedder, payload, actor=actor)
        except RuleConflict as exc:
            # 规则类卡撞上已有规则（create_card 的建卡查重闸）：这把不是系统错，
            # 是「库里已有类似规则」的判定，判定与候选要原样交回调用方。
            # 以前它落进下面的 except Exception，被标成 write_failed，
            # 调用方看不到撞的是哪张卡、覆盖率多少，只能盲猜措辞重试。
            entry.update({"status": "failed", "error": "rule_conflict",
                          "message": exc.advice, "verdict": exc.verdict,
                          "candidates": exc.candidates})
            items.append(entry)
            continue
        except (ValidationError, ValueError) as exc:
            entry.update({"status": "failed",
                          "error": getattr(exc, "code", type(exc).__name__),
                          "message": getattr(exc, "message", str(exc))})
            items.append(entry)
            continue
        except Exception as exc:  # embedding 网络失败等
            entry.update({"status": "failed", "error": "write_failed",
                          "message": f"{type(exc).__name__}: {exc}"})
            items.append(entry)
            continue

        row = conn.execute(
            "SELECT meta_json, sensitivity FROM cards WHERE id = ?",
            (result["card_id"],),
        ).fetchone()
        entry.update({
            "status": result["status"],          # created | deduped
            "card_id": result["card_id"],
            "detail_card_id": result.get("detail_card_id"),
            "sensitivity": result.get("sensitivity"),
            "meta_extracted": result.get("meta_extracted") or {},
            "derived_task_ids": [t["id"] for t in (result.get("derived_tasks") or [])],
            "meta": _load_meta(row),
        })
        items.append(entry)

    created = sum(1 for i in items if i["status"] == "created")
    deduped = sum(1 for i in items if i["status"] == "deduped")
    failed = sum(1 for i in items if i["status"] == "failed")
    audit.append(
        action="cards.batch_ingest",
        target="POST /cards/batch_ingest",
        detail=(f"total={len(texts)} created={created} deduped={deduped} failed={failed} "
                f"source={source} event_type={event_type} "
                f"with_meta={sum(1 for i in items if i.get('meta_extracted'))}"),
        actor=actor,
    )
    return {
        "total": len(texts),
        "created": created,
        "deduped": deduped,
        "failed": failed,
        "items": items,
    }


def _load_meta(row) -> dict:
    """回读落库后的 meta（合并了提取结果的那一份），不是本次提取到的片段。"""
    if row is None:
        return {}
    try:
        return json.loads(row["meta_json"] or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
