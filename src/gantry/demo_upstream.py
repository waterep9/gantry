"""本地演示上游：一个「订单/支付/通知」的假业务系统。

为什么要有它：工具平台的验证不能只打桩。只有真的跨进程 HTTP 调用，才能
验证超时、429、5xx、响应体过大、重定向、幂等键透传这些行为；也只有这样，
压测数字里才包含真实的网络与序列化开销。

同时提供一个**故障注入面**（``/_control/failures``），演练脚本用它把上游
打成 500 / 超时 / 429，而不是在客户端造假异常。
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

MAX_FAULT_PATH = 64


class DemoState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.faults: dict[str, dict[str, Any]] = {}
        self.calls: dict[str, int] = {}
        self.idempotency: dict[str, Any] = {}
        self.orders: dict[str, dict[str, Any]] = {
            "O-1001": {"id": "O-1001", "customer": "陈晓", "sku": "SKU-RED-M",
                       "quantity": 2, "amount": 19900, "currency": "CNY",
                       "status": "paid", "warehouse": "WH-SH"},
            "O-1002": {"id": "O-1002", "customer": "李雷", "sku": "SKU-BLUE-L",
                       "quantity": 1, "amount": 8800, "currency": "CNY",
                       "status": "pending", "warehouse": "WH-BJ"},
            "O-1003": {"id": "O-1003", "customer": "韩梅梅", "sku": "SKU-GREEN-S",
                       "quantity": 3, "amount": 35700, "currency": "CNY",
                       "status": "shipped", "warehouse": "WH-SH"},
        }
        self.stock: dict[str, int] = {"SKU-RED-M": 40, "SKU-BLUE-L": 12,
                                      "SKU-GREEN-S": 7, "SKU-GREY-XL": 0}
        self.payments: dict[str, dict[str, Any]] = {}
        self.reservations: dict[str, dict[str, Any]] = {}
        self.refunds: dict[str, dict[str, Any]] = {}
        self.notifications: list[dict[str, Any]] = []

    # ---- 故障注入 ----

    def reset(self) -> None:
        """把业务数据恢复初始状态（测试之间共享上游，必须能重置）。"""
        with self.lock:
            self.faults.clear()
            self.calls.clear()
            self.idempotency.clear()
            self.orders = {
                "O-1001": {"id": "O-1001", "customer": "陈晓", "sku": "SKU-RED-M",
                           "quantity": 2, "amount": 19900, "currency": "CNY",
                           "status": "paid", "warehouse": "WH-SH"},
                "O-1002": {"id": "O-1002", "customer": "李雷", "sku": "SKU-BLUE-L",
                           "quantity": 1, "amount": 8800, "currency": "CNY",
                           "status": "pending", "warehouse": "WH-BJ"},
                "O-1003": {"id": "O-1003", "customer": "韩梅梅", "sku": "SKU-GREEN-S",
                           "quantity": 3, "amount": 35700, "currency": "CNY",
                           "status": "shipped", "warehouse": "WH-SH"},
            }
            self.stock = {"SKU-RED-M": 40, "SKU-BLUE-L": 12,
                          "SKU-GREEN-S": 7, "SKU-GREY-XL": 0}
            self.payments.clear()
            self.reservations.clear()
            self.refunds.clear()
            self.notifications.clear()

    def set_fault(self, path: str, mode: str, count: int = 1) -> None:
        with self.lock:
            self.faults[path] = {"mode": mode, "remaining": max(1, int(count))}

    def clear_faults(self) -> None:
        with self.lock:
            self.faults.clear()

    def consume_fault(self, path: str) -> str | None:
        with self.lock:
            entry = self.faults.get(path)
            if not entry:
                return None
            entry["remaining"] -= 1
            mode = entry["mode"]
            if entry["remaining"] <= 0:
                self.faults.pop(path, None)
            return mode

    def count(self, path: str) -> None:
        with self.lock:
            self.calls[path] = self.calls.get(path, 0) + 1

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "calls": dict(self.calls),
                "faults": {k: dict(v) for k, v in self.faults.items()},
                "orders": len(self.orders),
                "payments": len(self.payments),
                "reservations": len(self.reservations),
                "refunds": len(self.refunds),
                "notifications": len(self.notifications),
                "idempotency_keys": len(self.idempotency),
                "stock": dict(self.stock),
            }


def _replay(state: DemoState, key: str | None) -> Any | None:
    if not key:
        return None
    with state.lock:
        return state.idempotency.get(key)


def _remember(state: DemoState, key: str | None, payload: Any) -> Any:
    if key:
        with state.lock:
            state.idempotency[key] = payload
    return payload


def create_demo_app(state: DemoState | None = None) -> FastAPI:
    state = state or DemoState()
    app = FastAPI(title="Gantry Demo Upstream", version="0.1.0")
    app.state.demo = state

    @app.middleware("http")
    async def faults_and_metrics(request: Request, call_next):
        path = request.url.path
        state.count(path)
        mode = state.consume_fault(path)
        if mode == "error_500":
            return JSONResponse({"error": "injected failure"}, status_code=500)
        if mode == "error_503":
            return JSONResponse({"error": "service unavailable"}, status_code=503)
        if mode == "rate_limit":
            return JSONResponse({"error": "slow down"}, status_code=429,
                                headers={"Retry-After": "1"})
        if mode == "timeout":
            await asyncio.sleep(2.0)
            return JSONResponse({"error": "too late"}, status_code=200)
        if mode == "redirect":
            return JSONResponse({"error": "moved"}, status_code=302,
                                headers={"Location": "http://169.254.169.254/latest"})
        if mode == "bad_json":
            return JSONResponse(content={"unexpected": "shape"}, status_code=200)
        if mode == "huge":
            return JSONResponse({"blob": "x" * 900_000})
        return await call_next(request)

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "service": "demo-upstream", "ts": time.time()}

    @app.get("/_control/state")
    def control_state() -> dict[str, Any]:
        return state.snapshot()

    @app.post("/_control/failures")
    async def control_failures(request: Request) -> dict[str, Any]:
        body = await request.json()
        for path, entry in (body or {}).items():
            state.set_fault(path, entry.get("mode", "error_500"), entry.get("count", 1))
        return {"ok": True, "faults": state.snapshot()["faults"]}

    @app.post("/_control/reset")
    def control_reset() -> dict[str, Any]:
        with state.lock:
            state.faults.clear()
            state.calls.clear()
            state.idempotency.clear()
        return {"ok": True}

    # ---------------- 业务端点 ----------------

    @app.get("/orders/{order_id}")
    def get_order(order_id: str) -> Any:
        order = state.orders.get(order_id)
        if order is None:
            return JSONResponse({"error": "order not found", "order_id": order_id},
                                status_code=404)
        return {"order": order, "server_time": time.time()}

    @app.get("/inventory/{sku}")
    def get_inventory(sku: str) -> Any:
        with state.lock:
            available = state.stock.get(sku)
        if available is None:
            return JSONResponse({"error": "sku not found", "sku": sku}, status_code=404)
        return {"sku": sku, "available": available}

    @app.post("/orders/{order_id}/reserve")
    async def reserve(order_id: str, request: Request) -> Any:
        body = await request.json()
        key = request.headers.get("idempotency-key")
        cached = _replay(state, key)
        if cached is not None:
            return {**cached, "replayed": True}
        order = state.orders.get(order_id)
        if order is None:
            return JSONResponse({"error": "order not found"}, status_code=404)
        quantity = int(body.get("quantity") or order["quantity"])
        sku = body.get("sku") or order["sku"]
        warehouse = body.get("warehouse") or order["warehouse"]
        with state.lock:
            available = state.stock.get(sku, 0)
            if available < quantity:
                return JSONResponse(
                    {"error": "insufficient stock", "sku": sku, "available": available},
                    status_code=409)
            state.stock[sku] = available - quantity
            reservation_id = f"RSV-{len(state.reservations) + 1:05d}"
            record = {"reservation_id": reservation_id, "order_id": order_id,
                      "sku": sku, "quantity": quantity, "warehouse": warehouse,
                      "status": "reserved", "created_at": time.time()}
            state.reservations[reservation_id] = record
            order["status"] = "reserved"
        return _remember(state, key, record)

    @app.post("/payments/charge")
    async def charge(request: Request) -> Any:
        body = await request.json()
        key = request.headers.get("idempotency-key")
        cached = _replay(state, key)
        if cached is not None:
            return {**cached, "replayed": True}
        order_id = body.get("order_id")
        amount = int(body.get("amount") or 0)
        if amount <= 0:
            return JSONResponse({"error": "amount must be positive"}, status_code=400)
        order = state.orders.get(order_id)
        if order is None:
            return JSONResponse({"error": "order not found"}, status_code=404)
        with state.lock:
            payment_id = f"PAY-{len(state.payments) + 1:05d}"
            record = {"payment_id": payment_id, "order_id": order_id, "amount": amount,
                      "currency": body.get("currency", "CNY"), "status": "captured",
                      "created_at": time.time()}
            state.payments[payment_id] = record
            order["status"] = "paid"
        return _remember(state, key, record)

    @app.post("/billing/refund")
    async def refund(request: Request) -> Any:
        body = await request.json()
        key = request.headers.get("idempotency-key")
        cached = _replay(state, key)
        if cached is not None:
            return {**cached, "replayed": True}
        payment_id = body.get("payment_id")
        if payment_id not in state.payments:
            return JSONResponse({"error": "payment not found"}, status_code=404)
        amount = int(body.get("amount") or state.payments[payment_id]["amount"])
        with state.lock:
            refund_id = f"RFD-{len(state.refunds) + 1:05d}"
            record = {"refund_id": refund_id, "payment_id": payment_id,
                      "amount": amount, "status": "refunded", "created_at": time.time()}
            state.refunds[refund_id] = record
        return _remember(state, key, record)

    @app.post("/notify/email")
    async def email(request: Request) -> Any:
        body = await request.json()
        to = str(body.get("to") or "").strip()
        if "@" not in to:
            return JSONResponse({"error": "invalid recipient"}, status_code=422)
        with state.lock:
            message_id = f"MSG-{len(state.notifications) + 1:05d}"
            state.notifications.append({"id": message_id, "to": to,
                                        "subject": body.get("subject", ""),
                                        "at": time.time()})
        return {"message_id": message_id, "queued": True}

    @app.delete("/orders/{order_id}")
    def purge_order(order_id: str) -> Any:
        order = state.orders.pop(order_id, None)
        if order is None:
            return JSONResponse({"error": "order not found"}, status_code=404)
        return {"purged": order_id, "at": time.time()}

    @app.get("/reports/sales")
    def sales_report(days: int = 7) -> dict[str, Any]:
        days = max(1, min(days, 90))
        rows = []
        for i in range(days):
            rows.append({"date": f"2026-12-{i + 1:02d}",
                         "orders": 100 + i * 7, "amount": 19900 + i * 313,
                         "currency": "CNY"})
        return {"days": days, "rows": rows,
                "total": {"orders": sum(r["orders"] for r in rows),
                          "amount": sum(r["amount"] for r in rows)}}

    @app.post("/reports/echo")
    async def echo(request: Request) -> Any:
        body = await request.json()
        return {"echo": body, "received_at": time.time(),
                "headers": {k.lower(): v for k, v in request.headers.items()}}

    return app


def serve_in_thread(port: int = 0) -> tuple[str, Any, threading.Thread]:
    """在后台线程起一个上游，返回 (base_url, uvicorn.Server, thread)。"""
    import socket

    import uvicorn

    if port == 0:
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
    app = create_demo_app()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, name="demo-upstream", daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    if not server.started:
        raise RuntimeError("演示上游启动失败")
    return f"http://127.0.0.1:{port}", server, thread


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(create_demo_app(), host="127.0.0.1", port=8099)
