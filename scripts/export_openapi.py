"""Export each service's OpenAPI document and (re)generate the per-service READMEs.

    python scripts/export_openapi.py

Writes docs/openapi/<service>.json and services/<service>/README.md. The READMEs are built from the
live route table and from the code (events produced with emit(), events consumed with @consumer.on),
so they cannot drift from the implementation. No services need to be running.
"""
from __future__ import annotations

import ast
import importlib
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "common"), str(ROOT / "agents")]
OUT = ROOT / "docs" / "openapi"

SERVICES = {
    "identity": ("Identity Service", "Sign-in, RS256 JWT issuing, JWKS, roles, user administration, sign-in audit.",
                 "identity_db", "Team member 1"),
    "patient": ("Patient Service", "Registration, demographics, consent, patient search; the only owner of contact data.",
                "patient_db", "Team member 1"),
    "doctor_staff": ("Doctor and Staff Service", "Departments, doctors, schedules and the slot calendar.",
                     "doctor_staff_db", "Team member 2"),
    "appointment": ("Appointment Service", "Booking, rescheduling, cancellation, check-in, waiting list and no-shows. "
                    "Double booking is prevented by a unique slot lock (T1).", "appointment_db", "Team member 2"),
    "emr": ("EMR Service", "Encounters, vitals, versioned notes, diagnoses, allergies, lab orders, prescriptions and "
            "doctor-approved summaries.", "emr_db", "Team member 3"),
    "lab": ("Lab Service", "Lab orders, results with reference ranges, critical-value detection and escalation, "
            "doctor-approved patient explanations.", "lab_db", "Team member 3"),
    "pharmacy": ("Pharmacy Service", "Prescription queue, safety checks (allergy, interaction, dose), verification, "
                 "dispensing and stock.", "pharmacy_db", "Team member 4"),
    "bed_ward": ("Bed and Ward Service", "Beds, admissions, transfers, discharge and cancellation (the admission saga), "
                 "occupancy.", "bed_ward_db", "Team member 4"),
    "billing": ("Billing Service", "Charges from clinical events, invoices with PDF, payments, insurance claim "
                "pre-check and submission.", "billing_db", "Team member 5"),
    "notification": ("Notification Service", "Templates, reminders, urgent alerts, mock SMS/e-mail channel with "
                     "retries, failed-work redrive.", "notification_db", "Team member 5"),
}


def _purge() -> None:
    for name in [m for m in sys.modules if m == "app" or m.startswith("app.")]:
        del sys.modules[name]
    from shcommon.db import Base

    keep = {"outbox", "inbox", "audit_log", "processed_events"}
    for key in list(Base.metadata.tables):
        if key not in keep and not key.startswith("outbox") and not key.startswith("inbox"):
            Base.metadata.remove(Base.metadata.tables[key])


def events_of(src: Path) -> tuple[list[str], list[str]]:
    tree = ast.parse(src.read_text(encoding="utf-8"))
    produced, consumed = set(), set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "emit"
                and len(node.args) > 1 and isinstance(node.args[1], ast.Constant)):
            produced.add(node.args[1].value)
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "on"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "consumer"
                and node.args and isinstance(node.args[0], ast.Constant)):
            consumed.add(node.args[0].value)
    return sorted(produced), sorted(consumed)


def roles_of(op: dict) -> str:
    return op.get("x-roles", "")


def readme(name: str, spec: dict, produced: list[str], consumed: list[str]) -> str:
    from shcommon.events import EVENT_TOPICS

    title, desc, db, owner = SERVICES[name]
    gw = f"/api/{name}"
    first = next((k for k in spec["paths"] if k not in ("/health", "/ready")), "/health")
    rows = []
    for path, ops in spec["paths"].items():
        if path in ("/health", "/ready"):
            continue
        for method, op in ops.items():
            rows.append(f"| `{method.upper()}` | `{path}` | {op.get('summary', '')} |")
    lines = [f"# {title}", "", desc, "",
             f"* **Owner:** {owner}", f"* **Database:** `{db}` (database-per-service; no other service reads it)",
             f"* **Through the gateway:** `{gw}` + the paths below (e.g. `{gw}{first}`)",
             f"* **OpenAPI:** [`docs/openapi/{name}.json`](../../docs/openapi/{name}.json), or `/docs` on the running service",
             "* **Health:** `GET /health` (liveness), `GET /ready` (database reachable)", "",
             "## Endpoints", "", "| Method | Path | Summary |", "|---|---|---|", *rows, "",
             "## Events", "",
             "| Direction | Event | Topic |", "|---|---|---|"]
    lines += [f"| publishes | `{e}` | `{EVENT_TOPICS[e]}` |" for e in produced]
    lines += [f"| consumes | `{e}` | `{EVENT_TOPICS[e]}` |" for e in consumed]
    if not produced and not consumed:
        lines.append("| — | none | — |")
    lines += ["", "Events are written to the outbox in the same transaction as the change and relayed to Service Bus. "
              "Consumers are idempotent: the inbox table remembers processed `event_id`s. Schemas: "
              "[`events/schemas`](../../events/schemas).", "",
              "## Run and test", "", "```powershell",
              f"cd services/{name}; ..\\..\\..\\.venv\\Scripts\\python -m uvicorn app.main:app --port 8000   # or scripts/run_local.py",
              f"..\\..\\..\\.venv\\Scripts\\python -m pytest services/{name}   # from the repo root",
              "```", "",
              "Configuration comes from environment variables (see the root README): `DATABASE_URL`, `EVENT_BUS`, "
              "`JWT_PUBLIC_KEY_URL`, `<SERVICE>_URL` for dependencies, `APPLICATIONINSIGHTS_CONNECTION_STRING`.", "",
              "_This README is generated by `scripts/export_openapi.py`._", ""]
    return "\n".join(lines)


def main() -> None:
    from fastapi.testclient import TestClient  # noqa: F401  (ensures fastapi is importable)
    from shcommon.testing import setup_test_env

    OUT.mkdir(parents=True, exist_ok=True)
    os.environ["OTEL_SDK_DISABLED"] = "true"
    tmp = tempfile.mkdtemp()
    for name in SERVICES:
        _purge()
        sys.path.insert(0, str(ROOT / "services" / name))
        setup_test_env(name.replace("_", "-") + "-service", tmp)
        mod = importlib.import_module("app.main")
        spec = mod.app.openapi()
        sys.path.remove(str(ROOT / "services" / name))
        (OUT / f"{name}.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
        produced, consumed = events_of(ROOT / "services" / name / "app" / "main.py")
        (ROOT / "services" / name / "README.md").write_text(readme(name, spec, produced, consumed), encoding="utf-8")
        n = sum(len(v) for k, v in spec["paths"].items() if k not in ("/health", "/ready"))
        print(f"{name:<13} {n:>3} operations, publishes {len(produced)}, consumes {len(consumed)}")
    _purge()
    sys.path.insert(0, str(ROOT / "agents"))
    for label, modname in (("orchestrator", "orchestrator.main"), ("gateway", None)):
        try:
            if modname:
                spec = importlib.import_module(modname).app.openapi()
            else:
                sys.path.insert(0, str(ROOT / "gateway"))
                spec = importlib.import_module("main").app.openapi()
            (OUT / f"{label}.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
            print(f"{label:<13} exported")
        except Exception as exc:  # pragma: no cover
            print(f"{label:<13} skipped ({type(exc).__name__}: {exc})")


if __name__ == "__main__":
    main()
