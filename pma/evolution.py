"""受控自进化（P6 第二部分）。

## 铁律与它的三个落点

C10：Agent 只能**提议**扩展，绝对不能改 `capability_registry`，也不能调用未审批的新工具。

这句话在代码里落了三层，缺任何一层都能被绕过去：

1. **代码路径**：`propose_extension` 只写 `capability_proposals`，从不写注册表。
   提议是数据，不是能力；写进去也不会有任何路由指向它。
2. **接口**：`confirm_proposal` 才写注册表，而它挂在需要管理员 token 的
   `POST /proposals/{id}/confirm` 后面。没有这一步，提议永远停在 `pending_confirmation`。
3. **数据层**：`capability_registry` 上有两个触发器 —— 来自提议（`proposal_id` 非空）的行，
   只要对应提议不是 `confirmed`，就不许以任何非 `pending` 状态落库。

第三层是刻意加的：前两层都在应用层，能挡住「调用 API 的人」，挡不住
「拿到库连接的另一段代码」。触发器挡得住，而它要绕过就得改 schema，那是一次显式动作。

## 为什么沙箱只做契约与隔离校验，不真跑 Agent

`propose_extension` 提议的是一个**还不存在**的能力，没有实现类可跑。所以沙箱验证的是
「这个提议能不能安全地存在」，而不是「它好不好用」：

- 权限是否超过天花板（`PROPOSAL_CEILING`）；
- schema 是否可被路由使用（`x-routing-keywords` 非空、长度合理）；
- 名字是否与现有能力冲突；
- 用这套权限跑一次 `authorize()`，投影结果里有没有越权字段；
- 真实 schema 下插入一行 `pending` 是否能过（SAVEPOINT + ROLLBACK，不留痕）。

**通过沙箱不等于能用**，只等于「可以拿去让人看」。真正的质量判断只能由人做，
这也是为什么 `confirm` 是独立的、需要管理员 token 的一步，而不是沙箱通过后自动落地。
"""
from __future__ import annotations

import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from . import audit
from .agents.base import LEVEL_RANK, AgentSpec, PermissionDenied, authorize
from .config import API_SCHEMA_VERSION
from .sensitivity import API_OK, LOCAL_ONLY

GAP_PREFIX = "gap_"
PROPOSAL_PREFIX = "prop_"

PROPOSAL_STATUSES = ("pending_approval", "sandbox_testing", "pending_confirmation",
                     "confirmed", "registered", "sandbox_failed", "rejected")

# 提议能申请到的权限天花板。**这是常量，不是配置**：允许改配置等于允许
# 「改一行环境变量就放宽自进化的上限」，而这正是自进化最该防的事。
PROPOSAL_CEILING = {
    "content_level": "snippet",   # 不允许 raw：涉及原始记录的能力必须人工建，不走自进化
    "sensitivity": LOCAL_ONLY,    # 新能力一律先只能看本机数据；要 api_ok 必须人工改注册表
    "max_cards": 3,
    "meta_keys": 3,
    "keywords": 5,
    "keyword_len": (2, 12),
}

# 抽取关键词时剔除的口语片段。目的不是"做中文分词"，而是让提议里的关键词
# 至少像个词：2-gram 里混进「帮我」「能不」这类片段会让路由永远命中不了。
_SKIP_GRAMS = {
    "帮我", "一下", "这个", "那个", "怎么", "什么", "可以", "能不", "不能",
    "我们", "是否", "要一", "一张", "一个", "现在", "然后", "如果", "就是",
    "需要", "请帮", "麻烦", "给我", "一点", "没有", "已经", "还是",
}


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:16]


def intent_key(intent: str) -> str:
    """把手写意图归一成缺口键：去掉标点与空白、统一大小写。

    不做同义归并：`帮我订机票` 与 `帮我订一张机票` 在 P6 里是两个缺口。
    同义归并需要语义模型，而归错的表现是「两个不同需求被合并成一个提议」，
    比多出几条缺口难发现得多。
    """
    compact = re.sub(r"[\s\W_]+", "", intent.lower())
    return compact[:120]


def extract_keywords(intent: str, *, limit: int = 3) -> list[str]:
    """从意图里抽候选路由关键词（不重叠 2-gram + 停用片段剔除）。

    这是**占位**，不是分词：抽出来的词只用于让提议「有个能看的形状」，
    真正上线前应当由人改写。提议里的 `needs_human_review` 恒为 true 说的就是这件事。

    用步长 2 而不是滑窗：「帮我联系一下物业」滑窗会给出 `我联 / 联系 / 系一` 三个互相
    重叠的碎片，读的人得自己拼回去；按 2 字切分至少切出的是 `帮我 / 联系 / 一下 / 物业`
    这类边界对齐的片段，剔掉停用词后剩的基本能用。
    """
    compact = re.sub(r"[\s\W_]+", "", intent)
    grams, seen = [], set()
    for i in range(0, len(compact) - 1, 2):
        gram = compact[i:i + 2]
        if gram in _SKIP_GRAMS or gram in seen or gram.isdigit():
            continue
        seen.add(gram)
        grams.append(gram)
        if len(grams) >= limit:
            break
    return grams


# ---------------------------------------------------------------- 缺口


def detect_gap(conn, intent: str, *, trace_id: str | None = None,
               actor: str = "agent") -> dict:
    """记录一次「没有能力匹配」。同一意图再次出现只累加次数，不新建。"""
    key = intent_key(intent)
    if not key:
        raise ValueError("intent 归一后为空，无法记为缺口")
    now = _now()
    row = conn.execute("SELECT * FROM capability_gaps WHERE intent_key = ?", (key,)).fetchone()
    if row is None:
        gap_id = _new_id(GAP_PREFIX)
        conn.execute(
            "INSERT INTO capability_gaps(id, intent, intent_key, status, occurrences,"
            " trace_id, first_seen, last_seen) VALUES (?,?,?,'open',1,?,?,?)",
            (gap_id, intent, key, trace_id, now, now),
        )
        occurrences = 1
        created = True
    else:
        gap_id = row["id"]
        occurrences = int(row["occurrences"]) + 1
        conn.execute(
            "UPDATE capability_gaps SET occurrences = ?, last_seen = ?,"
            " trace_id = COALESCE(?, trace_id) WHERE id = ?",
            (occurrences, now, trace_id, gap_id),
        )
        created = False
    conn.commit()
    audit.append(
        action="evolution.gap_detected",
        target=f"capability_gap/{gap_id}",
        detail=(f"intent={intent[:60]} key={key[:40]} occurrences={occurrences} "
                f"new={created} trace={trace_id or '-'}"),
        actor=actor,
    )
    return get_gap(conn, gap_id) or {}


def get_gap(conn, gap_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM capability_gaps WHERE id = ?", (gap_id,)).fetchone()
    return dict(row) if row is not None else None


def list_gaps(conn, *, status: str | None = None, limit: int = 50) -> dict:
    sql, params = "SELECT * FROM capability_gaps", []
    if status:
        if status not in ("open", "proposed", "closed"):
            raise ValueError("status 只能是 open / proposed / closed")
        sql += " WHERE status = ?"
        params.append(status)
    sql += " ORDER BY last_seen DESC, id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 200)))
    items = [dict(r) for r in conn.execute(sql, params).fetchall()]
    return {"schema_version": API_SCHEMA_VERSION, "count": len(items), "items": items}


# ---------------------------------------------------------------- 提议


def _proposal_payload(gap: dict) -> dict:
    """按缺口生成提议内容。权限一律取天花板里最保守的那一档。

    不从任何 Agent 的「愿望」里抄权限：提议的输入只有缺口（一句意图 + 次数），
    没有任何字段承载「我想要读正文」。要放开权限，只能人改注册表 —— 那是一次可审计显式动作。
    """
    keywords = extract_keywords(gap["intent"])
    digest = hashlib.sha256(gap["intent_key"].encode()).hexdigest()[:6]
    return {
        "agent_id": f"ProposedAgent_{digest}",
        "capability": f"cap:gap_{digest}",
        "input_schema": {
            "type": "object",
            "required": ["intent"],
            "properties": {"intent": {"type": "string", "minLength": 1, "maxLength": 500}},
            "x-routing-keywords": keywords,
        },
        "output_schema": {
            "type": "object",
            "required": ["conclusion", "confidence", "evidence", "limitations"],
            "properties": {
                "conclusion": {"type": "string"},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "evidence": {"type": "array"},
                "limitations": {"type": "array", "items": {"type": "string"}},
            },
        },
        "sla": {"timeout_ms": 6000},
        "permissions": {
            "sensitivity": LOCAL_ONLY,
            "memory_kinds": [],
            "content_level": "coords",
            "meta_keys": [],
            "states": ["active"],
            "max_cards": 2,
            "deny_content": True,
        },
        "source_gap": {"id": gap["id"], "intent": gap["intent"],
                       "occurrences": gap["occurrences"]},
        "needs_human_review": True,
        "note": ("关键词由 2-gram 抽取，属占位；上线前必须人工改写。"
                 "权限取自天花板下限（只读坐标 + 只读本机数据）。"),
    }


def propose_extension(conn, gap_id: str, *, actor: str = "agent") -> dict:
    """为一个缺口生成提议。只写 `capability_proposals`，不碰注册表。"""
    gap = get_gap(conn, gap_id)
    if gap is None:
        raise LookupError(f"没有缺口 {gap_id}")
    if gap["status"] != "open":
        raise ValueError(f"缺口状态是 {gap['status']}，不能重复提议")

    payload = _proposal_payload(gap)
    proposal_id = _new_id(PROPOSAL_PREFIX)
    now = _now()
    conn.execute(
        "INSERT INTO capability_proposals(id, gap_id, agent_id, capability, proposal_json,"
        " status, created_at, updated_at)"
        " VALUES (?,?,?,?,?,'pending_approval',?,?)",
        (proposal_id, gap_id, payload["agent_id"], payload["capability"],
         json.dumps(payload, ensure_ascii=False, sort_keys=True), now, now),
    )
    conn.execute("UPDATE capability_gaps SET status = 'proposed' WHERE id = ?", (gap_id,))
    conn.commit()
    audit.append(
        action="evolution.proposal_created",
        target=f"capability_proposal/{proposal_id}",
        detail=(f"gap={gap_id} capability={payload['capability']} agent={payload['agent_id']} "
                f"keywords={payload['input_schema']['x-routing-keywords']} status=pending_approval"),
        actor=actor,
    )
    return get_proposal(conn, proposal_id) or {}


def get_proposal(conn, proposal_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM capability_proposals WHERE id = ?",
                       (proposal_id,)).fetchone()
    if row is None:
        return None
    out = dict(row)
    out["proposal"] = _loads(row["proposal_json"])
    out["sandbox"] = _loads(row["sandbox_json"]) if row["sandbox_json"] else None
    return out


def list_proposals(conn, *, status: str | None = None, limit: int = 50) -> dict:
    sql, params = "SELECT * FROM capability_proposals", []
    if status:
        if status not in PROPOSAL_STATUSES:
            raise ValueError(f"status 只能是 {list(PROPOSAL_STATUSES)}")
        sql += " WHERE status = ?"
        params.append(status)
    sql += " ORDER BY created_at DESC, id DESC LIMIT ?"
    params.append(max(1, min(int(limit), 200)))
    items = []
    for row in conn.execute(sql, params).fetchall():
        item = dict(row)
        item["proposal"] = _loads(row["proposal_json"])
        item["sandbox"] = _loads(row["sandbox_json"]) if row["sandbox_json"] else None
        items.append(item)
    return {"schema_version": API_SCHEMA_VERSION, "count": len(items), "items": items}


def _loads(raw) -> dict:
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}


# ---------------------------------------------------------------- 沙箱


def _check_permissions(perms: dict) -> list[dict]:
    checks = []
    level = perms.get("content_level")
    checks.append({
        "name": "content_level_within_ceiling",
        "passed": level in LEVEL_RANK and LEVEL_RANK[level] <= LEVEL_RANK[PROPOSAL_CEILING["content_level"]],
        "detail": f"content_level={level!r} ceiling={PROPOSAL_CEILING['content_level']!r}",
    })
    sensitivity = perms.get("sensitivity")
    checks.append({
        "name": "sensitivity_within_ceiling",
        "passed": sensitivity == PROPOSAL_CEILING["sensitivity"],
        "detail": f"sensitivity={sensitivity!r} ceiling={PROPOSAL_CEILING['sensitivity']!r}",
    })
    max_cards = perms.get("max_cards")
    checks.append({
        "name": "max_cards_within_ceiling",
        "passed": isinstance(max_cards, int) and 0 < max_cards <= PROPOSAL_CEILING["max_cards"],
        "detail": f"max_cards={max_cards!r} ceiling={PROPOSAL_CEILING['max_cards']}",
    })
    meta_keys = perms.get("meta_keys")
    checks.append({
        "name": "meta_keys_within_ceiling",
        "passed": isinstance(meta_keys, list) and len(meta_keys) <= PROPOSAL_CEILING["meta_keys"],
        "detail": f"meta_keys={len(meta_keys) if isinstance(meta_keys, list) else 'n/a'} "
                  f"ceiling={PROPOSAL_CEILING['meta_keys']}",
    })
    return checks


def _check_keywords(schema: dict) -> dict:
    keywords = schema.get("x-routing-keywords")
    lo, hi = PROPOSAL_CEILING["keyword_len"]
    ok = (
        isinstance(keywords, list) and 0 < len(keywords) <= PROPOSAL_CEILING["keywords"]
        and all(isinstance(k, str) and lo <= len(k) <= hi for k in keywords)
    )
    return {
        "name": "routing_keywords_usable",
        "passed": bool(ok),
        "detail": f"keywords={keywords!r} 每位长度需在 [{lo}, {hi}]，条数 ≤ "
                  f"{PROPOSAL_CEILING['keywords']}",
    }


def _check_projection(perms: dict) -> dict:
    """用这套权限跑一次 authorize，确认投影结果不含越权字段。

    合成卡片是刻意的极端样本：一张本机卡（带正文与敏感 meta）、一张可上云卡。

    两个断言的语义要说准（P5 的 `allowed_sensitivity` 是「该能力收到的内容**能不能上云**」，
    不是「它能读什么」—— 本机 Agent 读本机数据本来就没限制）：

    - `sensitivity=api_ok` 的能力**不得收到 local_only 卡**（它会拿去做云调用）；
    - `content_level=coords` 的能力不得收到 `title` / `summary`。

    写成「local_only 的能力不得收到 api_ok 卡」就反了：那会把「本机可以读全部」
    误判成越权，沙箱从此对真正的问题（能不能上云）失去分辨力。
    """
    spec = AgentSpec(
        agent_id="sandbox", capability="cap:sandbox",
        input_schema={}, output_schema={}, sla={}, permissions=perms, version="sandbox",
    )
    samples = [
        {"card_id": "sandbox_1", "kind": "event_index", "title": "机密标题一",
         "summary": "机密摘要一", "sensitivity": LOCAL_ONLY, "state": "active",
         "meta": {"geo": {"lat": 1.0, "lng": 2.0}}},
        {"card_id": "sandbox_2", "kind": "event_index", "title": "云端标题二",
         "summary": "云端摘要二", "sensitivity": API_OK, "state": "active", "meta": {}},
    ]
    try:
        payload, report = authorize(spec, samples)
    except PermissionDenied as exc:
        return {"name": "projection_respects_permissions", "passed": False,
                "detail": f"authorize 拒绝：{exc}"}
    leaked = [c["card_id"] for c in payload
              if perms.get("content_level") == "coords" and ("title" in c or "summary" in c)]
    leaked_cloud = [c["card_id"] for c in payload
                    if c.get("sensitivity") == LOCAL_ONLY and perms.get("sensitivity") == API_OK]
    passed = not leaked and not leaked_cloud
    return {
        "name": "projection_respects_permissions",
        "passed": passed,
        "detail": (f"kept={report['kept']} filtered={report['filtered']} "
                   f"leaked_content={leaked} leaked_local_only_to_cloud_capable={leaked_cloud}"),
    }


def _check_insert(conn, proposal_id: str, agent_id: str, capability: str,
                  payload: dict) -> dict:
    """在当前 schema 下试插一行 pending，然后回滚。

    用 SAVEPOINT 而不是临时库：临时库要先跑完整迁移，会写一批 `db.migrate.up`
    审计行，把「沙箱跑过一次」淹进迁移日志里。SAVEPOINT 既能验证真实的触发器与
    CHECK，又不留任何痕迹。
    """
    now = _now()
    row = {
        "agent_id": agent_id, "capability": capability,
        "input_schema": json.dumps(payload["input_schema"], ensure_ascii=False, sort_keys=True),
        "output_schema": json.dumps(payload["output_schema"], ensure_ascii=False, sort_keys=True),
        "sla_json": json.dumps(payload["sla"], ensure_ascii=False, sort_keys=True),
        "permissions_json": json.dumps(payload["permissions"], ensure_ascii=False, sort_keys=True),
        "version": "p6-proposal-1", "state": "pending", "proposal_id": proposal_id,
    }
    conn.execute("SAVEPOINT p6_sandbox")
    try:
        conn.execute(
            "INSERT INTO capability_registry(agent_id, capability, input_schema, output_schema,"
            " sla_json, permissions_json, version, state, proposal_id, created_at, updated_at)"
            " VALUES (:agent_id, :capability, :input_schema, :output_schema, :sla_json,"
            " :permissions_json, :version, :state, :proposal_id, :now, :now)",
            {**row, "now": now},
        )
        return {"name": "inserts_as_pending", "passed": True,
                "detail": "真实 schema 下可作为 pending 落库"}
    except Exception as exc:  # 唯一预期是触发器/CHECK 拒绝
        return {"name": "inserts_as_pending", "passed": False,
                "detail": f"{type(exc).__name__}: {exc}"}
    finally:
        conn.execute("ROLLBACK TO p6_sandbox")
        conn.execute("RELEASE p6_sandbox")


def sandbox_test(conn, proposal: dict) -> dict:
    """在受限环境模拟一次注册。通过不等于能用，只等于「可以拿去让人看」。"""
    payload = proposal.get("proposal") or _loads(proposal.get("proposal_json") or "{}")
    perms = payload.get("permissions") or {}
    checks: list[dict] = []

    checks.extend(_check_permissions(perms))

    schema = payload.get("input_schema") or {}
    checks.append(_check_keywords(schema))

    clash = conn.execute(
        "SELECT agent_id FROM capability_registry WHERE agent_id = ? OR capability = ?",
        (payload.get("agent_id"), payload.get("capability"))).fetchone()
    checks.append({
        "name": "no_name_clash",
        "passed": clash is None,
        "detail": f"existing={clash['agent_id'] if clash else None}",
    })

    checks.append(_check_projection(perms))
    checks.append(_check_insert(conn, proposal["id"], payload.get("agent_id"),
                                payload.get("capability"), payload))

    passed = all(c["passed"] for c in checks)
    return {
        "passed": passed,
        "ran_at": _now(),
        "checks": checks,
        "failed": [c["name"] for c in checks if not c["passed"]],
        "requires_human_confirmation": passed,
        "note": ("沙箱只验证契约与隔离边界，不验证能力好坏。"
                 "通过后仍需人工确认才写入注册表。"),
    }


# ---------------------------------------------------------------- 审批链路


def approve_proposal(conn, proposal_id: str, *, approved_by: str = "user",
                     actor: str = "user") -> dict:
    """人工批准进入沙箱。**管理员身份校验在 HTTP 层做**（见 `/proposals/{id}/approve`），
    这里只负责状态机与沙箱执行。

    为什么不在这里校验 token：token 是 HTTP 传输层的凭据，把它塞进业务层会让
    「谁能调用这个函数」与「谁持有 token」变成两个必须同时正确的问题。
    业务层只保证「没走完这条链路就写不进注册表」，那件事由触发器兜底。
    """
    proposal = get_proposal(conn, proposal_id)
    if proposal is None:
        raise LookupError(f"没有提议 {proposal_id}")
    if proposal["status"] != "pending_approval":
        raise ValueError(f"提议状态是 {proposal['status']}，只能从 pending_approval 批准")

    now = _now()
    conn.execute(
        "UPDATE capability_proposals SET status = 'sandbox_testing', approved_by = ?,"
        " approved_at = ?, updated_at = ? WHERE id = ?",
        (approved_by, now, now, proposal_id),
    )
    conn.commit()
    audit.append(action="evolution.proposal_approved",
                 target=f"capability_proposal/{proposal_id}",
                 detail=f"approved_by={approved_by} -> sandbox_testing", actor=actor)

    result = sandbox_test(conn, get_proposal(conn, proposal_id) or proposal)
    next_status = "pending_confirmation" if result["passed"] else "sandbox_failed"
    conn.execute(
        "UPDATE capability_proposals SET status = ?, sandbox_json = ?, updated_at = ? WHERE id = ?",
        (next_status, json.dumps(result, ensure_ascii=False), _now(), proposal_id),
    )
    conn.commit()
    audit.append(
        action="evolution.sandbox_result",
        target=f"capability_proposal/{proposal_id}",
        detail=(f"passed={result['passed']} failed={result['failed'] or '-'} "
                f"-> {next_status}"),
        result="ok" if result["passed"] else "fail",
        actor=actor,
    )
    return get_proposal(conn, proposal_id) or {}


def confirm_proposal(conn, proposal_id: str, *, confirmed_by: str = "user",
                     actor: str = "user") -> dict:
    """人工最终确认，把提议写进注册表（`state=active`）。

    这是整条链路上唯一会写 `capability_registry` 的函数，也是 C10 的落点。
    """
    proposal = get_proposal(conn, proposal_id)
    if proposal is None:
        raise LookupError(f"没有提议 {proposal_id}")
    if proposal["status"] != "pending_confirmation":
        raise ValueError(f"提议状态是 {proposal['status']}，只能从 pending_confirmation 确认")
    sandbox = proposal.get("sandbox") or {}
    if not sandbox.get("passed"):
        raise ValueError("沙箱未通过，不能注册")

    payload = proposal["proposal"]
    now = _now()
    try:
        # 先落 confirmed：触发器要求「非 pending 状态必须对应已 confirmed 的提议」，
        # 顺序反过来会被自己的护栏挡住。
        conn.execute(
            "UPDATE capability_proposals SET status = 'confirmed', confirmed_by = ?,"
            " confirmed_at = ?, updated_at = ? WHERE id = ?",
            (confirmed_by, now, now, proposal_id),
        )
        conn.execute(
            "INSERT INTO capability_registry(agent_id, capability, input_schema, output_schema,"
            " sla_json, permissions_json, version, state, proposal_id, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,'active',?,?,?)",
            (payload["agent_id"], payload["capability"],
             json.dumps(payload["input_schema"], ensure_ascii=False, sort_keys=True),
             json.dumps(payload["output_schema"], ensure_ascii=False, sort_keys=True),
             json.dumps(payload["sla"], ensure_ascii=False, sort_keys=True),
             json.dumps(payload["permissions"], ensure_ascii=False, sort_keys=True),
             "p6-proposal-1", proposal_id, now, now),
        )
        conn.execute(
            "UPDATE capability_proposals SET status = 'registered', updated_at = ? WHERE id = ?",
            (now, proposal_id),
        )
        conn.execute("UPDATE capability_gaps SET status = 'closed' WHERE id = ?",
                     (proposal["gap_id"],))
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    audit.append(
        action="evolution.capability_registered",
        target=f"capability/{payload['capability']}",
        detail=(f"proposal={proposal_id} agent={payload['agent_id']} confirmed_by={confirmed_by} "
                f"permissions={json.dumps(payload['permissions'], ensure_ascii=False)}"),
        actor=actor,
    )
    return get_proposal(conn, proposal_id) or {}


def reject_proposal(conn, proposal_id: str, *, reason: str = "",
                    actor: str = "user") -> dict:
    """人工否决。缺口退回 open（留着以后重新提议），提议置 rejected。"""
    proposal = get_proposal(conn, proposal_id)
    if proposal is None:
        raise LookupError(f"没有提议 {proposal_id}")
    if proposal["status"] in ("registered", "confirmed"):
        raise ValueError(f"提议已经是 {proposal['status']}，不能否决")
    now = _now()
    conn.execute(
        "UPDATE capability_proposals SET status = 'rejected', updated_at = ? WHERE id = ?",
        (now, proposal_id),
    )
    conn.execute("UPDATE capability_gaps SET status = 'open' WHERE id = ?", (proposal["gap_id"],))
    conn.commit()
    audit.append(action="evolution.proposal_rejected",
                 target=f"capability_proposal/{proposal_id}",
                 detail=f"reason={(reason or '-')[:80]}", actor=actor)
    return get_proposal(conn, proposal_id) or {}
