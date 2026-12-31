"""FinanceAgent（Mock）：能力 `cap:finance`，只读 `api_ok` 记忆。

Mock 的边界写在 `limitations` 里：它**不做真实财务计算**，只按记忆里已有的结构化字段
（`meta.budget_delta`）给出判断。之所以不全硬编码一个结论，是因为「冲突裁决」要能测：
两条结论必须各自能从记忆里的证据推出来，否则测的只是两个常量字符串不一样。
"""
from __future__ import annotations

from .base import AgentResult, AgentSpec

SPEC = AgentSpec(
    agent_id="finance",
    capability="cap:finance",
    input_schema={
        "type": "object",
        "properties": {
            "intent": {"type": "string"},
            "cards": {"type": "array"},
        },
        "required": ["intent"],
        # 路由关键词：主 Agent 只按这张表决定交给谁（不猜、不从 intent 里提炼）
        "x-routing-keywords": ["预算", "财务", "成本", "报销", "花费", "费用", "账单", "毛利"],
    },
    output_schema={
        "type": "object",
        "properties": {
            "confidence": {"type": "number"},
            "conclusion": {"type": "string"},
            "verdict": {"type": "object"},
            "evidence": {"type": "array"},
            "limitations": {"type": "array"},
        },
        "required": ["confidence", "evidence", "limitations"],
    },
    sla={"timeout_ms": 6000, "cost_units": 1},
    permissions={
        # 只读 api_ok：财务口径要发给云模型做汇总，私密卡不许进这条路
        "sensitivity": "api_ok",
        "memory_kinds": ["event_index", "event_detail", "task"],
        "content_level": "snippet",
        # 财务只关心预算差额；其它 meta 字段（坐标、来源指针等）与它无关，不给
        "meta_keys": ["budget_delta"],
        "states": ["active", "cooling"],
        "max_cards": 3,
    },
    version="v1",
)


class FinanceAgent:
    spec = SPEC

    def run(self, cards: list[dict], *, intent: str, context: dict | None = None,
            action: str | None = None) -> AgentResult:
        result = self._analyze(cards)
        # P8：action 是请求级字段，每个被派到的能力都会收到。不认的能力必须**说出来**，
        # 不能静默当普通分析跑完 —— 否则「我说了存文件」和「它其实没存」在用户眼里
        # 长得一样，而这两种情况的处置完全不同。
        if action is not None:
            result.verdict["action_supported"] = False
            result.limitations.append(
                f"本能力不执行 action={action}，未产生任何副作用；本次只给财务口径")
        return result

    def _analyze(self, cards: list[dict]) -> AgentResult:
        deltas = []
        evidence = []
        for card in cards:
            meta = card.get("meta") or {}
            if "budget_delta" in meta:
                deltas.append(float(meta["budget_delta"]))
            evidence.append({
                "card_id": card["card_id"],
                "title": card.get("title") or "",
                "sensitivity": card.get("sensitivity"),
            })

        limitations = ["Mock 实现：不做真实财务计算，只读记忆里的 budget_delta 字段"]
        if not cards:
            return AgentResult(
                agent_id=self.spec.agent_id, capability=self.spec.capability,
                status="ok", confidence=0.2, conclusion="没有可用的 api_ok 记忆，无法给出财务判断",
                # 无法判断时**不放 verdict**：`unknown` 不是结论，
                # 放进 verdict 会让「一边说 suffient、一边说 unknown」被误判成结论冲突。
                verdict={}, evidence=[], limitations=limitations,
            )

        if deltas:
            verdict = "sufficient" if min(deltas) >= 0 else "overrun"
            confidence = 0.78 if len(deltas) == len(cards) else 0.66
            conclusion = ("按记忆里的预算差额，预算充足" if verdict == "sufficient"
                          else "按记忆里的预算差额，预算已超")
        else:
            verdict = None
            confidence = 0.35
            conclusion = "记忆里没有预算差额字段，只能确认相关记录存在，不做金额推断"
            limitations.append("缺少 budget_delta，未给金额结论")

        return AgentResult(
            agent_id=self.spec.agent_id, capability=self.spec.capability, status="ok",
            confidence=confidence, conclusion=conclusion,
            verdict={"budget": verdict} if verdict else {},
            evidence=evidence, limitations=limitations,
        )
