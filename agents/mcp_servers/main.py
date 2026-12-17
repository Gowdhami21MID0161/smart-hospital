"""MCP servers: each microservice's curated tools, exposed over MCP Streamable
HTTP at /mcp/{server}. Agents never touch databases; tools call the service
APIs with the CALLER'S token, so the service enforces role and patient scope.
The x-agent-name header is checked against the per-agent tool allow-list."""
from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

from fastapi import FastAPI, Request
from pydantic import BaseModel, Field

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shagents.guardrails import tool_allowed  # noqa: E402
from shagents.protocols import MCPServer, ToolError  # noqa: E402
from shcommon.auth import decode_token  # noqa: E402
from shcommon.context import set_correlation_id, user_role_var  # noqa: E402
from shcommon.errors import AppError  # noqa: E402
from shcommon.http import ServiceClient  # noqa: E402
from shcommon.logging import setup_logging  # noqa: E402
from shcommon.telemetry import M, instrument_app, setup_telemetry  # noqa: E402

SERVICE = "mcp-servers"
os.environ.setdefault("SERVICE_NAME", SERVICE)
setup_logging(SERVICE)
setup_telemetry(SERVICE)
log = logging.getLogger("sh")
audit_log = logging.getLogger("sh.audit")

api = {n: ServiceClient(n, timeout=8.0) for n in ["patient", "appointment", "emr", "lab", "pharmacy", "billing",
                                                   "bed_ward", "notification"]}


def authorize(request: Request, server: str, tool: str) -> dict:
    set_correlation_id(request.headers.get("x-correlation-id"))
    agent = request.headers.get("x-agent-name", "")
    full = f"{server}.{tool}"
    if not tool_allowed(agent, full):
        M.add("sh.agent.guardrail_blocks", agent=agent or "unknown", rule="tool_not_allowed")
        log.warning("mcp.tool_denied", extra={"agent": agent, "tool": full, "error_code": "AUTH_FORBIDDEN"})
        raise PermissionError(f"Tool {full} not allowed for agent '{agent}'")
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        raise PermissionError("Missing caller identity")
    try:
        p = decode_token(auth.split(" ", 1)[1])
    except AppError:
        raise PermissionError("Invalid caller identity")
    user_role_var.set(p.role)
    audit_log.info("mcp.tool_call", extra={"audit": True, "agent": agent, "tool": full, "user_role": p.role})
    return {"agent": agent, "token": p.token, "role": p.role, "patient_id": p.patient_id, "staff_id": p.staff_id}


def call(service: str, method: str, path: str, ctx: dict, **kw):
    try:
        return api[service].request(method, path, token=ctx["token"], **kw)
    except AppError as exc:
        raise ToolError(f"{exc.code}: {exc.message}")


# ------------------------------------------------------------------ appointment
appointment = MCPServer("appointment-mcp")


class SearchSlots(BaseModel):
    department: str
    date: str = Field(description="YYYY-MM-DD")
    part_of_day: str | None = Field(None, description="morning | afternoon | evening")


@appointment.tool("search_slots", SearchSlots, "Return free appointment slots for a department on a date.")
def search_slots(a: SearchSlots, ctx):
    params = {"department": a.department, "date": a.date, "limit": 10}
    if a.part_of_day:
        params["part_of_day"] = a.part_of_day
    return call("appointment", "GET", "/v1/appointments/search-slots", ctx, params=params)


class Book(BaseModel):
    slot_id: str
    patient_id: str
    confirmed: bool = Field(description="Must be true: the patient explicitly confirmed this slot")


@appointment.tool("book_appointment", Book, "Book a slot. Only allowed when the patient has explicitly confirmed.",
                  write=True)
def book_appointment(a: Book, ctx):
    if not a.confirmed:
        raise ToolError("Patient confirmation required")
    return call("appointment", "POST", "/v1/appointments", ctx,
                json={"patient_id": a.patient_id, "slot_id": a.slot_id, "channel": "agent"})


class Reschedule(BaseModel):
    appointment_id: str
    slot_id: str
    confirmed: bool


@appointment.tool("reschedule", Reschedule, "Move an appointment to a new slot after patient confirmation.", write=True)
def reschedule(a: Reschedule, ctx):
    if not a.confirmed:
        raise ToolError("Patient confirmation required")
    return call("appointment", "PUT", f"/v1/appointments/{a.appointment_id}", ctx, json={"slot_id": a.slot_id})


class Cancel(BaseModel):
    appointment_id: str
    confirmed: bool


@appointment.tool("cancel", Cancel, "Cancel an appointment after patient confirmation.", write=True)
def cancel(a: Cancel, ctx):
    if not a.confirmed:
        raise ToolError("Patient confirmation required")
    return call("appointment", "POST", f"/v1/appointments/{a.appointment_id}/cancel", ctx, idempotent=False)


class MyAppts(BaseModel):
    patient_id: str


@appointment.tool("list_my_appointments", MyAppts, "List a patient's appointments (own records only).")
def list_my_appointments(a: MyAppts, ctx):
    return call("appointment", "GET", "/v1/appointments", ctx, params={"patient_id": a.patient_id})


# ------------------------------------------------------------------ patient-lite
patient = MCPServer("patient-lite-mcp")


class PatientRef(BaseModel):
    patient_id: str


@patient.tool("get_patient_contact", PatientRef, "Return the patient's preferred channel and language (no contact values).")
def get_patient_contact(a: PatientRef, ctx):
    p = call("patient", "GET", f"/v1/patients/{a.patient_id}", ctx)
    return {"patient_id": p["id"], "preferred_channel": p.get("preferred_channel"),
            "preferred_language": p.get("preferred_language")}


# ------------------------------------------------------------------ emr (read + drafts)
emr = MCPServer("emr-mcp")


class EncRef(BaseModel):
    encounter_id: str


@emr.tool("get_encounter", EncRef, "Return a recorded encounter (complaints, vitals, notes, orders, prescriptions).")
def get_encounter(a: EncRef, ctx):
    return call("emr", "GET", f"/v1/encounters/{a.encounter_id}", ctx)


@emr.tool("get_vitals", EncRef, "Return recorded vitals of an encounter.")
def get_vitals(a: EncRef, ctx):
    return call("emr", "GET", f"/v1/encounters/{a.encounter_id}/vitals", ctx)


@emr.tool("get_orders", EncRef, "Return the lab orders of an encounter.")
def get_orders(a: EncRef, ctx):
    return {"items": call("emr", "GET", f"/v1/encounters/{a.encounter_id}", ctx)["lab_orders"]}


@emr.tool("get_allergies", PatientRef, "Return a patient's recorded allergies.")
def get_allergies(a: PatientRef, ctx):
    return call("emr", "GET", f"/v1/patients/{a.patient_id}/allergies", ctx)


class TriageNote(BaseModel):
    encounter_id: str
    text: str = Field(max_length=4000)


@emr.tool("create_triage_note", TriageNote, "Save an AI-generated triage suggestion as a triage note.", write=True)
def create_triage_note(a: TriageNote, ctx):
    return call("emr", "POST", f"/v1/encounters/{a.encounter_id}/notes", ctx,
                json={"text": a.text, "kind": "triage", "ai_generated": True})


class SummaryDraft(BaseModel):
    encounter_id: str
    kind: str
    content: str
    sources: list[str] = Field(default_factory=list)


@emr.tool("save_summary_draft", SummaryDraft, "Save a summary as a DRAFT for doctor approval.", write=True)
def save_summary_draft(a: SummaryDraft, ctx):
    return call("emr", "POST", f"/v1/encounters/{a.encounter_id}/summaries", ctx,
                json={"kind": a.kind, "content": a.content, "sources": a.sources})


# ------------------------------------------------------------------ lab
lab = MCPServer("lab-mcp")


class OrderRef(BaseModel):
    order_id: str


@lab.tool("get_result", OrderRef, "Return the results of a lab order with flags.")
def get_result(a: OrderRef, ctx):
    return call("lab", "GET", f"/v1/lab/orders/{a.order_id}", ctx)


class CodeRef(BaseModel):
    code: str


@lab.tool("get_reference_range", CodeRef, "Return the reference range of a test code.")
def get_reference_range(a: CodeRef, ctx):
    return call("lab", "GET", f"/v1/lab/reference-ranges/{a.code}", ctx)


class NotifyDoctor(BaseModel):
    alert_id: str
    doctor_id: str
    order_id: str
    test: str


@lab.tool("notify_doctor", NotifyDoctor, "Send a critical-value alert to the ordering doctor (L3).", write=True)
def notify_doctor(a: NotifyDoctor, ctx):
    return call("notification", "POST", "/v1/notifications", ctx, idempotent=True,
                json={"recipient_type": "doctor", "recipient_id": a.doctor_id, "template": "critical_lab_alert",
                      "params": {"order_id": a.order_id, "test": a.test, "alert_id": a.alert_id},
                      "priority": "high", "channel": "pager", "dedupe_key": f"critical:{a.alert_id}"})


class AlertRef(BaseModel):
    alert_id: str


@lab.tool("mark_alert_sent", AlertRef, "Record that a critical alert was delivered.", write=True)
def mark_alert_sent(a: AlertRef, ctx):
    return call("lab", "POST", f"/v1/lab/critical-alerts/{a.alert_id}/sent", ctx, idempotent=True)


class ExplanationDraft(BaseModel):
    order_id: str
    content: str


@lab.tool("save_explanation_draft", ExplanationDraft, "Save a patient explanation as a DRAFT (doctor releases).", write=True)
def save_explanation_draft(a: ExplanationDraft, ctx):
    return call("lab", "POST", f"/v1/lab/orders/{a.order_id}/explanations", ctx, json={"content": a.content})


# ------------------------------------------------------------------ pharmacy
pharmacy = MCPServer("pharmacy-mcp")


class RxRef(BaseModel):
    prescription_id: str


@pharmacy.tool("get_prescription", RxRef, "Return a prescription from the pharmacy verification queue.")
def get_prescription(a: RxRef, ctx):
    return call("pharmacy", "GET", f"/v1/pharmacy/queue/{a.prescription_id}", ctx)


class DrugRef(BaseModel):
    drug: str


@pharmacy.tool("check_stock", DrugRef, "Return stock level of a drug.")
def check_stock(a: DrugRef, ctx):
    try:
        return api["pharmacy"].get(f"/v1/pharmacy/stock/{a.drug.lower()}", token=ctx["token"])
    except AppError as exc:
        if exc.status == 404:
            return {"error": "not_in_formulary", "drug": a.drug}
        raise ToolError(exc.code)


class Warnings(BaseModel):
    prescription_id: str
    warnings: list[dict]


@pharmacy.tool("save_safety_warnings", Warnings, "Store safety warnings for the pharmacist (cannot verify or dispense).",
               write=True)
def save_safety_warnings(a: Warnings, ctx):
    return call("pharmacy", "POST", f"/v1/pharmacy/queue/{a.prescription_id}/safety-check", ctx,
                json={"warnings": a.warnings}, idempotent=True)


# ------------------------------------------------------------------ billing
billing = MCPServer("billing-mcp")


class InvRef(BaseModel):
    invoice_id: str


@billing.tool("get_invoice", InvRef, "Return an invoice with its line items.")
def get_invoice(a: InvRef, ctx):
    return call("billing", "GET", f"/v1/invoices/{a.invoice_id}", ctx)


@billing.tool("get_charges", PatientRef, "Return uninvoiced charges of a patient.")
def get_charges(a: PatientRef, ctx):
    return call("billing", "GET", "/v1/charges", ctx, params={"patient_id": a.patient_id})


class Precheck(BaseModel):
    invoice_id: str
    documents: list[str] = Field(default_factory=list)
    policy_number: str | None = None


@billing.tool("precheck_claim", Precheck, "Pre-check an insurance claim against the insurer rules.")
def precheck_claim(a: Precheck, ctx):
    return call("billing", "POST", "/v1/claims/precheck", ctx, idempotent=True, json=a.model_dump())


# ------------------------------------------------------------------ operations metrics
operations = MCPServer("operations-mcp")


class Empty(BaseModel):
    pass


@operations.tool("get_occupancy", Empty, "Bed occupancy by ward.")
def get_occupancy(a: Empty, ctx):
    return call("bed_ward", "GET", "/v1/occupancy", ctx)


@operations.tool("get_waiting_times", Empty, "Average OPD waiting time by department today.")
def get_waiting_times(a: Empty, ctx):
    return call("emr", "GET", "/v1/stats/waits", ctx)


@operations.tool("get_stock_alerts", Empty, "Medicines at or below reorder level.")
def get_stock_alerts(a: Empty, ctx):
    return call("pharmacy", "GET", "/v1/pharmacy/stock", ctx, params={"low": "true"})


@operations.tool("query_metrics", Empty, "Appointment and lab aggregates for today.")
def query_metrics(a: Empty, ctx):
    return {"appointments": call("appointment", "GET", "/v1/stats", ctx),
            "lab": call("lab", "GET", "/v1/lab/stats", ctx)}


SERVERS = {"appointment": appointment, "patient": patient, "emr": emr, "lab": lab, "pharmacy": pharmacy,
           "billing": billing, "operations": operations}

app = FastAPI(title="Smart Hospital MCP servers", version="1.0")
instrument_app(app)
for key, srv in SERVERS.items():
    app.include_router(srv.router(f"/mcp/{key}", authorize))


@app.get("/health")
def health():
    return {"status": "ok", "servers": list(SERVERS)}


@app.get("/ready")
def ready():
    return {"status": "ready"}
