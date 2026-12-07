"""受限 JSON Schema 校验器（自己实现，零依赖）。

为什么要自己写：工具契约是这个平台的核心边界，Schema 的接受面必须是被
显式枚举的。直接引入完整实现会同时引入一堆本平台根本不执行的语义
（$ref、if/then、dependentSchemas），反而让「发布时到底校验了什么」变得
不可解释。这里只支持一个**明确子集**，并在发布时对未知关键字直接报错，
避免拼错关键字后静默失效 —— 契约平台的静默失效比拒绝更危险。
"""

from __future__ import annotations

import math
import re
from typing import Any

SUPPORTED_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}

KNOWN_KEYWORDS = {
    "type", "properties", "required", "additionalProperties", "items",
    "minItems", "maxItems", "uniqueItems", "enum", "const",
    "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
    "minLength", "maxLength", "pattern", "format",
    "minProperties", "maxProperties",
    "anyOf", "oneOf", "allOf",
    "title", "description", "default", "examples", "deprecated",
}

FORMATS = {
    "date": re.compile(r"^\d{4}-\d{2}-\d{2}$"),
    "date-time": re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}"),
    "uuid": re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"),
    "email": re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$"),
    "uri": re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://\S+$"),
}


class SchemaError(ValueError):
    pass


def check_schema(schema: Any, path: str = "$") -> None:
    """发布期校验：Schema 自身必须是合法且只使用受支持的关键字。"""
    if not isinstance(schema, dict):
        raise SchemaError(f"{path}: Schema 必须是对象")
    unknown = set(schema) - KNOWN_KEYWORDS
    if unknown:
        raise SchemaError(f"{path}: 不支持的关键字 {sorted(unknown)}")
    declared = schema.get("type")
    if declared is not None:
        types = declared if isinstance(declared, list) else [declared]
        if not types:
            raise SchemaError(f"{path}.type: 不能为空")
        for t in types:
            if t not in SUPPORTED_TYPES:
                raise SchemaError(f"{path}.type: 未知类型 {t!r}")
    for key in ("required",):
        if key in schema:
            val = schema[key]
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise SchemaError(f"{path}.required: 必须是字符串数组")
    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict):
            raise SchemaError(f"{path}.properties: 必须是对象")
        for name, sub in props.items():
            check_schema(sub, f"{path}.properties.{name}")
    if "items" in schema:
        check_schema(schema["items"], f"{path}.items")
    if "additionalProperties" in schema and isinstance(schema["additionalProperties"], dict):
        check_schema(schema["additionalProperties"], f"{path}.additionalProperties")
    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            subs = schema[key]
            if not isinstance(subs, list) or not subs:
                raise SchemaError(f"{path}.{key}: 必须是非空数组")
            for i, sub in enumerate(subs):
                check_schema(sub, f"{path}.{key}[{i}]")
    if "pattern" in schema:
        try:
            re.compile(schema["pattern"])
        except re.error as exc:
            raise SchemaError(f"{path}.pattern: 非法正则 {exc}") from exc
    if "format" in schema and schema["format"] not in FORMATS:
        raise SchemaError(f"{path}.format: 不支持的格式 {schema['format']!r}")
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        raise SchemaError(f"{path}.enum: 必须是非空数组")


def _type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return "unknown"


def _matches_type(value: Any, declared: str) -> bool:
    actual = _type_of(value)
    if declared == "number":
        return actual in {"number", "integer"}
    return actual == declared


def validate(instance: Any, schema: Any, path: str = "$") -> list[str]:
    """返回人类可读的错误列表；空列表表示通过。"""
    if not isinstance(schema, dict):
        # 发布期已经拦下，这里只防御性处理
        return [f"{path}: Schema 非法"]

    errors: list[str] = []

    if "type" in schema:
        types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_matches_type(instance, t) for t in types):
            errors.append(f"{path}: 期望类型 {'|'.join(types)}，实际 {_type_of(instance)}")
            return errors  # 类型不符时后续断言没有意义

    if "const" in schema and instance != schema["const"]:
        errors.append(f"{path}: 必须等于 {schema['const']!r}")
    if "enum" in schema and instance not in schema["enum"]:
        errors.append(f"{path}: 必须是 {schema['enum']!r} 之一")

    if _type_of(instance) in {"integer", "number"}:
        errors.extend(_validate_number(instance, schema, path))
    elif isinstance(instance, str):
        errors.extend(_validate_string(instance, schema, path))
    elif isinstance(instance, list):
        errors.extend(_validate_array(instance, schema, path))
    elif isinstance(instance, dict):
        errors.extend(_validate_object(instance, schema, path))

    for key in ("allOf",):
        for sub in schema.get(key, []) or []:
            errors.extend(validate(instance, sub, path))
    if "anyOf" in schema:
        if not any(not validate(instance, sub, path) for sub in schema["anyOf"]):
            errors.append(f"{path}: 不满足 anyOf 中的任何分支")
    if "oneOf" in schema:
        hits = sum(1 for sub in schema["oneOf"] if not validate(instance, sub, path))
        if hits != 1:
            errors.append(f"{path}: oneOf 需要恰好命中 1 个分支，实际 {hits}")

    return errors


def _validate_number(value: Any, schema: dict, path: str) -> list[str]:
    errors: list[str] = []
    if "minimum" in schema and value < schema["minimum"]:
        errors.append(f"{path}: 不得小于 {schema['minimum']}")
    if "maximum" in schema and value > schema["maximum"]:
        errors.append(f"{path}: 不得大于 {schema['maximum']}")
    if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
        errors.append(f"{path}: 必须大于 {schema['exclusiveMinimum']}")
    if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
        errors.append(f"{path}: 必须小于 {schema['exclusiveMaximum']}")
    if "multipleOf" in schema:
        step = schema["multipleOf"]
        if step and not math.isclose(value / step, round(value / step), abs_tol=1e-9):
            errors.append(f"{path}: 必须是 {step} 的整数倍")
    return errors


def _validate_string(value: str, schema: dict, path: str) -> list[str]:
    errors: list[str] = []
    if "minLength" in schema and len(value) < schema["minLength"]:
        errors.append(f"{path}: 长度不得小于 {schema['minLength']}")
    if "maxLength" in schema and len(value) > schema["maxLength"]:
        errors.append(f"{path}: 长度不得大于 {schema['maxLength']}")
    if "pattern" in schema and not re.search(schema["pattern"], value):
        errors.append(f"{path}: 不匹配正则 {schema['pattern']}")
    fmt = schema.get("format")
    if fmt and fmt in FORMATS and not FORMATS[fmt].search(value):
        errors.append(f"{path}: 不是合法的 {fmt}")
    return errors


def _validate_array(value: list, schema: dict, path: str) -> list[str]:
    errors: list[str] = []
    if "minItems" in schema and len(value) < schema["minItems"]:
        errors.append(f"{path}: 元素数不得少于 {schema['minItems']}")
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        errors.append(f"{path}: 元素数不得多于 {schema['maxItems']}")
    if schema.get("uniqueItems"):
        seen = []
        for item in value:
            if item in seen:
                errors.append(f"{path}: 元素必须唯一")
                break
            seen.append(item)
    if "items" in schema:
        for i, item in enumerate(value):
            errors.extend(validate(item, schema["items"], f"{path}[{i}]"))
    return errors


def _validate_object(value: dict, schema: dict, path: str) -> list[str]:
    errors: list[str] = []
    props = schema.get("properties") or {}
    for name in schema.get("required") or []:
        if name not in value:
            errors.append(f"{path}.{name}: 必填字段缺失")
    if "minProperties" in schema and len(value) < schema["minProperties"]:
        errors.append(f"{path}: 字段数不得少于 {schema['minProperties']}")
    if "maxProperties" in schema and len(value) > schema["maxProperties"]:
        errors.append(f"{path}: 字段数不得多于 {schema['maxProperties']}")
    additional = schema.get("additionalProperties", True)
    for name, item in value.items():
        if name in props:
            errors.extend(validate(item, props[name], f"{path}.{name}"))
        elif additional is False:
            errors.append(f"{path}.{name}: 不允许的额外字段")
        elif isinstance(additional, dict):
            errors.extend(validate(item, additional, f"{path}.{name}"))
    return errors
