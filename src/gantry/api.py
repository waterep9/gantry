"""HTTP API。

设计上刻意把「请求级错误」与「调用结果」分开：
- 缺作用域 / 策略拒绝 / 入参不合契约 / 预算不足 → 4xx + 已在运行里留下一条
  ``rejected`` 步骤（可审计的拒绝）；
- 上游超时 / 5xx / 熔断 / 输出契约不符 → 200 + 一条 ``failed`` 步骤。

第二条容易被写成 502，但对 agent 来说「工具调用失败」是一个**可处理的结果**，
它需要看到错误码来决定换工具还是放弃；只有请求本身错了才该中断整个循环。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import APIRouter, Body, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from .config import Settings
from .errors import NotFound, Unprocessable
from .security import Guard
from .store import dumps


class InvokeBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    tool: str
    input: dict[str, Any] = Field(default_factory=dict)
    version: int | None = None
    idempotency_key: str | None = Field(default=None, max_length=120)
    async_: bool = Field(default=False, alias="async")


class RunBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="forbid")
    title: str = "未命名运行"
    budget: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = Field(default=None, max_length=120)


class ToolBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    title: str = ""
    description: str = ""
    category: str = "general"
    spec: dict[str, Any]


class PublishBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = ""


class ApprovalBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: str
    note: str = ""


class CloseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    force: bool = False
    reason: str = ""


class KeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    scopes: list[str]
    kind: str = "user"


def _deps(request: Request):
    return request.app.state.deps


def _auth(request: Request, *scopes: str) -> dict[str, Any]:
    deps = _deps(request)
    principal = deps.guard.principal(request)
    Guard.require(principal, *scopes)
    return principal


def build_router() -> APIRouter:
    router = APIRouter()

    # ---------------- 基础 ----------------

    @router.get("/api/health")
    def health(request: Request) -> dict[str, Any]:
        deps = _deps(request)
        return {"ok": True, "service": "gantry", "version": "0.1.0",
                "demo_base_url": deps.settings.demo_base_url,
                "worker": deps.settings.worker_enabled}

    @router.get("/api/overview")
    def overview(request: Request) -> dict[str, Any]:
        principal = _auth(request, "runs:read", "tools:read")
        data = _deps(request).runs.overview()
        data["principal"] = {"name": principal["name"], "scopes": principal["scopes"]}
        return data

    @router.get("/api/network")
    def network(request: Request) -> dict[str, Any]:
        _auth(request, "tools:read")
        from . import netguard
        return netguard.describe(_deps(request).settings)

    @router.get("/metrics")
    def metrics(request: Request):
        deps = _deps(request)
        _auth(request, "metrics:read")
        return StreamingResponse(
            iter([deps.metrics.render()]),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    # ---------------- 密钥 ----------------

    @router.get("/api/keys")
    def list_keys(request: Request) -> dict[str, Any]:
        _auth(request, "admin")
        keys = _deps(request).keys.list()
        return {"items": keys, "count": len(keys)}

    @router.post("/api/keys", status_code=201)
    def create_key(request: Request, body: KeyBody) -> dict[str, Any]:
        principal = _auth(request, "admin")
        created = _deps(request).keys.create(body.name, body.scopes, body.kind)
        _deps(request).audit.append(principal["name"], "key.created", f"key:{created['id']}",
                                    {"name": body.name, "scopes": sorted(set(body.scopes))})
        return created

    @router.delete("/api/keys/{key_id}")
    def revoke_key(request: Request, key_id: str) -> dict[str, Any]:
        principal = _auth(request, "admin")
        ok = _deps(request).keys.revoke(key_id)
        if not ok:
            raise NotFound(f"密钥不存在或已吊销：{key_id}")
        _deps(request).audit.append(principal["name"], "key.revoked", f"key:{key_id}", {})
        return {"revoked": key_id}

    # ---------------- 工具目录 ----------------

    @router.get("/api/tools")
    def list_tools(request: Request, q: str = "", status: str | None = None) -> dict[str, Any]:
        _auth(request, "tools:read")
        items = _deps(request).registry.list(q, status)
        return {"items": items, "count": len(items)}

    @router.post("/api/tools", status_code=201)
    def create_tool(request: Request, body: ToolBody) -> dict[str, Any]:
        principal = _auth(request, "tools:write")
        return _deps(request).registry.create(
            body.name, body.title, body.description, body.category,
            principal["name"], body.spec, principal["name"])

    @router.get("/api/tools/{name}")
    def tool_detail(request: Request, name: str) -> dict[str, Any]:
        _auth(request, "tools:read")
        return _deps(request).registry.detail(name)

    @router.put("/api/tools/{name}/versions/{version}")
    def update_draft(request: Request, name: str, version: int,
                     body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        principal = _auth(request, "tools:write")
        return _deps(request).registry.update_draft(name, version, body, principal["name"])

    @router.post("/api/tools/{name}/versions", status_code=201)
    def new_draft(request: Request, name: str) -> dict[str, Any]:
        principal = _auth(request, "tools:write")
        return _deps(request).registry.new_draft(name, principal["name"])

    @router.post("/api/tools/{name}/versions/{version}/publish")
    def publish(request: Request, name: str, version: int,
                body: PublishBody | None = None) -> dict[str, Any]:
        principal = _auth(request, "tools:publish")
        return _deps(request).registry.publish(name, version, principal["name"],
                                               (body.note if body else "") or "发布")

    @router.post("/api/tools/{name}/versions/{version}/deprecate")
    def deprecate(request: Request, name: str, version: int) -> dict[str, Any]:
        principal = _auth(request, "tools:publish")
        return _deps(request).registry.deprecate(name, version, principal["name"])

    @router.post("/api/tools/{name}/validate")
    def validate_input(request: Request, name: str,
                       body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        _auth(request, "tools:read")
        from . import jsonschema
        deps = _deps(request)
        version = body.get("version")
        ref = deps.registry.resolve(name, version, for_invoke=False)
        payload = body.get("input")
        errors = jsonschema.validate(payload, ref.spec["input_schema"])
        return {"valid": not errors, "errors": errors, "tool": ref.name,
                "version": ref.version}

    @router.get("/api/manifest")
    def manifest(request: Request, format: str = Query("openai")) -> dict[str, Any]:
        principal = _auth(request, "tools:read")
        if format not in {"openai", "anthropic"}:
            raise Unprocessable("format 只支持 openai / anthropic")
        deps = _deps(request)
        return deps.registry.manifest(format, principal, deps.policy)

    # ---------------- 策略 ----------------

    @router.get("/api/policies")
    def list_policies(request: Request) -> dict[str, Any]:
        _auth(request, "tools:read", "policy:write")
        items = _deps(request).policy.list_rules()
        return {"items": items, "count": len(items)}

    @router.post("/api/policies", status_code=201)
    def create_policy(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        principal = _auth(request, "policy:write")
        return _deps(request).policy.create(principal["name"], **body)

    @router.put("/api/policies/{rule_id}")
    def update_policy(request: Request, rule_id: str,
                      body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        principal = _auth(request, "policy:write")
        return _deps(request).policy.update(rule_id, principal["name"], **body)

    @router.delete("/api/policies/{rule_id}")
    def delete_policy(request: Request, rule_id: str) -> dict[str, Any]:
        principal = _auth(request, "policy:write")
        _deps(request).policy.delete(rule_id, principal["name"])
        return {"deleted": rule_id}

    @router.post("/api/policies/simulate")
    def simulate_policy(request: Request, body: dict[str, Any] = Body(...)) -> dict[str, Any]:
        _auth(request, "tools:read", "policy:write")
        tool = str(body.get("tool") or "")
        side_effect = str(body.get("side_effect") or "read")
        scopes = body.get("scopes") or []
        if not tool:
            raise Unprocessable("需要 tool")
        return _deps(request).policy.simulate(tool, side_effect, list(scopes))

    # ---------------- 运行 ----------------

    @router.post("/api/runs", status_code=201)
    def create_run(request: Request, body: RunBody) -> dict[str, Any]:
        principal = _auth(request, "runs:invoke")
        result = _deps(request).runs.create_run(
            principal, body.title, body.budget, body.metadata, body.idempotency_key)
        return result

    @router.get("/api/runs")
    def list_runs(request: Request, status: str | None = None,
                  owner: str | None = None, limit: int = 50) -> dict[str, Any]:
        _auth(request, "runs:read")
        items = _deps(request).runs.list_runs(status, owner, max(1, min(limit, 200)))
        return {"items": items, "count": len(items)}

    @router.get("/api/runs/{run_id}")
    def run_detail(request: Request, run_id: str) -> dict[str, Any]:
        _auth(request, "runs:read")
        return _deps(request).runs.get_run(run_id)

    @router.post("/api/runs/{run_id}/close")
    def close_run(request: Request, run_id: str,
                  body: CloseBody | None = None) -> dict[str, Any]:
        principal = _auth(request, "runs:invoke")
        body = body or CloseBody()
        return _deps(request).runs.close_run(principal, run_id, body.force, body.reason)

    @router.post("/api/runs/{run_id}/steps")
    def invoke(request: Request, run_id: str, body: InvokeBody):
        principal = _auth(request, "runs:invoke")
        result = _deps(request).runs.invoke(
            principal, run_id, body.tool, body.input, body.version,
            body.idempotency_key, body.async_)
        status_code = 202 if result.get("pending") else 200
        return JSONResponse(status_code=status_code,
                            content=json.loads(dumps(result)))

    @router.get("/api/steps/{step_id}")
    def step_detail(request: Request, step_id: str) -> dict[str, Any]:
        _auth(request, "runs:read")
        return _deps(request).runs.get_step(step_id, with_attempts=True)

    @router.get("/api/runs/{run_id}/events")
    def run_events(request: Request, run_id: str, after: int = 0) -> dict[str, Any]:
        _auth(request, "runs:read")
        deps = _deps(request)
        deps.runs.get_run(run_id)  # 存在性校验
        items = deps.events.list(run_id, after)
        return {"items": items, "count": len(items), "last_seq": items[-1]["seq"] if items else after}

    @router.get("/api/runs/{run_id}/events/stream")
    async def stream_events(request: Request, run_id: str, after: int = 0):
        _auth(request, "runs:read")
        deps = _deps(request)
        deps.runs.get_run(run_id)
        last = max(0, after)
        try:
            last = max(last, int(request.headers.get("last-event-id") or 0))
        except ValueError:
            pass

        async def generator():
            cursor = last
            deadline = time.time() + 60
            idle = 0
            while time.time() < deadline:
                if await request.is_disconnected():
                    return
                events = deps.events.list(run_id, cursor, 100)
                if events:
                    idle = 0
                    for event in events:
                        cursor = event["seq"]
                        payload = json.dumps(event["payload"], ensure_ascii=False)
                        yield (f"id: {event['seq']}\nevent: {event['type']}\n"
                               f"data: {payload}\n\n")
                else:
                    idle += 1
                    if idle % 25 == 0:
                        yield ": keep-alive\n\n"
                run = deps.runs.get_run(run_id)
                if run["status"] != "open" and not events:
                    yield "event: stream.end\ndata: {}\n\n"
                    return
                await asyncio.sleep(0.08)

        return StreamingResponse(
            generator(), media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                     "Connection": "keep-alive"},
        )

    # ---------------- 审批 ----------------

    @router.get("/api/approvals")
    def list_approvals(request: Request, status: str | None = "pending",
                       limit: int = 100) -> dict[str, Any]:
        _auth(request, "runs:read", "approvals:decide")
        items = _deps(request).runs.list_approvals(status, max(1, min(limit, 200)))
        return {"items": items, "count": len(items)}

    @router.post("/api/approvals/{approval_id}/decision")
    def decide_approval(request: Request, approval_id: str, body: ApprovalBody) -> dict[str, Any]:
        principal = _deps(request).guard.principal(request)
        return _deps(request).runs.decide_approval(principal, approval_id, body.decision,
                                                    body.note)

    @router.post("/api/approvals/expire")
    def expire_approvals(request: Request) -> dict[str, Any]:
        principal = _auth(request, "admin")
        count = _deps(request).runs.expire_approvals()
        _deps(request).audit.append(principal["name"], "approvals.swept", "approvals",
                                    {"expired": count})
        return {"expired": count}

    # ---------------- 作业与审计 ----------------

    @router.get("/api/jobs")
    def list_jobs(request: Request, status: str | None = None,
                  limit: int = 100) -> dict[str, Any]:
        _auth(request, "admin")
        deps = _deps(request)
        return {"items": deps.jobs.list(status, max(1, min(limit, 200))),
                "depth": deps.jobs.depth()}

    @router.post("/api/jobs/{job_id}/replay")
    def replay_job(request: Request, job_id: str) -> dict[str, Any]:
        principal = _auth(request, "admin")
        deps = _deps(request)
        return deps.runs.replay_dead_job(principal, job_id)

    @router.get("/api/audit")
    def audit_log(request: Request, limit: int = 100) -> dict[str, Any]:
        _auth(request, "audit:read")
        items = _deps(request).audit.recent(max(1, min(limit, 500)))
        return {"items": items, "count": len(items)}

    @router.get("/api/audit/verify")
    def audit_verify(request: Request) -> dict[str, Any]:
        _auth(request, "audit:read")
        return _deps(request).audit.verify()

    @router.get("/api/budget/verify")
    def budget_verify(request: Request) -> dict[str, Any]:
        _auth(request, "runs:read")
        return _deps(request).runs.verify_budget()

    return router


def error_response(exc: Exception, status: int, payload: dict[str, Any],
                   retry_after: float | None = None) -> JSONResponse:
    headers = {"Retry-After": f"{retry_after:.2f}"} if retry_after else None
    return JSONResponse(status_code=status, content=payload, headers=headers)


def settings_of(app) -> Settings:
    return app.state.deps.settings
