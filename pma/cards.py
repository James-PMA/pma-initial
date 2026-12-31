"""卡片写入：sha256 去重、详情卡生成、实体 upsert、FTS 与向量落库。"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

import numpy as np

from . import audit, status
from .audit import DEFAULT_ACTOR
from .config import API_SCHEMA_VERSION, CARD_SCHEMA_VERSION, CONFIG
from .entity_match import match_known_entities
from .extract_meta import extract_fields, extraction_source, merge_meta
from .ollama_client import Embedder, EmbedError, embedding_model_id
from .schema import (NormalizedCard, ValidationError, validate_card_payload,
                     validate_card_update_payload)
from .text import index_text


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _canonical(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# 「转述副本」判定（P7 / D-093）。任务卡会派生一张几乎同文的任务卡，若两张都参与
# 结构化提取与洞察扫描，同一句话就成了两个独立来源 —— 下游的同主题规则会把
# 「自己和自己的副本」判成矛盾。判定用两个条件，任一成立即视为副本：
#   1. `source` 以 `:task` 结尾（派生时的命名约定）；
#   2. 挂着一条 `source_event_id` 指向别处的任务行（语义判据，改名也认得出）。
# 两个一起用：只靠命名，改名就失效；只靠任务行，任务被清理后就认不出。
IS_NOT_COPY_SQL = """c.source NOT LIKE '%:task'
   AND NOT EXISTS (SELECT 1 FROM tasks t
                    WHERE t.card_id = c.id AND t.source_event_id != c.id)"""


def content_hash_for(card: NormalizedCard) -> str:
    """去重键 = 结构化事件 + raw 的规范化哈希。

    结构化字段参与哈希，是因为同一段 raw 在不同抽取结果下应视为不同卡片
    （P1 不做真实 LLM 抽取，但接口要能接住）；raw 参与哈希，保证原文改一个字就重算。
    """
    return _sha256(
        _canonical(
            {
                "schema_version": card.schema_version,
                "title": card.title,
                "summary": card.summary,
                "detail": card.detail,
                "event_type": card.event_type,
                "state": card.state,
                "importance": round(card.importance, 6),
                "confidence": round(card.confidence, 6),
                "decay": round(card.decay, 6),
                "event_time": card.event_time,
                "place": card.place,
                "entities": [[e.norm_name, e.kind, e.role] for e in card.entities],
                "raw": card.raw,
            }
        )
    )


def _embed_text(card: NormalizedCard) -> str:
    people = "、".join(e.name for e in card.entities if e.kind == "person")
    places = "、".join(e.name for e in card.entities if e.kind == "place") or (card.place or "")
    parts = [card.title, card.summary]
    if card.detail:
        parts.append(card.detail[:600])
    parts.append(f"类型:{card.event_type}")
    if people:
        parts.append(f"人物:{people}")
    if places:
        parts.append(f"地点:{places}")
    parts.append(f"时间:{card.event_time[:10]}")
    return "\n".join(p for p in parts if p)


def _upsert_entity(conn, name: str, norm_name: str, kind: str, now: str) -> str:
    row = conn.execute(
        "SELECT id FROM entities WHERE norm_name = ?", (norm_name,)
    ).fetchone()
    if row:
        conn.execute(
            """
            UPDATE entities
               SET mention_count = mention_count + 1,
                   last_seen = ?,
                   name = ?,
                   kind = CASE WHEN kind = 'other' THEN ? ELSE kind END
             WHERE norm_name = ?
            """,
            (now, name, kind, norm_name),
        )
        return row["id"]

    entity_id = "en_" + _sha256(norm_name)[:16]
    conn.execute(
        """
        INSERT INTO entities(id, name, norm_name, kind, mention_count, first_seen, last_seen)
        VALUES (?,?,?,?,1,?,?)
        """,
        (entity_id, name, norm_name, kind, now, now),
    )
    return entity_id


def _body_text(detail: str | None, summary: str, raw: str | None) -> str:
    """可检索正文：卡片上能读到的字，一个都不少。

    两处拼装分开：`detail_text` 决定**详情卡里存什么**（那是卡面内容，改了就是改数据），
    这里只决定**哪些字进检索索引**。所以有 detail 时也要把 raw 接上去 —— 只取 detail 的话，
    「原文里说过、摘要与详情里没重述」的那半句永远搜不到，而 expand 明明把 raw 也返回。

    上限 8000 与详情卡一致：FTS 存的是 bigram 集合，再往后的字对检索没有增量价值。
    """
    text = detail or f"【摘要】{summary}\n\n【原始记录】{raw or ''}"
    if raw and raw not in text:
        text = f"{text}\n\n【原始记录】{raw}"
    return text[:8000]


def _fts_upsert(conn, card_id: str, title: str, summary: str,
                body: str | None = None) -> None:
    """写一张卡的检索索引。

    `title` / `summary` 两列保留原文（bm25 靠列权重给标题更高分），`bigram`
    列存 index_text 切出来的 token 集合 —— **2026-11-08 起把正文也切进去**：
    以前只切标题+摘要，于是「正文里有、标题没有」的词永远搜不到，用户看到的是
    「检索只认卡名」。正文字段（detail / raw / 详情卡）见 `_body_text`。
    """
    conn.execute("DELETE FROM cards_fts WHERE card_id = ?", (card_id,))
    payload = " ".join(part for part in (title, summary, body) if part)
    conn.execute(
        "INSERT INTO cards_fts(card_id, title, summary, bigram) VALUES (?,?,?,?)",
        (card_id, title, summary, index_text(payload)),
    )


def _insert_card(
    conn,
    *,
    card_id: str,
    kind: str,
    parent_id: str | None,
    title: str,
    summary: str,
    detail: str | None,
    event_type: str,
    state: str,
    importance: float,
    confidence: float,
    decay: float,
    event_time: str,
    place: str | None,
    source: str,
    raw_segment_id: str | None,
    content_hash: str,
    now: str,
    sensitivity: str,
    sensitivity_reason: str | None,
    meta_json: str,
    subject_key: str | None = None,
) -> None:
    conn.execute(
        """
        INSERT INTO cards(
          id, schema_version, kind, parent_id, title, summary, detail, event_type, state,
          importance, confidence, decay, event_time, place, source, raw_segment_id,
          content_hash, last_accessed, access_count, created_at, updated_at,
          sensitivity, sensitivity_reason, meta_json, subject_key
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,0,?,?,?,?,?,?)
        """,
        (
            card_id, CARD_SCHEMA_VERSION, kind, parent_id, title, summary, detail,
            event_type, state, importance, confidence, decay, event_time, place,
            source, raw_segment_id, content_hash, now, now,
            sensitivity, sensitivity_reason, meta_json, subject_key,
        ),
    )


# 规则类卡片（constraint / preference）就是「规则库」本身。建这类卡之前必须先查已有规则，
# 否则「先查重、再建卡」只在 `/insights/{id}/rule` 一条小路上成立 —— 直连
# `POST /cards` 就能整个绕过去；闸只装在那条小路上时，绕过它的写入没有任何约束。
RULE_EVENT_TYPES = ("constraint", "preference")

# 建卡闸在卡片 meta 里留下的签名。为什么必须有它：
# 「这张规则卡有没有走过查重」原先靠 `meta.rule_duplicates` 存不存在来判断，
# 但手工补写同名字段就能造出同样的记录 ——
# 于是「闸写的」和「手工补的」在库里长得一模一样，任何按存在性判断的检查
# 都会把它算成走过闸。签名只能由闸自己写：谁写的，一眼分得开。
RULE_GATE_SOURCE = "create_card@v1"

# 闸进主写入路径的时间点。
# 分开记的原因：`rule_gate_coverage` 的 total 覆盖的是「库里现在所有规则卡」，
# 建在闸之前的那些永远不可能变绿，拿它当覆盖率就永远只有个位数。
# 口径是「从这个时间点起，新建的规则卡必须过闸」——
# 那么该被考核的分母只有一个：**这个时间点之后新增的规则卡**。
RULE_GATE_SINCE = "2026-11-08T20:19:38+08:00"


class RuleConflict(Exception):
    """规则类卡片撞上已有规则：不建，把判定与候选原样交回去。

    单独一个异常类型而不是 ValidationError：ValidationError 在这条路由上映射 400，
    而「库里已有类似规则」不是参数错，是状态冲突（409）。用 400 会让调用方去改参数，
    改了也没用 —— 该做的是合并或补监督。
    """

    def __init__(self, verdict: str, advice: str, candidates: list[dict]):
        super().__init__(advice)
        self.verdict = verdict
        self.advice = advice
        self.candidates = candidates

    def as_dict(self) -> dict:
        return {"verdict": self.verdict, "advice": self.advice,
                "candidates": self.candidates}


def rule_gate_coverage(conn, since: str | None = None) -> dict:
    """数一遍规则库里「谁真的走过建卡闸」，把自述换成可查的数（D-200）。

    起因：我说过「新账不再欠」，样本其实是 0 —— 闸 20:19:38 才提交，之前所有规则卡
    都建在没有闸的路径上。而唯一显示「有查重痕迹」的那张，痕迹是我两分钟后手写进去的。
    于是定下：**走过闸这件事只有闸自己能签**（`RULE_GATE_SOURCE`），手写的记录不算。

    三档互斥，合起来等于规则卡总数：
      through_gate  闸建的，带签名 → 这是唯一能拿来证明闸在工作的样本；
      hand_written  有记录但没签名（我事后补的 / 旧格式）→ 不计入「走过闸」；
      bypassed      完全没有记录 → 闸存在之前建的，或者从别的路径进来的。

    另给一组 `new_*`：只数「闸上线之后新增」的规则卡，用来回答用户 21:50 定的口径
    （从今天起新建的必须过闸）。老卡的欠账进 `bypassed`，不进 `new_ungated` ——
    两件事混一个分母，结果是两边都看不出真相。
    """
    since = since or RULE_GATE_SINCE
    placeholders = ",".join("?" * len(RULE_EVENT_TYPES))
    rows = conn.execute(
        "SELECT id, meta_json, created_at FROM cards"
        f" WHERE kind = 'event_index' AND event_type IN ({placeholders})"
        " ORDER BY created_at", RULE_EVENT_TYPES).fetchall()

    through, hand, bypassed, verdicts = [], [], [], {}
    new_total, new_ungated = 0, []
    for card_id, meta_json, created_at in rows:
        try:
            meta = json.loads(meta_json or "{}")
        except (TypeError, ValueError):
            meta = {}
        rec = meta.get("rule_duplicates")
        signed = isinstance(rec, dict) and rec.get("source") == RULE_GATE_SOURCE
        if not isinstance(rec, dict):
            bypassed.append(card_id)
        elif signed:
            through.append(card_id)
            verdict = rec.get("verdict") or "?"
            verdicts[verdict] = verdicts.get(verdict, 0) + 1
        else:
            hand.append({"card_id": card_id, "verdict": rec.get("verdict")})

        # 字符串比较够用：created_at 与 since 都是带 +08:00 的同一格式。
        if (created_at or "") >= since:
            new_total += 1
            if not signed:
                new_ungated.append(card_id)

    return {
        "total": len(rows),
        "through_gate": len(through),
        "through_ids": through,
        "through_verdicts": verdicts,
        "hand_written": hand,
        "bypassed": bypassed,
        "source": RULE_GATE_SOURCE,
        "new_since": since,
        "new_total": new_total,
        "new_through": new_total - len(new_ungated),
        "new_ungated": new_ungated,
    }


def _safe_embed(embedder: Embedder, text: str):
    """尽量取向量；向量服务不可用时返回 None，写卡仍照常完成（检索退回关键词通道）。"""
    try:
        vec = np.asarray(embedder.embed([text])[0], dtype=np.float32)
    except EmbedError:
        return None
    if vec.shape != (embedder.dim,) or not np.isfinite(vec).all():
        return None
    return vec


def create_card(conn, embedder: Embedder, payload: object, *, actor: str = DEFAULT_ACTOR,
                allow_new_rule: bool = False,
                allow_new_reason: str | None = None) -> dict:
    card = validate_card_payload(payload)
    # P6.5：从原文提取金额/工期填空到 meta（下游洞察规则要的字段）。
    # 必须在算 content_hash 之前合并 —— 不是为了让哈希含 meta（它本来就不含），
    # 而是让「去重命中」与「新建」两条分支看到同一份 meta。
    extracted = extract_fields(extraction_source(card))
    if extracted["meta"]:
        card.meta = merge_meta(card.meta, extracted["meta"])
    # P9.3：状态型卡片必须先确定主体。推导不出就抛 missing_subject —— 与其静默
    # 建一张「永远不会被更新」的快照，不如在写入这一刻就让调用方把话说清楚。
    subject_key = None
    if status.is_stateful(card.event_type):
        subject_key, _ = status.attach_subject(card)
    elif status.is_soft_stateful(card.event_type):
        # 软状态型（preference）：推得出主体就滚动，推不出就当一张独立偏好放行。
        # 为什么不强制：偏好大多互不相干，逼着填主体等于逼着人不写卡 ——
        # 唯一被拦住的会是记录本身。见 config.SOFT_STATEFUL_EVENT_TYPES。
        attached = status.attach_subject(card, optional=True)
        subject_key = attached[0] if attached else None
    now = _now()
    chash = content_hash_for(card)
    meta_json = json.dumps(card.meta, ensure_ascii=False, sort_keys=True)

    existing = conn.execute(
        "SELECT id, kind, sensitivity FROM cards WHERE content_hash = ?", (chash,)
    ).fetchone()
    if existing:
        # 去重命中时**不静默改写**敏感级：只有调用方显式声明 api_ok 才允许升级，
        # 且必须留审计。反过来说，同内容重复提交不会把 api_ok 降回 local_only。
        if card.sensitivity == "api_ok" and existing["sensitivity"] != "api_ok":
            conn.execute(
                "UPDATE cards SET sensitivity='api_ok', sensitivity_reason='explicit_upgrade_on_dedupe'"
                " WHERE id = ?",
                (existing["id"],),
            )
            conn.execute(
                "UPDATE raw_segments SET sensitivity='api_ok' WHERE card_id = ?", (existing["id"],)
            )
            conn.commit()
            audit.append(
                action="cards.sensitivity_upgrade",
                target=existing["id"],
                detail="去重命中，调用方显式 api_ok → 升级为 api_ok（含 raw）",
                actor=actor,
                card_id=existing["id"],
            )
        detail_row = conn.execute(
            "SELECT id FROM cards WHERE parent_id = ? AND kind = 'event_detail' LIMIT 1",
            (existing["id"],),
        ).fetchone()
        audit.append(
            action="cards.dedupe",
            target=existing["id"],
            detail=f"content_hash={chash[:16]}… 命中已有卡片，跳过写入",
            actor=actor,
            card_id=existing["id"],
        )
        return {
            "status": "deduped",
            # schema_version 描述的是**存下来的卡片**的载荷版本（与去重键一致）；
            # 信封版本另给一个字段，别让一个字段同时表示两件事。见 D-039。
            "schema_version": CARD_SCHEMA_VERSION,
            "api_schema_version": API_SCHEMA_VERSION,
            "card_id": existing["id"],
            "detail_card_id": detail_row["id"] if detail_row else None,
            "deduped": True,
            "sensitivity": "api_ok" if card.sensitivity == "api_ok" else existing["sensitivity"],
            "entities": [e.name for e in card.entities],
            "derived_tasks": [],
            # 去重命中的是已有卡，**不回写 meta**（那会改掉一张已存在的记忆）；
            # 这里只报本次从原文提取到了什么，方便对账「为什么没生效」。
            "meta_extracted": extracted["meta"],
            "meta_extracted_applied": False,
            # 去重命中的是已有卡，本次没有产生新的当前状态，故 superseded 恒为空。
            # 仍在响应里给出主体，便于调用方确认「我以为在建新状态，其实撞了旧卡」。
            "subject": card.meta.get("subject"),
            "subject_key": subject_key,
            "superseded": [],
        }

    index_id = "ec_" + chash[:20]

    # 规则查重（D-196 的第 1~3 种情况，装在主写入路径上而不是某一条小路上）。
    #
    # 只查 `constraint` / `preference`：规则库就是这两类，事件卡混进来是噪声。
    # 四种判定各有各的处置，没有一种叫「先建了再说」：
    #   new            → 放行，把「查过了」记进 meta；
    #   exists_active  → 拒收，指向那张卡（该做的是补机闸让它更死，不是再写一条）；
    #   exists_inactive→ 拒收，指向那张卡（该做的是给它补监督，不是新建一条）；
    #   mergeable      → 拒收，要么 merge_into 那张，要么显式 allow_new_rule + 理由。
    # `allow_new_rule` 不是逃生门，是「我确实合不了」的签名：没写理由一律 400。
    # `_row_to_dict` / 响应都不回写 meta 到已有卡，这里只影响本次要插入的新卡。
    if card.event_type in RULE_EVENT_TYPES:
        from . import insights  # 延迟导入：insights 顶层 import 本模块，会成环
        # 同主体已有 active 线时跳过规则查重：那种情况准确的诊断是「这条主体已经有
        # 一条卡，推进请用 /cards/update」，而不是「库里有类似规则要不要合并」。两个
        # 错误都能拒收，但前一个告诉调用方该按哪个按钮，后一个只会让人去合并两张
        # 正该并存的新旧卡。
        # 这一支不留查重痕迹，因为它必然被下面的 status_line_exists 拒收（第 438 行起），
        # 卡根本不会插入 —— 写了也落不进库，那是死代码。
        same_line = bool(subject_key) and status.find_current(
            conn, subject_key=subject_key, event_type=card.event_type) is not None
        dup = None if same_line else insights.find_rule_duplicates(
            conn, f"{card.title}\n{card.summary}")
        if dup is not None:
            if dup["verdict"] != "new":
                if not allow_new_rule:
                    raise RuleConflict(dup["verdict"], dup["advice"], dup["candidates"])
                if not (allow_new_reason or "").strip():
                    raise ValidationError(
                        "rule_allow_new_reason_required", "allow_new_reason",
                        "库里已有类似规则还坚持另立一条，必须写清楚为什么合不了"
                        "（allow_new_reason）。理由不写，下一个人查重时只会看到两条重复规则。")
                card.meta["rule_allow_new"] = {"reason": allow_new_reason.strip(),
                                               "verdict": dup["verdict"]}
            card.meta["rule_duplicates"] = {
                "source": RULE_GATE_SOURCE,
                "verdict": dup["verdict"],
                "top": [{"card_id": c["card_id"], "coverage": round(c["coverage"], 3)}
                        for c in dup["candidates"][:3]],
                "checked_at": _now(),
            }
            meta_json = json.dumps(card.meta, ensure_ascii=False, sort_keys=True)

    # 实体兜底（D-145）：调用方没给实体时，从文本里匹配**已经登记过**的名字。
    #
    # **必须放在算完 content_hash 之后**。哈希里含 `entities` 与 `place`，而自动匹配
    # 依赖实体表当下的内容 —— 若在哈希之前匹配，同一段文本会因为「实体表后来多了一个
    # 名字」而算出不同的哈希，去重键失效、生成重复卡。派生结果不该改变身份，身份只由
    # 调用方声明的输入决定。
    #
    # 代价：去重命中时不补实体。这与「命中不回写 meta」是同一条约定（见上面 dedupe 分支）。
    #
    # 调用方显式传了实体就完全不插手：半自动混入会让「这条关联是调用方写的还是匹配器
    # 猜的」查不清。匹配器只发现已认识的名字，新名字要先进实体表，这是它的边界。
    if not card.entities:
        matched = match_known_entities(conn, extraction_source(card))
        if matched:
            card.entities = matched
            # 命中地点实体且调用方没填 place 时回填。`place` 列参与摘要拼接与结构化
            # 过滤，此前 22 张事件卡里 0 张有值 —— 没有任何代码推导过它。
            if not card.place:
                place_names = [e.name for e in matched if e.kind == "place"]
                if place_names:
                    card.place = place_names[0]

    # raw_segment 挂在卡片下，同一段原文可能属于不同结构化事件，故 id 里必须带 card_id，
    # 否则第二张卡插入时撞 raw_segments.id 的 UNIQUE。
    raw_id = "rs_" + _sha256(f"{index_id}|{card.raw}")[:20]

    # 向量是可选派生数据：向量服务可用就写入，不可用时留空，卡片照常落库，
    # 检索自动退回关键词通道（search 侧本来就有该降级路径）。
    vec = _safe_embed(embedder, _embed_text(card))

    try:
        conn.execute("BEGIN")
        # D-171（状态卡同主体一条线）：同主体已有 active 状态卡时，新建一律拒收。
        # 旧的「新建即自动 supersede 旧卡」等于系统替调用方选了「新建」这条路——
        # 口径卡写「就地改」、update 注释写「新阶段建新卡」，两处规则矛盾被它掩盖。
        # 现在路由只有一条：同主体推进 → /cards/update（旧值进 revisions）；
        # 要并列两条阶段线 → 拆主体（不同 subject_key），而不是同主体开第二张卡。
        if subject_key:
            existing_line = status.find_current(
                conn, subject_key=subject_key, event_type=card.event_type)
            if existing_line is not None:
                raise ValidationError(
                    "status_line_exists",
                    "event.subject",
                    f"主体「{card.meta.get('subject')}」已有一张可见的"
                    f"{card.event_type} 卡（{existing_line['id']}，"
                    f"「{existing_line['title'][:40]}」）。"
                    "同主体一条线：推进请用 POST /cards/update 就地更新（旧值进 revisions）；"
                    "要把两条阶段线并列对比，请拆成不同主体再各建一条线。",
                )
        # P9.3：同主体的上一张状态卡在新卡插入的**同一个事务**里被标成 superseded。
        # 分开提交的话，中途失败会留下两张 active —— 读的人又要开始猜哪张是真的。
        # D-171 后这里只会发生在「旧卡不在 active（已被 superseded/归档）」的场景，
        # 正常路径都进上面的拒收分支了。
        prev = None
        if subject_key:
            prev = status.carry_history(conn, card, subject_key=subject_key)
            meta_json = json.dumps(card.meta, ensure_ascii=False, sort_keys=True)
        _insert_card(
            conn,
            card_id=index_id,
            kind="event_index",
            parent_id=None,
            title=card.title,
            summary=card.summary,
            detail=None,
            event_type=card.event_type,
            state=card.state,
            importance=card.importance,
            confidence=card.confidence,
            decay=card.decay,
            event_time=card.event_time,
            place=card.place,
            source=card.source,
            raw_segment_id=raw_id,
            content_hash=chash,
            now=now,
            sensitivity=card.sensitivity,
            sensitivity_reason=card.sensitivity_reason,
            meta_json=meta_json,
            subject_key=subject_key,
        )
        conn.execute(
            """
            INSERT INTO raw_segments(id, card_id, text, char_count, sha256, created_at, sensitivity)
            VALUES (?,?,?,?,?,?,?)
            """,
            (raw_id, index_id, card.raw, len(card.raw), _sha256(card.raw), now, card.sensitivity),
        )

        if prev is not None:
            status.mark_superseded(conn, prev["id"], index_id, now=now)

        for entity in card.entities:
            entity_id = _upsert_entity(conn, entity.name, entity.norm_name, entity.kind, now)
            conn.execute(
                """
                INSERT INTO card_entities(card_id, entity_id, role) VALUES (?,?,?)
                ON CONFLICT(card_id, entity_id, role) DO NOTHING
                """,
                (index_id, entity_id, entity.role),
            )

        detail_text = (card.detail or (
            f"【摘要】{card.summary}\n\n【原始记录】{card.raw}"
        ))[:8000]
        body_text = _body_text(card.detail, card.summary, card.raw)
        _fts_upsert(conn, index_id, card.title, card.summary, body_text)

        if vec is not None:
            conn.execute(
                """
                INSERT INTO card_embeddings(card_id, model, dim, vector, created_at)
                VALUES (?,?,?,?,?)
                """,
                (index_id, embedding_model_id(embedder), int(vec.shape[0]), vec.tobytes(), now),
            )

        detail_id = None
        if card.importance >= CONFIG.detail_importance_threshold:
            detail_hash = _sha256(f"detail|{chash}|{detail_text}")
            detail_id = "ed_" + detail_hash[:20]
            _insert_card(
                conn,
                card_id=detail_id,
                kind="event_detail",
                parent_id=index_id,
                title=f"{card.title}（详情）",
                summary=detail_text[:CONFIG.max_summary_chars],
                detail=detail_text,
                event_type=card.event_type,
                state=card.state,
                importance=card.importance,
                confidence=card.confidence,
                decay=card.decay,
                event_time=card.event_time,
                place=card.place,
                source=card.source,
                raw_segment_id=raw_id,
                content_hash=detail_hash,
                now=now,
                sensitivity=card.sensitivity,
                sensitivity_reason=card.sensitivity_reason,
                meta_json="{}",
            )
            _fts_upsert(conn, detail_id, f"{card.title}（详情）", detail_text[:CONFIG.max_summary_chars])
        conn.commit()
    except Exception:
        conn.rollback()
        audit.append(
            action="cards.create",
            target=index_id,
            detail=f"失败：{card.title[:40]}",
            result="fail",
            actor=actor,
            card_id=index_id,
        )
        raise

    derived = _derive_tasks(conn, index_id, card, actor=actor, embedder=embedder)

    audit.append(
        action="cards.create",
        target=index_id,
        detail=(
            f"type={card.event_type} state={card.state} importance={card.importance} "
            f"raw_chars={len(card.raw)} entities={len(card.entities)} "
            f"detail_card={detail_id or '-'} hash={chash[:16]}… "
            f"sensitivity={card.sensitivity}({card.sensitivity_reason}) "
            f"meta_extracted={extracted['meta'] or '-'} "
            f"derived_tasks={[t['id'] for t in derived]}"
        ),
        actor=actor,
        card_id=index_id,
    )
    return {
        "status": "created",
        "schema_version": CARD_SCHEMA_VERSION,
        "api_schema_version": API_SCHEMA_VERSION,
        "card_id": index_id,
        "detail_card_id": detail_id,
        "deduped": False,
        "sensitivity": card.sensitivity,
        "entities": [{"name": e.name, "kind": e.kind, "role": e.role} for e in card.entities],
        "raw_segment_id": raw_id,
        "derived_tasks": derived,
        "meta_extracted": extracted["meta"],
        "meta_extracted_applied": bool(extracted["meta"]),
        # P9.3：状态型卡片的滚动结果。`superseded` 列出被本次建卡取代的旧卡 ——
        # 调用方必须能看到这件事，否则「我明明建了新卡，为什么池子里还有旧状态」
        # 又会变成一个要事后排查的问题。
        "subject": card.meta.get("subject"),
        "subject_key": subject_key,
        "revision": card.meta.get("revision"),
        "superseded": [prev["id"]] if prev is not None else [],
    }


def _derive_tasks(conn, index_id: str, card: NormalizedCard, *, actor: str,
                  embedder: Embedder | None = None) -> list[dict]:
    """§E.17：写入时若含任务信号，生成一张**独立的 task 卡** + 一行 tasks。

    为什么任务要单独一张卡而不是复用事件卡：
      - 任务有自己的生命周期（状态会变），事件卡是「当时发生了什么」的不可变记录；
      - 任务通道要按任务语义检索，混在事件卡里会让两套阈值互相污染；
      - `tasks.source_event_id` 回指来源事件，双向可查（事件卡 meta.derived_tasks 也有）。

    任务生成失败不能让整张事件卡回滚 —— 记忆比任务重要。
    """
    from .tasks import NON_TASK_EVENT_TYPES, create_task, detect_task_signal

    # 记录类事件不自动派生任务（D-139）：约定与项目节点是「描述」，不是「承诺」。
    if card.event_type in NON_TASK_EVENT_TYPES:
        return []

    text = " ".join(x for x in (card.title, card.summary, card.raw) if x)
    signal = detect_task_signal(text, event_type=card.event_type)
    if not signal.is_task:
        return []
    if embedder is None:
        audit.append(action="task.derive", target=index_id,
                     detail="缺少 embedder，跳过任务卡生成", result="fail", actor=actor,
                     card_id=index_id)
        return []

    now = _now()
    task_hash = _sha256(f"task|{index_id}|{card.title}")
    task_card_id = "ec_" + task_hash[:20]
    title = f"任务：{card.title}"
    summary = card.summary or card.raw[:200]
    try:
        vec = _safe_embed(embedder, f"{title}\n{summary}\n类型:task")
        conn.execute("BEGIN")
        _insert_card(
            conn,
            card_id=task_card_id,
            kind="event_index",
            parent_id=None,
            title=title[:CONFIG.max_title_chars],
            summary=summary[:CONFIG.max_summary_chars],
            detail=None,
            event_type="task",
            state="active",
            importance=max(card.importance, 0.6),
            confidence=min(1.0, round(signal.score, 4)),
            decay=0.0,
            event_time=card.event_time,
            place=card.place,
            source=f"{card.source}:task",
            raw_segment_id=None,
            content_hash=task_hash,
            now=now,
            sensitivity=card.sensitivity,
            sensitivity_reason=card.sensitivity_reason,
            meta_json=json.dumps({"source_event_id": index_id},
                                 ensure_ascii=False, sort_keys=True),
        )
        _fts_upsert(conn, task_card_id, title, summary)
        if vec is not None:
            conn.execute(
                "INSERT INTO card_embeddings(card_id, model, dim, vector, created_at) VALUES (?,?,?,?,?)",
                (task_card_id, embedding_model_id(embedder), int(vec.shape[0]), vec.tobytes(), now),
            )
        task = create_task(
            conn,
            card_id=task_card_id,
            source_event_id=index_id,
            title=title,
            status="pending_confirm",
            deliverable=signal.deliverable,
            due_time=signal.due_hint,
            confidence=min(1.0, round(signal.score, 4)),
            origin="rule",
            actor=actor,
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        audit.append(
            action="task.derive",
            target=index_id,
            detail=f"任务派生失败：{type(exc).__name__}: {exc}",
            result="fail",
            actor=actor,
            card_id=index_id,
        )
        return []

    meta = json.loads(
        conn.execute("SELECT meta_json FROM cards WHERE id = ?", (index_id,)).fetchone()[0] or "{}"
    )
    meta["derived_tasks"] = sorted(set(meta.get("derived_tasks", []) + [task["id"]]))
    conn.execute("UPDATE cards SET meta_json = ? WHERE id = ?",
                 (json.dumps(meta, ensure_ascii=False, sort_keys=True), index_id))
    conn.commit()
    audit.append(
        action="task.derive",
        target=task["id"],
        detail=(f"event_card={index_id} task_card={task_card_id} signal={signal.score} "
                f"reasons={signal.reasons} deliverable={signal.deliverable or '-'} "
                f"due={signal.due_hint or '-'}"),
        actor=actor,
        card_id=index_id,
    )
    return [{"id": task["id"], "card_id": task_card_id, "status": task["status"],
             "confidence": task["confidence"], "signal": signal.as_dict(),
             "sensitivity": task["sensitivity"]}]


# ---------------------------------------------------------------- P9.3 就地更新


class NotUpdatable(ValueError):
    """这张卡不允许就地更新（事件卡 / 对象卡 / 已被取代的卡）。"""


def update_card(conn, embedder: Embedder, payload: object, *,
                actor: str = DEFAULT_ACTOR, expected_head=None, restore_missing=False) -> dict:
    """就地更新一张状态卡，旧值进 `meta.revisions`。

    ## 为什么不是「再建一张卡」

    建新卡会留下一条 superseded 链，每推进一次就多一行、多一张详情卡、
    多一条 raw。一天推三次的项目，一周就是 21 行历史 —— 而调用方想说的
    只是「现在到这一步了」。就地更新让「当前状态」永远只有一行。

    两种写法都保留，分工是：
      - 同一主体的事**往前走了**（新阶段、改数字、补进展）→ 就地更新这张卡，
        旧值进 revisions。D-171：同主体状态线只有这一条路，新建会被 409 拒收；
      - **换了一件事 / 要并列对比两条阶段线** → 拆成不同主体各建一条线（新卡）。
    判断键是 subject：主体没变就是同一条线，阶段推进写进正文。

    ## 为什么 content_hash 不重算

    content_hash 是「首次入库身份」，不是「当前内容指纹」。重算要连实体顺序
    一起复现才有意义，而实体是调用方给的顺序、update 这边只能从关联表读回来 ——
    两边算出的哈希永远对不上。真正保证「同一条线不打架」的是
    `subject_key + state`，不是哈希。见 D-155。
    """
    from .schema import ValidationError, validate_card_update_payload

    req = validate_card_update_payload(payload)
    if req["card_id"]:
        row = conn.execute("SELECT * FROM cards WHERE id = ?", (req["card_id"],)).fetchone()
    else:
        if not req["event_type"]:
            raise ValidationError("missing_field", "event_type",
                                  "按 subject 定位时必须给 event_type")
        key = status.normalize_subject(req["subject"])
        row = status.find_current(conn, subject_key=key, event_type=req["event_type"])
    if row is None:
        raise LookupError(req["card_id"] or f"{req['subject']}/{req['event_type']}")

    if row["kind"] != "event_index" or row["parent_id"] is not None:
        raise NotUpdatable(f"{row['id']} 不是索引卡；详情卡随父卡更新，不单独改")
    if not status.allows_update(row["event_type"]):
        raise NotUpdatable(
            f"{row['id']} 的 event_type={row['event_type']} 不是状态型卡片。"
            "事件卡记录「当时发生了什么」，不可变是它的价值：要更正请用 "
            "POST /feedback（action=wrong）或新建一张更正卡。"
            "可更新的类型见 PMA_STATEFUL_TYPES / PMA_SOFT_STATEFUL_TYPES（当前 "
            f"{list(status.STATEFUL_EVENT_TYPES)} + {list(status.SOFT_STATEFUL_EVENT_TYPES)}）。"
        )
    if row["state"] == status.SUPERSEDED_STATE:
        raise NotUpdatable(
            f"{row['id']} 已被 {row['superseded_by'] or '更新的卡'} 取代，不能再改。"
            "要改当前状态，请更新取代它的那张卡。")

    fields = dict(req["fields"])
    # next_step 在 meta 里，不在列上：它只对状态卡有意义，加列会让所有事件卡
    # 多一个恒空字段。单独摘出来，按「值变了没有」参与 changed 判定。
    next_given = "next_step" in fields
    new_next = fields.pop("next_step", None)
    # 域也在 meta 里，同样单独摘出来。空串 = 明确清掉（「这条不该标域」），
    # 与「这次改动跟域无关」是两件事 —— 和 next_step 用同一套语义，别让两个
    # 同处 meta 的字段有两套「空值」规则。
    domain_given = "domain" in fields
    new_domain = fields.pop("domain", None)
    now = _now()
    meta = _meta(row)
    old = {
        "title": row["title"], "summary": row["summary"], "detail": row["detail"],
        "event_time": row["event_time"], "state": row["state"],
        "importance": row["importance"], "confidence": row["confidence"],
    }
    new = {
        "title": fields.get("title", old["title"]),
        "summary": fields.get("summary", old["summary"]),
        "detail": fields.get("detail", old["detail"]),
        "event_time": fields.get("event_time", old["event_time"]),
        "state": fields.get("state", old["state"]),
        "importance": fields.get("importance", old["importance"]),
        "confidence": fields.get("confidence", old["confidence"]),
    }
    changed = [k for k in old if new[k] != old[k]]
    if next_given and (new_next or "") != (meta.get("next_step") or ""):
        changed.append("next_step")
    if domain_given and (new_domain or "") != (meta.get("domain") or ""):
        changed.append("domain")
    new_raw = fields.get("raw")
    old_raw = _read_raw(conn, row["id"])
    raw_changed = (old_raw is not None if restore_missing else
                   new_raw is not None and new_raw != old_raw)
    if restore_missing:
        new_raw = ""
    if raw_changed:
        changed.append("raw")

    if not changed:
        # 幂等：同一份内容重复 update 不该把 revisions 塞满。调用方重试很常见。
        return {
            "status": "unchanged",
            "card_id": row["id"],
            "changed_fields": [],
            "revision_count": len(_meta(row).get("revisions") or []),
            "freshness": status.freshness(_reload(conn, row["id"])),
            "note": "内容与库中一致，未写入，也未追加版本",
            **_readback(conn, row["id"]),
        }

    revisions = list(meta.get("revisions") or [])
    revisions.append(
        {
            "at": row["updated_at"],
            "event_time": old["event_time"],
            "title": (old["title"] or "")[:120],
            "summary": status.snippet(old["summary"]),
            # 完整内容保存在 memory_versions，卡面仅保留短摘要。
            # meta 有 4000 字符上限，塞满它会让这张卡的 history 先丢掉。
            "changed": changed,
            "note": req["note"],
        }
    )
    meta["revisions"] = revisions[-CONFIG.status_revision_keep:]
    meta["last_updated_at"] = now
    meta["last_updated_note"] = req["note"]
    if next_given:
        # 传空串 = 明确清掉「下一步」，与「没传这个字段」是两件事。
        if new_next:
            meta["next_step"] = new_next
        else:
            meta.pop("next_step", None)
    if domain_given:
        # 同上：空串 = 明确摘掉域标记。
        if new_domain:
            meta["domain"] = new_domain
        else:
            meta.pop("domain", None)

    from .versioning import snapshot
    vec = _safe_embed(embedder, _embed_text(_card_from_row(row, new)))
    try:
        conn.execute("BEGIN IMMEDIATE")
        if dict(_reload(conn, row["id"])) != dict(row) or old_raw != _read_raw(conn,row["id"]):
            raise NotUpdatable("卡片已变化，请重新读取后重试")
        if expected_head is not None and conn.execute(
                "SELECT MAX(id) FROM memory_versions WHERE card_id=?", (row["id"],)).fetchone()[0] != expected_head:
            raise NotUpdatable("版本已变化，请重新核对")
        if new["state"] in ("active","cooling","grayed") and row["subject_key"]:
            other = conn.execute("SELECT id FROM cards WHERE event_type=? AND subject_key=?"
                " AND id<>? AND state IN ('active','cooling','grayed') AND kind='event_index'",
                (row["event_type"], row["subject_key"], row["id"])).fetchone()
            if other:
                raise NotUpdatable("同主体存在另一条可见状态，请先核对")
        saved_version = snapshot(conn, row, now, actor, req["note"])
        conn.execute(
            """
            UPDATE cards
               SET title = ?, summary = ?, detail = ?, event_time = ?, state = ?,
                   importance = ?, confidence = ?, updated_at = ?,
                   state_changed_at = CASE WHEN state != ? OR state IN ('cooling','grayed') THEN ? ELSE state_changed_at END,
                   meta_json = ?
             WHERE id = ?
            """,
            (new["title"], new["summary"], new["detail"], new["event_time"], new["state"],
             new["importance"], new["confidence"], now, new["state"], now,
             json.dumps(meta, ensure_ascii=False, sort_keys=True), row["id"]),
        )
        body_text = _body_text(
            new["detail"], new["summary"],
            new_raw if new_raw is not None else _read_raw(conn, row["id"]),
        )
        _fts_upsert(conn, row["id"], new["title"], new["summary"], body_text)

        if raw_changed:
            cid = row["id"]
            segments = conn.execute("SELECT id FROM raw_segments WHERE card_id=?", (cid,)).fetchall()
            if len(segments) > 1:
                raise NotUpdatable("多段原文需先核对，未覆盖")
            rid = segments[0][0] if segments else "rs_" + _sha256(f"{cid}|{new_raw}")[:20]
            if restore_missing:
                rid = None
            elif segments:
                conn.execute("UPDATE raw_segments SET text=?,char_count=?,sha256=?,created_at=? WHERE id=?",
                             (new_raw,len(new_raw),_sha256(new_raw),now,rid))
            else:
                conn.execute("INSERT INTO raw_segments(id,card_id,text,char_count,sha256,created_at,sensitivity)"
                             " VALUES(?,?,?,?,?,?,?)",
                             (rid,cid,new_raw,len(new_raw),_sha256(new_raw),now,row["sensitivity"]))
            conn.execute("UPDATE cards SET raw_segment_id=? WHERE id=? OR (parent_id=? AND kind='event_detail')",
                         (rid,cid,cid))
            if restore_missing:
                conn.execute("DELETE FROM raw_segments WHERE card_id=?", (cid,))
            if _read_raw(conn,cid) != (None if restore_missing else new_raw):
                raise RuntimeError("原文回读不一致，已取消本次更新")

        # 向量要跟着摘要走：不重算的话，这张卡在语义检索里仍然指着旧内容 ——
        # 「更新了但搜不到新说法」比不更新更难发现。
        conn.execute("DELETE FROM card_embeddings WHERE card_id = ?", (row["id"],))
        if vec is not None:
            conn.execute(
                "INSERT INTO card_embeddings(card_id, model, dim, vector, created_at)"
                " VALUES (?,?,?,?,?)",
                (row["id"], embedding_model_id(embedder), int(vec.shape[0]), vec.tobytes(), now),
            )

        _sync_detail_card(conn, row["id"], new, now)
        conn.commit()
    except Exception:
        conn.rollback()
        audit.append(action="cards.update", target=row["id"],
                     detail=f"失败：{changed}", result="fail", actor=actor, card_id=row["id"])
        raise

    audit.append(
        action="cards.update",
        target=row["id"],
        detail=(f"changed={changed} revision={meta.get('revision')} "
                f"revisions={len(meta['revisions'])} note={req['note'] or '-'}"),
        actor=actor,
        card_id=row["id"],
    )
    fresh = status.freshness(_reload(conn, row["id"]))
    return {
        "status": "updated",
        "previous_version": saved_version,
        "card_id": row["id"],
        "changed_fields": changed,
        "revision_count": len(meta["revisions"]),
        "freshness": fresh,
        "sensitivity": row["sensitivity"],
        **_readback(conn, row["id"]),
    }


def _readback(conn, card_id: str) -> dict:
    """更新后的回读件（D-179）：「改完长什么样」不必再发一次 expand。

    起因：2026-11-07 改白名单卡，连改三次才排干净（重复的【摘要】前缀、
    正文放错字段），每次都靠额外请求才发现。写入成功只说明 SQL 没报错，
    不说明成品是对的 —— 把成品随响应一起返回，核验就不再是可选动作。

    拼装口径与 expand 的 detail 模式一致：有详情卡用详情卡正文，否则
    【摘要】+ summary +【原始记录】+ raw，并截断到同一个上限。两边若不一致，
    「我回读看到的」和「别人 expand 看到的」就会变成两个版本。
    """
    row = _reload(conn, card_id)
    detail_row = conn.execute(
        "SELECT detail, summary FROM cards WHERE parent_id = ? AND kind = 'event_detail'"
        " LIMIT 1", (card_id,)).fetchone()
    raw = _read_raw(conn, card_id) or ""
    if detail_row is not None:
        text = detail_row["detail"] or detail_row["summary"] or ""
    else:
        text = f"【摘要】{row['summary'] or row['title']}"
        if raw:
            text += f"\n\n【原始记录】{raw}"
    cap = CONFIG.max_detail_expand_chars
    return {
        "summary": row["summary"],
        "detail": row["detail"],
        "raw": raw,
        "text": text[:cap],
        "text_truncated": len(text) > cap,
    }


def _read_raw(conn, card_id: str) -> str | None:
    row = conn.execute(
        "SELECT text FROM raw_segments WHERE card_id = ? ORDER BY created_at DESC LIMIT 1",
        (card_id,),
    ).fetchone()
    return row["text"] if row else None


def _meta(row) -> dict:
    try:
        return json.loads(row["meta_json"] or "{}") or {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _reload(conn, card_id: str):
    return conn.execute("SELECT * FROM cards WHERE id = ?", (card_id,)).fetchone()


def _card_from_row(row, new: dict) -> NormalizedCard:
    """把「行 + 新字段」拼成 NormalizedCard，只为算向量文本。"""
    return NormalizedCard(
        title=new["title"], summary=new["summary"], detail=new["detail"],
        event_type=row["event_type"], state=new["state"], importance=new["importance"],
        confidence=new["confidence"], decay=row["decay"], event_time=new["event_time"],
        place=row["place"], entities=[], raw="", source=row["source"],
        sensitivity=row["sensitivity"],
    )


def _sync_detail_card(conn, card_id: str, new: dict, now: str) -> None:
    """详情卡跟着父卡走。不跟的话，/expand 展开出来的还是更新前的那段话 ——
    「卡片说已更新，点开还是旧的」是最容易被当成缓存 bug 的形态。"""
    detail_row = conn.execute(
        "SELECT id FROM cards WHERE parent_id = ? AND kind = 'event_detail' LIMIT 1",
        (card_id,),
    ).fetchone()
    if detail_row is None:
        return
    text = (new["detail"] or new["summary"])[:8000]
    conn.execute(
        "UPDATE cards SET title = ?, summary = ?, detail = ?, updated_at = ? WHERE id = ?",
        (f"{new['title']}（详情）", text[:CONFIG.max_summary_chars], text, now,
         detail_row["id"]),
    )
    _fts_upsert(conn, detail_row["id"], f"{new['title']}（详情）",
                text[:CONFIG.max_summary_chars])
