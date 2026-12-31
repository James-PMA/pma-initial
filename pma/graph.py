"""图扩展检索（P4 第 10–16 条）。

四个「必须说清楚」的点：

1. **跳数按「卡片间距」计，实体节点是通道不算一跳**。
   一个人名节点不是记忆，它只是「哪些卡提到同一个人」的接点。
   若把 card → entity → card 算成 2 跳，那么 `1hop` 对 participated_by / located_in
   这类边永远返回不了任何卡片 —— 而这些边恰恰是图扩展唯一有信息量的部分。
   所以：经过实体不算跳，经过卡片才算。

2. **2hop 只走到「种子的邻居的邻居」，不递归**（第 10 条）。
   实现上是 BFS 深度上限 2，不是「一直走直到收敛」。

3. **扩展卡永远排在种子卡之后**（第 12 条）。
   排序是按 rank_group 分组后拼接，不是靠分数大小碰巧实现 ——
   分数公式里 seed*0.7 不保证扩展分低于所有种子分（一个冷门种子 0.3 分、
   一条强边连到高 recency 的卡，扩展分可能到 0.4）。

4. **cloud 模式过滤的是节点与边两类**（第 13 条）。
   只过滤返回的节点不够：一条 local_only 的边本身就是信息
   （它说明「这两条记忆有联系」），所以边也要挡，并且分开报数。

5. **默认不端出归档/已取代的邻居（D-181，P0-1）**。
   与 `search._filter_sql` 逐字同义：调用方不显式给 state 时按
   `status.hidden_state_sql` 排除 `HIDDEN_BY_DEFAULT_STATES`；显式给 state
   （「我要看历史」）时放行，包括种子的邻居 —— 否则拿归档卡当种子做扩展
   恒为空。被挡下的条数进 `filtered_hidden_state`，不静默消失：
   「藏了几条」本身是判断这次扩展够不够用的依据。

   为什么必须在**遍历时就跳过**、而不是只在最后 `_load_card` 里过滤：
   归档卡一旦被当成跳板，它的邻居会被「一张死卡的联系」带进结果，
   路径证据链里也留着它。挡在入口才叫真的没走这条路。
"""
from __future__ import annotations

import json
from collections import deque
from datetime import datetime, timezone

from . import edges as edges_mod
from . import status as card_status
from .config import CONFIG, HIDDEN_BY_DEFAULT_STATES

MAX_HOPS = {"off": 0, "1hop": 1, "2hop": 2}
GRAPH_MODES = tuple(MAX_HOPS)


def _parse(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def _recency(event_time: str, now: datetime) -> float:
    delta = max(0.0, (now - _parse(event_time)).total_seconds() / 86400.0)
    return 0.5 ** (delta / max(CONFIG.recency_half_life_days, 1e-6))


def _top_per_type(cols: list[dict], limit: int) -> tuple[list[dict], list[str]]:
    """第 11 条：每类边只取 top N（按 weight*confidence 排序）。

    返回被截断的边类型，供审计 —— 「这次扩展有哪类边因为上限被丢掉了」
    是判断「图扩展够不够用」的直接依据，不能只留在实现里。
    """
    grouped: dict[str, list[dict]] = {}
    for edge in cols:
        grouped.setdefault(edge["type"], []).append(edge)
    kept: list[dict] = []
    truncated: list[str] = []
    for edge_type, group in grouped.items():
        group.sort(key=lambda e: (e["weight"] * e["confidence"], e["last_used"]), reverse=True)
        if len(group) > limit:
            truncated.append(edge_type)
        kept.extend(group[:limit])
    return kept, truncated


def _load_card(conn, card_id: str, *, score: float, now: datetime,
               allow_hidden: bool = False) -> dict | None:
    """扩展出来的卡也要有和种子卡同形的字段，否则调用方得写两套读取逻辑。

    `allow_hidden=False` 时按统一口径排除 `HIDDEN_BY_DEFAULT_STATES`。遍历阶段
    已经跳过一次（见模块注释第 5 点），这里是第二道：任何绕过遍历直接塞进
    `best` 的路径也不许把归档卡带出去。
    """
    sql = """
        SELECT c.id, c.title, c.summary, c.event_type, c.state, c.event_time, c.place,
               c.importance, c.confidence, c.sensitivity, c.source, c.meta_json,
               (SELECT COUNT(*) FROM cards d
                 WHERE d.parent_id = c.id AND d.kind = 'event_detail') AS detail_count,
               (SELECT COUNT(*) FROM raw_segments rs WHERE rs.card_id = c.id) AS raw_count,
               (SELECT t.id FROM tasks t WHERE t.card_id = c.id LIMIT 1) AS task_id,
               (SELECT t.status FROM tasks t WHERE t.card_id = c.id LIMIT 1) AS task_status,
               (SELECT t.due_time FROM tasks t WHERE t.card_id = c.id LIMIT 1) AS task_due
          FROM cards c WHERE c.id = ? AND c.kind = 'event_index'
    """
    params: list = [card_id]
    if not allow_hidden:
        hidden = card_status.hidden_state_sql("c.state")
        if hidden:
            sql += f" AND {hidden}"
            params.extend(card_status.hidden_state_params())
    row = conn.execute(sql, tuple(params)).fetchone()
    if row is None:
        return None
    meta = {}
    if row["meta_json"]:
        try:
            meta = json.loads(row["meta_json"])
        except (json.JSONDecodeError, TypeError):
            meta = {}
    return {
        "card_id": row["id"],
        "title": row["title"],
        "summary": row["summary"],
        "event_type": row["event_type"],
        "state": row["state"],
        "event_time": row["event_time"],
        "place": row["place"],
        "importance": row["importance"],
        "confidence": row["confidence"],
        "sensitivity": row["sensitivity"],
        "source": {"origin": row["source"], "raw_segment_id": None,
                   "card_kind": "event_index"},
        "expandable": {"detail": True, "detail_stored": bool(row["detail_count"]),
                       "raw": bool(row["raw_count"])},
        "task": ({"task_id": row["task_id"], "status": row["task_status"],
                  "due_time": row["task_due"]} if row["task_id"] else None),
        "meta": meta,
        "score": round(score, 6),
        "gate": "graph",
        "rank_group": "expanded",
        "components": {"recency": round(_recency(row["event_time"], now), 6)},
    }


def expand(conn, seed_hits: list[dict], *, mode: str = "off", exposure: str = "local",
           query: str = "", now: datetime | None = None,
           explicit_state: bool = False) -> dict:
    """从种子命中出发做 N 跳扩展。返回 `graph` 块 + 扩展卡列表。

    `explicit_state` 是调用方「显式指定了 state 过滤」的信号，与
    `search._filter_sql` 的判据同义：显式给 = 我在看历史，邻居一并放行。
    种子本身落在 `HIDDEN_BY_DEFAULT_STATES` 里时也按显式处理 —— 拿归档卡
    当种子，说明调用方已经明确要历史，此时再挡邻居会让扩展恒为空。
    """
    if mode not in MAX_HOPS:
        raise ValueError(f"graph_expand 只能是 {GRAPH_MODES}，收到 {mode!r}")
    now = now or datetime.now(timezone.utc)
    hops = MAX_HOPS[mode]
    allow_hidden = bool(explicit_state) or any(
        hit.get("state") in HIDDEN_BY_DEFAULT_STATES for hit in seed_hits)
    block = {
        "mode": mode,
        "hops": hops,
        "expanded": False,
        "seed_ids": [hit["card_id"] for hit in seed_hits],
        "count": 0,
        "edges_used": 0,
        "edges_by_type": {},
        "truncated_types": [],
        "filtered_local_only": {"nodes": 0, "edges": 0},
        "filtered_hidden_state": 0,
        "hidden_state_allowed": allow_hidden,
        "no_result_reason": None,
        "cards": [],
    }
    if hops == 0 or not seed_hits:
        if hops and not seed_hits:
            block["no_result_reason"] = "no_seed"
        return block

    seed_ids = {hit["card_id"] for hit in seed_hits}
    seed_scores = {hit["card_id"]: float(hit["score"]) for hit in seed_hits}
    seed_titles = {hit["card_id"]: hit["title"] for hit in seed_hits}

    filtered_nodes: set[str] = set()
    filtered_edges: set[str] = set()
    filtered_hidden: set[str] = set()
    by_type: dict[str, int] = {}
    truncated: set[str] = set()
    edges_used = 0
    best: dict[str, dict] = {}

    # 队列元素：(节点, 已走的卡片跳数, 来源种子, 路径权重(最小边权), 完整路径)
    # 路径从种子写起，是「这张卡为什么被扩出来」的证据链，要能原样回放给用户看。
    queue: deque = deque((sid, 0, sid, 1.0, (sid,)) for sid in seed_ids)
    # visited 带上 origin：不同种子走到的同一张卡要各算一次分（一个更强的种子
    # 应该能把它顶上来），只按 (节点, 深度) 去重会让「谁先被遍历谁说了算」。
    visited: set[tuple[str, int, str]] = {(sid, 0, sid) for sid in seed_ids}

    while queue:
        node, dist, origin, path_weight, path = queue.popleft()
        if dist >= hops:
            continue

        cols = edges_mod.edges_of_node(conn, node)
        # 指向种子的边先摘掉再算「每类 top N」的配额：种子本来就在结果里，
        # 让它去占名额等于把配额花在不会新增的边上 —— 实测 edge_top_per_type=1 时，
        # 实体节点上唯一的名额被「回到种子」那条边吃掉，1hop 于是取不到任何邻居。
        cols = [e for e in cols
                if not (edges_mod.is_card_node(e["other"]) and e["other"] in seed_ids)]
        kept, cut = _top_per_type(cols, CONFIG.edge_top_per_type)
        truncated.update(cut)

        for edge in kept:
            other = edge["other"]
            if exposure == "cloud" and edge["sensitivity"] != "api_ok":
                filtered_edges.add(edge["id"])
                continue
            is_card = edges_mod.is_card_node(other)
            next_dist = dist + (1 if is_card else 0)
            if next_dist > hops:
                continue

            level = None
            if is_card:
                info = _card_state(conn, other)
                if info is None:
                    continue
                state, level = info
                # D-181：隐藏态挡在遍历入口。既不进结果，也不当跳板 ——
                # 让它继续走，等于用「一张作废卡的联系」把别的卡拉进来。
                if not allow_hidden and state in HIDDEN_BY_DEFAULT_STATES:
                    filtered_hidden.add(other)
                    continue
                if exposure == "cloud" and level != "api_ok":
                    filtered_nodes.add(other)
                    continue

            weight = min(path_weight,
                         edges_mod.decayed_weight(edge["weight"], edge["last_used"], now))
            walk = path + (other,)
            if not is_card:
                # 实体节点：通道，不算跳，继续往后找卡片
                key = (other, next_dist, origin)
                if key in visited:
                    continue
                visited.add(key)
                queue.append((other, next_dist, origin, weight, walk))
                continue

            edges_used += 1
            by_type[edge["type"]] = by_type.get(edge["type"], 0) + 1
            recency = _recency_of(conn, other, now)
            seed_score = seed_scores.get(origin, 0.0)
            graph_score = (CONFIG.graph_seed_share * seed_score
                           + CONFIG.graph_edge_share * weight
                           + CONFIG.graph_recency_share * recency)
            # 第 12 条「扩展卡不得排到种子卡前面」有两种实现：靠分组拼接，或靠分数封顶。
            # 只做前者时，输出里会出现「下面那张的分数比上面高」（公式的 0.7*seed 项
            # 让扩展分几乎总是超过一个低分种子），任何按 score 重排的调用方都会把它翻过来。
            # 两个都做：候选内部按 graph_score 排，对外 score 统一封顶到**最弱种子**的分数，
            # 原始公式值留在 graph_score 里，不隐藏。
            candidate = {
                "card_id": other,
                "score": round(graph_score, 6),
                "graph_score": round(graph_score, 6),
                "seed_score": round(seed_score, 6),
                "seed_card_id": origin,
                "seed_title": seed_titles.get(origin),
                "hops": next_dist,
                "edge_type": edge["type"],
                "edge_weight": round(weight, 6),
                "sensitivity": level,
                "path": list(walk),
            }
            existing = best.get(other)
            if existing is None or candidate["score"] > existing["score"]:
                best[other] = candidate

            key = (other, next_dist, origin)
            if key in visited:
                continue
            visited.add(key)
            queue.append((other, next_dist, origin, weight, walk))

    # 封顶值取最弱种子：这样「按 score 重排」也不会把扩展卡顶到任何种子之前。
    cap = min(seed_scores.values()) if seed_scores else 0.0
    cards: list[dict] = []
    for card_id, cand in sorted(best.items(), key=lambda kv: kv[1]["graph_score"], reverse=True):
        payload = _load_card(conn, card_id, score=min(cand["graph_score"], cap), now=now,
                             allow_hidden=allow_hidden)
        if payload is None:
            continue
        payload |= {k: cand[k] for k in
                    ("seed_card_id", "seed_title", "seed_score", "graph_score",
                     "hops", "edge_type", "edge_weight", "path")}
        payload["score"] = round(min(cand["graph_score"], cap), 6)
        cards.append(payload)

    block.update({
        "expanded": bool(cards),
        "count": len(cards),
        "edges_used": edges_used,
        "edges_by_type": by_type,
        "truncated_types": sorted(truncated),
        "filtered_local_only": {"nodes": len(filtered_nodes), "edges": len(filtered_edges)},
        "filtered_hidden_state": len(filtered_hidden),
        "cards": cards,
    })
    if not cards:
        block["no_result_reason"] = "no_expansion"
    return block


def _card_state(conn, card_id: str) -> tuple[str, str] | None:
    """一次取 state 与 sensitivity。

    D-181 让遍历多了一个「这张卡是不是隐藏态」的判断。分两次查同一行等于
    每条边多跑一次往返，而这两列本来就属于同一次读取。
    """
    row = conn.execute("SELECT state, sensitivity FROM cards WHERE id = ?",
                       (card_id,)).fetchone()
    return None if row is None else (row["state"], row["sensitivity"])


def _recency_of(conn, card_id: str, now: datetime) -> float:
    row = conn.execute("SELECT event_time FROM cards WHERE id = ?", (card_id,)).fetchone()
    return _recency(row["event_time"], now) if row else 0.0
