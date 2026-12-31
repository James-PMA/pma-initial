"""装配器（P3 §2.3）。

把「要做什么」（任务或意图）变成一份可执行、可锁定、可复现的计划：
    capability → skill → resource_type → resource_instance → safety

三条硬约束，都能被单测钉住：
1. **计划是纯数据**：不含时间戳、不含随机 id，`hash = sha256(canonical_json(plan))`
   才能做到「同输入 20 次一致率 100%」。资源状态进了计划（`observed_state`），
   所以资源状态变化会改变 hash —— 这是要的，不是缺陷，变化原因因此可查。
2. **不许自选工具**：工具只能来自 `skill.tools.primary|fallback`；不可用就 blocked，
   绝不「临时用个差不多的」。
3. **不许静默降级**：技能不支持该资源类型、资源权限不够、硬安全规则不过 ——
   一律返回失败并给 reason，不退回上一个候选继续跑（那不是韧性，那是掩盖）。

计划一旦 `locked=1` 就不再改：要改只能出新计划（新 hash），旧计划留作证据。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from . import audit
from .config import CONFIG
from .contract import validate_contract
from .objects import canonical_json, list_objects, load_object
from .safety import check_ids_of, first_failure, run_checks
from .sensitivity import LOCAL_ONLY, max_sensitivity, normalize

class AssemblyError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


# 装配器自身必须执行的不变量（不由卡片声明决定）。
# 安全卡可以在这个集合之外追加规则，但删不掉这里的任何一条。
BUILTIN_CHECKS = (
    "local_only_blocks_cloud",
    "tool_whitelisted",
    "resource_available",
    "permission_granted",
    "role_boundary_respected",
    "typed_interfaces_only",
)


def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _score_capability(text: str, capabilities: list[str]) -> int:
    """能力命中数：能力名整体出现在文本里算命中（中文短语匹配，不做分词）。"""
    return sum(1 for cap in capabilities if cap and cap in text)


def _compatible(skill: dict, role_types: list[str]) -> bool:
    """技能可服务的资源类型是否落在角色允许的资源类型里。"""
    applies = skill["content"].get("applies_to") or []
    return not role_types or bool(set(applies) & set(role_types))


def _trigger_hit(skill: dict, text: str) -> bool:
    trigger = (skill["content"].get("trigger") or "").strip()
    return bool(trigger) and trigger in text


def plan_hash(plan: dict) -> str:
    return hashlib.sha256(canonical_json(plan).encode("utf-8")).hexdigest()


def plan_id_for(hash_hex: str) -> str:
    return "ap_" + hash_hex[:20]


# ------------------------------------------------------------------ 选择步骤


def _select_role(roles: list[dict], skills: list[dict], text: str) -> tuple[dict | None, list[dict]]:
    """角色选择：用「能力名命中 / 默认技能触发 / 可服务技能触发」三类证据打分。

    为什么能力名之外还要看技能触发：能力名是抽象标识（"报表生成"），
    用户说的是具体事项（"生成周报"）。只看能力名，装配器会对绝大多数真实说法
    报 no_capability_match —— 那是把「词表没覆盖」伪装成「没有这个能力」。
    """
    skills_by_id = {s["id"]: s for s in skills}
    scored = []
    for role in roles:
        caps = role["content"].get("capabilities") or []
        role_types = role["content"].get("resource_types") or []
        cap_hits = _score_capability(text, caps)
        default_hits = sum(1 for sid in (role["content"].get("default_skills") or [])
                           if sid in skills_by_id and _trigger_hit(skills_by_id[sid], text))
        compat_hits = sum(1 for s in skills if _compatible(s, role_types) and _trigger_hit(s, text))
        score = 3 * cap_hits + 2 * default_hits + compat_hits
        scored.append({"role": role, "score": score})
    scored.sort(key=lambda x: (-x["score"], x["role"]["id"]))
    best = scored[0] if scored else None
    return (best["role"] if best and best["score"] > 0 else None), scored


def _select_skill(skills: list[dict], role: dict, text: str, skill_id: str | None):
    """技能选择：只认角色声明的 default_skills 与文本命中 trigger 的技能。

    capability → skill 这条边没有独立字段，只能用 `role.default_skills`（显式声明）
    加 `skill.trigger`（文本证据）来表达。凭空按名字相似度挑技能，等于装配器自己发明映射。
    """
    role_types = role["content"].get("resource_types") or []
    defaults = list(role["content"].get("default_skills") or [])
    candidates = [s for s in skills if _compatible(s, role_types)]

    if skill_id:
        chosen = next((s for s in candidates if s["id"] == skill_id), None)
        if chosen is None:
            known = next((s for s in skills if s["id"] == skill_id), None)
            if known is None:
                raise AssemblyError("skill_not_found", f"技能 {skill_id} 不存在")
            raise AssemblyError(
                "skill_resource_mismatch",
                f"技能 {skill_id} 的 applies_to={known['content'].get('applies_to')} "
                f"与角色 {role['id']} 的资源类型 {role_types} 无交集",
            )
        return chosen, candidates

    def rank(s: dict) -> tuple:
        return (
            0 if _trigger_hit(s, text) else 1,        # 文本点名的技能优先
            0 if s["id"] in defaults else 1,          # 其次看角色声明的默认技能
            s["id"],
        )

    picked = sorted(candidates, key=rank)
    if not picked:
        return None, candidates
    best = picked[0]
    # 既不是默认技能、trigger 也没命中 —— 那不是「选了」，那是「碰上一个」。
    if best["id"] not in defaults and not _trigger_hit(best, text):
        return None, candidates
    return best, candidates


def _pick_resource_type(skill: dict, role: dict, instances: list[dict],
                        instance_id: str | None) -> tuple[str, dict | None]:
    applies = skill["content"].get("applies_to") or []
    role_types = role["content"].get("resource_types") or []

    if instance_id:
        inst = next((i for i in instances if i["id"] == instance_id), None)
        if inst is None:
            raise AssemblyError("resource_not_found", f"资源实例 {instance_id} 不存在")
        rtype = inst["content"].get("resource_type")
        if rtype not in applies:
            # §2.3 第 29 条：不匹配就报错，不静默换一个能跑的资源。
            raise AssemblyError(
                "skill_resource_mismatch",
                f"技能 {skill['id']} 的 applies_to={applies} 不支持资源类型 {rtype!r}",
            )
        return rtype, inst

    ordered = [t for t in role_types if t in applies] or list(applies)
    if not ordered:
        raise AssemblyError("skill_resource_mismatch",
                            f"技能 {skill['id']} 没有可用的资源类型（applies_to 为空）")
    return ordered[0], None


def _pick_instance(instances: list[dict], rtype: str, instance_id: str | None,
                   *, actor: str) -> dict | None:
    if instance_id:
        return next(i for i in instances if i["id"] == instance_id)
    same_type = [i for i in instances if i["content"].get("resource_type") == rtype]
    avail = [i for i in same_type if i["content"].get("status") == "available"]
    if avail:
        return sorted(avail, key=lambda x: x["id"])[0]
    if same_type:
        audit.append(action="assembly.block", target=rtype,
                     detail=f"资源类型 {rtype} 无 available 实例，"
                            f"状态={[i['content'].get('status') for i in same_type]}",
                     result="fail", actor=actor)
    return None


def _collect_safety_with_conn(conn, safety_cards, role, rtype, rtype_card, instance) -> list[dict]:
    """收齐适用的安全卡：scope 命中角色/资源类型，或被资源显式引用。"""
    wanted = set(role["content"].get("safety_scope") or [])
    wanted |= set(role["content"].get("capabilities") or [])
    wanted.add(rtype)
    refs = set((rtype_card or {}).get("content", {}).get("safety_refs") or [])
    refs |= set(instance["content"].get("safety_refs") or [])

    picked: dict[str, dict] = {}
    for card in safety_cards:
        if set(card["content"].get("scope") or []) & wanted or card["id"] in refs:
            picked[card["id"]] = card
    for cid in sorted(refs):
        if cid in picked:
            continue
        extra = load_object(conn, cid)
        if extra is not None and extra["kind"] == "safety":
            picked[cid] = extra
    return [picked[k] for k in sorted(picked)]


# ------------------------------------------------------------------ 主流程


def _scope_of(conn, *, task_id, intent, embedder) -> dict:
    """解析装配范围：拿到文本、敏感级、来源卡片。"""
    from .tasks import load_task

    if task_id:
        task = load_task(conn, task_id)
        card = conn.execute(
            "SELECT id, title, summary, sensitivity FROM cards WHERE id = ?", (task["card_id"],)
        ).fetchone()
        text = " ".join(x for x in ((card["title"] if card else ""), (card["summary"] if card else ""),
                                    task.get("title") or "") if x)
        levels = [task.get("sensitivity"), card["sensitivity"] if card else None]
        return {"task_id": task_id, "text": text, "levels": levels,
                "cards": [task["card_id"]] if card else []}

    if not intent or not str(intent).strip():
        raise AssemblyError("missing_input", "需要 task_id 或 intent 之一")

    text = str(intent).strip()
    levels: list[str | None] = []
    cards: list[str] = []
    if embedder is not None:
        from .search import search

        res = search(conn, embedder, {"query": text, "top_k": 5}, actor="agent",
                     exposure="local")
        for hit in res.get("results") or []:
            levels.append(hit.get("sensitivity"))
            cards.append(hit.get("card_id") or hit.get("id"))
    return {"task_id": None, "text": text, "levels": levels, "cards": [c for c in cards if c]}


def assemble(
    conn,
    *,
    task_id: str | None = None,
    intent: str | None = None,
    skill_id: str | None = None,
    resource_instance_id: str | None = None,
    embedder=None,
    exposure: str = "local",
    lock: bool = False,
    actor: str = "agent",
) -> dict:
    try:
        scope = _scope_of(conn, task_id=task_id, intent=intent, embedder=embedder)
    except AssemblyError as exc:
        return _error(code=exc.code, message=exc.message,
                      scope={"task_id": task_id}, actor=actor)
    text = scope["text"]

    roles = list_objects(conn, "role")
    skills = list_objects(conn, "skill")
    instances = list_objects(conn, "resource_instance")
    rtypes = list_objects(conn, "resource_type")
    safety_cards = list_objects(conn, "safety")

    role, _role_scores = _select_role(roles, skills, text)
    if role is None:
        return _blocked(reason="no_capability_match",
                        hint=f"没有角色的 capabilities 命中任务文本；已有角色 "
                             f"{[r['id'] for r in roles]}",
                        scope=scope, actor=actor, exposure=exposure)

    try:
        skill, _cands = _select_skill(skills, role, text, skill_id)
        if skill is None:
            return _blocked(reason="no_skill_for_capability",
                            hint=f"角色 {role['id']} 的能力 {role['content']['capabilities']} "
                                 f"没有匹配技能",
                            scope=scope, actor=actor, exposure=exposure)
        rtype, fixed_instance = _pick_resource_type(skill, role, instances, resource_instance_id)
        instance = fixed_instance or _pick_instance(instances, rtype, resource_instance_id,
                                                    actor=actor)
    except AssemblyError as exc:
        return _error(code=exc.code, message=exc.message, scope=scope, actor=actor)

    if instance is None:
        return _blocked(reason="no_available_resource_instance",
                        hint=f"资源类型 {rtype} 没有 available 的实例",
                        scope=scope, actor=actor, exposure=exposure)

    rtype_card = next((r for r in rtypes if r["title"] == rtype), None)
    if rtype_card is None:
        return _error(code="unknown_resource_type",
                      message=f"缺少资源类型卡 {rtype!r}（请先建 resource_type 卡）",
                      scope=scope, actor=actor)

    safety_cards_used = _collect_safety_with_conn(conn, safety_cards, role, rtype,
                                                  rtype_card, instance)
    safety_ids = [s["id"] for s in safety_cards_used]

    levels = [normalize(x) for x in scope["levels"] if x]
    levels += [role["sensitivity"], skill["sensitivity"], rtype_card["sensitivity"],
               instance["sensitivity"]] + [s["sensitivity"] for s in safety_cards_used]
    sensitivity_max = max_sensitivity(levels) if levels else LOCAL_ONLY

    requires_cloud = bool(skill["content"].get("requires_cloud"))
    tools = skill["content"].get("tools") or {}
    allowed_tools = [tools.get("primary")] + list(tools.get("fallback") or [])
    chosen_tool = tools.get("primary")

    ctx = {
        "sensitivity_max": sensitivity_max,
        "requires_cloud": requires_cloud,
        "tool": chosen_tool,
        "allowed_tools": allowed_tools,
        "forbidden_tools": tools.get("forbidden") or [],
        "resource_status": instance["content"].get("status"),
        "required_permissions": role["content"].get("capabilities") or [],
        "resource_permissions": instance["content"].get("permissions") or [],
        "role_boundaries": role["content"].get("boundaries") or [],
        "resource_type": rtype,
        "required_interfaces": rtype_card["content"].get("interfaces") or [],
        "resource_interfaces": instance["content"].get("interfaces") or [],
        "skill_id": skill["id"],
        "resource_instance_id": instance["id"],
    }

    # 敏感级 × requires_cloud 先判：这是本卡最重要的一条边界，
    # 其余检查即使都通过也不该放行，所以放在最前面、固定 reason。
    if requires_cloud and sensitivity_max == LOCAL_ONLY:
        audit.append(action="assembly.block", target=skill["id"],
                     detail=f"reason=local_only_requires_cloud_skill sensitivity_max={sensitivity_max}",
                     result="fail", actor=actor, card_id=skill["id"])
        return _blocked(reason="local_only_requires_cloud_skill",
                        hint="任务含 local_only 卡片，而技能要求走云；"
                             "请改用本地技能或先把相关卡片标为 api_ok",
                        scope=scope, actor=actor, exposure=exposure)

    try:
        declared = check_ids_of(safety_cards_used)
    except Exception as exc:   # SafetyConfigError
        return _error(code="safety_config_error", message=str(exc), scope=scope, actor=actor)

    # 装配器自身的不变量先跑，安全卡只能**加**规则、不能减。
    # 否则「这张场景没有 hard 安全卡」就等于「这套约束全都不存在」，
    # 权限与资源可用性会随配置缺失一起消失。
    check_ids = list(BUILTIN_CHECKS) + [c for c in declared if c not in BUILTIN_CHECKS]
    check_results = run_checks(check_ids, ctx, actor=actor)
    failure = first_failure(check_results)
    if failure:
        return _blocked(reason=failure["reason"] or failure["check"],
                        hint=f"硬安全规则 {failure['check']} 未通过",
                        scope=scope, actor=actor, exposure=exposure,
                        extra_checks=check_results)

    plan = {
        "schema_version": "p3.0",
        "task_id": scope["task_id"],
        "intent": None if scope["task_id"] else text,
        "role_id": role["id"],
        "skill_ids": [skill["id"]],
        "resource_instance_ids": [instance["id"]],
        "safety_ids": safety_ids,
        "tool_chain": [{"step": 1, "tool": chosen_tool, "skill_id": skill["id"]}],
        "fallback_tools": list(tools.get("fallback") or []),
        "output_schema_version": skill["content"]["output_schema"]["version"],
        # 契约快照随计划走：技能日后升级到 v2，这份 v1 计划仍按 v1 校验（§2.2 第 21 条）
        "output_contract": skill["content"]["output_schema"],
        "sensitivity_max": sensitivity_max,
        "requires_cloud": requires_cloud,
        "checks": check_results,
        "observed_state": {instance["id"]: instance["content"].get("status")},
        "resources": [{
            "id": instance["id"],
            "type": rtype,
            "status": instance["content"].get("status"),
            "sensitivity": instance["sensitivity"],
            "params": instance["content"].get("params") or {},
        }],
        "config_version": CONFIG.config_version,
    }

    hash_hex = plan_hash(plan)
    pid = plan_id_for(hash_hex)
    existing = conn.execute("SELECT * FROM assembly_plans WHERE id = ?", (pid,)).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO assembly_plans(id, task_id, plan_json, status, locked, hash, created_at, locked_at)"
            " VALUES (?,?,?,?,0,?,?,NULL)",
            (pid, scope["task_id"], json.dumps(plan, ensure_ascii=False, sort_keys=True),
             "ready", hash_hex, _now()),
        )
        conn.commit()
    locked = int(existing["locked"]) if existing is not None else 0
    if lock and not locked:
        conn.execute("UPDATE assembly_plans SET locked = 1, locked_at = ? WHERE id = ?",
                     (_now(), pid))
        conn.commit()
        locked = 1

    audit.append(
        action="assembly.plan",
        target=pid,
        detail=(f"status=ready hash={hash_hex[:16]} task={scope['task_id'] or '-'} "
                f"role={role['id']} skill={skill['id']} rt={rtype} ri={instance['id']} "
                f"tool={chosen_tool} sensitivity_max={sensitivity_max} "
                f"requires_cloud={requires_cloud} checks={len(check_results)} locked={locked} "
                f"exposure={exposure}"),
        actor=actor,
    )
    return _respond(status="ready", plan=plan, plan_id=pid, hash_hex=hash_hex,
                    locked=locked, exposure=exposure, reason=None, hint=None)


def _respond(*, status, plan, plan_id, hash_hex, locked, exposure, reason, hint,
             checks=None) -> dict:
    filtered = 0
    plan_out = None
    if plan:
        # 拷一份再裁剪：直接改 `plan` 会让返回的计划算不出响应里那个 hash
        # （hash 是对完整计划算的），响应与 hash 不一致比少给字段更糟。
        plan_out = json.loads(json.dumps(plan, ensure_ascii=False))
        if exposure == "cloud":
            for res in plan_out.get("resources") or []:
                if res.get("sensitivity") == LOCAL_ONLY and res.get("params"):
                    res["params"] = {}
                    filtered += 1
    return {
        "status": status,
        "plan_id": plan_id,
        "hash": hash_hex,
        "locked": locked,
        "exposure": exposure,
        "filtered_local_only": filtered,
        "reason": reason,
        "hint": hint,
        "plan": plan_out,
        "checks": checks if checks is not None else (plan or {}).get("checks", []),
    }


def _blocked(*, reason, hint, scope, actor, exposure, extra_checks=None) -> dict:
    audit.append(action="assembly.plan", target=scope["task_id"] or "-",
                 detail=f"status=blocked reason={reason} exposure={exposure}", result="fail",
                 actor=actor)
    return _respond(status="blocked", plan=None, plan_id=None, hash_hex=None, locked=0,
                    exposure=exposure, reason=reason, hint=hint,
                    checks=extra_checks or [])


def _error(*, code, message, scope, actor) -> dict:
    audit.append(action="assembly.plan", target=scope["task_id"] or "-",
                 detail=f"status=error code={code} msg={message[:120]}", result="fail", actor=actor)
    return {"status": "error", "code": code, "reason": code, "hint": message,
            "plan": None, "plan_id": None, "hash": None, "locked": 0,
            "exposure": None, "filtered_local_only": 0, "checks": []}


# ------------------------------------------------------------------ 锁定与读取


def load_plan(conn, plan_id: str) -> dict | None:
    row = conn.execute("SELECT * FROM assembly_plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "task_id": row["task_id"],
        "plan": json.loads(row["plan_json"]),
        "status": row["status"],
        "locked": bool(row["locked"]),
        "hash": row["hash"],
        "created_at": row["created_at"],
        "locked_at": row["locked_at"],
    }


def lock_plan(conn, plan_id: str, *, actor: str = "agent") -> dict:
    row = conn.execute("SELECT * FROM assembly_plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        raise LookupError(plan_id)
    if row["locked"]:
        return load_plan(conn, plan_id)
    conn.execute("UPDATE assembly_plans SET locked = 1, locked_at = ? WHERE id = ?",
                 (_now(), plan_id))
    conn.commit()
    audit.append(action="assembly.lock", target=plan_id,
                 detail=f"hash={row['hash'][:16]}", actor=actor)
    return load_plan(conn, plan_id)


def verify_plan_output(conn, plan_id: str, output: object) -> dict:
    """用计划里存的那份契约快照校验输出（不读技能卡的当前契约）。"""
    rec = load_plan(conn, plan_id)
    if rec is None:
        raise LookupError(plan_id)
    contract = rec["plan"].get("output_contract") or {}
    errors = validate_contract(contract, output)
    version = contract.get("version")
    audit.append(
        action="assembly.verify",
        target=plan_id,
        detail=f"contract_version={version} ok={not errors} errors={len(errors)}",
        result="ok" if not errors else "fail",
        actor="agent",
    )
    return {"ok": not errors, "version": version, "errors": errors, "plan_id": plan_id}
