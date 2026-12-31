"""敏感级硬边界（P2 的核心安全约束）。

策略是**全有全无**：只要待发送的卡片里有一张 `local_only`，整次云调用就不发。
P2 明确不做「脱敏后发云」——部分脱敏没法证明真的脱干净，
而「证明不了安全」在这个系统里等价于不安全。

本地模型 / 规则调用不过这道 guard：数据没出机器，不需要边界。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import audit
from .audit import DEFAULT_ACTOR

LOCAL_ONLY = "local_only"
API_OK = "api_ok"
LEVELS = (API_OK, LOCAL_ONLY)

# 越敏感 rank 越大，用于「取最大敏感级」
_RANK = {API_OK: 0, LOCAL_ONLY: 1}


class BlockedError(RuntimeError):
    """需要云模型才能完成，但内容不允许出机器。调用方必须把它转成 blocked，不得静默降级成编造。"""

    def __init__(self, reason: str, card_ids: list[str], hint: str):
        super().__init__(f"{reason}: {hint}")
        self.reason = reason
        self.card_ids = card_ids
        self.hint = hint


@dataclass
class GuardResult:
    result: str                     # allowed | blocked
    reason: str                     # ok | local_only_present | no_cards
    purpose: str
    card_ids: list[str] = field(default_factory=list)
    blocked_card_ids: list[str] = field(default_factory=list)
    hint: str | None = None

    @property
    def allowed(self) -> bool:
        return self.result == "allowed"

    def as_dict(self) -> dict:
        return {
            "result": self.result,
            "reason": self.reason,
            "purpose": self.purpose,
            "card_ids": self.card_ids,
            "blocked_card_ids": self.blocked_card_ids,
            "hint": self.hint,
        }


def rank(level: str) -> int:
    return _RANK.get(level, _RANK[LOCAL_ONLY])


def max_sensitivity(levels: list[str] | tuple[str, ...]) -> str:
    """取最大敏感级。空输入按 local_only 处理 —— 缺少信息时选更严的那一侧。"""
    if not levels:
        return LOCAL_ONLY
    return max(levels, key=rank)


def normalize(level: str | None) -> str:
    return level if level in _RANK else LOCAL_ONLY


def guard_before_cloud(
    payload_cards: list[dict],
    purpose: str,
    *,
    actor: str = DEFAULT_ACTOR,
    allow_unmarked: bool = False,
) -> GuardResult:
    """云调用前的唯一闸门。

    `payload_cards` 可以是卡片行（含 `id`/`sensitivity`）或 `{"id":..,"sensitivity":..}`。
    缺 `sensitivity` 视同 local_only（宁严不宽）；`allow_unmarked=True` 时视为 api_ok，
    但那必须由配置显式打开并在 audit 里留下 warning。
    """
    card_ids: list[str] = []
    blocked: list[str] = []
    unmarked: list[str] = []
    for card in payload_cards:
        cid = str(card.get("id") or card.get("card_id") or "")
        card_ids.append(cid)
        raw = card.get("sensitivity")
        if raw is None:
            unmarked.append(cid)
        level = normalize(raw) if raw is not None else (API_OK if allow_unmarked else LOCAL_ONLY)
        if level == LOCAL_ONLY:
            blocked.append(cid)

    if blocked:
        reason = "local_only_present"
        hint = "需切换本地模式（PMA_EXPOSURE=local）或把这些卡片显式标记为 api_ok 后重试"
        result = GuardResult("blocked", reason, purpose, card_ids, blocked, hint)
    else:
        result = GuardResult("allowed", "ok", purpose, card_ids, [])

    detail = (
        f"purpose={purpose} result={result.result} reason={result.reason} "
        f"cards={len(card_ids)} blocked={blocked[:5]}"
    )
    if unmarked:
        detail += f" unmarked={len(unmarked)}"
    if unmarked and allow_unmarked:
        detail += " WARNING=allow_cloud_for_unmarked_enabled"
    audit.append(
        action="sensitivity.guard",
        target=purpose,
        detail=detail,
        result="ok" if result.allowed else "fail",
        actor=actor,
    )
    return result


def assert_cloud_allowed(payload_cards: list[dict], purpose: str, *, actor: str = DEFAULT_ACTOR,
                         allow_unmarked: bool = False) -> GuardResult:
    """guard 的抛异常版本，供「没有降级路径就必须失败」的调用点使用。"""
    res = guard_before_cloud(payload_cards, purpose, actor=actor, allow_unmarked=allow_unmarked)
    if not res.allowed:
        raise BlockedError(res.reason, res.blocked_card_ids, res.hint or "")
    return res
