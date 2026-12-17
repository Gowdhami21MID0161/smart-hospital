"""Gateway unit tests: rate limiting, trusted X-Forwarded-For, blocked internal routes."""
import importlib
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def gw(monkeypatch):
    def _load(**env):
        for k, v in {"RATE_LIMIT_PER_SEC": "1", "RATE_LIMIT_BURST": "3", **env}.items():
            monkeypatch.setenv(k, v)
        monkeypatch.syspath_prepend(str(ROOT / "gateway"))
        sys.modules.pop("main", None)
        return importlib.import_module("main")
    yield _load
    sys.modules.pop("main", None)


def test_burst_then_429(gw):
    c = TestClient(gw().app)
    codes = [c.post("/api/identity/v1/auth/service-token").status_code for _ in range(5)]
    assert codes[:3] == [404, 404, 404]  # within the burst: reaches routing (internal route -> 404)
    assert codes[3:] == [429, 429]
    assert c.post("/api/identity/v1/auth/service-token").json()["error"]["code"] == "RATE_LIMITED"


def test_trusted_forwarded_for_gives_each_client_its_own_bucket(gw):
    c = TestClient(gw(TRUST_FORWARDED_FOR="1").app)
    for _ in range(3):
        c.get("/api/identity/v1/auth/service-token", headers={"x-forwarded-for": "10.0.0.1"})
    assert c.get("/api/identity/v1/auth/service-token", headers={"x-forwarded-for": "10.0.0.1"}).status_code == 429
    assert c.get("/api/identity/v1/auth/service-token", headers={"x-forwarded-for": "10.0.0.2"}).status_code == 404
    # a client cannot dodge the limit by prepending its own value: the proxy-appended entry counts
    assert c.get("/api/identity/v1/auth/service-token", headers={"x-forwarded-for": "1.2.3.4, 10.0.0.1"}).status_code == 429


def test_forwarded_for_ignored_unless_trusted(gw):
    c = TestClient(gw().app)
    for i in range(3):
        c.get("/api/identity/v1/auth/service-token", headers={"x-forwarded-for": f"10.0.0.{i}"})
    assert c.get("/api/identity/v1/auth/service-token", headers={"x-forwarded-for": "10.9.9.9"}).status_code == 429


def test_internal_routes_not_exposed(gw):
    c = TestClient(gw(RATE_LIMIT_BURST="100").app)
    assert c.post("/api/identity/v1/auth/service-token", json={}).status_code == 404
    assert c.get("/api/patient/v1/patients/P-1001/contact").status_code == 404
