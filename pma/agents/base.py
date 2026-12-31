"""专业 Agent 的公共契约：能力描述、权限模型、统一返回结构。

三个 Mock（Finance / Doc / Driving）都只实现 `run(spec, payload)`，
其余全部在这里 —— 目的是让「权限」只有一份实现，而不是每个 Agent 各写一遍。
权限一旦分散到各 Agent 内部，「主 Agent 按 permissions 过滤」就变成了
「主 Agent 相信各 Agent 会自己过滤」，那是两件完全不同的事。

## 内容级别

只有两档，`coords < snippet`，是一个**严格有序**的授权梯度：

- `coords`：只给卡片 id、时间、坐标。任何自然语言内容都算越权。
- `snippet`：标题 + 摘要截断（默认上限 200 字），外加 `permissions.meta_keys`
  白名单里的 meta 字段。

没有第三档 `raw`：P5 的三个能力没有一个需要原始记录，留着它就是一条永不执行的
分支（而且把入口开在那儿，将来谁想「顺手」读原文就不用改任何声明）。要读原文，
应当是新增一个 `content_level="raw"` 的能力并在注册表里显式登记，而不是让这一档
从 P5 起就存在。

梯度有序是必须的：`requested_level` 强于 `permissions.content_level` 时**必须报错**，
不能「按低的那档悄悄给」。后者会让调用方以为拿到了正文，实际拿到的是标题，
而它没有办法发现这件事 —— 静默降级比拒绝更难排查。

## meta 字段也是权限

`meta_keys` 是白名单，默认空。卡片 meta 里可能有 `geo`、`budget_delta`、`spent`
这类结构化字段，它们同样属于「记忆内容」。只做卡片级过滤是不够的：
两张卡同为 `api_ok`、同为 `snippet`，Driving 也不该看到其中的金额。

## action 是请求级字段，不是权限

P8 起 `run()` 多一个 `action` 关键字（默认 None）：同一次 delegate 里，每个被派到的
能力都会收到**同一个** action，各自决定认不认。认的必须真的做（或明确说没做），
不认的必须把「我没做这件事」写进 limitations —— 静默当普通分析跑完，会让
「我说了存文件」和「它其实没存」这两件事在用户眼里长得一样。

`action` 不能当权限用：它既不放宽授权，也不改变 `authorize` 的裁剪结果。
一个只拿坐标的能力不会因为 `action=save_file` 就拿到正文。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

from pma.sensitivity import API_OK, LOCAL_ONLY, rank

# 内容级别（表达能力由弱到强）。数值只用于比较，不对外暴露。
LEVEL_RANK = {"coords": 0, "snippet": 1}
LEVELS = tuple(LEVEL_RANK)

SNIPPET_MAX_CHARS = 200

# 真实执行的**唯一**开关（P8）。写磁盘、拉起外部 App 都归它管。
#
# 默认关，理由是这两类动作都会改变系统状态，而 Mock 路径返回的结论同样能回答
# 用户的问题 —— 两者差别只在「有没有副作用」。默认带副作用的系统，第一次跑错
# 就是把文件写到不该写的地方、或者一个窗口弹到用户脸上。
#
# P8 原本的取舍（D-104）是**不拆**：一个总开关意味着「开了它，你就知道这一整套
# 会真的动手」，而不是开了写文件却没意识到地图也会被拉起来。
#
# 2026-11-02 拆出一把专用闸（D-146），因为用户明确只需要落盘、不要地图。理由是
# 两种动作的**可回退性**不同：落盘把内容写进 `workspace/docs/`，删掉文件就回到原状；
# 拉起地图 App 会抢窗口焦点，且目的地来自记忆里的坐标 —— 坐标错一次就弹出一个错的
# 地方，用户得手动关掉。打扰程度不对称，就不该共用一把闸。
#
# 现在地图需要**两把都开**：总闸管「允许真实执行」，专用闸管「允许弹窗打扰」。
# 只开总闸时落盘可用、地图永远不触发。
REAL_EXEC_ENV = "PMA_ALLOW_REAL_EXEC"

# 地图启动的专用闸。默认关 —— 不是「跟着总闸走」，而是额外一道。
MAPS_LAUNCH_ENV = "PMA_ALLOW_MAPS_LAUNCH"

# action 的合法取值。放在 base 里而不是各 Agent 里，因为它是**请求级**字段：
# 同一次 delegate 里每个被派到的 Agent 都会收到同一个 action，各自决定认不认。
ACTION_SAVE_FILE = "save_file"
ACTION_LAUNCH_MAPS = "launch_maps"
ACTIONS = (ACTION_SAVE_FILE, ACTION_LAUNCH_MAPS)


def real_exec_enabled() -> bool:
    """真实执行是否开启。只有字面量 `1` 算开，`true` / `yes` 都不算。

    严格比字面量的原因：这个开关一旦被误判成「开」，后果是往磁盘写东西或弹窗，
    而误判成「关」只是退化成 Mock。两侧代价不对称时，解析就该朝保守的方向严格。
    """
    return os.environ.get(REAL_EXEC_ENV, "").strip() == "1"


def maps_launch_enabled() -> bool:
    """地图启动的专用闸。同样只认字面量 `1`，默认关。

    与 `real_exec_enabled()` 是**与**关系，不是替代：总闸关着一律不动手，总闸开着
    但这里关着只做落盘。见 `REAL_EXEC_ENV` 上方的取舍说明（D-146）。
    """
    return os.environ.get(MAPS_LAUNCH_ENV, "").strip() == "1"


class PermissionDenied(PermissionError):
    """要求的内容超出了该 Agent 的授权范围。调用方必须把它当失败，不能降级放行。"""

    def __init__(self, agent_id: str, reason: str, hint: str = ""):
        super().__init__(f"{agent_id}: {reason}{('；' + hint) if hint else ''}")
        self.agent_id = agent_id
        self.reason = reason
        self.hint = hint


@dataclass
class AgentSpec:
    """`capability_registry` 一行的结构化视图。"""

    agent_id: str
    capability: str
    input_schema: dict
    output_schema: dict
    sla: dict
    permissions: dict
    version: str
    state: str = "active"

    @property
    def routing_keywords(self) -> list[str]:
        """路由关键词放在 input_schema 的扩展键里。

        为什么不加一列：任务卡把注册表的列固定住了（agent_id / capability /
        input_schema / output_schema / sla_json / permissions_json / version / state）。
        「这个能力关心哪些意图词」本来就是输入契约的一部分，
        且 JSON Schema 允许 `x-` 前缀的自定义注解键。
        """
        keys = self.input_schema.get("x-routing-keywords") or []
        return [str(k) for k in keys]

    @property
    def timeout_ms(self) -> int:
        return int(self.sla.get("timeout_ms", 8000))

    @property
    def max_cards(self) -> int:
        return int(self.permissions.get("max_cards", 3))

    @property
    def content_level(self) -> str:
        level = self.permissions.get("content_level", "snippet")
        return level if level in LEVEL_RANK else "coords"

    @property
    def memory_kinds(self) -> list[str]:
        kinds = self.permissions.get("memory_kinds") or []
        return [str(k) for k in kinds]

    @property
    def allowed_sensitivity(self) -> str:
        raw = self.permissions.get("sensitivity", LOCAL_ONLY)
        return raw if raw in ("api_ok", "local_only") else LOCAL_ONLY

    @property
    def deny_content(self) -> bool:
        return bool(self.permissions.get("deny_content", False))

    @property
    def meta_keys(self) -> list[str]:
        """允许投喂的 meta 字段白名单（默认空：不给任何 meta）。"""
        keys = self.permissions.get("meta_keys") or []
        return [str(k) for k in keys]

    def as_row(self) -> dict:
        """转成可以直接写进 capability_registry 的列值。"""
        return {
            "agent_id": self.agent_id,
            "capability": self.capability,
            "input_schema": json.dumps(self.input_schema, ensure_ascii=False, sort_keys=True),
            "output_schema": json.dumps(self.output_schema, ensure_ascii=False, sort_keys=True),
            "sla_json": json.dumps(self.sla, ensure_ascii=False, sort_keys=True),
            "permissions_json": json.dumps(self.permissions, ensure_ascii=False, sort_keys=True),
            "version": self.version,
            "state": self.state,
        }


@dataclass
class AgentResult:
    """统一返回结构（任务卡第 6 条）：confidence / evidence / limitations。

    `verdict` 是结构化判断，专供冲突裁决用 —— 只比 conclusion 的文字无法断言
    「两条结论是不是在说同一件事、结论相反」。verdict 用 `{key: value}`，
    同一个 key 上取值不同才算冲突。
    """

    agent_id: str
    capability: str
    status: str = "ok"                     # ok | denied | timeout | error
    confidence: float = 0.0
    conclusion: str = ""
    verdict: dict = field(default_factory=dict)
    evidence: list[dict] = field(default_factory=list)
    limitations: list[str] = field(default_factory=list)
    latency_ms: int = 0
    error: str | None = None

    def as_dict(self) -> dict:
        return {
            "agent_id": self.agent_id,
            "capability": self.capability,
            "status": self.status,
            "confidence": round(float(self.confidence), 3),
            "conclusion": self.conclusion,
            "verdict": self.verdict,
            "evidence": self.evidence,
            "limitations": self.limitations,
            "latency_ms": self.latency_ms,
            "error": self.error,
        }


def _project(card: dict, level: str, meta_keys: list[str]) -> dict:
    """把一张卡片按内容级别投影成投喂给 Agent 的片段。

    投影是**白名单**：未列出的字段一律不带。黑名单式（`del payload["raw"]`）
    在将来加了新字段时会自动泄露，白名单不会。
    """
    base = {
        "card_id": card.get("card_id") or card.get("id"),
        "event_time": card.get("event_time"),
        "sensitivity": card.get("sensitivity"),
    }
    # meta 白名单对两档都生效：坐标本身就是 meta.geo，Driving 显式申请了 "geo"。
    meta = card.get("meta") or {}
    picked = {k: meta[k] for k in meta_keys if k in meta}
    if picked:
        base["meta"] = picked
    if level == "coords":
        return base
    base["title"] = card.get("title") or ""
    base["summary"] = (card.get("summary") or "")[:SNIPPET_MAX_CHARS]
    return base


def authorize(spec: AgentSpec, cards: list[dict], *, requested_level: str | None = None
              ) -> tuple[list[dict], dict]:
    """按 permissions 裁剪投喂内容。

    返回 `(payload_cards, report)`。两种失败要分开处理，不能混成一种：

    - **不匹配就剔除**（敏感级过高 / 类型不许 / 超出条数）—— 这是最小授权的**正常**
      行为，调用方应当照常拿到结果，只是结果基于更少的证据（D3）；
    - **索要超权限的内容级别** —— 抛 `PermissionDenied`（D4）。调用方明确要正文，
      而该 Agent 只能拿坐标，这时给一个「只含坐标的正文」是欺骗。

    `report` 里留 `filtered`，是为了让「为什么只给了 1 张卡」可回答 ——
    否则最小授权会表现为「结果很单薄但没原因」。
    """
    level = requested_level or spec.content_level
    if level not in LEVEL_RANK:
        raise PermissionDenied(spec.agent_id, f"未知内容级别 {level!r}", f"允许 {list(LEVELS)}")
    if LEVEL_RANK[level] > LEVEL_RANK[spec.content_level]:
        raise PermissionDenied(
            spec.agent_id,
            f"要求 content_level={level!r}，本能力上限是 {spec.content_level!r}",
            "该能力按设计只能拿到坐标，不能读卡片正文；请改派有读正文权限的能力",
        )

    report = {"requested_level": level, "filtered": {"sensitivity": [], "kind": [],
                                                     "state": [], "overflow": []}}
    kept: list[dict] = []
    for card in cards:
        cid = card.get("card_id") or card.get("id") or "?"
        level_of_card = card.get("sensitivity") or LOCAL_ONLY
        if rank(level_of_card) > rank(spec.allowed_sensitivity):
            report["filtered"]["sensitivity"].append(cid)
            continue
        kind = card.get("kind")
        if spec.memory_kinds and kind and kind not in spec.memory_kinds:
            report["filtered"]["kind"].append(cid)
            continue
        allowed_states = spec.permissions.get("states")
        state = card.get("state")
        if allowed_states and state and state not in allowed_states:
            report["filtered"]["state"].append(cid)
            continue
        if len(kept) >= spec.max_cards:
            report["filtered"]["overflow"].append(cid)
            continue
        kept.append(_project(card, level, spec.meta_keys))

    report["kept"] = len(kept)
    report["sensitivity_max"] = (
        API_OK if kept and all(c.get("sensitivity") == API_OK for c in kept) else LOCAL_ONLY
    )
    return kept, report


def geo_of(card: dict) -> dict | None:
    """取卡片坐标。P5 不引入地理编码：没有 `meta.geo` 就是没有坐标，如实返回 None。"""
    geo = (card.get("meta") or {}).get("geo", card.get("geo"))
    if isinstance(geo, dict) and "lat" in geo and "lng" in geo:
        try:
            return {"lat": float(geo["lat"]), "lng": float(geo["lng"])}
        except (TypeError, ValueError):
            return None
    return None
