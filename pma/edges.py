"""记忆图的边：建边、去重合并、敏感级传播、权重衰减、状态联动。

三条不可放松的规则（都来自 P4 任务卡第二/四部分）：

1. **边的敏感级 = max(两端节点)**，且**不接受调用方显式降低**。
   `edges.sensitivity` 在库里没有默认值，写入时只接受「已算出」的值，
   调用方给的更低级会被拒绝而不是被采信 —— 不然「边上标 api_ok、端点却是 local_only」
   会让 cloud 图扩展顺着这条边把私密内容带出去。

2. **节点有两个命名空间**（migration 006 注释里解释了为什么）：
   - `cards.id`：`ec_` / `ed_` / `ro_` / `sk_` / `rt_` / `ri_` / `sf_` 前缀；
   - `entities.id`：`en_` 前缀（人 / 地点 / 组织 / 主题）。
   实体节点的敏感级是**派生**的：取「提到它的卡片的最大敏感级」，没有卡片提到时按
   local_only（缺信息时选更严的一侧）。这样一条 participated_by 边不会因为
   「实体本身没有敏感级」而被默认成 api_ok。

3. **权重衰减只影响排序，不改状态**（第 8 条）。
   衰减是纯函数 `decayed_weight(weight, last_used, now)`，不落库 ——
   落库会让「昨天算过的值」和「今天该算的值」混在一起，无法复核。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import numpy as np

from . import audit
from .audit import DEFAULT_ACTOR
from .config import CONFIG, EDGE_STATES, EDGE_TYPES
from .sensitivity import LOCAL_ONLY, API_OK, max_sensitivity, rank
from .text import cjk_bigrams

# 卡片 id 前缀（P1–P3 全部用到）+ 实体 id 前缀
CARD_PREFIXES = ("ec_", "ed_", "ro_", "sk_", "rt_", "ri_", "sf_")
ENTITY_PREFIX = "en_"

# 由实体角色/类型推出的边（方向恒为 卡片 → 实体）
ENTITY_EDGES = {
    "person": ("participated_by", 0.90),
    "place": ("located_in", 0.90),
    "org": ("belongs_to", 0.80),
    "topic": ("purpose", 0.70),
    "other": ("belongs_to", 0.60),
}

# P4 不产生这两类边：occurred_at 需要时间轴节点（P5），depends_on 是 P5 预留。
# 枚举先登记，是为了让「表结构一次到位」，而不是每期再改一次 CHECK。
NOT_GENERATED_IN_P4 = ("occurred_at", "depends_on")


class EdgeError(ValueError):
    """边的入参或语义错误。"""


class NodeMissing(LookupError):
    def __init__(self, node_id: str):
        super().__init__(node_id)
        self.node_id = node_id


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _parse(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def is_card_node(node_id: str) -> bool:
    return any(node_id.startswith(p) for p in CARD_PREFIXES)


def is_entity_node(node_id: str) -> bool:
    return node_id.startswith(ENTITY_PREFIX)


def edge_id_for(from_id: str, to_id: str, type: str) -> str:
    key = f"{from_id}|{to_id}|{type}"
    return "eg_" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:20]


# ---------------------------------------------------------------- 节点敏感级


def node_sensitivity(conn, node_id: str) -> str:
    """节点敏感级。未知节点直接抛，不返回默认值 —— 默认值在这里等于放行。"""
    if is_entity_node(node_id):
        row = conn.execute("SELECT id FROM entities WHERE id = ?", (node_id,)).fetchone()
        if row is None:
            raise NodeMissing(node_id)
        levels = [
            r["sensitivity"]
            for r in conn.execute(
                "SELECT c.sensitivity FROM card_entities ce JOIN cards c ON c.id = ce.card_id"
                " WHERE ce.entity_id = ?",
                (node_id,),
            )
        ]
        # 没有卡片提到它 → 缺信息，按最严处理
        if not levels:
            return LOCAL_ONLY
        mode = CONFIG.entity_sensitivity_mode
        if mode == "strict":
            return max_sensitivity(levels)
        if mode == "relaxed":
            # 任一提到它的卡是 api_ok → 实体算 api_ok。
            # 注意这只放宽「中转节点」：边仍然 = max(两端节点)，所以一张 local_only 卡
            # 与这个实体之间的那条边依旧是 local_only，不会被带出去（见 D-060 的泄漏验证）。
            return API_OK if API_OK in levels else LOCAL_ONLY
        raise ValueError(f"未知 entity_sensitivity_mode={mode!r}，只允许 strict / relaxed")

    row = conn.execute("SELECT sensitivity FROM cards WHERE id = ?", (node_id,)).fetchone()
    if row is None:
        raise NodeMissing(node_id)
    return row["sensitivity"]


def edge_sensitivity_for(conn, from_id: str, to_id: str) -> str:
    """第 4 条：边敏感级 = max(两端节点)。"""
    return max_sensitivity([node_sensitivity(conn, from_id), node_sensitivity(conn, to_id)])


def refresh_sensitivity(conn, *, actor: str = DEFAULT_ACTOR) -> dict:
    """按当前口径重算全部边的敏感级并落库（P4.5 §4，R2 = B）。

    为什么需要它：边的敏感级是**建边那一刻**算好存下来的。改了实体口径（strict→relaxed）
    之后，既有边仍停在旧值上 —— 只翻开关不刷边，cloud 仍然一条都扩不出去（实测如此）。
    反过来，`upsert_edge` 的合并规则只升不降，也不会自动把旧边放松，所以必须显式刷一次。

    这个函数会把边**放松**（api_ok 变多），因此：只由受控入口调用（重建脚本 / 量化脚本），
    并且无论升还是降都写 `edge.sensitivity_refresh` 审计 —— 松了多少条要能查得到。
    """
    relaxed = tightened = 0
    rows = conn.execute("SELECT id, from_id, to_id, sensitivity FROM edges").fetchall()
    for row in rows:
        want = edge_sensitivity_for(conn, row["from_id"], row["to_id"])
        if want == row["sensitivity"]:
            continue
        if rank(want) < rank(row["sensitivity"]):
            relaxed += 1
        else:
            tightened += 1
        conn.execute("UPDATE edges SET sensitivity = ? WHERE id = ?", (want, row["id"]))
    conn.commit()
    result = {"scanned": len(rows), "relaxed": relaxed, "tightened": tightened,
              "unchanged": len(rows) - relaxed - tightened,
              "mode": CONFIG.entity_sensitivity_mode}
    if relaxed or tightened:
        audit.append(
            action="edge.sensitivity_refresh",
            target="edges",
            actor=actor,
            detail=(f"按 entity_sensitivity_mode={result['mode']} 重算边敏感级："
                    f"scanned={result['scanned']} relaxed={relaxed} tightened={tightened} "
                    f"unchanged={result['unchanged']}"),
        )
    return result


_DECAY_ORDER = {"active": 0, "cooling": 1, "grayed": 2, "archived": 3}


def node_state(conn, node_id: str) -> str:
    """节点状态。实体的状态是派生的：取它名下卡片里**最不陈旧**的那个状态。

    为什么是「最不陈旧」：实体只要有任意一张仍然活着的卡能被想到，这个实体就还是可达的。
    反过来（取最陈旧）会让「人名节点」在有一张卡灰掉之后立刻判死，
    连带把它名下所有还活跃的边一起拉灰 —— 那不是遗忘，那是连坐。
    """
    if is_entity_node(node_id):
        states = [
            r["state"]
            for r in conn.execute(
                "SELECT c.state FROM card_entities ce JOIN cards c ON c.id = ce.card_id"
                " WHERE ce.entity_id = ?",
                (node_id,),
            )
        ]
        if not states:
            return "active"
        return min(states, key=lambda s: _DECAY_ORDER.get(s, 0))
    row = conn.execute("SELECT state FROM cards WHERE id = ?", (node_id,)).fetchone()
    if row is None:
        raise NodeMissing(node_id)
    return row["state"]


# ---------------------------------------------------------------- 权重衰减

def decayed_weight(weight: float, last_used: str, now: datetime | None = None) -> float:
    """第 8 条：weight 随 last_used 衰减。只用于排序，不写回库、不改 state。"""
    if not last_used:
        return float(weight)
    now = now or datetime.now(timezone.utc)
    delta_days = max(0.0, (now - _parse(last_used)).total_seconds() / 86400.0)
    half_life = max(CONFIG.edge_decay_half_life_days, 1e-6)
    return round(float(weight) * 0.5 ** (delta_days / half_life), 6)


# ---------------------------------------------------------------- 建边 / 合并


def upsert_edge(
    conn,
    *,
    from_id: str,
    to_id: str,
    type: str,
    weight: float = 0.5,
    confidence: float = 0.5,
    source_card_id: str | None = None,
    sensitivity: str | None = None,
    now: str | None = None,
    actor: str = DEFAULT_ACTOR,
) -> dict:
    """建一条边；已存在同 (from_id, to_id, type) 时合并而不是再建一条（第 6 条）。

    合并规则：weight / confidence 取较大值，last_used 更新，sensitivity 取较大值
    （永远向更严的一侧合并，不可能被后来的写入降级）。
    """
    if type not in EDGE_TYPES:
        raise EdgeError(f"未知边类型 {type!r}，允许 {EDGE_TYPES}")
    if from_id == to_id:
        raise EdgeError("不允许自环（from_id == to_id）")

    computed = edge_sensitivity_for(conn, from_id, to_id)
    if sensitivity is not None:
        if sensitivity not in (API_OK, LOCAL_ONLY):
            raise EdgeError(f"敏感级只能是 {API_OK!r} 或 {LOCAL_ONLY!r}，收到 {sensitivity!r}")
        if rank(sensitivity) < rank(computed):
            # 第 4 条：不接受调用方显式降低。宁可拒绝，也不要写进一条标错级的边。
            raise EdgeError(
                f"拒绝把边敏感级降到 {sensitivity}：两端节点的最大敏感级是 {computed}"
            )
        computed = max_sensitivity([computed, sensitivity])

    now = now or _now()
    for value, name in ((weight, "weight"), (confidence, "confidence")):
        if not 0.0 <= float(value) <= 1.0:
            raise EdgeError(f"{name} 必须在 [0,1]，收到 {value}")

    existing = conn.execute(
        "SELECT * FROM edges WHERE from_id = ? AND to_id = ? AND type = ?",
        (from_id, to_id, type),
    ).fetchone()

    if existing is not None:
        merged_sensitivity = max_sensitivity([existing["sensitivity"], computed])
        conn.execute(
            """
            UPDATE edges
               SET weight = ?, confidence = ?, last_used = ?, sensitivity = ?,
                   source_card_id = COALESCE(source_card_id, ?)
             WHERE id = ?
            """,
            (max(existing["weight"], float(weight)),
             max(existing["confidence"], float(confidence)),
             now, merged_sensitivity, source_card_id, existing["id"]),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM edges WHERE id = ?", (existing["id"],)).fetchone()
        audit.append(
            action="edge.merge",
            target=existing["id"],
            detail=(f"type={type} from={from_id} to={to_id} "
                    f"weight={existing['weight']}->{row['weight']} "
                    f"confidence={existing['confidence']}->{row['confidence']} "
                    f"sensitivity={existing['sensitivity']}->{row['sensitivity']}"),
            actor=actor,
            card_id=source_card_id or (from_id if is_card_node(from_id) else None),
        )
        return dict(row) | {"merged": True}

    edge_id = edge_id_for(from_id, to_id, type)
    conn.execute(
        """
        INSERT INTO edges(id, from_id, to_id, type, weight, confidence, state,
                          sensitivity, source_card_id, created_at, last_used)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """,
        (edge_id, from_id, to_id, type, float(weight), float(confidence), "active",
         computed, source_card_id, now, now),
    )
    conn.commit()
    audit.append(
        action="edge.create",
        target=edge_id,
        detail=(f"type={type} from={from_id} to={to_id} weight={weight} "
                f"confidence={confidence} sensitivity={computed}"),
        actor=actor,
        card_id=source_card_id or (from_id if is_card_node(from_id) else None),
    )
    row = conn.execute("SELECT * FROM edges WHERE id = ?", (edge_id,)).fetchone()
    return dict(row) | {"merged": False}


# ---------------------------------------------------------------- 自动建边


def _title_bigrams(title: str) -> set[str]:
    return set(cjk_bigrams(title or ""))


def subject_bigram_coverage(a: str, b: str) -> float:
    """标题 2 字组覆盖率：取两个方向里大的那个（「谁覆盖谁」不该决定能不能建边）。"""
    ba, bb = _title_bigrams(a), _title_bigrams(b)
    if not ba or not bb:
        return 0.0
    return max(len(ba & bb) / len(ba), len(ba & bb) / len(bb))


def _cos_between(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a)) * float(np.linalg.norm(b))
    return float(np.dot(a, b) / denom) if denom else 0.0


def _load_meta(raw) -> dict:
    try:
        meta = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return meta if isinstance(meta, dict) else {}


def _derived_pair_rows(a: dict, b: dict) -> bool:
    """两张索引卡是不是「同一件事的两次落库」。

    两种派生关系，都是库里真实存在的写法：

    - `parent_id`：详情卡（`event_detail`）指回自己的索引卡；
    - `meta.source_event_id`：从事件卡派生的任务卡（标题带「任务：」前缀）指回来源事件。

    为什么必须排除：派生对天然标题几乎相同（有时只差一个前缀），similar 边在图上
    会把「一件事」连成「两件事」，扩展时把同一段记忆算两遍；更糟的是这类边的
    weight/confidence 通常是 1.0，会稳定占据每卡 top-N 配额，把真正跨事件的关联挤掉。
    """
    if a.get("parent_id") and a["parent_id"] == b.get("id"):
        return True
    if b.get("parent_id") and b["parent_id"] == a.get("id"):
        return True
    if _load_meta(a.get("meta_json")).get("source_event_id") == b.get("id"):
        return True
    if _load_meta(b.get("meta_json")).get("source_event_id") == a.get("id"):
        return True
    return False


def is_derived_pair(conn, a_id: str, b_id: str) -> bool:
    """公开判据（测试与重建脚本共用），未知节点直接抛。"""
    rows = {}
    for cid in (a_id, b_id):
        row = conn.execute(
            "SELECT id, parent_id, meta_json FROM cards WHERE id = ?", (cid,)
        ).fetchone()
        if row is None:
            raise NodeMissing(cid)
        rows[cid] = dict(row)
    return _derived_pair_rows(rows[a_id], rows[b_id])


_SIMILAR_SELECT = (
    "SELECT c.id, c.title, c.event_type, c.sensitivity, c.parent_id, c.meta_json, e.vector"
    "  FROM cards c LEFT JOIN card_embeddings e ON e.card_id = c.id"
)


def similar_candidates(conn, card_id: str, *, limit: int | None = None) -> list[dict]:
    """为一张卡找符合第 7 条条件的 similar 邻居。

    条件：同一 event_type 且（标题 bigram 覆盖 ≥ 阈值 或 余弦 ≥ 阈值）。
    两个条件用的是**不同信号**：前者管「字面几乎一样」，后者管「换了说法但语义接近」。
    只留一个都会漏掉另一类；两个都用又必须防止 O(n²) 爆炸，故调用方限制条数。

    派生对（见 `_derived_pair_rows`）在进入打分前就被剔除，不占 top-N 配额。
    """
    row = conn.execute(_SIMILAR_SELECT + " WHERE c.id = ?", (card_id,)).fetchone()
    if row is None:
        raise NodeMissing(card_id)
    me = dict(row)

    mine = None
    if me["vector"] is not None:
        mine = np.frombuffer(me["vector"], dtype=np.float32)

    out: list[dict] = []
    others = conn.execute(
        _SIMILAR_SELECT + " WHERE c.id != ? AND c.kind = 'event_index' AND c.event_type = ?",
        (card_id, me["event_type"]),
    ).fetchall()
    for other_row in others:
        other = dict(other_row)
        if _derived_pair_rows(me, other):
            continue
        cov = subject_bigram_coverage(me["title"], other["title"])
        cos = None
        if mine is not None and other["vector"] is not None:
            vec = np.frombuffer(other["vector"], dtype=np.float32)
            if vec.shape[0] == mine.shape[0]:
                cos = _cos_between(mine, vec)
        by_bigram = cov >= CONFIG.similar_min_bigram_coverage
        by_vector = cos is not None and cos >= CONFIG.similar_min_cos
        if not (by_bigram or by_vector):
            continue
        out.append({
            "card_id": other["id"],
            "title": other["title"],
            "bigram_coverage": round(cov, 4),
            "cos": None if cos is None else round(cos, 4),
            "reason": "bigram" if by_bigram else "vector",
        })
    out.sort(key=lambda item: (item["bigram_coverage"], item["cos"] or 0.0), reverse=True)
    return out[: (limit if limit is not None else CONFIG.similar_max_per_card)]


def build_edges_for_card(conn, card_id: str, *, actor: str = DEFAULT_ACTOR,
                         similar: bool = True, entities: bool = True) -> dict:
    """按一张卡现有的实体与相似度建边。返回统计，不吞异常。"""
    if conn.execute("SELECT 1 FROM cards WHERE id = ?", (card_id,)).fetchone() is None:
        raise NodeMissing(card_id)

    created = merged = 0
    entity_rows = conn.execute(
        "SELECT en.id AS entity_id, en.kind AS kind, ce.role AS role"
        "  FROM card_entities ce JOIN entities en ON en.id = ce.entity_id"
        " WHERE ce.card_id = ?",
        (card_id,),
    ).fetchall()
    if entities:
        for row in entity_rows:
            edge_type, confidence = ENTITY_EDGES.get(row["kind"], ENTITY_EDGES["other"])
            res = upsert_edge(conn, from_id=card_id, to_id=row["entity_id"], type=edge_type,
                              weight=0.6, confidence=confidence, source_card_id=card_id,
                              actor=actor)
            created += 0 if res["merged"] else 1
            merged += 1 if res["merged"] else 0

    skipped = 0
    if similar:
        for cand in similar_candidates(conn, card_id):
            # similar 是无向关系：一对卡只留一条边。
            # 不这样收口时，A→B 与 B→A 会同时存在（去重键是 (from,to,type)，两个方向不同），
            # 实测 309 条 similar 里有一半是这种镜像行 —— 图扩展时同一条关系被走两遍，
            # 计数与 top-N 配额都被虚增。反向已有就不再加，边界条件见 D-059。
            if conn.execute("SELECT 1 FROM edges WHERE type = 'similar'"
                            " AND from_id = ? AND to_id = ?",
                            (cand["card_id"], card_id)).fetchone() is not None:
                skipped += 1
                continue
            weight = max(cand["bigram_coverage"], cand["cos"] or 0.0)
            confidence = max(cand["bigram_coverage"], cand["cos"] or 0.0)
            res = upsert_edge(conn, from_id=card_id, to_id=cand["card_id"], type="similar",
                              weight=round(weight, 6), confidence=round(confidence, 6),
                              source_card_id=card_id, actor=actor)
            created += 0 if res["merged"] else 1
            merged += 1 if res["merged"] else 0

    return {"card_id": card_id, "created": created, "merged": merged,
            "entities": len(entity_rows), "similar_skipped": skipped}


# ---------------------------------------------------------------- 状态联动


def sync_edge_states(conn, card_ids: list[str] | None = None, *,
                     actor: str = DEFAULT_ACTOR) -> dict:
    """第 22 条：两端都 grayed → 边 grayed；一端复活（active）→ 边复活。

    `card_ids` 给定时只处理与被改动的卡相连的边（批量灰化时不必全表扫）。
    """
    if card_ids:
        placeholders = ",".join("?" for _ in card_ids)
        rows = conn.execute(
            f"SELECT * FROM edges WHERE from_id IN ({placeholders}) OR to_id IN ({placeholders})",
            (*card_ids, *card_ids),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM edges").fetchall()

    changed = {"to_grayed": 0, "to_active": 0, "to_archived": 0}
    now = _now()
    for edge in rows:
        try:
            states = [node_state(conn, edge["from_id"]), node_state(conn, edge["to_id"])]
        except NodeMissing:
            # 端点已被物理删除（archived 时详情卡会删）：边随之作废，不留悬挂引用
            conn.execute("DELETE FROM edges WHERE id = ?", (edge["id"],))
            continue
        if all(s == "grayed" for s in states):
            target = "grayed"
        elif all(s == "archived" for s in states):
            target = "archived"
        elif any(s == "active" for s in states):
            target = "active"
        else:  # cooling 混合：边比端点更保守地跟随
            target = "cooling" if any(s == "cooling" for s in states) else "active"
        if target == edge["state"]:
            continue
        conn.execute("UPDATE edges SET state = ?, last_used = ? WHERE id = ?",
                     (target, now, edge["id"]))
        key = f"to_{target}"
        changed[key] = changed.get(key, 0) + 1
    conn.commit()
    if any(changed.values()):
        audit.append(
            action="edge.sync_state",
            target="edges",
            detail=f"scanned={len(rows)} " + " ".join(f"{k}={v}" for k, v in changed.items() if v),
            actor=actor,
        )
    return {"scanned": len(rows), **changed}


# ---------------------------------------------------------------- 查询


def edges_of_node(conn, node_id: str, *, min_confidence: float | None = None,
                  states: tuple[str, ...] = ("active", "cooling")) -> list[dict]:
    bad = set(states) - set(EDGE_STATES)
    if bad:
        raise EdgeError(f"未知边状态 {sorted(bad)}，允许 {EDGE_STATES}")
    threshold = CONFIG.edge_min_confidence if min_confidence is None else min_confidence
    placeholders = ",".join("?" for _ in states)
    rows = conn.execute(
        f"SELECT * FROM edges WHERE (from_id = ? OR to_id = ?)"
        f"  AND confidence >= ? AND state IN ({placeholders})",
        (node_id, node_id, threshold, *states),
    ).fetchall()
    return [dict(r) | {"other": r["to_id"] if r["from_id"] == node_id else r["from_id"]}
            for r in rows]


def counts(conn) -> dict:
    total = conn.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    local = conn.execute("SELECT COUNT(*) FROM edges WHERE sensitivity='local_only'").fetchone()[0]
    by_type = dict(conn.execute("SELECT type, COUNT(*) FROM edges GROUP BY 1").fetchall())
    by_state = dict(conn.execute("SELECT state, COUNT(*) FROM edges GROUP BY 1").fetchall())
    return {"edges_total": total, "edges_local_only": local,
            "edges_by_type": by_type, "edges_by_state": by_state}
