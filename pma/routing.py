"""意图路由（POST /route）。

三档：`task`（要去做的事）/ `memory`（要从记忆里回忆的事）/ `chat`（普通对话）。

为什么要有低置信度这档：路由错了，后面全错——把「我周五要交初稿」当成闲聊，
任务就丢了；把「上次那个方案叫什么」当成任务，就会凭空造一条待办。
所以 `confidence < 0.60` 时返回 `need_confirm` 并给出话术，由用户点头，不自动执行。

路由本身默认走 DeepSeek；API 不可用时降级到规则（`rule_route`），
降级原因写进 audit 的 `fallback_reason`。
"""
from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from . import audit
from .config import API_SCHEMA_VERSION, CONFIG
from .model_router import blocked_payload
from .schema import validate_route_payload
from .tasks import detect_task_signal

MODES = ("task", "memory", "chat")

MEMORY_MARKERS = ("上次", "之前", "以前", "我和", "聊过", "说过", "提过", "记得", "记录",
                  "查一下", "找一下", "回忆", "那次", "当时")
CHAT_MARKERS = ("你好", "在吗", "谢谢", "怎么", "为什么", "是什么", "能不能", "吗？", "吗?")


class RouteOutput(BaseModel):
    mode: Literal["task", "memory", "chat"]
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str | None = None


def rule_route(text: str) -> dict:
    """规则路由：云端不可用时的降级路径，也是标定任务阈值的基线。"""
    signal = detect_task_signal(text)
    memory_hits = [m for m in MEMORY_MARKERS if m in text]
    chat_hits = [m for m in CHAT_MARKERS if m in text]

    if signal.score >= 0.55:
        conf = min(0.95, 0.55 + 0.40 * signal.score)
        return {"mode": "task", "confidence": round(conf, 4),
                "reason": f"任务信号 {signal.score}：{signal.reasons}",
                "signals": {"task": signal.as_dict(), "memory_hits": memory_hits}}
    if memory_hits:
        conf = min(0.90, 0.62 + 0.06 * len(memory_hits))
        return {"mode": "memory", "confidence": round(conf, 4),
                "reason": f"回忆线索：{memory_hits}",
                "signals": {"task": signal.as_dict(), "memory_hits": memory_hits}}
    if chat_hits and signal.score < 0.3:
        return {"mode": "chat", "confidence": 0.72, "reason": f"寒暄/提问：{chat_hits}",
                "signals": {"task": signal.as_dict(), "chat_hits": chat_hits}}
    # 都没命中：按 chat 处理但置信度低，交给 need_confirm
    return {"mode": "chat", "confidence": 0.45, "reason": "无明确信号，按对话处理但置信度低",
            "signals": {"task": signal.as_dict()}}


def _load_cards(conn, card_ids: list[str]) -> list[dict]:
    if not card_ids:
        return []
    marks = ",".join("?" * len(card_ids))
    rows = conn.execute(
        f"SELECT id, sensitivity FROM cards WHERE id IN ({marks})", card_ids
    ).fetchall()
    return [dict(r) for r in rows]


def route(conn, router, payload: object, *, actor: str = "agent") -> dict:
    req = validate_route_payload(payload)
    text = req["text"]
    cards = _load_cards(conn, req["card_ids"])

    messages = [
        {"role": "system", "content": (
            "你是意图路由器。把用户这句话分成三类之一："
            "task=需要去做、有交付物或时间约束的事；"
            "memory=需要从过往记录里回忆的事（上次/之前/我说过/找一下）；"
            "chat=普通对话、提问、寒暄。"
            "只输出 JSON：{\"mode\":\"task|memory|chat\",\"confidence\":0~1,\"reason\":\"简短理由\"}。"
            "不确定时把 confidence 压低，不要硬猜。"
        )},
        {"role": "user", "content": text},
    ]

    decision = router.complete_json(
        "route", messages, RouteOutput,
        purpose=f"route:{text[:40]}", cards=cards,
        rule_fallback=lambda: rule_route(text), actor=actor,
    )

    if decision.result == "blocked":
        audit.append(action="route.blocked", target=text[:60],
                     detail=f"reason={decision.blocked_reason}", result="fail", actor=actor)
        return blocked_payload(decision.blocked_reason or "blocked",
                               decision.extra.get("hint") if decision.extra else None)

    if decision.provider == "rule":
        parsed = decision.output  # 规则输出已是 dict
        mode, confidence = parsed["mode"], float(parsed["confidence"])
        reason = parsed.get("reason")
        signals = parsed.get("signals", {})
    else:
        parsed: RouteOutput = decision.output
        mode, confidence = parsed.mode, float(parsed.confidence)
        reason = parsed.reason
        signals = {}

    need_confirm = confidence < CONFIG.route_confidence_threshold
    result = {
        "schema_version": API_SCHEMA_VERSION,
        "status": "need_confirm" if need_confirm else "ok",
        "mode": mode,
        "confidence": round(confidence, 4),
        "reason": reason,
        "provider": decision.provider,
        "model": decision.model,
        "cloud_called": decision.cloud_called,
        "fallback_reason": decision.fallback_reason,
        "signals": signals,
    }
    if need_confirm:
        result["script"] = (
            f"我理解你是想「{_mode_label(mode)}」，但不太确定（置信度 {confidence:.2f}）。"
            "要我按这个理解继续，还是你说一下具体是哪种？"
        )
        result["options"] = [
            {"mode": "task", "label": "这是个任务，帮我记下来"},
            {"mode": "memory", "label": "这是我让你回忆以前的事"},
            {"mode": "chat", "label": "只是随便聊聊"},
        ]
    audit.append(
        action="route.decide",
        target=text[:60],
        detail=(
            f"mode={mode} confidence={confidence} status={result['status']} "
            f"provider={decision.provider} model={decision.model} "
            f"cloud_called={decision.cloud_called} fallback_reason={decision.fallback_reason or '-'} "
            f"cards={[c['id'] for c in cards][:5]}"
        ),
        actor=actor,
    )
    return result


def _mode_label(mode: str) -> str:
    return {"task": "一件要去做的事", "memory": "回忆以前记录的事", "chat": "随便聊聊"}.get(mode, mode)
