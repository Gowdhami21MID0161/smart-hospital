"""Outbound HTTP with timeouts, retries with backoff and a circuit breaker.
Correlation id, trace context and the caller's token travel with every call."""
from __future__ import annotations

import logging
import random
import threading
import time

import httpx

from .config import get_settings, service_url
from .context import get_correlation_id
from .errors import AppError, DependencyTimeout, DependencyUnavailable
from .telemetry import M, inject_headers

log = logging.getLogger("sh")


class CircuitBreaker:
    def __init__(self, name: str, threshold: int = 5, reset_after: float = 30.0) -> None:
        self.name, self.threshold, self.reset_after = name, threshold, reset_after
        self.failures = 0
        self.opened_at: float | None = None
        self.lock = threading.Lock()

    def allow(self) -> bool:
        with self.lock:
            if self.opened_at is None:
                return True
            if time.time() - self.opened_at >= self.reset_after:
                return True  # half-open: let one call through
            return False

    def success(self) -> None:
        with self.lock:
            if self.opened_at is not None:
                log.info("circuit.closed", extra={"dependency": self.name})
                M.add("sh.circuit_breaker.events", dependency=self.name, state="closed")
            self.failures, self.opened_at = 0, None

    def failure(self) -> None:
        with self.lock:
            self.failures += 1
            if self.failures >= self.threshold and self.opened_at is None:
                self.opened_at = time.time()
                log.warning("circuit.open", extra={"dependency": self.name, "error_code": "DEP_UNAVAILABLE"})
                M.add("sh.circuit_breaker.events", dependency=self.name, state="open")
            elif self.opened_at is not None:
                self.opened_at = time.time()


_breakers: dict[str, CircuitBreaker] = {}


class ServiceClient:
    def __init__(self, name: str, base_url: str | None = None, timeout: float = 5.0, retries: int = 2) -> None:
        self.name = name
        self.base_url = (base_url or service_url(name)).rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.breaker = _breakers.setdefault(self.base_url, CircuitBreaker(name))

    def request(self, method: str, path: str, token: str | None = None, json=None, params=None,
                idempotent: bool | None = None, headers: dict | None = None):
        if not self.breaker.allow():
            raise DependencyUnavailable(f"{self.name} unavailable (circuit open)")
        idem = method.upper() in ("GET", "PUT", "DELETE") if idempotent is None else idempotent
        attempts = self.retries + 1 if idem else 1
        hdrs = {"x-correlation-id": get_correlation_id()}
        if token:
            hdrs["authorization"] = f"Bearer {token}"
        if headers:
            hdrs.update(headers)
        inject_headers(hdrs)
        last_exc: Exception | None = None
        for attempt in range(attempts):
            try:
                resp = httpx.request(method, self.base_url + path, json=json, params=params, headers=hdrs,
                                     timeout=self.timeout)
                if resp.status_code >= 500:
                    raise httpx.HTTPStatusError("server error", request=resp.request, response=resp)
                self.breaker.success()
                if resp.status_code >= 400:
                    try:
                        err = resp.json().get("error", {})
                    except Exception:
                        err = {}
                    raise AppError(err.get("message", "dependency rejected request"),
                                   code=err.get("code", "DEP_REJECTED"), status=resp.status_code,
                                   details=err.get("details"))
                return resp.json() if resp.content else None
            except AppError:
                raise
            except httpx.TimeoutException as exc:
                last_exc = exc
                self.breaker.failure()
            except (httpx.HTTPError, OSError) as exc:
                last_exc = exc
                self.breaker.failure()
            if attempt < attempts - 1:
                time.sleep(min(0.2 * (2 ** attempt) + random.random() * 0.1, 2.0))
        log.warning("dependency.failed", extra={"dependency": self.name, "error_code": "DEP_UNAVAILABLE"})
        if isinstance(last_exc, httpx.TimeoutException):
            raise DependencyTimeout(f"{self.name} timed out")
        raise DependencyUnavailable(f"{self.name} unavailable")

    def get(self, path: str, **kw):
        return self.request("GET", path, **kw)

    def post(self, path: str, **kw):
        return self.request("POST", path, **kw)

    def put(self, path: str, **kw):
        return self.request("PUT", path, **kw)


class ServiceTokenProvider:
    """Client-credentials token for service-to-service calls made without a user
    (event consumers, schedulers). In Azure this would be a managed-identity token."""

    def __init__(self) -> None:
        self.token: str | None = None
        self.expires = 0.0
        self.lock = threading.Lock()

    def get(self) -> str:
        with self.lock:
            if self.token and time.time() < self.expires - 60:
                return self.token
            s = get_settings()
            data = ServiceClient("identity").post(
                "/v1/auth/service-token",
                json={"client_id": s.service_client_id, "client_secret": s.service_client_secret,
                      "service": s.service_name}, idempotent=True)
            self.token = data["access_token"]
            self.expires = time.time() + int(data.get("expires_in", 900))
            return self.token


service_tokens = ServiceTokenProvider()
