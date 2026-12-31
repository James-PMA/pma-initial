"""三级展开的第二、三级：detail / raw。

字数上限由服务端硬限制（config.max_raw_expand_chars / max_detail_expand_chars），
调用方只能要求更短，不能要求更长 —— 否则「raw 限字数」形同虚设。
"""
from __future__ import annotations

from datetime import datetime, timezone

from . import audit
from .audit import DEFAULT_ACTOR
from .config import API_SCHEMA_VERSION, CONFIG
from .schema import validate_expand_payload


class CardNotFound(LookupError):
    def __init__(self, card_id: str):
        super().__init__(card_id)
        self.card_id = card_id


class ExposureBlocked(PermissionError):
    """cloud 暴露模式下试图展开 local_only 卡片。必须明确拒绝，不能返回截断后的内容。"""

    def __init__(self, card_id: str, sensitivity: str):
        super().__init__(f"{card_id} 的敏感级为 {sensitivity}，cloud 暴露模式不得展开")
        self.card_id = card_id
        self.sensitivity = sensitivity


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _load_card(conn, card_id: str):
    row = conn.execute(
        """
        SELECT c.*, (SELECT COUNT(*) FROM cards d
                      WHERE d.parent_id = c.id AND d.kind = 'event_detail') AS detail_count
          FROM cards c WHERE c.id = ?
        """,
        (card_id,),
    ).fetchone()
    if row is None:
        raise CardNotFound(card_id)
    return row


def _resolve_index(conn, row):
    """把详情卡解析回它的索引卡：访问计数记在索引卡上，避免同一记忆被算两次。"""
    if row["kind"] == "event_detail" and row["parent_id"]:
        parent = conn.execute("SELECT * FROM cards WHERE id = ?", (row["parent_id"],)).fetchone()
        if parent is not None:
            return parent
    return row


def expand(conn, payload: object, *, actor: str = DEFAULT_ACTOR, exposure: str | None = None) -> dict:
    req = validate_expand_payload(payload)
    card_id, mode, max_chars = req["card_id"], req["mode"], req["max_chars"]

    row = _load_card(conn, card_id)
    index_row = _resolve_index(conn, row)

    # §D.12：cloud 模式下 local_only 一律拒绝。检查放在「取到卡之后、取内容之前」，
    # 保证拒绝时没有任何正文进入响应（连截断片段都不给）。
    for candidate in (index_row, row):
        if exposure == "cloud" and candidate["sensitivity"] != "api_ok":
            audit.append(
                action="expand.deny",
                target=candidate["id"],
                detail=f"exposure=cloud 拒绝展开 sensitivity={candidate['sensitivity']} 的卡片",
                result="fail",
                actor=actor,
                card_id=candidate["id"],
            )
            raise ExposureBlocked(candidate["id"], candidate["sensitivity"])

    from .versioning import validity
    info = validity(conn, index_row, exposure)
    if mode == "detail":
        cap = CONFIG.max_detail_expand_chars
        limit = min(max_chars or cap, cap)
        detail_row = None
        if row["kind"] == "event_detail":
            detail_row = row
        else:
            detail_row = conn.execute(
                "SELECT * FROM cards WHERE parent_id = ? AND kind = 'event_detail' LIMIT 1",
                (index_row["id"],),
            ).fetchone()
        if detail_row is not None:
            full = detail_row["detail"] or detail_row["summary"]
            origin = "stored_detail_card"
            detail_card_id = detail_row["id"]
        else:
            raw_row = conn.execute(
                "SELECT text FROM raw_segments WHERE card_id = ?", (index_row["id"],)
            ).fetchone()
            raw_text = raw_row["text"] if raw_row else ""
            full = f"【摘要】{index_row['summary'] or index_row['title']}"
            if raw_text:
                full += f"\n\n【原始记录】{raw_text}"
            origin = "composed_from_fields"
            detail_card_id = None
    else:
        cap = CONFIG.max_raw_expand_chars
        limit = min(max_chars or cap, cap)
        raw_row = conn.execute(
            "SELECT id, text FROM raw_segments WHERE card_id = ?",
            (index_row["id"],),
        ).fetchone()
        if raw_row is None:
            audit.append(
                action="expand.get",
                target=index_row["id"],
                detail="mode=raw 但无 raw_segments 记录",
                result="fail",
                actor=actor,
                card_id=index_row["id"],
            )
            return {
                # P4 §0：这里曾是全仓最后一处写死的版本号（"p1.1"），
                # 结果同一条链路里 /search 说 p3.0、/expand 的这一支说 p1.1。
                # 版本号只有一个来源：config.API_SCHEMA_VERSION。
                "schema_version": API_SCHEMA_VERSION,
                **info,
                "status": "no_raw",
                "card_id": index_row["id"],
                "mode": mode,
                "text": "",
                "truncated": False,
                "total_chars": 0,
            }
        full = raw_row["text"]
        origin = "raw_segment"
        detail_card_id = None

    text = full[:limit]
    truncated = len(full) > len(text)

    now = _now()
    conn.execute(
        "UPDATE cards SET last_accessed = ?, access_count = access_count + 1 WHERE id = ?",
        (now, index_row["id"]),
    )
    conn.commit()
    access_count = conn.execute(
        "SELECT access_count FROM cards WHERE id = ?", (index_row["id"],)
    ).fetchone()["access_count"]

    audit.append(
        action="expand.get",
        target=index_row["id"],
        detail=(
            f"mode={mode} origin={origin} returned_chars={len(text)} total_chars={len(full)} "
            f"truncated={truncated} cap={cap} access_count={access_count} "
            f"sensitivity={index_row['sensitivity']} exposure={exposure or 'local'}"
        ),
        actor=actor,
        card_id=index_row["id"],
    )
    return {
        "schema_version": API_SCHEMA_VERSION,
        **info,
        "status": "ok",
        "card_id": index_row["id"],
        "sensitivity": index_row["sensitivity"],
        "exposure": exposure or "local",
        "detail_card_id": detail_card_id,
        "mode": mode,
        "title": index_row["title"],
        "event_time": index_row["event_time"],
        "origin": origin,
        "text": text,
        "truncated": truncated,
        "total_chars": len(full),
        "returned_chars": len(text),
        "char_cap": cap,
        "access_count": access_count,
        "last_accessed": now,
    }
