"""构造测试用工具契约的小工具。"""

from __future__ import annotations

from typing import Any


def tool_spec(base: str, **over: Any) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "description": "测试工具：回显请求体",
        "side_effect": "read",
        "cost": 1,
        "max_attempts": 1,
        "scopes": [],
        "connector": {
            "type": "http",
            "method": "POST",
            "url": f"{base}/reports/echo",
            "timeout_ms": 1000,
            "body": {"value": "{{input.value}}"},
            "response_map": {"echo": "body.echo"},
        },
        "input_schema": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
            "additionalProperties": False,
        },
        "output_schema": {
            "type": "object",
            "properties": {"echo": {"type": "object"}},
            "required": ["echo"],
        },
    }
    connector_over = over.pop("connector", {})
    schema_over = over.pop("input_schema", {})
    spec.update(over)
    spec["connector"] = {**spec["connector"], **connector_over}
    spec["input_schema"] = {**spec["input_schema"], **schema_over}
    return spec
