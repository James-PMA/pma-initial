"""对象类卡片：角色 / 技能 / 资源类型 / 资源实例 / 安全规则（P3 §2.1–§2.2）。

它们与事件卡共存在 `cards` 表里，靠 `kind` 区分，结构化正文放 `content_json`。
不单独建表的理由：对象卡同样需要 id 空间、敏感级、审计、检索入口一致；
一旦拆表，「这张卡到底是什么」就取决于你查的是哪张表。

与事件卡的三处不同（都是刻意的）：
1. **敏感级默认值按 kind 走**（config.object_sensitivity_defaults），不是一律 local_only；
2. **不生成 raw_segments / 实体 / 详情卡** —— 对象卡没有「原话」这回事；
3. **不参与事件检索**（search 固定 `kind='event_index'`），只在装配时按 id 取。

字段校验偏严：未知字段直接拒绝。对象卡是给装配器读的配置，
写错字段名却静默忽略，等于让一条规则永远不生效还看不出来。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from . import audit
from .config import CARD_SCHEMA_VERSION, CONFIG, OBJECT_KIND_TO_TYPE, OBJECT_KINDS
from .safety import HARD_CHECKS
from .schema import SENSITIVITIES, ValidationError, _err
from .sensitivity import normalize

KIND_PREFIX = {
    "role": "ro_",
    "skill": "sk_",
    "resource_type": "rt_",
    "resource_instance": "ri_",
    "safety": "sf_",
}

RESOURCE_STATUSES = ("available", "maintenance", "fault", "restricted")
SAFETY_LEVELS = ("hard", "soft")


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def canonical_json(obj) -> str:
    """规范化 JSON：键排序、无多余空白、不转义中文。

    hash 与「20 次一致」都建立在它之上 —— 换实现就会换 hash，属于破坏性变更。
    """
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


# ------------------------------------------------------------------ 字段校验


def _need(obj: dict, key: str, path: str):
    if key not in obj or obj[key] is None:
        _err("missing_field", f"{path}.{key}", "必填")
    return obj[key]


def _str_list(value, path: str, *, allow_empty: bool = True, item_max: int = 200) -> list[str]:
    if not isinstance(value, list):
        _err("invalid_type", path, f"期望 array，收到 {type(value).__name__}")
    if not allow_empty and not value:
        _err("too_short", path, "不能为空数组")
    out = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            _err("invalid_type", f"{path}[{idx}]", "期望非空 string")
        if len(item) > item_max:
            _err("too_long", f"{path}[{idx}]", f"上限 {item_max} 字符")
        out.append(item.strip())
    return out


def _str(value, path: str, *, max_len: int = 2000, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        _err("invalid_type", path, f"期望 string，收到 {type(value).__name__}")
    if not allow_empty and not value.strip():
        _err("too_short", path, "不能为空白")
    if len(value) > max_len:
        _err("too_long", path, f"上限 {max_len} 字符，收到 {len(value)}")
    return value.strip()


def _obj(value, path: str) -> dict:
    if not isinstance(value, dict):
        _err("invalid_type", path, f"期望 object，收到 {type(value).__name__}")
    return value


def _reject_unknown(content: dict, allowed: set[str], path: str) -> None:
    unknown = sorted(set(content) - allowed)
    if unknown:
        _err("unknown_field", path, f"不支持的字段 {unknown}；允许 {sorted(allowed)}")


def _norm_role(c: dict) -> dict:
    allowed = {"capabilities", "default_skills", "resource_types", "safety_scope",
               "boundaries", "escalation"}
    _reject_unknown(c, allowed, "content")
    return {
        "capabilities": _str_list(_need(c, "capabilities", "content"), "content.capabilities",
                                  allow_empty=False),
        "default_skills": _str_list(c.get("default_skills", []), "content.default_skills"),
        "resource_types": _str_list(c.get("resource_types", []), "content.resource_types"),
        "safety_scope": _str_list(c.get("safety_scope", []), "content.safety_scope"),
        "boundaries": _str_list(c.get("boundaries", []), "content.boundaries"),
        "escalation": _str(c.get("escalation", ""), "content.escalation", allow_empty=True),
    }


def _norm_skill(c: dict) -> dict:
    allowed = {"applies_to", "trigger", "inputs", "steps", "tools", "output_schema",
               "acceptance", "common_pitfalls", "requires_cloud", "version"}
    _reject_unknown(c, allowed, "content")

    tools = _obj(_need(c, "tools", "content"), "content.tools")
    _reject_unknown(tools, {"primary", "fallback", "forbidden", "selection_rules"}, "content.tools")
    primary = _str(_need(tools, "primary", "content.tools"), "content.tools.primary", max_len=120)
    fallback = _str_list(tools.get("fallback", []), "content.tools.fallback")
    forbidden = _str_list(tools.get("forbidden", []), "content.tools.forbidden")
    # 一个工具同时出现在白名单与黑名单里，等于规则互相抵消；这种情况必须修卡，不能猜。
    overlap = sorted(({primary} | set(fallback)) & set(forbidden))
    if overlap:
        _err("conflict", "content.tools", f"工具同时在白名单与 forbidden 里：{overlap}")

    schema_doc = _obj(_need(c, "output_schema", "content"), "content.output_schema")
    _reject_unknown(schema_doc, {"version", "schema"}, "content.output_schema")
    version = _str(_need(schema_doc, "version", "content.output_schema"),
                   "content.output_schema.version", max_len=32)
    schema_body = _obj(_need(schema_doc, "schema", "content.output_schema"),
                       "content.output_schema.schema")
    if not schema_body:
        _err("too_short", "content.output_schema.schema", "契约不能是空对象")

    requires_cloud = c.get("requires_cloud", False)
    if not isinstance(requires_cloud, bool):
        _err("invalid_type", "content.requires_cloud", "期望 boolean")

    return {
        "applies_to": _str_list(_need(c, "applies_to", "content"), "content.applies_to",
                                allow_empty=False),
        "trigger": _str(_need(c, "trigger", "content"), "content.trigger", max_len=500),
        "inputs": _str_list(c.get("inputs", []), "content.inputs"),
        "steps": _str_list(_need(c, "steps", "content"), "content.steps", allow_empty=False),
        "tools": {
            "primary": primary,
            "fallback": fallback,
            "forbidden": forbidden,
            "selection_rules": _str_list(tools.get("selection_rules", []),
                                         "content.tools.selection_rules"),
        },
        "output_schema": {"version": version, "schema": schema_body},
        "acceptance": _str_list(c.get("acceptance", []), "content.acceptance"),
        "common_pitfalls": _str_list(c.get("common_pitfalls", []), "content.common_pitfalls"),
        "requires_cloud": requires_cloud,
        "version": _str(c.get("version", "v1"), "content.version", max_len=32),
    }


def _norm_resource_type(c: dict) -> dict:
    allowed = {"params_schema", "interfaces", "safety_refs"}
    _reject_unknown(c, allowed, "content")
    return {
        "params_schema": _obj(_need(c, "params_schema", "content"), "content.params_schema"),
        "interfaces": _str_list(_need(c, "interfaces", "content"), "content.interfaces",
                                allow_empty=False),
        "safety_refs": _str_list(c.get("safety_refs", []), "content.safety_refs"),
    }


def _norm_resource_instance(c: dict) -> dict:
    allowed = {"resource_type", "params", "interfaces", "permissions", "status", "safety_refs"}
    _reject_unknown(c, allowed, "content")
    status = _need(c, "status", "content")
    if status not in RESOURCE_STATUSES:
        _err("invalid_value", "content.status", f"允许值 {RESOURCE_STATUSES}，收到 {status!r}")
    return {
        "resource_type": _str(_need(c, "resource_type", "content"), "content.resource_type",
                              max_len=120),
        "params": _obj(c.get("params", {}), "content.params"),
        "interfaces": _str_list(_need(c, "interfaces", "content"), "content.interfaces",
                                allow_empty=False),
        "permissions": _str_list(c.get("permissions", []), "content.permissions"),
        "status": status,
        "safety_refs": _str_list(c.get("safety_refs", []), "content.safety_refs"),
    }


def _norm_safety(c: dict) -> dict:
    allowed = {"scope", "level", "rules", "checklist", "forbidden", "escalation"}
    _reject_unknown(c, allowed, "content")
    level = _need(c, "level", "content")
    if level not in SAFETY_LEVELS:
        _err("invalid_value", "content.level", f"允许值 {SAFETY_LEVELS}，收到 {level!r}")

    raw_rules = _need(c, "rules", "content")
    if not isinstance(raw_rules, list) or not raw_rules:
        _err("too_short", "content.rules", "至少要有一条规则")
    rules = []
    seen: set[str] = set()
    for idx, item in enumerate(raw_rules):
        path = f"content.rules[{idx}]"
        item = _obj(item, path)
        _reject_unknown(item, {"id", "desc", "check"}, path)
        rid = _str(_need(item, "id", path), f"{path}.id", max_len=64)
        if rid in seen:
            _err("duplicate", f"{path}.id", f"规则 id 重复：{rid}")
        seen.add(rid)
        desc = _str(item.get("desc", ""), f"{path}.desc", allow_empty=True)
        check = item.get("check")
        if level == "hard":
            # 硬规则必须有代码检查函数：只有描述没有执行体的「门」等于画的门。
            if not check:
                _err("missing_field", f"{path}.check", "hard 级别规则必须指定 check 函数")
            if check not in HARD_CHECKS:
                _err("unknown_check", f"{path}.check",
                     f"pma/safety.py 里没有 {check!r}；可用 {sorted(HARD_CHECKS)}")
        elif check is not None and check not in HARD_CHECKS:
            _err("unknown_check", f"{path}.check",
                 f"pma/safety.py 里没有 {check!r}；可用 {sorted(HARD_CHECKS)}")
        rules.append({"id": rid, "desc": desc, "check": check})

    return {
        "scope": _str_list(_need(c, "scope", "content"), "content.scope", allow_empty=False),
        "level": level,
        "rules": rules,
        "checklist": _str_list(c.get("checklist", []), "content.checklist"),
        "forbidden": _str_list(c.get("forbidden", []), "content.forbidden"),
        "escalation": _str(c.get("escalation", ""), "content.escalation", allow_empty=True),
    }


_NORMALIZERS = {
    "role": (_norm_role, {"capabilities", "default_skills", "resource_types", "safety_scope",
                          "boundaries", "escalation"}),
    "skill": (_norm_skill, {"applies_to", "trigger", "inputs", "steps", "tools",
                            "output_schema", "acceptance", "common_pitfalls",
                            "requires_cloud", "version"}),
    "resource_type": (_norm_resource_type, {"params_schema", "interfaces", "safety_refs"}),
    "resource_instance": (_norm_resource_instance, {"resource_type", "params", "interfaces",
                                                    "permissions", "status", "safety_refs"}),
    "safety": (_norm_safety, {"scope", "level", "rules", "checklist", "forbidden", "escalation"}),
}

REQUIRED_FIELDS = {kind: sorted(spec) for kind, (_fn, spec) in _NORMALIZERS.items()}


def validate_object_payload(payload: object) -> dict:
    """校验对象卡载荷，返回 {kind, title, summary, content, sensitivity, sensitivity_reason, meta}。"""
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")
    kind = payload.get("kind")
    if kind not in OBJECT_KINDS:
        _err("invalid_value", "kind", f"允许值 {OBJECT_KINDS}，收到 {kind!r}")

    title = _str(_need(payload, "title", "$"), "title", max_len=CONFIG.max_title_chars)
    summary = _str(payload.get("summary", ""), "summary",
                   max_len=CONFIG.max_summary_chars, allow_empty=True)

    content = _obj(_need(payload, "content", "$"), "content")
    normalizer, _fields = _NORMALIZERS[kind]
    normalized = normalizer(content)

    sensitivity = payload.get("sensitivity")
    if sensitivity is None:
        sensitivity = CONFIG.object_sensitivity_defaults.get(kind, "local_only")
        reason = "kind_default"
    else:
        if not isinstance(sensitivity, str) or sensitivity not in SENSITIVITIES:
            _err("invalid_value", "sensitivity", f"允许值 {SENSITIVITIES}，收到 {sensitivity!r}")
        reason = "explicit_flag"

    meta = payload.get("meta", {}) or {}
    _obj(meta, "meta")

    return {
        "kind": kind,
        "title": title,
        "summary": summary,
        "content": normalized,
        "sensitivity": normalize(sensitivity),
        "sensitivity_reason": reason,
        "meta": meta,
    }


# ------------------------------------------------------------------ 写入与读取


def object_id_for(kind: str, title: str, content: dict) -> str:
    prefix = KIND_PREFIX[kind]
    digest = hashlib.sha256(f"{kind}|{title}|{canonical_json(content)}".encode()).hexdigest()
    return prefix + digest[:20]


def create_object_card(conn, payload: object, *, actor: str = "system") -> dict:
    data = validate_object_payload(payload)
    kind = data["kind"]
    card_id = object_id_for(kind, data["title"], data["content"])
    now = _now()
    content_json = json.dumps(data["content"], ensure_ascii=False, sort_keys=True)
    chash = hashlib.sha256(f"object|{canonical_json({'kind': kind, 'title': data['title'], 'content': data['content']})}".encode()).hexdigest()

    existing = conn.execute("SELECT id FROM cards WHERE id = ?", (card_id,)).fetchone()
    if existing:
        audit.append(action="object.create", target=card_id,
                     detail=f"kind={kind} 已存在，跳过", result="skip", actor=actor,
                     card_id=card_id)
        return load_object(conn, card_id)

    conn.execute(
        """
        INSERT INTO cards(
          id, schema_version, kind, parent_id, title, summary, detail, event_type, state,
          importance, confidence, decay, event_time, place, source, raw_segment_id,
          content_hash, last_accessed, access_count, created_at, updated_at,
          sensitivity, sensitivity_reason, meta_json, content_json
        ) VALUES (?,?,?,NULL,?,?,NULL,?,'active',?,?,0.0,?,NULL,?,NULL,?,NULL,0,?,?,?,?,?,?)
        """,
        (card_id, CARD_SCHEMA_VERSION, kind, data["title"], data["summary"],
         OBJECT_KIND_TO_TYPE[kind], 0.9, 1.0, now, data.get("meta", {}).get("source", "object"),
         chash, now, now, data["sensitivity"], data["sensitivity_reason"],
         json.dumps(data["meta"], ensure_ascii=False), content_json),
    )
    conn.commit()
    audit.append(
        action="object.create",
        target=card_id,
        detail=f"kind={kind} sensitivity={data['sensitivity']}({data['sensitivity_reason']}) "
               f"title={data['title'][:40]}",
        actor=actor,
        card_id=card_id,
    )
    return load_object(conn, card_id)


def load_object(conn, card_id: str) -> dict | None:
    row = conn.execute(
        "SELECT id, kind, title, summary, content_json, sensitivity, sensitivity_reason, "
        "created_at FROM cards WHERE id = ? AND kind IN "
        "('role','skill','resource_type','resource_instance','safety')",
        (card_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "kind": row["kind"],
        "title": row["title"],
        "summary": row["summary"],
        "content": json.loads(row["content_json"] or "{}"),
        "sensitivity": row["sensitivity"],
        "sensitivity_reason": row["sensitivity_reason"],
        "created_at": row["created_at"],
    }


def list_objects(conn, kind: str) -> list[dict]:
    if kind not in OBJECT_KINDS:
        raise ValueError(f"未知对象类型 {kind}")
    rows = conn.execute(
        "SELECT id FROM cards WHERE kind = ? AND state = 'active' ORDER BY id", (kind,)
    ).fetchall()
    return [obj for row in rows if (obj := load_object(conn, row["id"])) is not None]
