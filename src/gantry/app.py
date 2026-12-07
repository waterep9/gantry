"""应用装配：把各层拼起来，负责生命周期与错误映射。

装配顺序是有依赖含义的：审计要在注册表之前（发布也要留痕），
作业队列要在运行服务之前（运行服务把 handler 挂到队列上），
执行器要在运行服务之前（运行服务只负责编排，不关心 HTTP 细节）。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import api
from .audit import AuditLog
from .breaker import BreakerRegistry
from .config import Settings
from .errors import AppError
from .events import RunEvents
from .executor import HttpExecutor
from .jobs import JobQueue
from .metrics import Metrics
from .policy import PolicyEngine
from .registry import Registry
from .runs import RunService
from .security import Guard, KeyStore, TokenBucket
from .store import Store


@dataclass
class Deps:
    settings: Settings
    store: Store
    metrics: Metrics
    keys: KeyStore
    guard: Guard
    audit: AuditLog
    registry: Registry
    policy: PolicyEngine
    events: RunEvents
    breakers: BreakerRegistry
    executor: HttpExecutor
    jobs: JobQueue
    runs: RunService


def build_deps(settings: Settings) -> Deps:
    store = Store(settings.db_path)
    metrics = Metrics()
    keys = KeyStore(store)
    guard = Guard(keys, TokenBucket(settings.key_burst, settings.key_refill_per_sec))
    guard.metrics = metrics
    audit = AuditLog(store)
    registry = Registry(store, settings, audit)
    policy = PolicyEngine(store, audit)
    events = RunEvents(store)
    breakers = BreakerRegistry(threshold=settings.breaker_threshold,
                               window=settings.breaker_window_seconds,
                               cooldown=settings.breaker_cooldown_seconds,
                               max_cooldown=settings.breaker_max_cooldown_seconds,
                               metrics=metrics)
    executor = HttpExecutor(settings, breakers, metrics)
    jobs = JobQueue(store, settings, metrics)
    runs = RunService(store, settings, registry, policy, executor, jobs, audit,
                      events, metrics, breakers)
    jobs.sweeper = runs.expire_approvals
    return Deps(settings=settings, store=store, metrics=metrics, keys=keys,
                guard=guard, audit=audit, registry=registry, policy=policy,
                events=events, breakers=breakers, executor=executor, jobs=jobs,
                runs=runs)


def create_app(settings: Settings | None = None, deps: Deps | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    deps = deps or build_deps(settings)
    static_dir = Path(__file__).parent / "static"
    has_console = (static_dir / "index.html").exists()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if settings.worker_enabled:
            deps.jobs.start()
        try:
            yield
        finally:
            deps.jobs.stop()
            deps.executor.close()
            deps.store.close()

    app = FastAPI(
        title="Gantry - AI Agent 工具执行平台",
        description="工具契约注册、策略与审批、预算账本、幂等执行、熔断与死信",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/docs",
        openapi_url="/openapi.json",
    )
    app.state.deps = deps

    app.include_router(api.build_router())

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError):
        return api.error_response(exc, exc.status, exc.payload(), exc.retry_after)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError):
        details = []
        for item in exc.errors():
            details.append({"path": ".".join(str(p) for p in item.get("loc", [])),
                            "message": item.get("msg", "")})
        return JSONResponse(status_code=422, content={
            "error": {"code": "invalid_request", "message": "请求体不合法",
                      "details": {"errors": details}}})

    if has_console:
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

        @app.get("/", include_in_schema=False)
        def console() -> Any:
            return FileResponse(str(static_dir / "index.html"),
                                headers={"Cache-Control": "no-store"})

        @app.get("/favicon.ico", include_in_schema=False)
        def favicon():
            return JSONResponse(status_code=204, content=None)

    import gantry
    app.state.version = gantry.__version__
    return app
