"""Error taxonomy (section 7.9) and the consistent error response format."""
from __future__ import annotations

import logging

from sqlalchemy.exc import OperationalError
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from .context import get_correlation_id

log = logging.getLogger("sh")


class AppError(Exception):
    code = "INTERNAL_ERROR"
    status = 500

    def __init__(self, message: str = "", code: str | None = None, status: int | None = None, details=None):
        super().__init__(message or self.code)
        self.message = message or self.code
        if code:
            self.code = code
        if status:
            self.status = status
        self.details = details


class NotFound(AppError):
    code, status = "NOT_FOUND", 404


class Conflict(AppError):
    code, status = "DB_CONFLICT", 409


class ValidationFailed(AppError):
    code, status = "VALIDATION_ERROR", 422


class Unauthorized(AppError):
    code, status = "AUTH_INVALID", 401


class Forbidden(AppError):
    code, status = "AUTH_FORBIDDEN", 403


class DependencyUnavailable(AppError):
    code, status = "DEP_UNAVAILABLE", 503


class DependencyTimeout(AppError):
    code, status = "DEP_TIMEOUT", 504


class GuardrailBlocked(AppError):
    code, status = "GUARDRAIL_BLOCKED", 422


class ConfigError(AppError):
    code, status = "CONFIG_ERROR", 500


def error_body(code: str, message: str, details=None) -> dict:
    body = {"error": {"code": code, "message": message, "correlation_id": get_correlation_id()}}
    if details is not None:
        body["error"]["details"] = details
    return body


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError):
        s = trace.get_current_span()
        s.set_attribute("error_code", exc.code)
        if exc.status >= 500:
            s.set_status(Status(StatusCode.ERROR))
            log.error("request.failed", extra={"error_code": exc.code, "operation": f"{request.method} {request.url.path}"})
        else:
            log.info("request.rejected", extra={"error_code": exc.code, "status": exc.status,
                                                "operation": f"{request.method} {request.url.path}"})
        return JSONResponse(error_body(exc.code, exc.message, exc.details), status_code=exc.status)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        # do not echo the input back (may contain personal data)
        details = [{"loc": e.get("loc"), "msg": e.get("msg")} for e in exc.errors()]
        return JSONResponse(error_body("VALIDATION_ERROR", "Invalid request", details), status_code=422)

    @app.exception_handler(OperationalError)
    async def _db_error(request: Request, exc: OperationalError):
        # connection lost / database unavailable: retryable, so 503 (case study 7.9 DB_ERROR)
        s = trace.get_current_span()
        s.set_attribute("error_code", "DB_ERROR")
        s.set_status(Status(StatusCode.ERROR))
        log.error("request.failed", extra={"error_code": "DB_ERROR", "detail": type(exc.orig).__name__,
                                           "operation": f"{request.method} {request.url.path}"})
        return JSONResponse(error_body("DB_ERROR", "Database unavailable, please retry"), status_code=503,
                            headers={"Retry-After": "2"})

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        s = trace.get_current_span()
        s.record_exception(exc)
        s.set_status(Status(StatusCode.ERROR))
        log.exception("request.unhandled", extra={"error_code": "INTERNAL_ERROR",
                                                  "operation": f"{request.method} {request.url.path}"})
        return JSONResponse(error_body("INTERNAL_ERROR", "Unexpected error"), status_code=500)
