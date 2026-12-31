"""请求体校验（纯 Python，不依赖框架）。

放这一层的原因：HTTP 入口与 MCP 入口必须用同一套规则，避免两边校验口径漂移。
校验失败抛 ValidationError，带稳定错误码，便于测试断言。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import (CARD_SCHEMA_VERSION, CARD_STATES, CARD_TYPE_ALIASES,
                     CARD_TYPES, CARD_TYPES_INTERNAL, CONFIG, SUPERSEDED_STATE,
                     SUPPORTED_CARD_SCHEMA_VERSIONS)
from .text import normalize_name

ENTITY_KINDS = ("person", "place", "org", "topic", "other")
ENTITY_ROLES = ("mention", "subject", "place", "topic")
# P4：状态集合加 cooling / grayed（软遗忘用），保留 pending / resolved 两个历史取值
STATES = CARD_STATES
# 可读状态 = 可写状态 + 系统态。`superseded` 只能由「同主体建了新卡」产生，
# 但必须能被查出来（否则历史不可达），故过滤允许、写入不允许。见 D-155。
READABLE_STATES = CARD_STATES + (SUPERSEDED_STATE,)
SENSITIVITIES = ("local_only", "api_ok")
CARD_EVENT_TYPES = ("task", "preference", "correction")
FEEDBACK_ACTIONS = ("adopt", "ignore", "wrong", "already_known")
ROUTE_MODES = ("task", "memory", "chat")
TASK_STATUSES = ("pending_confirm", "todo", "in_progress", "blocked", "done", "cancelled", "failed")

# 卡片的生活域（meta.domain）。**必须是封闭枚举**，理由是一次实错：
# 写卡时手填了 `personal`，而下游 `insights._DOMAIN_CODES` 只认
# life/work/learn —— 这张卡对「域盲区」规则完全隐形，很久都不会有人发现。
# 自由字段 + 下游有个映射表 = 两套口径，写入方永远不知道自己造了个孤儿值。
#
# 三个人的生活域（life/work/learn）是 D-180 收窄过的，别加第四个：域越细，
# 「某个域这周没记录」越容易成立，提醒就退化成噪音。`ops` 是系统自记、`global`
# 是跨域通用，两者允许写入但**不计入盲区**（它们不是人的生活）——这条分工在
# `insights._DOMAIN_ORDER` 那一侧实现，写入侧只管「值合法」。
CARD_DOMAINS = ("life", "work", "learn", "ops", "global")
DOMAIN_ALIASES = {
    "life": "life", "work": "work", "learn": "learn", "ops": "ops", "global": "global",
    "生活": "life", "工作": "work", "学习": "learn", "运营": "ops", "跨域": "global",
}


def normalize_domain(value: object, *, field_name: str = "meta.domain") -> str | None:
    """域值 → 规范码；空值返回 None（= 不标域）。

    别名认中文，是因为历史数据里有手写中文的；但**不认识的码一律拒收**，
    不静默放过 —— 静默放过正是那个 `personal` 活下来的原因。
    """
    if value is None:
        return None
    if not isinstance(value, str):
        _err("invalid_type", field_name, f"期望 string，收到 {type(value).__name__}")
    key = value.strip()
    if not key:
        return None
    code = DOMAIN_ALIASES.get(key.lower())
    if code is None:
        _err("invalid_value", field_name,
             f"未知的域 {value!r}；允许 {list(CARD_DOMAINS)} 或中文 "
             f"{['生活', '工作', '学习', '运营']}")
    return code


class ValidationError(ValueError):
    def __init__(self, code: str, field_name: str, message: str):
        super().__init__(f"{code}: {field_name}: {message}")
        self.code = code
        self.field = field_name
        self.message = message

    def as_dict(self) -> dict:
        return {"code": self.code, "field": self.field, "message": self.message}


@dataclass
class Entity:
    name: str
    norm_name: str
    kind: str = "other"
    role: str = "mention"


@dataclass
class NormalizedCard:
    title: str
    summary: str
    detail: str | None
    event_type: str
    state: str
    importance: float
    confidence: float
    decay: float
    event_time: str
    place: str | None
    entities: list[Entity] = field(default_factory=list)
    raw: str = ""
    source: str = "api"
    schema_version: str = CARD_SCHEMA_VERSION
    # P2：敏感级。默认 local_only；只有调用方显式声明 api_ok 才放行云调用。
    sensitivity: str = "local_only"
    sensitivity_reason: str | None = None
    # P2：类型专属字段（preference / correction / task 的附加信息），避免为每类再加列
    meta: dict = field(default_factory=dict)
    # P9.3：状态型卡片的主体（项目名/任务名/学习目标）。只有 project_status /
    # progress 这类会滚动的卡需要；事件卡留空。**不参与 content_hash**：
    # 主体描述的是「这张卡属于哪条线」，不是「这张卡说了什么」，
    # 换一种写法写同一个项目，不该被当成一张新卡。见 D-155。
    subject: str | None = None


def _err(code: str, field_name: str, message: str):
    raise ValidationError(code, field_name, message)


def _require_str(obj: dict, key: str, *, max_len: int, min_len: int = 1, path: str) -> str:
    if key not in obj or obj[key] is None:
        _err("missing_field", f"{path}.{key}", "必填")
    value = obj[key]
    if not isinstance(value, str):
        _err("invalid_type", f"{path}.{key}", f"期望 string，收到 {type(value).__name__}")
    if len(value.strip()) < min_len:
        _err("too_short", f"{path}.{key}", f"至少 {min_len} 个字符")
    if len(value) > max_len:
        _err("too_long", f"{path}.{key}", f"上限 {max_len} 字符，收到 {len(value)}")
    return value


def _opt_str(obj: dict, key: str, *, max_len: int, path: str) -> str | None:
    value = obj.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        _err("invalid_type", f"{path}.{key}", f"期望 string，收到 {type(value).__name__}")
    if len(value) > max_len:
        _err("too_long", f"{path}.{key}", f"上限 {max_len} 字符，收到 {len(value)}")
    return value


def _unit_float(obj: dict, key: str, *, default: float, path: str) -> float:
    value = obj.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _err("invalid_type", f"{path}.{key}", f"期望 number，收到 {type(value).__name__}")
    value = float(value)
    if not 0.0 <= value <= 1.0:
        _err("out_of_range", f"{path}.{key}", f"必须在 [0,1]，收到 {value}")
    return value


def parse_iso8601(text: str, *, field_name: str) -> str:
    if not isinstance(text, str) or not text.strip():
        _err("missing_field", field_name, "必填 ISO8601 时间")
    raw = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        _err("invalid_time", field_name, f"无法解析为 ISO8601：{text[:40]}")
    if dt.tzinfo is None:
        _err("invalid_time", field_name, "必须带时区，例如 2026-10-20T09:00:00+08:00")
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def validate_card_payload(payload: object) -> NormalizedCard:
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")

    version = payload.get("schema_version", CARD_SCHEMA_VERSION)
    if version not in SUPPORTED_CARD_SCHEMA_VERSIONS:
        _err("unsupported_schema_version", "schema_version",
             f"仅支持 {SUPPORTED_CARD_SCHEMA_VERSIONS}，收到 {version}")

    # 敏感级（§A.4）：显式标注优先；未标注按配置默认（2026-11-02 起 api_ok，D-132）。
    # 默认放宽不等于「缺字段也放行」—— 运行期归一化仍按 local_only 兜底。
    sensitivity = payload.get("sensitivity")
    if sensitivity is None:
        sensitivity = CONFIG.default_sensitivity
        reason = "unmarked_default"
    else:
        if not isinstance(sensitivity, str) or sensitivity not in SENSITIVITIES:
            _err("invalid_value", "sensitivity", f"允许值 {SENSITIVITIES}，收到 {sensitivity!r}")
        reason = "explicit_flag"

    meta = payload.get("meta", {})
    if meta is None:
        meta = {}
    if not isinstance(meta, dict):
        _err("invalid_type", "meta", "期望 object")
    if len(meta) > 32:
        _err("too_many", "meta", "上限 32 个键")
    # 域值在入口就归一：下游只认规范码，写入方给中文也行，给生造值当场 400。
    if "domain" in meta:
        code = normalize_domain(meta["domain"])
        meta = {k: v for k, v in meta.items() if k != "domain"}
        if code:
            meta["domain"] = code
    try:
        meta_json_size = len(json.dumps(meta, ensure_ascii=False))
    except (TypeError, ValueError):
        _err("invalid_type", "meta", "必须可 JSON 序列化")
    if meta_json_size > 4000:
        _err("too_long", "meta", f"序列化后上限 4000 字符，收到 {meta_json_size}")

    source = payload.get("source", "api")
    if not isinstance(source, str) or not source.strip():
        _err("invalid_type", "source", "期望非空 string")
    if len(source) > 64:
        _err("too_long", "source", "上限 64 字符")

    event = payload.get("event")
    if not isinstance(event, dict):
        _err("missing_field", "event", "必填 object")

    title = _require_str(event, "title", max_len=CONFIG.max_title_chars, path="event")
    summary = _require_str(event, "summary", max_len=CONFIG.max_summary_chars, min_len=0, path="event")
    detail = _opt_str(event, "detail", max_len=8000, path="event")
    event_type = _require_str(event, "event_type", max_len=32, path="event")
    if not all(c.isalnum() or c in "_-" for c in event_type):
        _err("invalid_value", "event.event_type", "仅允许字母数字 _ -")
    # 白名单（2026-11-07，D-162）。旧名拒收要说清改成什么，只说「不允许」的话，
    # 调用方会以为是自己拼错了，然后在两个名字之间反复试。
    if event_type in CARD_TYPE_ALIASES:
        _err("invalid_value", "event.event_type",
             f"{event_type!r} 已作废，改用 "
             f"{CARD_TYPE_ALIASES[event_type]!r}")
    if event_type not in CARD_TYPES and event_type not in CARD_TYPES_INTERNAL:
        _err("invalid_value", "event.event_type",
             f"未知类型 {event_type!r}；主卡 12 种：{list(CARD_TYPES)}；"
             f"系统内部类型：{list(CARD_TYPES_INTERNAL)}")

    state = event.get("state", "active")
    if state not in STATES:
        _err("invalid_value", "event.state", f"允许值 {STATES}，收到 {state!r}")

    importance = _unit_float(event, "importance", default=0.5, path="event")
    confidence = _unit_float(event, "confidence", default=0.5, path="event")
    decay = _unit_float(event, "decay", default=0.0, path="event")

    event_time = parse_iso8601(event.get("event_time"), field_name="event.event_time")
    place = _opt_str(event, "place", max_len=200, path="event")
    # P9.3：主体只对状态型卡片有意义，但**不在这里校验必填** —— 类型白名单是
    # 可配的（PMA_STATEFUL_TYPES），必填判定跟着配置走，放在 status.attach_subject 里。
    # 这里只管格式：非空、长度、类型。
    subject = _opt_str(event, "subject", max_len=64, path="event")
    if subject is not None and not subject.strip():
        subject = None
    # P9.3：下一步。状态卡如果不写「接下来做什么」，读的人只能拿到「做到哪了」，
    # 下次接手还得重新判断一遍 —— 这正是「记忆失效」的另一半。
    # 存 meta 而不是加列：它只对状态卡有意义，加列会让所有事件卡多一个恒空的字段。
    next_step = _opt_str(event, "next_step", max_len=500, path="event")
    if next_step and next_step.strip():
        meta = {**meta, "next_step": next_step.strip()}

    raw = payload.get("raw")
    if not isinstance(raw, str):
        _err("missing_field", "raw", "必填 string")
    if not raw.strip():
        _err("too_short", "raw", "不能为空白")
    if len(raw) > CONFIG.max_raw_chars:
        _err("too_long", "raw", f"上限 {CONFIG.max_raw_chars} 字符，收到 {len(raw)}")

    entities: list[Entity] = []
    raw_entities = event.get("entities", []) or []
    if not isinstance(raw_entities, list):
        _err("invalid_type", "event.entities", "期望 array")
    if len(raw_entities) > 32:
        _err("too_many", "event.entities", "上限 32 个实体")
    seen: set[str] = set()
    for idx, item in enumerate(raw_entities):
        path = f"event.entities[{idx}]"
        if not isinstance(item, dict):
            _err("invalid_type", path, "期望 object")
        name = _require_str(item, "name", max_len=64, path=path)
        kind = item.get("kind", "other")
        if kind not in ENTITY_KINDS:
            _err("invalid_value", f"{path}.kind", f"允许值 {ENTITY_KINDS}，收到 {kind!r}")
        role = item.get("role", "mention")
        if role not in ENTITY_ROLES:
            _err("invalid_value", f"{path}.role", f"允许值 {ENTITY_ROLES}，收到 {role!r}")
        norm = normalize_name(name)
        if not norm:
            _err("invalid_value", f"{path}.name", "规范化后为空")
        if norm in seen:
            continue
        seen.add(norm)
        entities.append(Entity(name=name.strip(), norm_name=norm, kind=kind, role=role))

    return NormalizedCard(
        title=title.strip(),
        summary=summary.strip(),
        detail=detail.strip() if detail else None,
        event_type=event_type,
        state=state,
        importance=importance,
        confidence=confidence,
        decay=decay,
        event_time=event_time,
        place=place.strip() if place else None,
        entities=entities,
        raw=raw,
        source=source.strip(),
        schema_version=CARD_SCHEMA_VERSION,
        sensitivity=sensitivity,
        sensitivity_reason=reason,
        meta=meta,
        subject=subject.strip() if subject else None,
    )


# 状态卡可就地更新的字段。**不含 event_type / subject / entities**：
# 改类型会让「同主体的当前链」断掉，改主体等于换一条线 —— 这两件事的正确做法
# 是新建一张卡让旧卡被取代，而不是就地改掉历史归属。
#
# `domain` 在列里是 2026-11-17 补的：它原本只能写、不能改，写错了就没有任何
# 正规路径纠正（要么删库重来，要么直接 UPDATE meta_json 绕过审计）。一个
# 只进不出的字段，错一次就永久错着。
UPDATABLE_FIELDS = ("title", "summary", "detail", "event_time", "state",
                    "importance", "confidence", "raw", "next_step", "domain")


def validate_card_update_payload(payload: object) -> dict:
    """`POST /cards/update` 的请求体校验。

    定位方式二选一：
      - `card_id`：直接改这张；
      - `subject` + `event_type`：改该主体当前那张状态卡（不用先查 id）。

    两种都允许，是因为调用方在「刚收到项目进展」这一刻通常只有项目名，
    逼它先检索一次拿 id，等于把一次原子更新拆成两步、中间还会被别的写入插队。
    """
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")

    card_id = payload.get("card_id")
    subject = payload.get("subject")
    event_type = payload.get("event_type")
    if card_id is None and subject is None:
        _err("missing_field", "card_id", "必须给 card_id，或给 subject + event_type")
    if card_id is not None:
        if not isinstance(card_id, str) or not card_id.strip():
            _err("invalid_type", "card_id", "期望非空 string")
        card_id = card_id.strip()
    if subject is not None and (not isinstance(subject, str) or not subject.strip()):
        _err("invalid_type", "subject", "期望非空 string")
    if event_type is not None:
        if not isinstance(event_type, str) or not all(c.isalnum() or c in "_-" for c in event_type):
            _err("invalid_value", "event_type", "仅允许字母数字 _ -")
        if len(event_type) > 32:
            _err("too_long", "event_type", "上限 32 字符")

    fields = payload.get("fields")
    if not isinstance(fields, dict) or not fields:
        _err("missing_field", "fields", "必填 object，至少一个可更新字段")
    unknown = set(fields) - set(UPDATABLE_FIELDS)
    if unknown:
        _err("unknown_field", "fields",
             f"不支持就地修改 {sorted(unknown)}；可改 {list(UPDATABLE_FIELDS)}。"
             "换主体请新建卡片（同主体状态线只允许就地更新）。")

    clean: dict = {}
    if "title" in fields:
        clean["title"] = _require_str(fields, "title", max_len=CONFIG.max_title_chars, path="fields")
    if "summary" in fields:
        clean["summary"] = _require_str(fields, "summary", max_len=CONFIG.max_summary_chars,
                                        min_len=0, path="fields")
    if "detail" in fields:
        clean["detail"] = _opt_str(fields, "detail", max_len=8000, path="fields")
    if "event_time" in fields:
        clean["event_time"] = parse_iso8601(fields["event_time"], field_name="fields.event_time")
    if "state" in fields:
        if fields["state"] not in STATES:
            _err("invalid_value", "fields.state", f"允许值 {STATES}，收到 {fields['state']!r}")
        clean["state"] = fields["state"]
    for key in ("importance", "confidence"):
        if key in fields:
            clean[key] = _unit_float(fields, key, default=0.5, path="fields")
    # 域可改（2026-11-17）：空串 = 明确清掉域标记，与「没传」是两件事。
    if "domain" in fields:
        clean["domain"] = normalize_domain(fields["domain"], field_name="fields.domain") or ""
    if "raw" in fields:
        raw = fields["raw"]
        if not isinstance(raw, str):
            _err("invalid_type", "fields.raw", "期望 string")
        if not raw.strip():
            _err("too_short", "fields.raw", "不能为空白")
        if len(raw) > CONFIG.max_raw_chars:
            _err("too_long", "fields.raw", f"上限 {CONFIG.max_raw_chars} 字符，收到 {len(raw)}")
        clean["raw"] = raw
    if "next_step" in fields:
        clean["next_step"] = _opt_str(fields, "next_step", max_len=500, path="fields")

    note = _opt_str(payload, "note", max_len=500, path="$")
    return {"card_id": card_id, "subject": subject.strip() if subject else None,
            "event_type": event_type, "fields": clean, "note": note}


def validate_search_payload(payload: object, *, max_top_k: int, default_top_k: int) -> dict:
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")
    query = payload.get("query")
    if not isinstance(query, str):
        _err("missing_field", "query", "必填 string")
    if not query.strip():
        _err("too_short", "query", "不能为空白")
    if len(query) > 500:
        _err("too_long", "query", "上限 500 字符")

    top_k = payload.get("top_k", default_top_k)
    if isinstance(top_k, bool) or not isinstance(top_k, int):
        _err("invalid_type", "top_k", f"期望 integer，收到 {type(top_k).__name__}")
    if not 1 <= top_k <= max_top_k:
        _err("out_of_range", "top_k", f"必须在 [1,{max_top_k}]，收到 {top_k}")

    filters = payload.get("filters", {}) or {}
    if not isinstance(filters, dict):
        _err("invalid_type", "filters", "期望 object")
    unknown = set(filters) - {"time_from", "time_to", "person", "event_type", "state"}
    if unknown:
        _err("unknown_field", "filters", f"不支持的过滤字段 {sorted(unknown)}")

    channel = payload.get("channel", "event")
    if channel not in ("event", "task"):
        _err("invalid_value", "channel", f"允许值 ('event','task')，收到 {channel!r}")

    # P4：图扩展。默认 off —— 图扩展会引入「没有直接命中」的卡片，
    # 这个副作用必须是调用方显式要的，不能是默认行为。
    graph_expand = payload.get("graph_expand", "off")
    if graph_expand not in ("off", "1hop", "2hop"):
        _err("invalid_value", "graph_expand",
             f"允许值 ('off','1hop','2hop')，收到 {graph_expand!r}")

    out_filters: dict = {}
    for key in ("time_from", "time_to"):
        if key in filters and filters[key] is not None:
            out_filters[key] = parse_iso8601(filters[key], field_name=f"filters.{key}")
    if "person" in filters and filters["person"] is not None:
        person = filters["person"]
        if not isinstance(person, str) or not person.strip():
            _err("invalid_type", "filters.person", "期望非空 string")
        out_filters["person"] = person.strip()
    if "event_type" in filters and filters["event_type"] is not None:
        et = filters["event_type"]
        if not isinstance(et, str) or not et.strip():
            _err("invalid_type", "filters.event_type", "期望非空 string")
        out_filters["event_type"] = et.strip()
    if "state" in filters and filters["state"] is not None:
        st = filters["state"]
        # 过滤允许 `superseded`，写入不允许 —— 两个方向的约束本来就不是一回事。
        # 「别让我写这个状态」与「让我查这个状态」是同一条设计的两面：
        # 后者是「我要看历史」，禁掉它等于把被取代的卡藏成不可达。
        if st not in READABLE_STATES:
            _err("invalid_value", "filters.state",
                 f"允许值 {READABLE_STATES}，收到 {st!r}")
        out_filters["state"] = st

    if "time_from" in out_filters and "time_to" in out_filters:
        if out_filters["time_from"] > out_filters["time_to"]:
            _err("invalid_range", "filters", "time_from 晚于 time_to")

    return {"query": query.strip(), "top_k": top_k, "filters": out_filters, "channel": channel,
            "graph_expand": graph_expand}


def validate_expand_payload(payload: object) -> dict:
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")
    card_id = payload.get("card_id")
    if not isinstance(card_id, str) or not card_id.strip():
        _err("missing_field", "card_id", "必填 string")
    if len(card_id) > 64:
        _err("too_long", "card_id", "上限 64 字符")
    mode = payload.get("mode", "detail")
    if mode not in ("detail", "raw"):
        _err("invalid_value", "mode", f"允许值 ('detail','raw')，收到 {mode!r}")
    max_chars = payload.get("max_chars")
    if max_chars is not None:
        if isinstance(max_chars, bool) or not isinstance(max_chars, int):
            _err("invalid_type", "max_chars", "期望 integer")
        if not 1 <= max_chars <= 8000:
            _err("out_of_range", "max_chars", "必须在 [1,8000]")
    return {"card_id": card_id.strip(), "mode": mode, "max_chars": max_chars}


# ---------------------------------------------------------------- P2 载荷


def validate_route_payload(payload: object) -> dict:
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")
    text = payload.get("text")
    if not isinstance(text, str) or not text.strip():
        _err("missing_field", "text", "必填非空 string")
    if len(text) > 2000:
        _err("too_long", "text", "上限 2000 字符")
    mode = payload.get("mode")
    if mode is not None and (not isinstance(mode, str) or mode not in ROUTE_MODES):
        _err("invalid_value", "mode", f"允许值 {ROUTE_MODES}，收到 {mode!r}")
    card_ids = payload.get("card_ids") or []
    if not isinstance(card_ids, list) or any(not isinstance(c, str) for c in card_ids):
        _err("invalid_type", "card_ids", "期望 string 数组")
    if len(card_ids) > 32:
        _err("too_many", "card_ids", "上限 32")
    return {"text": text.strip(), "mode": mode, "card_ids": card_ids}


def validate_task_create_payload(payload: object) -> dict:
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")
    card_id = payload.get("card_id")
    if not isinstance(card_id, str) or not card_id.strip():
        _err("missing_field", "card_id", "必填 string")
    title = payload.get("title")
    if not isinstance(title, str) or not title.strip():
        _err("missing_field", "title", "必填非空 string")
    if len(title) > 200:
        _err("too_long", "title", "上限 200 字符")
    status = payload.get("status", "pending_confirm")
    if status not in ("pending_confirm", "todo"):
        _err("invalid_value", "status", "新建任务只允许 pending_confirm 或 todo")
    confidence = payload.get("confidence", 0.5)
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        _err("invalid_type", "confidence", "期望 number")
    if not 0.0 <= float(confidence) <= 1.0:
        _err("out_of_range", "confidence", "必须在 [0,1]")
    sensitivity = payload.get("sensitivity")
    if sensitivity is not None and sensitivity not in SENSITIVITIES:
        _err("invalid_value", "sensitivity", f"允许值 {SENSITIVITIES}")
    return {
        "card_id": card_id.strip(),
        "title": title.strip(),
        "status": status,
        "deliverable": (payload.get("deliverable") or None),
        "due_time": (payload.get("due_time") or None),
        "acceptance": (payload.get("acceptance") or None),
        "confidence": float(confidence),
        "sensitivity": sensitivity,
        "origin": (payload.get("origin") or "api"),
    }


def validate_task_update_payload(payload: object) -> dict:
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")
    task_id = payload.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        _err("missing_field", "task_id", "必填 string")
    status = payload.get("status")
    if not isinstance(status, str):
        _err("missing_field", "status", "必填 string")
    if status not in ("pending_confirm", "todo", "in_progress", "blocked", "done", "cancelled", "failed"):
        _err("invalid_value", "status", f"允许值 {TASK_STATUSES}")
    acceptance = payload.get("acceptance")
    if acceptance is not None and not isinstance(acceptance, str):
        _err("invalid_type", "acceptance", "期望 string")
    note = payload.get("note")
    if note is not None and (not isinstance(note, str) or len(note) > 500):
        _err("invalid_value", "note", "期望 string 且不超过 500 字符")
    return {"task_id": task_id.strip(), "status": status, "note": note, "acceptance": acceptance}


def validate_feedback_payload(payload: object) -> dict:
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")
    action = payload.get("action")
    if action not in FEEDBACK_ACTIONS:
        _err("invalid_value", "action", f"允许值 {FEEDBACK_ACTIONS}，收到 {action!r}")
    card_id = payload.get("card_id")
    if not isinstance(card_id, str) or not card_id.strip():
        _err("missing_field", "card_id", "必填 string")
    if action == "wrong":
        right = payload.get("right")
        if not isinstance(right, str) or not right.strip():
            _err("missing_field", "right", "action=wrong 必须给出正确内容")
        if len(right) > 2000:
            _err("too_long", "right", "上限 2000 字符")
    scope = payload.get("scope", "self")
    if scope not in ("self", "scope", "global"):
        _err("invalid_value", "scope", "允许值 ('self','scope','global')")
    return {
        "action": action,
        "card_id": card_id.strip(),
        "wrong": payload.get("wrong"),
        "right": payload.get("right"),
        "scope": scope,
        "note": payload.get("note"),
        "preference": payload.get("preference"),
        "confidence": float(payload.get("confidence", 0.7)),
    }


# ---------------------------------------------------------------- P3 载荷


def validate_assemble_payload(payload: object) -> dict:
    """装配请求：task_id 与 intent 二选一；skill_id / resource_instance_id 用于显式指定。"""
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")

    task_id = payload.get("task_id")
    intent = payload.get("intent")
    if task_id is None and intent is None:
        _err("missing_field", "task_id", "task_id 与 intent 至少要给一个")
    if task_id is not None:
        if not isinstance(task_id, str) or not task_id.strip():
            _err("invalid_type", "task_id", "期望非空 string")
        if len(task_id) > 64:
            _err("too_long", "task_id", "上限 64 字符")
    if intent is not None:
        if not isinstance(intent, str) or not intent.strip():
            _err("invalid_type", "intent", "期望非空 string")
        if len(intent) > 500:
            _err("too_long", "intent", "上限 500 字符")

    out = {
        "task_id": task_id.strip() if isinstance(task_id, str) else None,
        "intent": intent.strip() if isinstance(intent, str) else None,
        "skill_id": None,
        "resource_instance_id": None,
        "lock": False,
    }
    for key in ("skill_id", "resource_instance_id"):
        value = payload.get(key)
        if value is not None:
            if not isinstance(value, str) or not value.strip():
                _err("invalid_type", key, "期望非空 string")
            if len(value) > 64:
                _err("too_long", key, "上限 64 字符")
            out[key] = value.strip()

    lock = payload.get("lock", False)
    if not isinstance(lock, bool):
        _err("invalid_type", "lock", "期望 boolean")
    out["lock"] = lock
    return out


def validate_delegate_payload(payload: object) -> dict:
    """代理调用请求（P5 §2）。

    `requested_level` 是调用方要求的内容级别（coords / snippet），它**只能用来提要求**，
    不能放宽任何能力自己的授权：超出该能力上限时，主 Agent 记 `denied` 而不是降级投喂。
    `timeout_ms` 只允许把超时**改短**（上限 60000）；放大超时得改注册表的 sla，
    否则「降级」会被一次调用轻易绕开。
    """
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")

    intent = payload.get("intent")
    if intent is None:
        _err("missing_field", "intent", "必填")
    if not isinstance(intent, str) or not intent.strip():
        _err("invalid_type", "intent", "期望非空 string")
    if len(intent) > 500:
        _err("too_long", "intent", "上限 500 字符")

    out = {"intent": intent.strip(), "context": {}, "requested_level": None,
           "timeout_ms": None, "action": None}

    context = payload.get("context")
    if context is not None:
        if not isinstance(context, dict):
            _err("invalid_type", "context", "期望 object")
        if len(context) > 32:
            _err("too_many", "context", "上限 32 个键")
        try:
            size = len(json.dumps(context, ensure_ascii=False))
        except (TypeError, ValueError):
            _err("invalid_type", "context", "必须可 JSON 序列化")
        if size > 4000:
            _err("too_long", "context", f"序列化后上限 4000 字符，收到 {size}")
        out["context"] = context

    level = payload.get("requested_level")
    if level is not None:
        if level not in ("coords", "snippet"):
            _err("invalid_value", "requested_level", "只能是 coords 或 snippet")
        out["requested_level"] = level

    timeout = payload.get("timeout_ms")
    if timeout is not None:
        if isinstance(timeout, bool) or not isinstance(timeout, int):
            _err("invalid_type", "timeout_ms", f"期望 integer，收到 {type(timeout).__name__}")
        if not 1 <= timeout <= 60000:
            _err("out_of_range", "timeout_ms", f"必须在 [1, 60000]，收到 {timeout}")
        out["timeout_ms"] = timeout

    # action（P8）：请求级字段，同一次 delegate 里的每个能力都会收到。
    # 白名单而不是自由字符串 —— 它是会触发真实副作用的开关（写盘 / 拉起 App），
    # 让「写错一个字母」变成静默无效，比直接 400 危险得多。
    action = payload.get("action")
    if action is not None:
        from .agents.base import ACTIONS  # 延迟导入：schema 不依赖 agents 的模块加载顺序

        if action not in ACTIONS:
            _err("invalid_value", "action", f"允许值 {list(ACTIONS)}，收到 {action!r}")
        out["action"] = action

    return out


def validate_batch_ingest_payload(payload: object) -> dict:
    """批量摄入请求（P8 §3）。

    形状错就**整批拒掉**：先校验完所有条目再写，避免出现「前 3 条进了库、第 4 条
    报 400」—— 那种半成品状态比直接拒绝难收拾得多，调用方重试会撞去重、不重试又少 3 条。

    与「单条写入失败不中断」不冲突：那是**写入**时的失败（embedding 网络抖动），
    这里是**请求**的形状错误（空串 / 超长 / 类型不对），两者处置本来就该不同。
    """
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")

    texts = payload.get("texts")
    if texts is None:
        _err("missing_field", "texts", "必填，string 数组")
    if not isinstance(texts, list):
        _err("invalid_type", "texts", f"期望 array，收到 {type(texts).__name__}")
    if not texts:
        _err("too_short", "texts", "至少 1 条")
    if len(texts) > CONFIG.batch_ingest_max_items:
        _err("too_many", "texts",
             f"单批上限 {CONFIG.batch_ingest_max_items} 条，收到 {len(texts)}")

    cleaned: list[str] = []
    for index, item in enumerate(texts):
        if not isinstance(item, str):
            _err("invalid_type", f"texts[{index}]", f"期望 string，收到 {type(item).__name__}")
        stripped = item.strip()
        if not stripped:
            _err("too_short", f"texts[{index}]", "不能为空白")
        if len(stripped) > CONFIG.max_raw_chars:
            _err("too_long", f"texts[{index}]",
                 f"上限 {CONFIG.max_raw_chars} 字符，收到 {len(stripped)}")
        cleaned.append(stripped)

    source = payload.get("source", "batch_ingest")
    if not isinstance(source, str) or not source.strip():
        _err("invalid_type", "source", "期望非空 string")
    if len(source) > 64:
        _err("too_long", "source", "上限 64 字符")

    sensitivity = payload.get("sensitivity")
    if sensitivity is not None and sensitivity not in SENSITIVITIES:
        _err("invalid_value", "sensitivity", f"允许值 {SENSITIVITIES}，收到 {sensitivity!r}")

    # 批量入库的默认类型（2026-11-07，D-162）：note → event。
    # 这里也要校验白名单，否则批量入口会成为旧名回流的口子。
    event_type = payload.get("event_type", "event")
    if not isinstance(event_type, str) or not event_type:
        _err("invalid_type", "event_type", "期望非空 string")
    if len(event_type) > 32 or not all(c.isalnum() or c in "_-" for c in event_type):
        _err("invalid_value", "event_type", "仅允许字母数字 _ -，上限 32 字符")
    if event_type in CARD_TYPE_ALIASES:
        _err("invalid_value", "event_type",
             f"{event_type!r} 已作废，改用 {CARD_TYPE_ALIASES[event_type]!r}")
    if event_type not in CARD_TYPES and event_type not in CARD_TYPES_INTERNAL:
        _err("invalid_value", "event_type",
             f"未知类型 {event_type!r}；主卡 12 种：{list(CARD_TYPES)}；"
             f"系统内部类型：{list(CARD_TYPES_INTERNAL)}")

    event_time = payload.get("event_time")
    if event_time is not None:
        event_time = parse_iso8601(event_time, field_name="event_time")

    # 实体按条给：与 texts 等长，每项是该条的 `event.entities` 数组（null 表示这条没有）。
    # 只在这里校验**结构**（是不是数组、长度对不对）。单个实体的 kind/role 非法留给
    # `create_card`：那是一条数据的错，该让那条 failed，不该牵连同批其他条目 ——
    # 与「形状错整批拒掉」的边界就在这里：长度错是请求错，字段错是数据错。
    entities = payload.get("entities")
    if entities is not None:
        if not isinstance(entities, list):
            _err("invalid_type", "entities", "期望 array（与 texts 等长，每项是该条的实体数组）")
        if len(entities) != len(cleaned):
            _err("invalid_value", "entities",
                 f"长度必须与 texts 一致（{len(cleaned)} 条），收到 {len(entities)} 条")
        for index, group in enumerate(entities):
            if group is None:
                continue
            if not isinstance(group, list):
                _err("invalid_type", f"entities[{index}]", "期望 array 或 null")

    return {
        "texts": cleaned,
        "source": source.strip(),
        "sensitivity": sensitivity,
        "event_type": event_type,
        "event_time": event_time,
        "entities": entities,
    }


def validate_insight_generate_payload(payload: object) -> dict:
    """洞察生成请求（P6 §2）。

    只接受 `query`：不接受调用方直接指定「用哪几张卡」。
    一旦能指定卡，洞察就会变成「把你挑好的两张卡对比一下」——
    矛盾检测的前提「这两条是检索出来的」就被绕开了，而「检出冲突」的可信度全在这个前提上。
    """
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")

    query = payload.get("query")
    if query is None:
        _err("missing_field", "query", "必填")
    if not isinstance(query, str) or not query.strip():
        _err("invalid_type", "query", "期望非空 string")
    if len(query) > 500:
        _err("too_long", "query", "上限 500 字符")

    return {"query": query.strip()}


def validate_insight_status_payload(payload: object) -> dict:
    """洞察采纳/忽略（P6 §3）。

    只允许 `adopted` / `dismissed`：`pending` 是初始态，不提供「退回未读」的入口 ——
    那会让 `adoption_ratio` 变成「最后一次点的是哪个」。
    """
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")

    status = payload.get("status")
    if status is None:
        _err("missing_field", "status", "必填")
    if status not in ("adopted", "dismissed"):
        _err("invalid_value", "status", "只能是 adopted 或 dismissed")

    out = {"status": status, "feedback": None}
    feedback = payload.get("feedback")
    if feedback is not None:
        if not isinstance(feedback, str):
            _err("invalid_type", "feedback", "期望 string")
        if len(feedback) > 500:
            _err("too_long", "feedback", "上限 500 字符")
        out["feedback"] = feedback.strip() or None
    return out


def validate_extract_payload(payload: object) -> dict:
    """`POST /cards/extract_test` 的载荷（P6.5 §2.6）。

    只接受一段纯文本：这个接口存在的意义是「在真接语料之前先看提取对不对」，
    给它加一个写库开关就会变成「绕过 create_card 直接造字段」的旁路。
    """
    if not isinstance(payload, dict):
        _err("invalid_type", "$", f"期望 object，收到 {type(payload).__name__}")
    text = payload.get("text")
    if text is None:
        _err("missing_field", "text", "必填")
    if not isinstance(text, str):
        _err("invalid_type", "text", "期望 string")
    if not text.strip():
        _err("too_short", "text", "不能为空白")
    if len(text) > CONFIG.max_raw_chars:
        _err("too_long", "text", f"上限 {CONFIG.max_raw_chars} 字符，收到 {len(text)}")
    return {"text": text}
