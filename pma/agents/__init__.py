"""专业 Agent 集合与能力注册表（P5 第一部分）。

三个 Mock 的 `spec` 就是注册表的**唯一事实来源**：`ensure_registry` 把它们同步进
`capability_registry`。改能力不改表只会在下次启动时被同步掉 —— 让「代码里写了一套、
表里是另一套」这种漂移无法长期存在。

为什么 `ensure_registry` 在启动时跑而不是一次性 seed 脚本：
新增一个能力应该是「加一个类 + 重启」，而不是「加一个类 + 记得跑 seed」。
漏跑 seed 的表现是「能力注册了但路由找不到」，这种失败很难从现象定位。
同步是幂等的，且只在**有变化时**写审计，所以每次启动多一条 `capability.*` 也不会
把审计刷成噪声。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

from pma import audit

from .base import AgentResult, AgentSpec, PermissionDenied
from .doc import DocAgent
from .driving import DrivingAgent
from .finance import FinanceAgent

__all__ = [
    "AGENTS", "AUTHORS", "PERMISSION_EVENT", "AgentResult", "AgentSpec", "PermissionDenied",
    "ensure_registry", "get_agent", "load_specs", "route_candidates",
]

AUTHORS: tuple = (FinanceAgent(), DocAgent(), DrivingAgent())

# agent_id -> 实例。dict 原地维护（不做模块级重绑定），测试可以按 id 替换单个实例。
AGENTS: dict = {agent.spec.agent_id: agent for agent in AUTHORS}

# 定义列（不含 state）：state 由库里的值说了算，同步时不覆盖。
_SYNCED_COLUMNS = ("capability", "input_schema", "output_schema", "sla_json",
                   "permissions_json", "version")

# 权限变更单独记一条事件：它改的是「谁能看什么」，不该埋在 update 的长 diff 里
# 让读者自己找（R2 决议，D-071）。
PERMISSION_EVENT = "capability.permissions_change"
_DETAIL_LIMIT = 600


def _short(value, limit: int = 160) -> str:
    text = " ".join(str(value).split())
    return text if len(text) <= limit else text[:limit] + "…"


def _describe_change(column: str, old: str, new: str) -> str:
    """把一次列变更写成「旧值 -> 新值」。

    只记字段名的话，审计能证明「改过」，证明不了改成了什么 —— 而「把
    `content_level` 从 coords 改成 snippet」与反过来是性质完全不同的两件事。
    """
    if column in ("permissions_json", "sla_json"):
        try:
            before = json.loads(old or "{}")
            after = json.loads(new or "{}")
        except (json.JSONDecodeError, TypeError):
            before = after = None
        if isinstance(before, dict) and isinstance(after, dict):
            deltas = [
                f"{key}: {_short(before.get(key, '<none>'))} -> {_short(after.get(key, '<none>'))}"
                for key in sorted(set(before) | set(after))
                if before.get(key) != after.get(key)
            ]
            if deltas:
                return f"{column} " + "; ".join(deltas)
    return f"{column}: {_short(old)} -> {_short(new)}"


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def get_agent(agent_id: str):
    return AGENTS.get(agent_id)


def ensure_registry(conn, *, actor: str = "system") -> dict:
    """把 AUTHORS 的 spec 同步进 `capability_registry`（幂等）。

    `state` 不参与同步：管理员把某个能力设为 `disabled` 之后，重启不应该把它打开。
    """
    registered, updated, unchanged = [], [], []
    now = _now()
    for agent in AUTHORS:
        row = agent.spec.as_row()
        existing = conn.execute(
            "SELECT * FROM capability_registry WHERE agent_id = ?", (row["agent_id"],)
        ).fetchone()
        if existing is None:
            conn.execute(
                "INSERT INTO capability_registry("
                " agent_id, capability, input_schema, output_schema, sla_json, permissions_json,"
                " version, state, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (row["agent_id"], row["capability"], row["input_schema"], row["output_schema"],
                 row["sla_json"], row["permissions_json"], row["version"], row["state"],
                 now, now),
            )
            registered.append(row["agent_id"])
            audit.append(
                action="capability.register",
                target=row["agent_id"],
                detail=(f"capability={row['capability']} version={row['version']} "
                        f"permissions={row['permissions_json']}"),
                actor=actor,
            )
            continue

        changed = [c for c in _SYNCED_COLUMNS if existing[c] != row[c]]
        if changed:
            assignments = ", ".join(f"{c} = ?" for c in changed)
            conn.execute(
                f"UPDATE capability_registry SET {assignments}, updated_at = ?"
                " WHERE agent_id = ?",
                [row[c] for c in changed] + [now, row["agent_id"]],
            )
            updated.append(row["agent_id"])
            detail = "changed=[{}] version={} | {}".format(
                ", ".join(changed), row["version"],
                "; ".join(_describe_change(c, existing[c], row[c]) for c in changed),
            )
            audit.append(
                action="capability.update",
                target=row["agent_id"],
                detail=detail[:_DETAIL_LIMIT],
                actor=actor,
            )
            if "permissions_json" in changed:
                audit.append(
                    action=PERMISSION_EVENT,
                    target=row["agent_id"],
                    detail=_describe_change("permissions_json", existing["permissions_json"],
                                            row["permissions_json"])[:_DETAIL_LIMIT],
                    actor=actor,
                )
        else:
            unchanged.append(row["agent_id"])
    conn.commit()
    return {"registered": registered, "updated": updated, "unchanged": unchanged}


def _row_to_spec(row) -> AgentSpec:
    def _loads(text: str) -> dict:
        try:
            value = json.loads(text or "{}")
            return value if isinstance(value, dict) else {}
        except (json.JSONDecodeError, TypeError):
            return {}

    return AgentSpec(
        agent_id=row["agent_id"],
        capability=row["capability"],
        input_schema=_loads(row["input_schema"]),
        output_schema=_loads(row["output_schema"]),
        sla=_loads(row["sla_json"]),
        permissions=_loads(row["permissions_json"]),
        version=row["version"],
        state=row["state"],
    )


def load_specs(conn, *, only_active: bool = True) -> list[AgentSpec]:
    sql = "SELECT * FROM capability_registry"
    if only_active:
        sql += " WHERE state = 'active'"
    sql += " ORDER BY agent_id"
    return [_row_to_spec(row) for row in conn.execute(sql).fetchall()]


def route_candidates(conn, intent: str) -> list[dict]:
    """按注册表的 routing keywords 决定「这次交给谁」。

    返回按命中关键词数降序的候选，每项 `{spec, hits, matched_keywords}`。
    零命中返回空列表 —— 由调用方给出 `no_capability_match`，**不做相似度兜底**：
    「猜一个最像的能力」在能力集合变多之后就是随机派活，宁可明确说没有能力。
    """
    text = intent or ""
    out = []
    for spec in load_specs(conn):
        matched = [k for k in spec.routing_keywords if k and k in text]
        if matched:
            out.append({"spec": spec, "hits": len(matched), "matched_keywords": matched})
    out.sort(key=lambda item: (-item["hits"], item["spec"].agent_id))
    return out
