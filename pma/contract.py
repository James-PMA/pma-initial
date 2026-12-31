"""输出契约（P3 §2.2 第 21 条、§2.3 第 30 条）。

两个要求，缺一不可：
1. 技能输出必须过自己声明的 schema，**不过就不交付**（不「先跑起来再说」）；
2. 契约带版本，**旧任务按旧版本校验** —— 技能升级到 v2 后，用 v1 装配的历史计划
   不能因为新契约更严就被判失败。

第 2 点的实现方式：契约**快照随计划一起存**（`plan.output_contract`），
校验时只认那份快照，不回头读技能卡的当前契约。这样「技能升级」与「历史计划」彻底解耦，
也不需要维护一张「技能某版本对应哪份 schema」的历史表 —— 那张表一定会漏。

支持的 schema 子集（够用且可断言，不引入 jsonschema 依赖）：
  type / required / properties / additionalProperties / items /
  enum / minLength / maxLength / minimum / maximum
"""
from __future__ import annotations


class ContractError(ValueError):
    """输出不符合契约。带 version，便于区分「老计划配老契约」与「实现真的错了」。"""

    def __init__(self, version: str, errors: list[str]):
        super().__init__(f"输出不符合契约 {version}：{errors[:3]}")
        self.version = version
        self.errors = errors


_TYPE_MAP = {
    "object": dict,
    "array": list,
    "string": str,
    "boolean": bool,
}


def _type_ok(value, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True   # 未知 type 不擅自判定失败，交由 schema 侧的严格校验拦截


def validate_value(value, schema: dict, path: str = "$") -> list[str]:
    if not isinstance(schema, dict):
        return [f"{path}: schema 不是对象"]

    errors: list[str] = []
    expected = schema.get("type")
    if expected and not _type_ok(value, expected):
        return [f"{path}: 期望 {expected}，收到 {type(value).__name__}"]

    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: 取值不在 {schema['enum']} 中")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(f"{path}: 长度 {len(value)} < minLength {schema['minLength']}")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(f"{path}: 长度 {len(value)} > maxLength {schema['maxLength']}")

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(f"{path}: {value} < minimum {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(f"{path}: {value} > maximum {schema['maximum']}")

    if isinstance(value, dict):
        for key in schema.get("required", []) or []:
            if key not in value:
                errors.append(f"{path}: 缺少必填字段 {key}")
        props = schema.get("properties") or {}
        for key, sub in props.items():
            if key in value:
                errors.extend(validate_value(value[key], sub, f"{path}.{key}"))
        if schema.get("additionalProperties") is False:
            extra = sorted(set(value) - set(props))
            if extra:
                errors.append(f"{path}: 出现未声明字段 {extra}")

    if isinstance(value, list) and "items" in schema:
        for idx, item in enumerate(value):
            errors.extend(validate_value(item, schema["items"], f"{path}[{idx}]"))

    return errors


def validate_contract(contract: object, payload: object) -> list[str]:
    """按契约校验输出，返回错误列表（空 = 通过）。契约自身结构不对也算失败。"""
    if not isinstance(contract, dict):
        return ["契约不是对象"]
    version = contract.get("version")
    schema = contract.get("schema")
    if not isinstance(version, str) or not version.strip():
        return ["契约缺少 version"]
    if not isinstance(schema, dict) or not schema:
        return [f"契约 {version} 缺少 schema"]
    return validate_value(payload, schema)


def assert_contract(contract: object, payload: object) -> str:
    """校验并在失败时抛 ContractError；成功返回契约版本号。"""
    version = (contract or {}).get("version") if isinstance(contract, dict) else None
    errors = validate_contract(contract, payload)
    if errors:
        raise ContractError(version or "<unknown>", errors)
    return version
