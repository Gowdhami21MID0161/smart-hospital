"""Telemetry privacy probe (acceptance test T9), shared by pytest and check_telemetry_privacy.py.

Runs real requests through the Patient Service in-process with a distinctive synthetic identity,
captures every log line (as the JSON formatter writes it) and every span (name, attributes, events,
including the URL with its query string), then reports where the identity appears.
"""
from __future__ import annotations

import importlib
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

PROBE = {"first_name": "Zephyrine", "last_name": "Quillfeather", "phone": "+91-98765-43210",
         "email": "zephyrine.q@example.test", "address": "42 Probe Lane, Testpur", "dob": "1990-01-02"}
NEEDLES = ["Zephyrine", "Quillfeather", "98765-43210", "9876543210", "zephyrine.q@example.test", "Probe Lane"]


def _spans_text(spans) -> list[str]:
    out = []
    for sp in spans:
        parts = [sp.name, json.dumps(dict(sp.attributes or {}), default=str)]
        for ev in sp.events:
            parts.append(ev.name + json.dumps(dict(ev.attributes or {}), default=str))
        out.append(" ".join(parts))
    return out


def run_probe(tmp_dir: str) -> dict:
    """Returns {"logs": [...], "spans": [...], "findings": [...], "requests": n}."""
    for p in (ROOT / "common", ROOT / "services" / "patient"):
        if str(p) not in sys.path:
            sys.path.insert(0, str(p))
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from shcommon import telemetry
    from shcommon.logging import ContextFilter, JsonFormatter
    from shcommon.testing import auth, setup_test_env

    # a real SDK provider with the production redaction processor, plus an in-memory exporter
    provider = trace.get_tracer_provider()
    if not isinstance(provider, TracerProvider):
        provider = TracerProvider()
        provider.add_span_processor(telemetry.RedactUrlQueryProcessor())
        trace.set_tracer_provider(provider)
        telemetry._configured = True
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    lines: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            lines.append(self.format(record))

    for name in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        del sys.modules[name]
    setup_test_env("patient-service", tmp_dir)
    from fastapi.testclient import TestClient

    mod = importlib.import_module("app.main")  # create_app() configures logging; attach after it
    handler = Capture()
    handler.setFormatter(JsonFormatter())
    handler.addFilter(ContextFilter())
    logging.getLogger("sh").addHandler(handler)
    logging.getLogger("sh").setLevel(logging.DEBUG)
    n = 0
    try:
        with TestClient(mod.app, raise_server_exceptions=False) as c:
            rec = auth("receptionist", sub="u-r1")
            r = c.post("/v1/patients", headers=rec, json=PROBE)
            n += 1
            pid = r.json()["id"]
            for path in (f"/v1/patients?q={PROBE['first_name']}", f"/v1/patients?q={PROBE['phone']}",
                         f"/v1/patients/{pid}", f"/v1/patients/{pid}/contact"):
                c.get(path, headers=rec)
                n += 1
            c.post("/v1/patients", headers=rec, json=PROBE)  # duplicate -> 409 with details
            c.post("/v1/patients", headers=rec, json=PROBE | {"dob": "not-a-date"})  # 422 must not echo input
            c.get(f"/v1/patients/{pid}", headers=auth("patient", sub="u-x", patient_id="P-OTHER"))  # 403, audited
            n += 3
    finally:
        logging.getLogger("sh").removeHandler(handler)
    spans = _spans_text(exporter.get_finished_spans())
    findings = [f"log: {needle!r} in {ln[:160]}" for ln in lines for needle in NEEDLES if needle in ln]
    findings += [f"span: {needle!r} in {sp[:160]}" for sp in spans for needle in NEEDLES if needle in sp]
    return {"logs": lines, "spans": spans, "findings": findings, "requests": n}
