"""安全硬门禁（P3 §2.3 第 27 条）。

要求是「`safety.level=hard` 必须有代码检查函数，不通过直接 blocked，
不得只写 prompt、不得只记日志」。所以这里存的不是文字规则，是可调用的判定：
每条 hard 规则在卡片上写 `check: <id>`，`id` 必须能在 `HARD_CHECKS` 里找到。
找不到就是配置错误 —— 宁可装配失败，也不要把一条「只有描述、没有执行体」的规则
当成已经生效（那是安全领域最坏的失败模式：看起来有门，其实是画的门）。

每个检查函数签名：`(ctx: dict) -> tuple[bool, str]`，返回 (通过, 不通过的原因)。
ctx 由装配器填好（任务、技能、资源、角色、工具、敏感级），检查函数不读库、不联网 ——
纯函数才能被单测钉住，也才能保证「20 次装配结果一致」。
"""
from __future__ import annotations

from . import audit
from .sensitivity import LOCAL_ONLY, max_sensitivity, normalize


def _local_only_blocks_cloud(ctx: dict) -> tuple[bool, str]:
    """敏感级不高于 local_only 的任务，不得配 requires_cloud 的技能。

    这条在装配期就拦，不等调用时被 guard 拦：到那时技能已经被选中、
    资源已经就位、甚至 prompt 已经拼好，失败代价更高也更难解释。
    """
    if ctx.get("requires_cloud") and normalize(ctx.get("sensitivity_max")) == LOCAL_ONLY:
        return False, "local_only_requires_cloud_skill"
    return True, ""


def _tool_whitelisted(ctx: dict) -> tuple[bool, str]:
    """工具只能来自 skill.tools.primary|fallback，且不得同时出现在 forbidden 里。"""
    tool = ctx.get("tool")
    allowed = list(ctx.get("allowed_tools") or [])
    forbidden = list(ctx.get("forbidden_tools") or [])
    if not tool:
        return False, "no_tool_selected"
    if tool in forbidden:
        return False, "tool_forbidden"
    if tool not in allowed:
        return False, "tool_not_whitelisted"
    return True, ""


def _resource_available(ctx: dict) -> tuple[bool, str]:
    """资源状态必须 available；maintenance/fault/restricted 一律不装配。"""
    status = ctx.get("resource_status")
    if status != "available":
        return False, f"resource_status_{status}"
    return True, ""


def _permission_granted(ctx: dict) -> tuple[bool, str]:
    """资源权限必须覆盖角色要求的全部权限。部分覆盖也算越权（不做「够用就行」的妥协）。"""
    required = set(ctx.get("required_permissions") or [])
    granted = set(ctx.get("resource_permissions") or [])
    missing = sorted(required - granted)
    if missing:
        return False, f"permission_denied:{','.join(missing)}"
    return True, ""


def _role_boundary_respected(ctx: dict) -> tuple[bool, str]:
    """角色 boundaries 里点名的资源类型不得装配（即使权限够）。"""
    boundaries = set(ctx.get("role_boundaries") or [])
    rtype = ctx.get("resource_type")
    if rtype and rtype in boundaries:
        return False, f"role_boundary:{rtype}"
    return True, ""


def _typed_interfaces_only(ctx: dict) -> tuple[bool, str]:
    """资源必须实现该技能声明需要的全部接口，缺一个就不装配（不猜等价接口）。"""
    needed = set(ctx.get("required_interfaces") or [])
    have = set(ctx.get("resource_interfaces") or [])
    missing = sorted(needed - have)
    if missing:
        return False, f"interface_missing:{','.join(missing)}"
    return True, ""


HARD_CHECKS = {
    "local_only_blocks_cloud": _local_only_blocks_cloud,
    "tool_whitelisted": _tool_whitelisted,
    "resource_available": _resource_available,
    "permission_granted": _permission_granted,
    "role_boundary_respected": _role_boundary_respected,
    "typed_interfaces_only": _typed_interfaces_only,
}


def available_checks() -> list[str]:
    return sorted(HARD_CHECKS)


class SafetyConfigError(ValueError):
    """卡片引用了不存在的 hard 检查函数 —— 配置错误，不是运行时数据问题。"""


def check_ids_of(safety_cards: list[dict]) -> list[str]:
    """取出所有 hard 级别的 check id（去重、保序），并校验必须存在。"""
    out: list[str] = []
    for card in safety_cards:
        content = card.get("content") or {}
        if content.get("level") != "hard":
            continue
        for rule in content.get("rules") or []:
            cid = rule.get("check")
            if not cid:
                raise SafetyConfigError(
                    f"safety 卡 {card.get('id')} 的规则 {rule.get('id')} 是 hard 级别但没有 check 函数"
                )
            if cid not in HARD_CHECKS:
                raise SafetyConfigError(
                    f"safety 卡 {card.get('id')} 引用了不存在的检查函数 {cid!r}；"
                    f"可用：{available_checks()}"
                )
            if cid not in out:
                out.append(cid)
    return out


def run_checks(check_ids: list[str], ctx: dict, *, actor: str = "agent") -> list[dict]:
    """执行全部 hard 检查，返回逐条结果（不抛异常，由调用方决定 blocked）。"""
    results = []
    for cid in check_ids:
        func = HARD_CHECKS[cid]
        passed, reason = func(ctx)
        results.append({"check": cid, "passed": bool(passed), "reason": reason})
        if not passed:
            audit.append(
                action="safety.block",
                target=cid,
                detail=f"reason={reason} skill={ctx.get('skill_id')} "
                       f"resource={ctx.get('resource_instance_id')} type={ctx.get('resource_type')}",
                result="fail",
                actor=actor,
            )
    return results


def first_failure(results: list[dict]) -> dict | None:
    return next((r for r in results if not r["passed"]), None)


def plan_sensitivity(*levels: str) -> str:
    """计划敏感级 = 参与卡片的最大级；空输入按 local_only（宁严不宽）。"""
    return max_sensitivity([normalize(x) for x in levels if x])
