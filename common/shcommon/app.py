"""Service template: every service is created through create_app() so it gets the
same standards (health/ready probes, correlation id, error format, telemetry,
outbox relay and consumers)."""
from __future__ import annotations

import logging
import os
import time
from contextlib import asynccontextmanager
from typing import Callable, Iterable

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from .config import get_settings
from .context import correlation_id_var, set_correlation_id, user_role_var
from .db import init_db
from .errors import error_body, install_error_handlers
from .events import Consumer, get_bus, start_relay
from .logging import setup_logging
from .telemetry import instrument_app, setup_telemetry

log = logging.getLogger("sh")


class CorrelationIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        set_correlation_id(request.headers.get("x-correlation-id"))
        user_role_var.set(None)
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            log.exception("request.crashed")
            response = JSONResponse(error_body("INTERNAL_ERROR", "Unexpected error"), status_code=500)
        duration = round((time.perf_counter() - start) * 1000, 1)
        response.headers["x-correlation-id"] = correlation_id_var.get() or ""
        if request.url.path not in ("/health", "/ready"):
            log.info("http.request", extra={"operation": f"{request.method} {request.url.path}",
                                            "status": response.status_code, "duration_ms": duration})
        return response


def create_app(service_name: str, routers: Iterable[APIRouter], *, consumer: Consumer | None = None,
               on_startup: Callable[[], None] | None = None, background: Iterable[Callable[[], None]] = (),
               relay: bool = True, title: str | None = None, description: str = "") -> FastAPI:
    os.environ.setdefault("SERVICE_NAME", service_name)
    settings = get_settings()
    settings.service_name = service_name
    setup_logging(service_name, settings.log_level)
    setup_telemetry(service_name)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db = init_db(service_name.replace("-service", ""), settings.database_url)
        db.create_all()
        if on_startup:
            on_startup()
        if os.environ.get("DISABLE_WORKERS") != "1":
            if relay:
                start_relay(db)
            if consumer:
                consumer.start(db)
            for fn in background:
                fn()
        log.info("service.started")
        yield
        log.info("service.stopping")

    app = FastAPI(title=title or service_name, version="1.0", description=description, lifespan=lifespan)
    app.add_middleware(CorrelationIdMiddleware)
    install_error_handlers(app)
    instrument_app(app)

    @app.get("/health", tags=["ops"])
    def health():
        return {"status": "ok", "service": service_name}

    @app.get("/ready", tags=["ops"])
    def ready():
        from .db import get_db

        checks = {}
        try:
            get_db().ping()
            checks["database"] = "ok"
        except Exception:
            checks["database"] = "down"
        if relay or consumer:
            try:
                get_bus().ping()
                checks["event_bus"] = "ok"
            except Exception:
                checks["event_bus"] = "down"
        ok = all(v == "ok" for v in checks.values())
        return JSONResponse({"status": "ready" if ok else "not_ready", "checks": checks},
                            status_code=200 if ok else 503)

    for r in routers:
        app.include_router(r)
    return app
