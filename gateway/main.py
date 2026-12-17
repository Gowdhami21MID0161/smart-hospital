"""API gateway for local runs and as the single external entry point in Azure
Container Apps (Azure API Management can sit in front: see infra/apim/).

Routing, JWT validation, rate limiting, request-size limits, correlation id,
gateway.request spans, and the simple web UI."""
from __future__ import annotations

import os
import sys
import time
from collections import defaultdict
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "common"))
from shcommon.auth import decode_token  # noqa: E402
from shcommon.config import service_url  # noqa: E402
from shcommon.context import correlation_id_var, set_correlation_id  # noqa: E402
from shcommon.errors import AppError, error_body  # noqa: E402
from shcommon.logging import setup_logging  # noqa: E402
from shcommon.telemetry import M, inject_headers, setup_telemetry, span  # noqa: E402

import logging  # noqa: E402

SERVICE = "api-gateway"
os.environ.setdefault("SERVICE_NAME", SERVICE)
setup_logging(SERVICE)
setup_telemetry(SERVICE)
log = logging.getLogger("sh")

ROUTES = {name: name for name in ["identity", "patient", "doctor_staff", "appointment", "emr", "lab", "pharmacy",
                                  "billing", "bed_ward", "notification"]}
ROUTES.update({"doctors": "doctor_staff", "beds": "bed_ward"})
AGENTS_URL = os.environ.get("ORCHESTRATOR_URL", "http://127.0.0.1:8100")
PUBLIC = {("identity", "/v1/auth/login"), ("identity", "/v1/auth/register"), ("identity", "/.well-known/jwks.json"), ("doctor_staff", "/v1/departments"),
          ("lab", "/v1/lab/reference-ranges")}
BLOCKED_SUFFIXES = ("/v1/auth/service-token", "/contact", "/critical-alerts/{}/sent")
MAX_BODY = int(os.environ.get("MAX_BODY_BYTES", str(1024 * 1024)))
RATE = float(os.environ.get("RATE_LIMIT_PER_SEC", "30"))
BURST = float(os.environ.get("RATE_LIMIT_BURST", "120"))
LOGIN_PER_MIN = int(os.environ.get("LOGIN_LIMIT_PER_MIN", "20"))
# Behind Container Apps ingress / APIM every request arrives from the proxy's address. With
# TRUST_FORWARDED_FOR=1 the client address is the right-most X-Forwarded-For entry, which the trusted
# proxy appends itself (values a client sends are further left, so they cannot be used to dodge limits).
TRUST_XFF = os.environ.get("TRUST_FORWARDED_FOR", "0") == "1"

_buckets: dict[str, list[float]] = defaultdict(lambda: [BURST, time.time()])
_logins: dict[str, list[float]] = defaultdict(list)
client = httpx.AsyncClient(timeout=30.0)
app = FastAPI(title="Smart Hospital API Gateway", version="1.0")


def _client_ip(request: Request) -> str:
    if TRUST_XFF:
        xff = [x.strip() for x in request.headers.get("x-forwarded-for", "").split(",") if x.strip()]
        if xff:
            return xff[-1]
    return request.client.host if request.client else "unknown"


def _allow(ip: str) -> bool:
    tokens, last = _buckets[ip]
    now = time.time()
    tokens = min(BURST, tokens + (now - last) * RATE)
    if tokens < 1:
        _buckets[ip] = [tokens, now]
        return False
    _buckets[ip] = [tokens - 1, now]
    return True


def _login_allowed(ip: str) -> bool:
    now = time.time()
    _logins[ip] = [t for t in _logins[ip] if now - t < 60]
    if len(_logins[ip]) >= LOGIN_PER_MIN:
        return False
    _logins[ip].append(now)
    return True


def _err(code: str, msg: str, status: int) -> JSONResponse:
    r = JSONResponse(error_body(code, msg), status_code=status)
    r.headers["x-correlation-id"] = correlation_id_var.get() or ""
    return r


@app.get("/health")
def health():
    return {"status": "ok", "service": SERVICE}


@app.get("/ready")
def ready():
    return {"status": "ready"}


@app.api_route("/api/{target}/{path:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH"])
async def proxy(target: str, path: str, request: Request):
    set_correlation_id(request.headers.get("x-correlation-id"))
    ip = _client_ip(request)
    path = "/" + path
    if target == "agents":
        base, svc = AGENTS_URL, "orchestrator"
    elif target in ROUTES:
        svc = ROUTES[target]
        base = service_url(svc)
    else:
        return _err("NOT_FOUND", "Unknown API", 404)
    role = "anonymous"
    with span("gateway.request", route=f"/api/{target}", method=request.method) as sp:
        if not _allow(ip):
            sp.set_attribute("status", 429)
            log.warning("gateway.rate_limited", extra={"reason": "rate_limit"})
            return _err("RATE_LIMITED", "Too many requests", 429)
        if any(path.endswith(sfx) for sfx in BLOCKED_SUFFIXES[:2]) or "/sent" in path:
            sp.set_attribute("status", 404)
            return _err("NOT_FOUND", "Not available through the gateway", 404)
        body = await request.body()
        if len(body) > MAX_BODY:
            return _err("VALIDATION_ERROR", "Request too large", 413)
        if (svc, path) in {("identity", "/v1/auth/login"), ("identity", "/v1/auth/register")} and not _login_allowed(ip):
            M.add("sh.auth.failures", reason="login_rate_limited", service=SERVICE)
            return _err("RATE_LIMITED", "Too many sign-in attempts", 429)
        if (svc, path) not in PUBLIC:
            auth = request.headers.get("authorization", "")
            if not auth.lower().startswith("bearer "):
                M.add("sh.auth.failures", reason="missing", service=SERVICE)
                sp.set_attribute("status", 401)
                return _err("AUTH_INVALID", "Missing bearer token", 401)
            try:
                role = decode_token(auth.split(" ", 1)[1]).role
            except AppError as exc:
                sp.set_attribute("status", exc.status)
                return _err(exc.code, exc.message, exc.status)
        sp.set_attribute("role", role)
        headers = {k: v for k, v in request.headers.items()
                   if k.lower() in ("authorization", "content-type", "accept")}
        headers["x-correlation-id"] = correlation_id_var.get() or ""
        headers["x-forwarded-for"] = ip
        inject_headers(headers)
        try:
            resp = await client.request(request.method, base.rstrip("/") + path, params=request.query_params,
                                        content=body, headers=headers)
        except httpx.HTTPError:
            sp.set_attribute("status", 503)
            log.error("gateway.upstream_unavailable", extra={"dependency": svc, "error_code": "DEP_UNAVAILABLE"})
            return _err("DEP_UNAVAILABLE", f"{svc} is unavailable", 503)
        sp.set_attribute("status", resp.status_code)
        log.info("gateway.request", extra={"operation": f"{request.method} /api/{target}{path}",
                                           "status": resp.status_code, "user_role": role, "target": svc})
        out_headers = {"x-correlation-id": correlation_id_var.get() or ""}
        if "content-type" in resp.headers:
            out_headers["content-type"] = resp.headers["content-type"]
        return Response(resp.content, status_code=resp.status_code, headers=out_headers)


STATIC = Path(__file__).resolve().parent / "static"
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")
