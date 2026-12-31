"""混合检索：FTS5 词法 + Ollama 向量 + 结构化过滤 + 加权打分。

打分公式（任务卡指定）：
    score = w_sim*sim + w_importance*importance + w_recency*recency
            + w_confidence*confidence - w_decay*decay + relevance_bonus + policy_adjustment

relevance_bonus 处理标题精确命中与直接证据；policy_adjustment 记录任务、新鲜度和纠错调整，
不改变准入门，且在 components 中逐项公开。
其中 sim 是向量余弦与词法得分的混合，权重与标定参数见 config.py（记录 CONFIG_VERSION）。

「无命中」的判定与排序分开：排序用上面的综合分，是否算命中只看相关性
（向量余弦 >= min_sim_cos 或有词法命中）。否则一条 importance=1 的无关卡片
会靠非相关项把分数抬过阈值，变成编造命中。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

import numpy as np

from . import audit
# `status` 在这个模块里是**局部变量名**（检索结果 status=ok/no_result），
# 直接 `from . import status` 会让函数里的 `status = "ok"` 把模块名遮蔽掉，
# 报错形态是「局部变量在赋值前被引用」，与真实原因（命名冲突）看起来毫无关系。
# 故状态卡模块在这边一律叫 card_status。见 D-155。
from . import forgetting, graph
from . import status as card_status
from .audit import DEFAULT_ACTOR
from .config import API_SCHEMA_VERSION, CONFIG
from .ollama_client import Embedder, EmbedError, embedding_model_id
from .schema import validate_search_payload
from .text import (
    char_coverage,
    cjk_bigrams,
    content_chars,
    count_bigram_hits,
    fts_match_expr, index_text,
    identifier_hits,
    latin_tokens,
    normalize_name,
)


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def _filter_sql(filters: dict, *, exposure: str | None = None) -> tuple[str, list]:
    clauses, params = [], []
    # cloud 暴露模式（§D.12）：local_only 卡片在读的入口就被过滤掉，
    # 而不是靠上层「记得不要展示」。过滤放在 SQL 里，详情卡也不会被顺手带出来。
    if exposure == "cloud":
        clauses.append("c.sensitivity = 'api_ok'")
    if "time_from" in filters:
        clauses.append("c.event_time >= ?")
        params.append(filters["time_from"])
    if "time_to" in filters:
        clauses.append("c.event_time <= ?")
        params.append(filters["time_to"])
    if "event_type" in filters:
        clauses.append("c.event_type = ?")
        params.append(filters["event_type"])
    if "state" in filters:
        clauses.append("c.state = ?")
        params.append(filters["state"])
    else:
        # P9.3：默认不返回已被取代的状态卡。**调用方显式给 state 时不加这条** ——
        # 「我要看历史」是个明确的请求，替它过滤掉才是错的。
        hidden = card_status.hidden_state_sql("c.state")
        if hidden:
            clauses.append(hidden)
            params.extend(card_status.hidden_state_params())
    if "person" in filters:
        norm = normalize_name(filters["person"])
        clauses.append(
            "EXISTS (SELECT 1 FROM card_entities ce JOIN entities en ON en.id = ce.entity_id"
            " WHERE ce.card_id = c.id AND en.norm_name = ?)"
        )
        params.append(norm)
    sql = (" AND " + " AND ".join(clauses)) if clauses else ""
    return sql, params


def _lexical_scores(conn, query: str, *, limit: int = 200) -> dict[str, float]:
    expr = fts_match_expr(query)
    if not expr:
        return {}
    try:
        rows = conn.execute(
            """
            SELECT f.card_id AS card_id, bm25(cards_fts, 0.0, 2.5, 1.5, 1.0) AS rank
              FROM cards_fts f
              JOIN cards c ON c.id = f.card_id
             WHERE cards_fts MATCH ? AND c.kind = 'event_index'
             ORDER BY rank
             LIMIT ?
            """,
            (expr, limit),
        ).fetchall()
    except sqlite3.OperationalError:
        # 查询串异常时退化为纯向量检索，不把 500 抛给调用方
        return {}
    return {r["card_id"]: max(0.0, -float(r["rank"])) for r in rows}


# 「在问当前状态」的查询特征（D-164）。这不是关键词检索，是意图判定：
# 出现这些词，问的多半是「现在到哪一步」，答案在状态卡里。
# 之所以只加状态词、不加别的事件类型，是因为状态卡有唯一性（一个主体一张），
# 排序错了就是给了个过期答案；事件卡是流水，多排一张少排一张不致命。
STATUS_INTENT_WORDS = ("现在", "当前", "目前", "进展", "进度", "状态",
                       "到哪", "走到", "怎么样", "如何了", "什么情况", "最新")


def _has_status_intent(query: str) -> bool:
    return any(w in query for w in STATUS_INTENT_WORDS)


def _load_candidates(conn, where_sql: str, params: list, *, channel: str = "event",
                     exclude_tasks: bool = True, exposure=None):
    # 任务通道的候选 = 「有 tasks 记录的那张卡」，也就是派生出来的任务卡。
    # 不用 event_type='task' 判断：来源事件本身也可能被标成 task，
    # 用它会把「事件的转述」和「任务本身」混在一起。
    #
    # 事件通道反之要**排除**任务卡：派生任务卡与原事件卡标题几乎一样，
    # 两条一起返回等于同一件事报两遍，而且任务卡还带着 status/due 字段会误导。
    # 想看任务就显式用 channel=task（或 filters.event_type='task'）。
    # Task identity is (card, title), not card. Never attach a random task to an event.
    tasks = channel == "task"
    channel_sql = "" if tasks or not exclude_tasks else " AND c.event_type != 'task'"
    join = "JOIN tasks t ON t.card_id=c.id" if tasks else ""
    if tasks and exposure == "cloud":
        channel_sql += " AND t.sensitivity='api_ok'"
    task_fields = ("t.id AS task_id,t.status AS task_status,t.due_time AS task_due"
                   if tasks else "NULL AS task_id,NULL AS task_status,NULL AS task_due")
    title = "t.title" if tasks else "c.title"
    rows = conn.execute(
        f"""
        SELECT c.id, {title} AS title, c.summary, c.event_type, c.state, c.event_time, c.place,
               c.importance, c.confidence, c.decay, c.source, c.raw_segment_id,
               c.access_count, c.last_accessed, c.sensitivity, c.meta_json,
               c.updated_at, c.subject_key,
               e.model AS embed_model, e.dim AS embed_dim, e.vector AS vector,
               (SELECT bigram FROM cards_fts f WHERE f.card_id = c.id) AS bigram_text,
               (SELECT COUNT(*) FROM cards d
                 WHERE d.parent_id = c.id AND d.kind = 'event_detail') AS detail_count,
               (SELECT COUNT(*) FROM raw_segments rs WHERE rs.card_id = c.id) AS raw_count,
               {task_fields}
          FROM cards c {join}
          LEFT JOIN card_embeddings e ON e.card_id = c.id
         WHERE c.kind = 'event_index'{channel_sql}{where_sql}
        """,
        params,
    ).fetchall()
    return rows


# 改期/取消/推迟这类「要改变任务状态」的查询，不能当成普通任务检索。
# P2 没有「自动改期」能力，若把旧任务当命中返回，模型会以为事情还在原状 ——
# 正确做法是明确说「这看起来是要改状态，请用 pma_task_update」，即返回 no_result + 原因。
TASK_MUTATION_MARKERS = ("改到", "改期", "推迟", "延后", "提前到", "取消", "不做了", "别做了",
                         "撤回", "作废")


def _task_struct_score(query: str, row, coverage: float, bigram_hits: int) -> tuple[float, dict]:
    """任务通道的结构化信号（§0.4：结构化为主，余弦只作辅助）。

    四个分量都不依赖语义相似度：
      1. 查询本身像不像任务（祈使/交付物/时间，规则判定）；
      2. 查询与任务卡的**字符覆盖**（去掉功能字后的内容字命中比例）——
         这一项刻意不用「交付物词表」判，否则「供应商名单」这种表外词会漏；
      3. 时间表达式与任务 due_time 是否对得上；
      4. 共有 2 字组数量（粗糙但稳定的「不是只撞一个字」证据）。
    """
    from .tasks import detect_task_signal

    q_signal = detect_task_signal(query)
    card_text = f"{row['title']} {row['summary'] or ''}"
    q_score = min(q_signal.score, 1.0)

    time_match = 0.0
    if q_signal.due_hint:
        if row["task_due"] and q_signal.due_hint in (row["task_due"] or ""):
            time_match = 1.0
        else:
            time_match = 0.6 if any(ch.isdigit() for ch in q_signal.due_hint) else 0.4

    bigram_bonus = min(1.0, bigram_hits / 3.0)
    struct = 0.30 * q_score + 0.45 * coverage + 0.15 * time_match + 0.10 * bigram_bonus
    return round(min(struct, 1.0), 6), {
        "query_signal": round(q_score, 4),
        "coverage": round(coverage, 4),
        "time_match": round(time_match, 4),
        "bigram_bonus": round(bigram_bonus, 4),
    }


def _recency(event_time: str, now: datetime) -> float:
    delta_days = max(0.0, (now - _parse_dt(event_time)).total_seconds() / 86400.0)
    half_life = max(CONFIG.recency_half_life_days, 1e-6)
    return 0.5 ** (delta_days / half_life)


def _rescale(cos: float) -> float:
    lo, hi = CONFIG.sim_cos_floor, CONFIG.sim_cos_ceil
    if hi <= lo:
        return max(0.0, cos)
    return min(1.0, max(0.0, (cos - lo) / (hi - lo)))


def _load_entity_names(conn) -> list[str]:
    """库里已有的实体名，用于把查询里的人物/地点从「内容词」里剔除。

    理由：硬负例（「上次和张三聊量子计算」）与正例共享人名，人名会同时抬高
    余弦与词法得分，只有把人名摘掉、只看内容词覆盖，才能区分「真的聊过」和
    「只提到了同一个人」。
    """
    return [r["name"] for r in conn.execute("SELECT name FROM entities ORDER BY LENGTH(name) DESC")]


def _strip_entities(query: str, names: list[str]) -> str:
    """剥掉查询里的已知实体名，只留「问的是什么」。

    剥的目的：问「张三最近怎么样」时，不想让命中的理由仅仅是「卡里有张三」
    —— 那样每张提到他的卡都会同分。但剥有个反作用，2026-11-07 实测：

        「某项目的进展现在怎样」→ 剥完剩「现在怎样」，内容字只剩 {现, 怎}。
        `content_chars` 只剔功能字，「怎样/现在」不是功能字，所以兜底没触发，
        于是**任何卡都覆盖不了这条查询**，前 7 名全是无关事件卡。
        问谁就查不到谁，而且不报错。

    所以加一道：剥完只剩骨头（少于 3 个内容字、或不到原来四成）就不剥。
    实体名本身是最强的定位线索，宁可让它参与覆盖计算，也不要把它扔掉。
    """
    text = query
    for name in names:
        if name and name in text:
            text = text.replace(name, " ")
    before = len(content_chars(query))
    after = len(content_chars(text))
    if after < max(3, before * 0.4):
        return query
    return text


SNIPPET_WIDTH = 64


def _card_body(conn, card_id: str) -> str:
    """卡片可读正文：详情卡 > 本卡 detail > 原始记录 > 摘要。"""
    row = conn.execute(
        """
        SELECT c.summary, c.detail,
               (SELECT d.detail FROM cards d
                 WHERE d.parent_id = c.id AND d.kind = 'event_detail' LIMIT 1) AS child,
               (SELECT rs.text FROM raw_segments rs
                 WHERE rs.card_id = c.id ORDER BY rs.created_at DESC LIMIT 1) AS raw
          FROM cards c WHERE c.id = ?
        """,
        (card_id,),
    ).fetchone()
    if row is None:
        return ""
    return row["child"] or row["detail"] or row["raw"] or row["summary"] or ""


def _matched_snippet(text: str, query: str, *, width: int = SNIPPET_WIDTH) -> str | None:
    """在正文里找「命中的那句话」。

    正文命中如果不给这一句，结果看起来就是「搜一个词，出来一张标题毫不相干的卡」——
    用户没法判断是真命中还是噪声。取第一个共有的 2 字组所在位置，向两侧各取一段；
    找不到位置（例如只靠覆盖率拼上的）就退回正文开头，也不假装知道在哪。
    """
    flat = " ".join((text or "").split())
    if not flat:
        return None
    pos = -1
    for term in cjk_bigrams(query) + latin_tokens(query):
        idx = flat.find(term)
        if idx >= 0 and (pos < 0 or idx < pos):
            pos = idx
    if pos < 0:
        return flat[:width] + ("…" if len(flat) > width else "")
    start = max(0, pos - width // 3)
    end = min(len(flat), start + width)
    head = "…" if start > 0 else ""
    tail = "…" if end < len(flat) else ""
    return f"{head}{flat[start:end]}{tail}"


def _count_hidden_local_only(conn, filters: dict, channel: str) -> int:
    """cloud 模式下被过滤掉的 local_only 条数（只报数，不返回内容）。"""
    clause, params = _filter_sql(filters)
    channel_sql = " AND EXISTS (SELECT 1 FROM tasks t WHERE t.card_id = c.id)" if channel == "task" else ""
    sql = (
        "SELECT COUNT(*) FROM cards c WHERE c.kind='event_index' AND c.sensitivity='local_only'"
        + channel_sql + clause
    )
    return conn.execute(sql, params).fetchone()[0]


def _prefer_direct_evidence(scored: list[dict]) -> None:
    """Break metadata-driven inversions among semantically unsupported matches.

    Keep body recall intact. Promote only the strongest direct match with full
    header coverage and no weaker lexical evidence. Evaluate against original
    scores, so promotions cannot cascade or depend on candidate iteration order.
    """
    bonuses = {item["card_id"]: 0.0 for item in scored}
    for body in scored:
        bc = body["components"]
        if body["gate"] != "body" or (bc["cos"] is not None and bc["cos"] >= CONFIG.sim_cos_floor):
            continue
        direct = [item for item in scored
                  if item["gate"] == "lexical"
                  and item["components"]["char_coverage"] == 1.0
                  and item["components"]["lex"] >= bc["lex"]
                  and item["components"]["bigram_hits"] >= bc["bigram_hits"]
                  and item["confidence"] >= body["confidence"]
                  and not item["meta"].get("superseded_by")
                  and (item["components"]["cos"] is None
                       or item["components"]["cos"] < CONFIG.sim_cos_floor)]
        if not direct:
            continue
        best = max(direct, key=lambda item: (item["score"], item["card_id"]))
        # One response-score precision unit makes the preference explicit.
        bonuses[best["card_id"]] = max(
            bonuses[best["card_id"]], body["score"] + 0.000001 - best["score"])
    for item in scored:
        bonus = round(bonuses[item["card_id"]], 6)
        item["components"]["relevance_bonus"] = bonus
        item["score"] = round(item["score"] + bonus, 6)


def search(conn, embedder: Embedder, payload: object, *, actor: str = DEFAULT_ACTOR,
           exposure: str | None = None, probe=False) -> dict:
    req = validate_search_payload(
        payload, max_top_k=CONFIG.max_top_k, default_top_k=CONFIG.default_top_k
    )
    query, top_k, filters = req["query"], req["top_k"], req["filters"]
    channel = req["channel"]
    if filters.get("event_type") == "task":
        channel = "task"
        filters = {k:v for k,v in filters.items() if k != "event_type"}
    is_task = channel == "task"

    # A dependency outage must not take the independent lexical channel down.
    # Catch only the embedding contract error; SQL and programming failures still fail.
    qvec = None
    try:
        qvec = np.asarray(embedder.embed([query])[0], dtype=np.float32)
        if qvec.shape != (embedder.dim,) or not np.isfinite(qvec).all():
            raise EmbedError("invalid query embedding")
    except EmbedError:
        qvec = None
    degraded = qvec is None
    qnorm = (float(np.linalg.norm(qvec)) or 1.0) if qvec is not None else 1.0
    vector_share = 0.0 if degraded else CONFIG.sim_vector_share

    where_sql, params = _filter_sql(filters, exposure=exposure)
    rows = _load_candidates(conn, where_sql, params, channel=channel,
                           exclude_tasks="event_type" not in filters, exposure=exposure)
    lex = _lexical_scores(conn, query)
    hidden_local_only = _count_hidden_local_only(conn, filters, channel) if exposure == "cloud" else 0

    entity_names = _load_entity_names(conn)
    content_query = _strip_entities(query, entity_names)
    # 内容字符：查询剔除已有人物/地点与功能字；若摘空（例如只问了某个人），退回全查询。
    # 覆盖与 2 字组必须用同一份查询文本，否则「张三」这种纯人名查询会因 2 字组取空而漏检。
    coverage_query = content_query if content_chars(content_query) else query
    query_chars = content_chars(coverage_query)

    now = _now_dt()
    expect_model = embedding_model_id(embedder)
    stale_models: set[str] = set()

    mutation_markers = [m for m in TASK_MUTATION_MARKERS if m in query] if is_task else []
    status_intent = (not is_task) and _has_status_intent(query)

    # 第一遍：算余弦（用于对比度）与字符覆盖
    # Historical titles are aliases, never new facts. Resolve through the full
    # correction chain and only promote a target already inside the caller's filters.
    aliases = set()
    if not is_task and "state" not in filters and not filters.get("time_to"):
        from .versioning import validity
        for old in conn.execute("""SELECT * FROM cards WHERE kind='event_index'
                  AND (superseded_by IS NOT NULL OR json_extract(meta_json,'$.superseded_by') IS NOT NULL)
                  AND (? <> 'cloud' OR sensitivity='api_ok')""", (exposure or "local",)):
            title = old["title"].strip().casefold()
            needle = query.strip().casefold()
            if title == needle or (len(needle)>=6 and needle in title):
                target = validity(conn,old,exposure)["superseded_by"]
                if target: aliases.add(target)
    prepared: list[dict] = []
    cos_values: list[float] = []
    for row in rows:
        cos = None
        if qvec is not None and row["vector"] is not None and row["embed_dim"] == qvec.shape[0]:
            if row["embed_model"] != expect_model:
                stale_models.add(row["embed_model"])
            vec = np.frombuffer(row["vector"], dtype=np.float32)
            denom = float(np.linalg.norm(vec)) * qnorm
            cos = float(np.dot(qvec, vec) / denom) if denom else 0.0
            cos_values.append(cos)
        card_text = f"{row['title']} {row['summary'] or ''}"
        # 正文（detail / raw / 详情卡）2026-11-08 起也进了 FTS 的 bigram 列，
        # 于是 `bigram_text` 就是「这张卡所有可检索的字」——覆盖率的第二个口径用
        # 它算，正文里出现的词才算「卡片里有」。两个口径要分开算：只把头部的
        # 覆盖放宽到全文，等于把「长卡天然高覆盖」变成准入门，无关查询会被捞上来。
        body_text = row["bigram_text"] or ""
        if is_task:
            body_text += " " + index_text(row["title"])
        prepared.append(
            {
                "row": row,
                "cos": cos,
                "lex_rel": lex.get(row["id"], 0.0),
                "coverage": char_coverage(query_chars, card_text),
                "body_coverage": char_coverage(query_chars, body_text),
                "bigram_hits": count_bigram_hits(coverage_query, body_text),
                # 专名命中（D-143）：query 里的 ASCII 标识符在 FTS 索引里整体出现的那些。
                # 索引侧 `index_text` 已经把 latin token 一并写入，所以这里只做集合交。
                # **用 `query` 而不是 `coverage_query`**：后者是剥掉已知实体名之后的串
                # （`_strip_entities`），而标识符一旦被登记成实体（如 qwen3），就会被
                # 剥没 —— 于是「搜自己刚登记过的专名」反而 no_result。实体名是最强的
                # 检索线索，不该在专名门上被消除。
                "identifier_hits": identifier_hits(
                    query, set((row["bigram_text"] or "").split())),
            }
        )
    cos_mean = float(np.mean(cos_values)) if cos_values else 0.0

    open_list = is_task and query.strip(" ？?。") in {
        "待办","待办任务","我的待办","未完成任务","还有哪些任务","有哪些待办","还有什么没做","还有哪些未完成任务"}
    scored: list[dict] = []
    for item in prepared:
        row, cos = item["row"], item["cos"]
        contrast = (cos - cos_mean) if cos is not None else 0.0
        lex_rel = item["lex_rel"]
        lex_norm = lex_rel / (lex_rel + CONFIG.lex_k) if lex_rel > 0 else 0.0
        vec_part = _rescale(cos) if cos is not None else 0.0
        sim = vector_share * vec_part + (1.0 - vector_share) * lex_norm

        cov = item["coverage"]
        bigram_hits = item["bigram_hits"]

        if is_task:
            # 任务通道：结构化信号为主、向量为辅（§0.4 的结论：任务查询之间的 bigram
            # 高度相似，「周五前」与「下周一」的余弦也几乎一样，靠语义分不开）。
            struct, struct_parts = _task_struct_score(query, row, cov, bigram_hits)
            sim = CONFIG.task_struct_share * struct + (1.0 - CONFIG.task_struct_share) * sim
            gate_struct = struct >= CONFIG.task_min_struct_score
            gate_vector = (
                cos is not None
                and cos >= CONFIG.task_min_sim_cos
                and contrast >= CONFIG.task_min_cos_contrast
                and cov >= CONFIG.task_min_char_coverage
            )
            gate_lexical = False
            passed = (gate_struct or gate_vector or open_list) and not mutation_markers
            gate_name = "open_tasks" if open_list else ("struct" if gate_struct else "vector")
        else:
            struct, struct_parts = None, None
            gate_lexical = cov >= CONFIG.min_char_coverage and bigram_hits >= CONFIG.min_matched_bigrams
            # 正文门（2026-11-08）：命中落在正文里也算命中 —— 以前只切标题+摘要，
            # 「详情里写过、标题没写」的词搜不到，用户看到的现象是「检索只认卡名」。
            gate_body = (item["body_coverage"] >= CONFIG.min_body_coverage
                         and bigram_hits >= CONFIG.min_body_bigrams)
            # 专名门（D-143）：完整命中一个标识符就放行，不受字符覆盖约束。
            # 不加这道门时 `num_ctx 设置` 恒为 no_result —— 即使卡里就有这个词。
            gate_identifier = bool(item["identifier_hits"])
            gate_vector = cos is not None and cos >= CONFIG.min_sim_cos and contrast >= CONFIG.min_cos_contrast
            passed = gate_lexical or gate_body or gate_identifier or gate_vector
            gate_name = ("lexical" if gate_lexical
                         else "body" if gate_body
                         else "identifier" if gate_identifier else "vector")
            # 状态意图门（D-164）：问「现在怎样」时，状态卡命中 2 个以上 2 字组
            # 就放它进来，不要求 45% 字符覆盖 —— 状态卡标题里是项目名 + 进度描述，
            # 长句查询按覆盖率卡必然过不去。
            # 为什么是 2 个而不是 1 个：1 个 2 字组太容易撞（「验证」一个词就能让
            # 无关的状态卡挤进查询第一名），实测确认过。
            # 也只对 status 放宽，别的类型不许走这道门。
            if not passed and status_intent and row["event_type"] == "status" \
                    and bigram_hits >= 2:
                passed = True
                gate_name = "status_intent"

        recency = _recency(row["event_time"], now)
        w = CONFIG.weights
        score = (
            w.w_sim * sim
            + w.w_importance * row["importance"]
            + w.w_recency * recency
            + w.w_confidence * row["confidence"]
            - w.w_decay * row["decay"]
        )
        if row["id"] in aliases:
            passed, gate_name = True, "corrected_title"
            score += 1.0
        if not passed:
            continue
        card_meta = {}
        if row["meta_json"]:
            try:
                card_meta = json.loads(row["meta_json"])
            except (json.JSONDecodeError, TypeError):
                card_meta = {}
        scored.append(
            {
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
                "source": {
                    "origin": row["source"],
                    "raw_segment_id": row["raw_segment_id"],
                    "card_kind": "event_index",
                },
                "expandable": {
                    # detail 恒可展开：没有存详情卡时由服务端用结构化字段 + raw 现组
                    # cloud 暴露模式下 local_only 已被过滤，故这里恒为 True
                    "detail": True,
                    "detail_stored": bool(row["detail_count"]),
                    "raw": bool(row["raw_count"]),
                },
                "task": (
                    {"task_id": row["task_id"], "status": row["task_status"], "due_time": row["task_due"]}
                    if row["task_id"] else None
                ),
                "meta": card_meta,
                # P9.3：状态卡的新鲜度。非状态卡为 None。
                # 「命中了但可能是旧的」必须让调用方看见 —— 一张三天没动的项目状态，
                # 在答案里和在库里说同样的话，但可信度完全不同。
                "freshness": card_status.freshness(row, now=now),
                "score": round(score, 6),
                "gate": gate_name,
                # 正文命中时补「命中的那句话」（下面按 top_k 现算，不在候选循环里做）。
                "matched_snippet": None,
                # P4：种子/扩展的分组标记。响应里两种卡同形，靠这个字段区分，
                # 不需要调用方去比对 graph.seed_ids。
                "rank_group": "seed",
                "components": {
                    "sim": round(sim, 6),
                    "cos": None if cos is None else round(cos, 6),
                    "cos_contrast": round(contrast, 6),
                    "char_coverage": round(cov, 6),
                    "bigram_hits": bigram_hits,
                    "identifier_hits": item["identifier_hits"],
                    "lex": round(lex_norm, 6),
                    "struct": struct,
                    "struct_parts": struct_parts,
                    "importance": row["importance"],
                    "recency": round(recency, 6),
                    "confidence": row["confidence"],
                    "decay": row["decay"],
                },
            }
        )

    if not is_task:
        _prefer_direct_evidence(scored)
    # Completed tasks remain searchable. Explicit open-task requests drop terminal rows.
    if open_list or (is_task and any(term in query for term in ("待办","未完成","还没做","进行中"))):
        scored = [i for i in scored if i["task"]["status"] not in ("done","cancelled","failed")]
    for item in scored:
        before = item["score"] - float(item["gate"] == "corrected_title")
        if not is_task and item["title"].strip() == query.strip() and not item["meta"].get("superseded_by") and item["state"] != "superseded":
            item["components"]["relevance_bonus"] += 0.04
            item["score"] += 0.04
            before += 0.04
        if item["meta"].get("superseded_by") or item["state"] in ("superseded","archived"):
            item["score"] -= 1.0
        fresh = item.get("freshness")
        if status_intent and fresh and fresh["is_stale"]:
            item["score"] -= 0.08
        if is_task and item["title"].strip() == query.strip():
            item["score"] += 0.2
        item["components"]["policy_adjustment"] = round(item["score"] - before, 6)
        item["score"] = round(item["score"],6)
    scored.sort(key=lambda item: item["score"], reverse=True)
    if open_list:
        scored.sort(key=lambda i: (i["task"]["due_time"] or "9999", i["task"]["task_id"]))
    top = scored[:top_k]

    if probe:
        # Identical top-k ranking, no revive, audit, graph expansion or counter writes.
        return {"results": top, "degraded": degraded}
    # 只给「正文门」进来的结果现算命中片段：标题/摘要命中时，列表里那一行本身就是证据；
    # 给全部结果都查一遍正文会把每次检索变成 top_k 次额外的库读。
    for item in top:
        if item["gate"] == "body":
            item["matched_snippet"] = _matched_snippet(_card_body(conn, item["card_id"]), query)

    # P4 第 20 条：灰化卡遇到强线索要复活。放在图扩展之前 —— 复活会联动边状态，
    # 先复活再扩展，扩展看到的边状态才与响应里报的一致。
    revived = forgetting.revive_on_search(conn, top, query=query, now=now, actor=actor)

    # P4 第 10–16 条：图扩展。种子恒排在扩展之前（第 12 条），
    # 所以这里是「拼接」而不是「合并后重排」。
    # D-181：把「调用方是否显式指定了 state」传下去，与 _filter_sql 同一判据 ——
    # 显式就是「我要看历史」，图扩展不能再按默认隐藏集把邻居挡掉。
    graph_block = graph.expand(conn, top, mode=req["graph_expand"],
                               exposure=exposure or "local", query=query, now=now,
                               explicit_state="state" in req["filters"])
    expanded_cards = graph_block.pop("cards", [])[:top_k]
    graph_block["revived"] = [r["card_id"] for r in revived]
    final_results = top + expanded_cards
    from .versioning import validity
    for item in final_results:
        record = conn.execute("SELECT * FROM cards WHERE id=?", (item["card_id"],)).fetchone()
        info = validity(conn, record, exposure)
        if info["historical"]:
            item.update(info)
            item["title"] = "【历史，勿作为现行依据】" + item["title"]
            if exposure == "cloud":
                item.get("meta", {}).pop("superseded_by", None)

    if req["graph_expand"] != "off":
        audit.append(
            action="search.graph_expand",
            target=f"pma://search?q={query[:60]}",
            detail=(f"mode={req['graph_expand']} hops={graph_block['hops']} "
                    f"seeds={len(top)} expanded={graph_block['count']} "
                    f"edges_used={graph_block['edges_used']} "
                    f"by_type={graph_block['edges_by_type'] or '-'} "
                    f"truncated_types={graph_block['truncated_types'] or '-'} "
                    f"filtered_nodes={graph_block['filtered_local_only']['nodes']} "
                    f"filtered_edges={graph_block['filtered_local_only']['edges']} "
                    f"filtered_hidden={graph_block['filtered_hidden_state']} "
                    f"hidden_allowed={graph_block['hidden_state_allowed']} "
                    f"revived={graph_block['revived'] or '-'} exposure={exposure or 'local'}"),
            actor=actor,
        )

    status = "ok" if final_results else "no_result"
    result = {
        "schema_version": API_SCHEMA_VERSION,
        "status": status,
        "query": query,
        "retrieval": {
            "mode": "lexical" if degraded else "hybrid",
            "degraded": degraded,
            "reason": "embedding_unavailable" if degraded else None,
            "limitation": "Semantic matches may be missing; no result does not prove absence."
                          if degraded else None,
        },
        "channel": channel,
        "exposure": exposure or "local",
        "top_k": top_k,
        "filters": filters,
        "count": len(final_results),
        "seed_count": len(top),
        "candidates": len(rows),
        "filtered_local_only": hidden_local_only,
        "results": final_results,
        # P9.3：全库范围内「很久没更新的状态卡」。放在顶层而不是只挂在命中项上：
        # 用户问某个项目怎么样时，如果那张卡确实过期了，必须能一眼看到 ——
        # 而不是等他点开某一条才发现旁边有行小字。
        "stale_status_cards": card_status.stale_cards(
            conn, now=now, exposure=exposure or "local", limit=5),
        "graph": graph_block,
        "scoring": {
            "config_version": CONFIG.config_version,
            "weights": CONFIG.weights.as_dict(),
            "sim_share": {"vector": vector_share, "lexical": round(1 - vector_share, 3)},
            "channel": channel,
            "gate": (
                {
                    "task_min_struct_score": CONFIG.task_min_struct_score,
                    "task_min_sim_cos": CONFIG.task_min_sim_cos,
                    "task_min_cos_contrast": CONFIG.task_min_cos_contrast,
                    "task_min_char_coverage": CONFIG.task_min_char_coverage,
                    "task_struct_share": CONFIG.task_struct_share,
                }
                if is_task else
                {
                    "min_char_coverage": CONFIG.min_char_coverage,
                    "min_matched_bigrams": CONFIG.min_matched_bigrams,
                    "min_sim_cos": CONFIG.min_sim_cos,
                    "min_cos_contrast": CONFIG.min_cos_contrast,
                }
            ),
            "cos_rescale": [CONFIG.sim_cos_floor, CONFIG.sim_cos_ceil],
            "recency_half_life_days": CONFIG.recency_half_life_days,
            "graph_shares": {"seed": CONFIG.graph_seed_share,
                             "edge": CONFIG.graph_edge_share,
                             "recency": CONFIG.graph_recency_share},
            "edge_min_confidence": CONFIG.edge_min_confidence,
        },
    }
    if status == "no_result":
        if is_task and mutation_markers:
            result["reason"] = (
                f"查询含任务状态变更意图（{mutation_markers}），任务通道不把它当普通检索返回："
                "返回旧任务会让人以为事情还在原状"
            )
            result["hint"] = "这是要改状态，请用 pma_task_update 更新，而不是检索。"
            audit.append(
                action="search.mutation_intent",
                target=f"pma://search?q={query[:60]}",
                detail=f"markers={mutation_markers} channel=task",
                actor=actor,
            )
        elif is_task:
            result["reason"] = (
                "任务通道无命中：结构化信号 "
                f"< {CONFIG.task_min_struct_score}，且（余弦 < {CONFIG.task_min_sim_cos} 或 "
                f"对比度 < {CONFIG.task_min_cos_contrast} 或覆盖 < {CONFIG.task_min_char_coverage}）"
            )
        else:
            result["reason"] = (
                "没有任何卡片同时满足命中门槛与过滤条件："
                f"字符覆盖 < {CONFIG.min_char_coverage} 或共有 2 字组 < {CONFIG.min_matched_bigrams}，"
                f"且（余弦 < {CONFIG.min_sim_cos} 或对比度 < {CONFIG.min_cos_contrast}）"
            )
        if exposure == "cloud" and hidden_local_only:
            result["reason"] += f"；另有 {hidden_local_only} 张 local_only 卡片被 cloud 暴露模式过滤"
        if req["graph_expand"] != "off":
            # 第 15 条：图扩展不制造结果。没有种子就没有扩展，如实说明而不是「编一条」。
            result["reason"] += (
                f"；图扩展 mode={req['graph_expand']} 也没有带来额外卡片"
                f"（{graph_block['no_result_reason'] or '-'}）"
            )
        # 只有还没给过专属提示时才用通用话术。
        # 曾经无条件覆盖，导致上面「请用 pma_task_update」的提示被这句盖掉，
        # 调用方看到的仍是「可以放宽过滤再查」——方向正好相反。
        result.setdefault(
            "hint", "记忆中没有相关记录，请勿据此推测内容；如需可按时间或人物放宽过滤再查。"
        )

    if degraded and status == "no_result":
        result["reason"] = "嵌入不可用，当前仅词法/结构化检索无命中；语义匹配可能遗漏。"
        if not (is_task and mutation_markers):
            result["hint"] = "不能据此断言没有记录；可换原文关键词或恢复嵌入服务后重查。"

    audit.append(
        action="search.query",
        target=f"pma://search?q={query[:60]}",
        detail=(
            f"status={status} retrieval={'lexical' if degraded else 'hybrid'} channel={channel} exposure={exposure or 'local'} "
            f"hits={len(final_results)} seeds={len(top)} "
            f"candidates={len(rows)} lex_candidates={len(lex)} hidden_local_only={hidden_local_only} "
            f"graph={req['graph_expand']} filters={filters or '-'} "
            f"top={[t['card_id'] for t in final_results[:3]]}"
            + (f" stale_embed_models={sorted(stale_models)}" if stale_models else "")
        ),
        actor=actor,
    )
    return result
