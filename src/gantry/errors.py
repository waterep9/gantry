"""统一错误模型。

对外只暴露 ``error.code``（稳定机器可读）+ 中文 ``message``；
内部细节放 ``details``，既能给调用方定位问题，也不会把堆栈泄出去。
"""

from __future__ import annotations

from typing import Any


class AppError(Exception):
    status = 400
    code = "bad_request"

    def __init__(self, message: str, *, details: dict[str, Any] | None = None,
                 retry_after: float | None = None):
        super().__init__(message)
        self.message = message
        self.details = details or {}
        self.retry_after = retry_after

    def payload(self) -> dict[str, Any]:
        body: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details:
            body["details"] = self.details
        return {"error": body}


class Unauthorized(AppError):
    status = 401
    code = "unauthorized"


class Forbidden(AppError):
    status = 403
    code = "forbidden"


class NotFound(AppError):
    status = 404
    code = "not_found"


class Conflict(AppError):
    status = 409
    code = "conflict"


class BudgetExceeded(Conflict):
    code = "budget_exceeded"


class RunClosed(Conflict):
    code = "run_closed"


class RateLimited(AppError):
    status = 429
    code = "rate_limited"

    def __init__(self, message: str, retry_after: float = 1.0, **kw: Any):
        super().__init__(message, retry_after=retry_after, **kw)


class Unprocessable(AppError):
    status = 422
    code = "unprocessable"


class UpstreamError(AppError):
    status = 502
    code = "upstream_error"


class ToolUnavailable(AppError):
    status = 503
    code = "tool_unavailable"


class CircuitOpen(ToolUnavailable):
    code = "circuit_open"

    def __init__(self, message: str, cooldown: float = 1.0):
        super().__init__(message, retry_after=cooldown, details={"cooldown_seconds": cooldown})


class SchemaInvalid(Unprocessable):
    code = "schema_invalid"


class TemplateError(Unprocessable):
    code = "template_error"
