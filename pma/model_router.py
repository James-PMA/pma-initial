"""模型路由：决定一次调用走云（DeepSeek）还是走本地规则/本地小模型，并留下决策审计。

四类模型（任务卡 §B.6）：
    extract  抽取（结构化字段）→ 默认 deepseek-chat
    route    意图路由        → 默认 deepseek-chat
    chat     对话生成        → 默认 deepseek-chat，可手动切 deepseek-reasoner
    fallback 降级            → 云不可用时先由本机 Ollama 小模型接管，它也不可用才退回
                               确定性规则，最后才 blocked（不使用 14B）

三条不可绕过的规则：
1. **云调用前必须过 SensitivityGuard**（§C.10）。含 local_only 的卡片一律不出机器。
2. **降级不等于成功**：能降级就降级并写 `fallback_reason`；不能降级必须返回 `blocked`，
   绝不静默返回一个「看起来成功」的空结果。
3. **本地兜底不是绕过 guard**：`local_client` 走的是本机进程，卡片不出机器；
   guard 仍然拦住云，本地只是接住被拦下的那一次调用。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from . import audit
from .config import CONFIG
from .deepseek_client import DeepSeekError
from .sensitivity import BlockedError, guard_before_cloud

ROLES = ("extract", "route", "chat", "fallback")


@dataclass
class RouteDecision:
    role: str
    result: str                      # ok | blocked
    provider: str                    # deepseek | rule | ollama | none
    model: str
    cloud_called: bool
    fallback_reason: str | None = None
    blocked_reason: str | None = None
    output: object = None
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "role": self.role,
            "result": self.result,
            "provider": self.provider,
            "model": self.model,
            "cloud_called": self.cloud_called,
            "fallback_reason": self.fallback_reason,
            "blocked_reason": self.blocked_reason,
        }


class ModelRouter:
    def __init__(self, client=None, *, local_client=None, config=CONFIG):
        self.config = config
        self.client = client
        # 默认 None：单测与旧调用点行为完全不变（规则 → blocked）。
        # 生产装配在 `api.create_app` 里注入，见 `_default_local_client`。
        self.local_client = local_client

    # ---- 配置 ----
    def model_for(self, role: str) -> str:
        return {
            "extract": self.config.extract_model,
            "route": self.config.route_model,
            "chat": self.config.chat_model,
            "fallback": self.config.fallback_model,
        }.get(role, self.config.chat_model)

    def _audit(self, decision: RouteDecision, *, purpose: str, actor: str,
               local_result: str | None = None) -> None:
        audit.append(
            action="model.route",
            target=f"{decision.role}:{decision.model}",
            detail=(
                f"purpose={purpose} provider={decision.provider} model={decision.model} "
                f"cloud_called={decision.cloud_called} result={decision.result} "
                f"fallback_reason={decision.fallback_reason or '-'} "
                f"blocked_reason={decision.blocked_reason or '-'} "
                f"local={local_result or '-'}"
            ),
            result="ok" if decision.result == "ok" else "fail",
            actor=actor,
        )

    # ---- 主路径 ----
    def complete(
        self,
        role: str,
        messages: list[dict],
        *,
        purpose: str,
        cards: list[dict] | None = None,
        rule_fallback: Callable[[], object] | None = None,
        actor: str = "agent",
        response_format: dict | None = None,
    ) -> RouteDecision:
        """走云 → 失败/被拦则降级 → 不能降级则 blocked。

        `cards` 是本次调用会带出去的记忆卡片；它决定 guard 是否放行。
        """
        cards = cards or []
        guard = guard_before_cloud(
            cards, purpose, actor=actor, allow_unmarked=self.config.allow_cloud_for_unmarked
        )
        if not guard.allowed:
            return self._fallback(
                role, messages, rule_fallback, purpose=purpose, actor=actor,
                reason=guard.reason, hint=guard.hint,
            )

        if self.client is None:
            return self._fallback(role, messages, rule_fallback, purpose=purpose, actor=actor,
                                  reason="no_client")

        model = self.model_for(role)
        try:
            res = self.client.chat(messages, response_format=response_format)
        except DeepSeekError as exc:
            return self._fallback(role, messages, rule_fallback, purpose=purpose, actor=actor,
                                  reason=exc.code, detail=exc.message)

        decision = RouteDecision(
            role=role, result="ok", provider=getattr(self.client, "provider", "deepseek"),
            model=res.model, cloud_called=True, output=res.text,
        )
        self._audit(decision, purpose=purpose, actor=actor)
        return decision

    def _fallback(self, role, messages, rule_fallback, *, purpose, actor, reason,
                  hint=None, detail=None, schema=None) -> RouteDecision:
        """云不可用时的三级降级：本地模型 → 规则 → blocked。

        顺序理由：本地模型是「云的替身」，语义能力与云同层，所以先试它；
        规则是确定性兜底，永远能给出结果，放在它后面保证「有输出优先于没输出」。
        两条都不可用才 blocked —— 这正是「降级不等于成功」的边界。
        """
        local_error: str | None = None
        if self.local_client is not None:
            try:
                if schema is None:
                    res = self.local_client.chat(messages)
                    output: object = res.text
                else:
                    output, res = self.local_client.chat_json(messages, schema)
            except DeepSeekError as exc:
                local_error = exc.code
            else:
                decision = RouteDecision(
                    role=role, result="ok", provider=getattr(self.local_client, "provider", "ollama"),
                    model=res.model, cloud_called=False, fallback_reason=reason,
                    output=output, extra={"hint": hint, "detail": detail, "local": True},
                )
                self._audit(decision, purpose=purpose, actor=actor, local_result="ok")
                return decision

        if rule_fallback is not None:
            try:
                output = rule_fallback()
            except Exception as exc:  # 规则本身坏了也要如实报，不能假装成功
                decision = RouteDecision(
                    role=role, result="blocked", provider="none", model="-",
                    cloud_called=False, fallback_reason=reason,
                    blocked_reason=f"rule_fallback_failed:{type(exc).__name__}",
                )
                self._audit(decision, purpose=purpose, actor=actor, local_result=local_error)
                return decision
            decision = RouteDecision(
                role=role, result="ok", provider="rule", model="rule:v1",
                cloud_called=False, fallback_reason=reason, output=output,
                extra={"hint": hint, "detail": detail, "local_error": local_error},
            )
            self._audit(decision, purpose=purpose, actor=actor, local_result=local_error)
            return decision

        blocked = reason if local_error is None else f"{reason};local:{local_error}"
        decision = RouteDecision(
            role=role, result="blocked", provider="none", model="-",
            cloud_called=False, fallback_reason=reason,
            blocked_reason=blocked,
            extra={"hint": hint or "无可用降级路径：需切换本地模式或把这些卡片标记为 api_ok",
                   "detail": detail, "local_error": local_error},
        )
        self._audit(decision, purpose=purpose, actor=actor, local_result=local_error)
        return decision

    # ---- 云调用 + 结果校验（extract/route 用）----
    def complete_json(self, role: str, messages: list[dict], schema, *, purpose: str,
                      cards: list[dict] | None = None,
                      rule_fallback: Callable[[], object] | None = None,
                      actor: str = "agent") -> RouteDecision:
        """要求 JSON 输出并校验；校验失败按降级处理（不是静默接受坏结构）。"""
        cards = cards or []
        guard = guard_before_cloud(
            cards, purpose, actor=actor, allow_unmarked=self.config.allow_cloud_for_unmarked
        )
        if not guard.allowed:
            return self._fallback(role, messages, rule_fallback, purpose=purpose, actor=actor,
                                  reason=guard.reason, hint=guard.hint, schema=schema)
        if self.client is None:
            return self._fallback(role, messages, rule_fallback, purpose=purpose, actor=actor,
                                  reason="no_client", schema=schema)

        try:
            parsed, res = self.client.chat_json(messages, schema)
        except DeepSeekError as exc:
            return self._fallback(role, messages, rule_fallback, purpose=purpose, actor=actor,
                                  reason=exc.code, detail=exc.message, schema=schema)

        decision = RouteDecision(
            role=role, result="ok", provider=getattr(self.client, "provider", "deepseek"),
            model=res.model, cloud_called=True, output=parsed,
        )
        self._audit(decision, purpose=purpose, actor=actor)
        return decision


def blocked_payload(reason: str, hint: str | None = None) -> dict:
    """blocked 的统一响应体：状态明确是 blocked，不伪装成 ok。"""
    return {
        "status": "blocked",
        "reason": reason,
        "hint": hint or "内容不允许出机器，且没有可用的本地降级路径",
    }
