"""生成一组用于控制台截图/演示的活动数据。

不属于测试；只是把「一次客服履约会话」演出来：正常查询 → 扣款 →
上游抖动导致的失败步骤 → 一个等待审批的删除请求。
"""

from __future__ import annotations

import json
import os

import httpx

BASE = os.environ.get("GANTRY_BASE", "http://127.0.0.1:8080")

with open("data/gantry.token", encoding="utf-8") as fh:
    tokens = dict(line.strip().split("=", 1) for line in fh if "=" in line)

agent = {"Authorization": f"Bearer {tokens['agent']}"}
client = httpx.Client(base_url=BASE, timeout=20.0)


def step(run_id: str, tool: str, payload: dict, key: str | None = None) -> dict:
    body = {"tool": tool, "input": payload}
    if key:
        body["idempotency_key"] = key
    resp = client.post(f"/api/runs/{run_id}/steps", headers=agent, json=body)
    data = resp.json()
    if resp.status_code >= 400:
        print(f"  {tool}: HTTP {resp.status_code} {data['error']['code']}")
    else:
        s = data["step"]
        print(f"  {tool}: {s['status']} {s['error_code'] or ''} cost={s['cost']}")
    return data


run = client.post("/api/runs", headers=agent,
                  json={"title": "客服工单：O-1002 履约异常处理", "budget": 40}).json()
print("run:", run["id"])
step(run["id"], "orders.lookup", {"order_id": "O-1002"})
step(run["id"], "inventory.check", {"sku": "SKU-BLUE-L"})
step(run["id"], "payments.charge", {"order_id": "O-1002", "amount": 8800}, key="charge-O-1002")

# 上游抖动：让一次查询失败（计数 3 只影响后续调用）
client.post("http://127.0.0.1:8099/_control/failures",
            json={"/orders/O-1002": {"mode": "error_500", "count": 3}})
step(run["id"], "orders.lookup", {"order_id": "O-1002"})

# 破坏性操作：留在审批队列里
pending = step(run["id"], "orders.purge", {"order_id": "O-1003"})
print(json.dumps({"run_id": run["id"], "pending_approval": pending.get("approval", {}).get("id")},
                 ensure_ascii=False))
