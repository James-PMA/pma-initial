"""反馈与纠错（POST /feedback）。

四种反馈的处理方式不同，不能一律「收到」：
    adopt          采纳 → 写 preference 卡（记住这条偏好）
    ignore         忽略 → 只审计，不改任何卡片
    wrong          纠错 → 写 correction 卡，并把被纠正的卡标为 superseded（降低置信度）
    already_known  已知 → 提升原卡置信度（说明这条记忆确实有用）

`wrong` 是唯一会改变既有检索行为的动作：被纠正的卡片置信度降到 0.1、
并在 `meta_json.superseded_by` 指向纠错卡，检索时纠错卡会排到前面。
P2 不做多卡片传播（`scope` 字段仅记录意图，`propagated` 记 false），
因为「纠错该传播到哪些卡」需要一个可靠的语义等价判断，P2 没有这个能力。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from . import audit
from .cards import create_card
from .config import API_SCHEMA_VERSION, CARD_SCHEMA_VERSION
from .schema import validate_feedback_payload


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _card(conn, card_id: str) -> dict:
    row = conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()
    if row is None:
        raise LookupError(card_id)
    return dict(row)


def _meta(card: dict) -> dict:
    try:
        return json.loads(card.get("meta_json") or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}


def apply_feedback(conn, embedder, payload: object, *, actor: str = "user") -> dict:
    req = validate_feedback_payload(payload)
    action, card_id = req["action"], req["card_id"]
    target = _card(conn, card_id)
    now = _now()

    if action == "ignore":
        audit.append(action="feedback.ignore", target=card_id,
                     detail=f"用户忽略，不改动卡片 note={(req.get('note') or '-')[:60]}",
                     actor=actor, card_id=card_id)
        return {"schema_version": API_SCHEMA_VERSION, "status": "ok", "action": action, "card_id": card_id,
                "effects": []}

    if action == "already_known":
        new_conf = min(1.0, round(float(target["confidence"]) + 0.10, 4))
        conn.execute("UPDATE cards SET confidence = ?, updated_at = ? WHERE id = ?",
                     (new_conf, now, card_id))
        conn.commit()
        audit.append(action="feedback.already_known", target=card_id,
                     detail=f"confidence {target['confidence']} -> {new_conf}",
                     actor=actor, card_id=card_id)
        return {"schema_version": API_SCHEMA_VERSION, "status": "ok", "action": action, "card_id": card_id,
                "confidence": new_conf, "effects": ["confidence_up"]}

    if action == "adopt":
        preference_text = req.get("preference") or target["title"]
        body = {
            # 写进库的卡片载荷用 CARD_SCHEMA_VERSION（它参与 content_hash 去重）；
            # 响应信封才用 API_SCHEMA_VERSION。两者在 P4 已经不同（见 D-039）——
            # 这里曾跟着信封一起升，结果偏好卡写入直接被 validate 拒绝。
            "schema_version": CARD_SCHEMA_VERSION,
            "source": "feedback",
            "sensitivity": target["sensitivity"],
            "event": {
                "title": f"偏好：{preference_text[:60]}",
                "summary": preference_text,
                "event_type": "preference",
                "state": "active",
                "importance": 0.6,
                "confidence": req["confidence"],
                "event_time": now,
            },
            "raw": f"用户采纳（adopt）：{preference_text}",
            "meta": {
                "preference": preference_text,
                "confidence": req["confidence"],
                "evidence": card_id,
                "last_confirmed": now,
                "supersedes": None,
            },
        }
        created = create_card(conn, embedder, body, actor=actor)
        audit.append(action="feedback.adopt", target=created["card_id"],
                     detail=f"由 {card_id} 生成偏好卡", actor=actor, card_id=card_id)
        return {"schema_version": API_SCHEMA_VERSION, "status": "ok", "action": action, "card_id": card_id,
                "preference_card_id": created["card_id"], "effects": ["preference_created"]}

    # action == "wrong"
    right = req["right"]
    body = {
        "schema_version": CARD_SCHEMA_VERSION,   # 同上：卡片载荷版本，不是信封版本
        "source": "feedback",
        "sensitivity": target["sensitivity"],
        "event": {
            "title": f"纠正：{right[:60]}",
            # summary 里必须带上被纠正那张卡的标题：纠错卡的标题是「纠正：<正确内容>」，
            # 与原来的话题词往往不重合，用户按原话题再查时就会漏掉这条纠正
            # （实撞：搜「周会时间确认」查不到「纠正：周会定在周四下午两点」）。
            "summary": (f"关于「{target['title']}」："
                        f"原记录「{req.get('wrong') or target['summary'][:60]}」有误，"
                        f"正确为：{right}"),
            "event_type": "correction",
            "state": "active",
            "importance": 0.9,
            "confidence": req["confidence"],
            "event_time": now,
        },
        "raw": f"用户纠错（wrong）：{req.get('wrong') or '(未给原文)'} → {right}",
        "meta": {
            "corrected_card": card_id,
            "wrong": req.get("wrong"),
            "right": right,
            "scope": req["scope"],
            "propagated": False,
        },
    }
    created = create_card(conn, embedder, body, actor=actor)

    # 被纠正的卡：置信度打到底并标注 superseded_by。不是删除 —— 删了就查不到「曾经记错过什么」。
    meta = _meta(target)
    meta["superseded_by"] = created["card_id"]
    meta["wrong_text"] = req.get("wrong")
    conn.execute(
        "UPDATE cards SET confidence = 0.10, meta_json = ?, updated_at = ? WHERE id = ?",
        (json.dumps(meta, ensure_ascii=False, sort_keys=True), now, card_id),
    )
    conn.commit()
    audit.append(
        action="feedback.wrong",
        target=card_id,
        detail=(f"生成纠错卡 {created['card_id']}；原卡 confidence {target['confidence']} -> 0.1 "
                f"scope={req['scope']} propagated=False"),
        actor=actor,
        card_id=card_id,
    )
    return {
        "schema_version": API_SCHEMA_VERSION,
        "status": "ok",
        "action": action,
        "card_id": card_id,
        "correction_card_id": created["card_id"],
        "confidence": 0.10,
        "effects": ["correction_created", "original_superseded"],
        "note": "P2 只纠正被指出的那张卡，不做跨卡传播（scope 仅记录意图）",
    }
