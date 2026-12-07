"""HTTP 层：鉴权、状态码语义、错误体、SSE、运维接口。"""

from __future__ import annotations

import json

from conftest import auth


def test_health_is_open(client):
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["ok"] is True


def test_requires_token(client):
    resp = client.get("/api/tools")
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "unauthorized"


def test_invalid_token(client):
    resp = client.get("/api/tools", headers=auth("gk_nope"))
    assert resp.status_code == 401


def test_scope_enforced(env, client):
    resp = client.get("/api/tools", headers=auth(env.tokens["operator"]))
    assert resp.status_code == 200
    resp = client.post("/api/tools", headers=auth(env.tokens["operator"]),
                       json={"name": "x.y", "spec": {}})
    assert resp.status_code == 403
    assert "作用域" in resp.json()["error"]["message"]


def test_overview(client, env):
    resp = client.get("/api/overview", headers=auth(env.tokens["agent"]))
    body = resp.json()
    assert body["tools"]["published"] >= 8
    assert body["principal"]["name"] == "agent"


def test_metrics_text(client, env):
    client.post("/api/runs", headers=auth(env.tokens["agent"]),
                json={"title": "指标", "budget": 5})
    resp = client.get("/metrics", headers=auth(env.tokens["admin"]))
    assert resp.status_code == 200
    assert "text/plain" in resp.headers["content-type"]
    assert "gantry_runs_opened_total" in resp.text
    assert "# TYPE gantry_runs_opened_total counter" in resp.text


def test_tool_catalog_and_detail(client, env):
    listing = client.get("/api/tools", headers=auth(env.tokens["agent"])).json()
    assert listing["count"] >= 8
    detail = client.get("/api/tools/orders.lookup", headers=auth(env.tokens["agent"])).json()
    assert detail["versions"][0]["status"] == "published"
    assert detail["versions"][0]["spec"]["cost"] == 1


def test_tool_create_publish_and_validate(client, env):
    from helpers import tool_spec

    payload = {"name": "demo.echo", "title": "回显", "description": "回显",
               "category": "测试", "spec": tool_spec(env.base_url)}
    created = client.post("/api/tools", headers=auth(env.tokens["builder"]), json=payload)
    assert created.status_code == 201
    assert created.json()["versions"][0]["status"] == "draft"

    published = client.post("/api/tools/demo.echo/versions/1/publish",
                            headers=auth(env.tokens["builder"]), json={"note": "上线"})
    assert published.status_code == 200
    assert published.json()["head_version"] == 1

    valid = client.post("/api/tools/demo.echo/validate", headers=auth(env.tokens["builder"]),
                        json={"input": {"value": "ok"}})
    assert valid.json()["valid"] is True
    invalid = client.post("/api/tools/demo.echo/validate", headers=auth(env.tokens["builder"]),
                          json={"input": {"nope": 1}})
    assert invalid.json()["valid"] is False
    assert invalid.json()["errors"]


def test_manifest_via_http(client, env):
    body = client.get("/api/manifest", headers=auth(env.tokens["agent"]),
                      params={"format": "openai"}).json()
    assert body["format"] == "openai"
    assert body["count"] == len(body["tools"])
    assert all(item["type"] == "function" for item in body["tools"])
    bad = client.get("/api/manifest", headers=auth(env.tokens["agent"]),
                     params={"format": "xml"})
    assert bad.status_code == 422


def test_run_flow_http(client, env):
    created = client.post("/api/runs", headers=auth(env.tokens["agent"]),
                          json={"title": "HTTP 流程", "budget": 30})
    assert created.status_code == 201
    run_id = created.json()["id"]

    resp = client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                       json={"tool": "orders.lookup", "input": {"order_id": "O-1001"}})
    assert resp.status_code == 200
    body = resp.json()
    assert body["step"]["status"] == "succeeded"

    replay = client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                          json={"tool": "orders.lookup", "input": {"order_id": "O-1001"},
                                "idempotency_key": "a"})
    replay2 = client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                           json={"tool": "orders.lookup", "input": {"order_id": "O-1001"},
                                 "idempotency_key": "a"})
    assert replay.status_code == 200 and replay2.json()["replayed"] is True

    detail = client.get(f"/api/runs/{run_id}", headers=auth(env.tokens["agent"])).json()
    assert detail["settled"] == 2
    assert len(detail["steps"]) == 2


def test_invoke_error_mapping(client, env):
    run_id = client.post("/api/runs", headers=auth(env.tokens["agent"]),
                         json={"title": "错误映射", "budget": 3}).json()["id"]

    denied = client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                         json={"tool": "billing.refund", "input": {"payment_id": "PAY-00001"}})
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "forbidden"
    assert denied.json()["error"]["details"]["step_id"].startswith("stp_")

    bad_input = client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                            json={"tool": "orders.lookup", "input": {"order_id": "bad"}})
    assert bad_input.status_code == 422
    assert bad_input.json()["error"]["details"]["errors"]

    budget = client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                         json={"tool": "payments.charge",
                               "input": {"order_id": "O-1001", "amount": 100}})
    assert budget.status_code == 409
    assert budget.json()["error"]["code"] == "budget_exceeded"

    missing = client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                          json={"tool": "nope.none", "input": {}})
    assert missing.status_code == 404

    closed = client.post(f"/api/runs/{run_id}/close", headers=auth(env.tokens["agent"]), json={})
    assert closed.status_code == 200
    again = client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                        json={"tool": "orders.lookup", "input": {"order_id": "O-1001"}})
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "run_closed"


def test_approval_http_flow(client, env):
    env.deps.jobs.start()
    run_id = client.post("/api/runs", headers=auth(env.tokens["agent"]),
                         json={"title": "审批流程", "budget": 20}).json()["id"]
    pending = client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                          json={"tool": "orders.purge", "input": {"order_id": "O-1003"}})
    assert pending.status_code == 202
    approval_id = pending.json()["approval"]["id"]

    listing = client.get("/api/approvals", headers=auth(env.tokens["operator"])).json()
    assert any(a["id"] == approval_id for a in listing["items"])

    forbidden = client.post(f"/api/approvals/{approval_id}/decision",
                            headers=auth(env.tokens["agent"]),
                            json={"decision": "approve"})
    assert forbidden.status_code == 403

    decided = client.post(f"/api/approvals/{approval_id}/decision",
                          headers=auth(env.tokens["operator"]),
                          json={"decision": "approve", "note": "核对完成"})
    assert decided.status_code == 200
    assert decided.json()["approval"]["status"] == "approved"

    from conftest import wait_for
    step = wait_for(env.deps, pending.json()["step"]["id"])
    assert step["status"] == "succeeded"


def test_async_invoke_returns_202(client, env):
    run_id = client.post("/api/runs", headers=auth(env.tokens["agent"]),
                         json={"title": "异步", "budget": 20}).json()["id"]
    resp = client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                       json={"tool": "reports.sales", "input": {"days": 2}, "async": True})
    assert resp.status_code == 202
    assert resp.json()["pending"] is True
    assert resp.json()["step"]["status"] == "queued"


def test_events_and_sse(client, env):
    run_id = client.post("/api/runs", headers=auth(env.tokens["agent"]),
                         json={"title": "事件", "budget": 20}).json()["id"]
    client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                json={"tool": "orders.lookup", "input": {"order_id": "O-1001"}})
    events = client.get(f"/api/runs/{run_id}/events", headers=auth(env.tokens["agent"])).json()
    types = [e["type"] for e in events["items"]]
    assert types[0] == "run.opened" and "step.succeeded" in types

    closed = client.post(f"/api/runs/{run_id}/close", headers=auth(env.tokens["agent"]),
                         json={"reason": "收尾"})
    assert closed.status_code == 200
    with client.stream("GET", f"/api/runs/{run_id}/events/stream",
                       headers=auth(env.tokens["agent"])) as resp:
        assert resp.status_code == 200
        assert "text/event-stream" in resp.headers["content-type"]
        payload = "".join(resp.iter_text())
    assert "event: run.opened" in payload
    assert "stream.end" in payload


def test_policy_endpoints(client, env):
    simulate = client.post("/api/policies/simulate", headers=auth(env.tokens["builder"]),
                           json={"tool": "billing.refund", "side_effect": "destructive",
                                 "scopes": ["billing:refund"]})
    assert simulate.json()["effect"] == "deny"

    created = client.post("/api/policies", headers=auth(env.tokens["builder"]),
                          json={"priority": 3, "name": "HTTP 规则", "effect": "deny",
                                "tool_pattern": "demo.*"})
    assert created.status_code == 201
    rule_id = created.json()["id"]
    updated = client.put(f"/api/policies/{rule_id}", headers=auth(env.tokens["builder"]),
                         json={"enabled": False})
    assert updated.json()["enabled"] is False
    deleted = client.delete(f"/api/policies/{rule_id}", headers=auth(env.tokens["builder"]))
    assert deleted.status_code == 200


def test_audit_and_budget_endpoints(client, env):
    audit = client.get("/api/audit/verify", headers=auth(env.tokens["builder"])).json()
    assert audit["valid"] is True and audit["entries"] > 0
    entries = client.get("/api/audit", headers=auth(env.tokens["builder"])).json()
    assert entries["count"] > 0
    budget = client.get("/api/budget/verify", headers=auth(env.tokens["agent"])).json()
    assert budget["ok"] is True


def test_keys_admin_only(client, env):
    created = client.post("/api/keys", headers=auth(env.tokens["admin"]),
                          json={"name": "临时", "scopes": ["runs:read"]})
    assert created.status_code == 201
    raw = created.json()["key"]
    assert client.get("/api/runs", headers=auth(raw)).status_code == 200
    listing = client.get("/api/keys", headers=auth(env.tokens["admin"])).json()
    assert any(k["name"] == "临时" for k in listing["items"])
    revoked = client.delete(f"/api/keys/{created.json()['id']}",
                            headers=auth(env.tokens["admin"]))
    assert revoked.status_code == 200
    assert client.get("/api/runs", headers=auth(raw)).status_code == 401
    assert client.get("/api/keys", headers=auth(env.tokens["agent"])).status_code == 403


def test_jobs_endpoint_admin_only(client, env):
    assert client.get("/api/jobs", headers=auth(env.tokens["agent"])).status_code == 403
    body = client.get("/api/jobs", headers=auth(env.tokens["admin"])).json()
    assert "depth" in body


def test_invalid_request_body(client, env):
    resp = client.post("/api/runs", headers=auth(env.tokens["agent"]),
                       json={"title": "x", "budget": "abc"})
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_request"
    extra = client.post("/api/runs", headers=auth(env.tokens["agent"]),
                        json={"title": "x", "unknown": 1})
    assert extra.status_code == 422


def test_network_info(client, env):
    body = client.get("/api/network", headers=auth(env.tokens["agent"])).json()
    assert body["follow_redirects"] is False
    assert "127.0.0.1" in body["allowed_hosts"]


def test_flow_lists_runs(client, env):
    client.post("/api/runs", headers=auth(env.tokens["agent"]),
                json={"title": "列表", "budget": 10})
    body = client.get("/api/runs", headers=auth(env.tokens["agent"])).json()
    assert body["count"] >= 1
    assert "step_counts" in body["items"][0]


def test_error_payload_json_serializable(client, env):
    resp = client.post("/api/runs", headers=auth(env.tokens["agent"]),
                       json={"title": "x", "budget": 1})
    run_id = resp.json()["id"]
    resp = client.post(f"/api/runs/{run_id}/steps", headers=auth(env.tokens["agent"]),
                       json={"tool": "payments.charge",
                             "input": {"order_id": "O-1001", "amount": 100}})
    json.dumps(resp.json())  # 必须是合法 JSON（历史项目踩过 None/NaN 序列化坑）
