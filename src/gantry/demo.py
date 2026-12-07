"""演示数据：一套「电商客服 / 履约」工具集与三类主体。

选题理由：agent 工具平台的真实风险不在「能不能调通」，而在
「agent 能不能自己退款」「谁能批准删除订单」「调用失败会不会重复扣款」。
这套演示把这三件事都摆出来：

- ``billing.refund``：破坏性资金出口，策略直接拒绝非财务主体（不给审批机会）；
- ``orders.purge``：破坏性数据操作，走人工审批，申请人不能自批；
- ``payments.charge``：写操作 + 幂等键，重试不会重复扣款。
"""

from __future__ import annotations

import os
import time
from typing import Any

from .config import Settings
from .policy import PolicyEngine
from .registry import Registry
from .security import KeyStore
from .store import Store

TOOLS: list[dict[str, Any]] = [
    {
        "name": "orders.lookup", "title": "查询订单", "category": "订单",
        "description": "按订单号读取订单详情（状态、金额、SKU、仓库）。只读，可安全重试。",
        "spec": {
            "description": "按订单号读取订单详情，返回订单状态、金额与履约仓库。",
            "side_effect": "read", "cost": 1, "max_attempts": 3,
            "scopes": ["orders:read"],
            "connector": {
                "type": "http", "method": "GET",
                "url": "/orders/{{input.order_id}}",
                "timeout_ms": 1500,
                "response_map": {"order": "body.order", "server_time": "body.server_time"},
            },
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string", "pattern": "^O-[0-9]{4}$"}},
                "required": ["order_id"], "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "order": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"}, "status": {"type": "string"},
                            "amount": {"type": "integer", "minimum": 0},
                            "currency": {"type": "string"},
                            "sku": {"type": "string"},
                            "quantity": {"type": "integer", "minimum": 1},
                        },
                        "required": ["id", "status", "amount"],
                    },
                    "server_time": {"type": "number"},
                },
                "required": ["order"],
            },
            "tags": ["订单", "只读"],
        },
    },
    {
        "name": "inventory.check", "title": "查询库存", "category": "库存",
        "description": "查询某个 SKU 的可售库存。只读，可安全重试。",
        "spec": {
            "description": "查询 SKU 可售库存；返回 available 为可用件数。",
            "side_effect": "read", "cost": 1, "max_attempts": 3,
            "scopes": ["inventory:read"],
            "connector": {
                "type": "http", "method": "GET", "url": "/inventory/{{input.sku}}",
                "timeout_ms": 1500,
                "response_map": {"sku": "body.sku", "available": "body.available"},
            },
            "input_schema": {
                "type": "object",
                "properties": {"sku": {"type": "string", "minLength": 3}},
                "required": ["sku"], "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {"sku": {"type": "string"},
                               "available": {"type": "integer", "minimum": 0}},
                "required": ["sku", "available"],
            },
            "tags": ["库存", "只读"],
        },
    },
    {
        "name": "orders.reserve", "title": "预占库存", "category": "订单",
        "description": "为订单预占库存并生成预占单。写操作，不支持自动重试。",
        "spec": {
            "description": "为指定订单预占库存；quantity 省略时按订单原始数量预占。",
            "side_effect": "write", "cost": 3, "max_attempts": 1, "retry_safe": False,
            "scopes": ["orders:write"],
            "connector": {
                "type": "http", "method": "POST",
                "url": "/orders/{{input.order_id}}/reserve",
                "timeout_ms": 2500,
                "body": {"quantity": "{{input.quantity?}}", "sku": "{{input.sku?}}",
                         "warehouse": "{{input.warehouse?}}"},
                "response_map": {"reservation_id": "body.reservation_id",
                                 "status": "body.status"},
            },
            "input_schema": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "pattern": "^O-[0-9]{4}$"},
                    "quantity": {"type": "integer", "minimum": 1, "maximum": 20},
                    "sku": {"type": "string"},
                    "warehouse": {"type": "string"},
                },
                "required": ["order_id"], "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {"reservation_id": {"type": "string"},
                               "status": {"type": "string"}},
                "required": ["reservation_id", "status"],
            },
            "tags": ["订单", "写"],
        },
    },
    {
        "name": "payments.charge", "title": "发起扣款", "category": "支付",
        "description": "对订单发起扣款。金额单位为分。写操作，必须带幂等键。",
        "spec": {
            "description": "对订单发起扣款，amount 单位为分；支持幂等键避免重复扣款。",
            "side_effect": "write", "cost": 5, "max_attempts": 1, "retry_safe": False,
            "scopes": ["payments:charge"],
            "connector": {
                "type": "http", "method": "POST", "url": "/payments/charge",
                "timeout_ms": 3000,
                "body": {"order_id": "{{input.order_id}}", "amount": "{{input.amount}}",
                         "currency": "{{input.currency?}}"},
                "response_map": {"payment_id": "body.payment_id",
                                 "status": "body.status", "amount": "body.amount"},
            },
            "input_schema": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string", "pattern": "^O-[0-9]{4}$"},
                    "amount": {"type": "integer", "minimum": 1, "maximum": 500000},
                    "currency": {"type": "string", "enum": ["CNY", "USD"]},
                },
                "required": ["order_id", "amount"], "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {"payment_id": {"type": "string"},
                               "status": {"type": "string"},
                               "amount": {"type": "integer", "minimum": 1}},
                "required": ["payment_id", "status", "amount"],
            },
            "tags": ["支付", "写", "资金"],
        },
    },
    {
        "name": "billing.refund", "title": "发起退款", "category": "支付",
        "description": "对已支付订单退款。破坏性资金操作，仅财务主体可直接调用。",
        "spec": {
            "description": "对支付单发起退款；未持有 finance:refund 的主体会被策略直接拒绝。",
            "side_effect": "destructive", "cost": 8, "max_attempts": 1, "retry_safe": False,
            "scopes": ["billing:refund"],
            "connector": {
                "type": "http", "method": "POST", "url": "/billing/refund",
                "timeout_ms": 3000,
                "body": {"payment_id": "{{input.payment_id}}", "amount": "{{input.amount}}"},
                "response_map": {"refund_id": "body.refund_id", "status": "body.status"},
            },
            "input_schema": {
                "type": "object",
                "properties": {
                    "payment_id": {"type": "string", "pattern": "^PAY-[0-9]{5}$"},
                    "amount": {"type": "integer", "minimum": 1},
                },
                "required": ["payment_id"], "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {"refund_id": {"type": "string"},
                               "status": {"type": "string"}},
                "required": ["refund_id", "status"],
            },
            "tags": ["支付", "破坏性", "资金"],
        },
    },
    {
        "name": "notify.email", "title": "发送邮件通知", "category": "通知",
        "description": "给客户发送通知邮件。写操作，单次执行。",
        "spec": {
            "description": "发送一封客户通知邮件；需要收件人、主题与正文。",
            "side_effect": "write", "cost": 1, "max_attempts": 1, "retry_safe": False,
            "scopes": ["notify:send"],
            "connector": {
                "type": "http", "method": "POST", "url": "/notify/email",
                "timeout_ms": 2000,
                "body": {"to": "{{input.to}}", "subject": "{{input.subject}}",
                         "body": "{{input.body}}"},
                "response_map": {"message_id": "body.message_id", "queued": "body.queued"},
            },
            "input_schema": {
                "type": "object",
                "properties": {
                    "to": {"type": "string", "format": "email"},
                    "subject": {"type": "string", "maxLength": 120},
                    "body": {"type": "string", "maxLength": 2000},
                },
                "required": ["to", "subject"], "additionalProperties": False,
            },
            "tags": ["通知", "写"],
        },
    },
    {
        "name": "orders.purge", "title": "删除订单", "category": "订单",
        "description": "彻底删除订单数据。破坏性操作，需人工审批。",
        "spec": {
            "description": "删除订单及其关联数据；不可恢复，需要人工审批后才能执行。",
            "side_effect": "destructive", "cost": 2, "max_attempts": 1,
            "scopes": ["orders:purge"],
            "connector": {
                "type": "http", "method": "DELETE", "url": "/orders/{{input.order_id}}",
                "timeout_ms": 2000, "body_mode": "none",
                "response_map": {"purged": "body.purged"},
            },
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string", "pattern": "^O-[0-9]{4}$"}},
                "required": ["order_id"], "additionalProperties": False,
            },
            "output_schema": {
                "type": "object", "properties": {"purged": {"type": "string"}},
                "required": ["purged"],
            },
            "tags": ["订单", "破坏性", "需审批"],
        },
    },
    {
        "name": "reports.sales", "title": "销售报表", "category": "报表",
        "description": "拉取最近 N 天销售汇总。只读，可重试。",
        "spec": {
            "description": "拉取最近 days 天的销售汇总，返回每日明细与总计。",
            "side_effect": "read", "cost": 2, "max_attempts": 3,
            "scopes": ["reports:read"],
            "connector": {
                "type": "http", "method": "GET", "url": "/reports/sales",
                "query": {"days": "{{input.days}}"},
                "timeout_ms": 4000, "max_response_bytes": 524288,
                "response_map": {"days": "body.days", "total": "body.total",
                                 "rows": "body.rows"},
            },
            "input_schema": {
                "type": "object",
                "properties": {"days": {"type": "integer", "minimum": 1, "maximum": 90}},
                "required": ["days"], "additionalProperties": False,
            },
            "output_schema": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "minimum": 1},
                    "total": {"type": "object",
                              "properties": {"orders": {"type": "integer"},
                                             "amount": {"type": "integer"}},
                              "required": ["orders", "amount"]},
                    "rows": {"type": "array", "minItems": 1},
                },
                "required": ["days", "total", "rows"],
            },
            "tags": ["报表", "只读"],
        },
    },
]

SCOPES = {
    "agent": ["tools:read", "runs:read", "runs:invoke", "orders:read", "orders:write",
              "orders:purge", "inventory:read", "payments:charge", "billing:refund",
              "notify:send", "reports:read"],
    "builder": ["tools:read", "tools:write", "tools:publish", "runs:read", "policy:write",
                "audit:read", "metrics:read"],
    "operator": ["tools:read", "runs:read", "approvals:decide", "audit:read", "metrics:read"],
    "finance": ["tools:read", "runs:read", "runs:invoke", "billing:refund",
                "finance:refund", "approvals:decide", "payments:charge"],
    "admin": ["admin"],
}


def _base(settings: Settings) -> str:
    return settings.demo_base_url


def seed(store: Store, settings: Settings, registry: Registry, policy: PolicyEngine,
         keys: KeyStore, audit, with_example: bool = True,
         base_url: str | None = None) -> dict[str, Any]:
    base = (base_url or _base(settings)).rstrip("/")
    policy.seed_defaults("system")

    tokens: dict[str, str] = {}
    for name, scopes in SCOPES.items():
        existing = next((k for k in keys.list() if k["name"] == name and not k["revoked"]), None)
        if existing is not None:
            # 已有同名主体：不重建（重跑 seed 不应该把旧 token 弄失效）
            continue
        created = keys.create(name, scopes, kind="service" if name == "builder" else "user")
        tokens[name] = created["key"]

    created_tools = []
    for item in TOOLS:
        if registry.exists(item["name"]):
            continue
        spec = _with_base(item["spec"], base)
        registry.create(item["name"], item["title"], item["description"],
                        item["category"], "waterep9", spec, "seed")
        registry.publish(item["name"], 1, "seed", "初始版本")
        created_tools.append(item["name"])

    example = None
    if with_example and "agent" in tokens:
        agent = keys.lookup(tokens["agent"]) if tokens.get("agent") else None
        if agent is not None:
            example = _example_run(store, settings, registry, policy, audit, agent, base)

    return {"tokens": tokens, "tools": created_tools, "example_run": example}


def _with_base(spec: dict[str, Any], base: str) -> dict[str, Any]:
    connector = dict(spec["connector"])
    url = connector["url"]
    connector["url"] = base + url
    return {**spec, "connector": connector}


def _example_run(store, settings, registry, policy, audit, principal, base) -> dict[str, Any]:
    from .executor import HttpExecutor
    from .breaker import BreakerRegistry
    from .events import RunEvents
    from .jobs import JobQueue
    from .metrics import Metrics
    from .runs import RunService

    metrics = Metrics()
    breakers = BreakerRegistry(threshold=settings.breaker_threshold,
                               window=settings.breaker_window_seconds,
                               cooldown=settings.breaker_cooldown_seconds,
                               max_cooldown=settings.breaker_max_cooldown_seconds)
    queue = JobQueue(store, settings, metrics)
    service = RunService(store, settings, registry, policy,
                         HttpExecutor(settings, breakers, metrics), queue, audit,
                         RunEvents(store), metrics, breakers)
    try:
        run = service.create_run(principal, "演示：订单 O-1001 履约核对", budget=40,
                                 metadata={"demo": True})
        service.invoke(principal, run["id"], "orders.lookup", {"order_id": "O-1001"})
        service.invoke(principal, run["id"], "inventory.check", {"sku": "SKU-RED-M"})
        service.invoke(principal, run["id"], "reports.sales", {"days": 3})
        service.close_run(principal, run["id"], reason="演示数据初始化完成")
        return {"run_id": run["id"]}
    finally:
        service.executor.close()


def write_token_file(settings: Settings, tokens: dict[str, str]) -> str | None:
    """把演示令牌写到与数据库同名的 .token 文件，方便控制台/脚本读取。

    与数据库同名是关键：多个实例共用 data/ 目录时不会互相覆盖（历史上踩过）。
    """
    if not tokens:
        return None
    stem = os.path.splitext(os.path.basename(settings.db_path))[0]
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    path = settings.data_dir / f"{stem}.token"
    lines = [f"{name}={token}" for name, token in sorted(tokens.items())]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return str(path)


def seed_default_password_hint() -> str:
    return f"seed 完成于 {time.strftime('%Y-%m-%d %H:%M:%S')}"
