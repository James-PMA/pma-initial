"""Local-only history. A restore is a new checked edit, never a database rewind."""
import json

CONTENT = ("title", "summary", "detail", "event_time", "importance", "confidence")


def snapshot(c, row, now, actor, note):
    record = dict(row)
    record["raw"] = [dict(r) for r in c.execute(
        "SELECT * FROM raw_segments WHERE card_id=? ORDER BY created_at DESC", (row["id"],))]
    record["children"] = [dict(r) for r in c.execute(
        "SELECT * FROM cards WHERE parent_id=? AND kind='event_detail'", (row["id"],))]
    return c.execute("INSERT INTO memory_versions(card_id,saved_at,actor,reason,snapshot)"
                     " VALUES(?,?,?,?,?)", (row["id"], now, actor, note or "",
                     json.dumps(record, ensure_ascii=False))).lastrowid


def previous(c, cid, version):
    row = c.execute("SELECT snapshot FROM memory_versions WHERE card_id=? AND id=?",
                    (cid, version)).fetchone()
    if not row:
        raise LookupError(cid)
    return json.loads(row[0])


def restore(c, embedder, cid, version, expected_head):
    from .cards import update_card, NotUpdatable
    old = previous(c, cid, version)
    meta = json.loads(old["meta_json"])
    fields = {key: old[key] for key in CONTENT}
    fields.update(next_step=meta.get("next_step") or "", domain=meta.get("domain") or "")
    if old["raw"]:
        fields["raw"] = old["raw"][0]["text"]
    current = c.execute("SELECT * FROM cards WHERE id=?", (cid,)).fetchone()
    if current["sensitivity"] != old["sensitivity"] or current["event_type"] != old["event_type"]:
        raise NotUpdatable("敏感级或类型已变，需人工复核")
    if current["state"] not in ("active","cooling","grayed") or json.loads(current["meta_json"]).get("superseded_by"):
        raise NotUpdatable("旧卡不可回滚，请先核对现行版本")
    return update_card(c, embedder, {"card_id": cid, "fields": fields,
                       "note": f"恢复内容版本 #{version}"}, actor="user",
                       expected_head=expected_head, restore_missing=not old["raw"])


def validity(c, row, exposure):
    from .status import freshness
    meta = json.loads(row["meta_json"] or "{}")
    nxt = row["superseded_by"] or meta.get("superseded_by")
    historical = bool(nxt or row["state"] in ("superseded", "archived"))
    seen = {row["id"]}
    latest = None
    while nxt and nxt not in seen and len(seen) <= 64:
        seen.add(nxt)
        target = c.execute("SELECT * FROM cards WHERE id=?", (nxt,)).fetchone()
        if not target or (exposure == "cloud" and target["sensitivity"] != "api_ok"):
            break
        nxt = target["superseded_by"] or json.loads(target["meta_json"] or "{}").get("superseded_by")
        if not nxt and target["state"] not in ("superseded","archived"):
            latest = target["id"]
    fresh = freshness(row)
    return dict(state=row["state"], historical=historical, superseded_by=latest,
                freshness=fresh, warning=("历史记录，勿作为现行依据。" if historical
                else (fresh or {}).get("note")))
