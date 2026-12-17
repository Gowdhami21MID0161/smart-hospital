"""Shared pytest fixtures.

Every microservice is a package called `app` inside services/<name>/, so a fixture loads one service at a
time: it clears previously imported `app.*` modules, points the service at a fresh SQLite file, uses the
in-memory event bus and a test RSA key, and returns a started TestClient. Calls to other services are
stubbed per test with monkeypatch.
"""
from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
for p in (ROOT / "common", ROOT / "agents"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

from shcommon.testing import auth, setup_test_env  # noqa: E402

SCHEMAS = ROOT / "events" / "schemas"


import shcommon.audit  # noqa: E402,F401  (register the shared tables first)
import shcommon.events  # noqa: E402,F401
from shcommon.db import Base  # noqa: E402

_SHARED_TABLES = set(Base.metadata.tables)


def _purge_app_modules() -> None:
    """Forget the previously loaded service: its modules and the tables it added to the shared metadata."""
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    for key in list(Base.metadata.tables):
        if key not in _SHARED_TABLES:
            Base.metadata.remove(Base.metadata.tables[key])


class ServiceHandle:
    def __init__(self, module, client):
        self.module = module
        self.client = client

    # --- helpers used by many tests
    def outbox(self, event_type: str | None = None) -> list[dict]:
        from shcommon.db import get_db
        from shcommon.events import Outbox
        from sqlalchemy import select

        with get_db().session() as s:
            rows = s.scalars(select(Outbox).order_by(Outbox.created_at)).all()
            envs = [json.loads(r.payload) for r in rows]
        return [e for e in envs if event_type is None or e["event_type"] == event_type]

    def deliver(self, env: dict) -> str:
        """Feed an event to this service's consumer exactly as the bus would."""
        from shcommon.db import get_db

        return self.module.consumer.dispatch(get_db(), env)


@pytest.fixture
def load_service(tmp_path, monkeypatch):
    """load_service("appointment") -> ServiceHandle with .client (TestClient) and .module (app.main)."""
    started = []

    def _load(name: str) -> ServiceHandle:
        from fastapi.testclient import TestClient

        _purge_app_modules()
        svc_dir = ROOT / "services" / name
        monkeypatch.syspath_prepend(str(svc_dir))
        setup_test_env(name.replace("_", "-") + "-service", tmp_path)
        module = importlib.import_module("app.main")
        client = TestClient(module.app, raise_server_exceptions=False)
        client.__enter__()  # runs lifespan: create tables + seed data
        started.append(client)
        return ServiceHandle(module, client)

    yield _load
    for c in started:
        c.__exit__(None, None, None)
    _purge_app_modules()


@pytest.fixture
def event_schema():
    def _get(event_type: str) -> dict:
        return json.loads((SCHEMAS / f"{event_type}.v1.json").read_text(encoding="utf-8"))
    return _get


@pytest.fixture
def assert_valid_event(event_schema):
    import jsonschema

    def _check(env: dict) -> None:
        jsonschema.validate(env, event_schema(env["event_type"]), cls=jsonschema.Draft202012Validator)
    return _check


def make_event(event_type: str, data: dict, patient_id: str | None = None) -> dict:
    from shcommon.events import build_envelope

    return build_envelope(event_type, data, patient_id)


__all__ = ["auth", "make_event"]
