"""Notification Service: templates, scheduling (24 h and 2 h reminders), mock
SMS / e-mail providers, delivery status, retries and idempotency (NOT-1).

Idempotency: every notification has a dedupe_key (event id + template) with a
unique constraint, so a repeated event never sends two messages."""
from __future__ import annotations

import logging
import os
import random
import threading
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import DateTime, JSON, String, Text, case, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from shcommon.app import create_app
from shcommon.audit import audit
from shcommon.auth import Principal, ensure_patient_scope, require_role
from shcommon.context import new_id
from shcommon.db import Base, FailedWork, get_db, get_session, utcnow
from shcommon.errors import NotFound
from shcommon.events import Consumer
from shcommon.http import ServiceClient, service_tokens
from shcommon.privacy import patient_ref
from shcommon.telemetry import M, span

log = logging.getLogger("sh")
MOCK_FAILURE_RATE = float(os.environ.get("MOCK_FAILURE_RATE", "0.0"))
MAX_ATTEMPTS = 5
patients_api = ServiceClient("patient", timeout=3.0)

TEMPLATES = {
    "appointment_confirmed": "Hello {first_name}, your appointment with {doctor} ({department}) is confirmed for {slot}. Ref {appointment_id}.",
    "appointment_reminder_24h": "Reminder: you have an appointment tomorrow at {slot} ({department}). Ref {appointment_id}.",
    "appointment_reminder_2h": "Reminder: your appointment is in 2 hours at {slot} ({department}). Ref {appointment_id}.",
    "appointment_rescheduled": "Your appointment {appointment_id} has been moved to {slot}.",
    "appointment_cancelled": "Your appointment {appointment_id} on {slot} has been cancelled.",
    "waiting_list_offer": "A slot is now available in {department}. Reply or open the portal to book it.",
    "lab_result_ready": "Your lab results for order {order_id} are being reviewed by your doctor.",
    "lab_explanation_released": "Your doctor has released your lab report for order {order_id}. View it in the portal.",
    "critical_lab_alert": "CRITICAL lab value for order {order_id} (test {test}). Please review immediately. Alert {alert_id}.",
    "invoice_generated": "Your invoice {invoice_id} for INR {amount} is ready in the portal.",
    "payment_received": "We received INR {amount} for invoice {invoice_id}. Thank you.",
    "admitted": "You have been admitted to ward {ward}, bed {bed_id}.",
    "discharged": "You have been discharged. Your discharge instructions and bill are in the portal.",
    "stock_low": "Stock alert: {drug_id} is at {level} units (reorder level {reorder_level}).",
    "bill_explanation": "Your bill {invoice_id} is ready: total INR {amount}. Each line is explained in the portal.",
    "triage_escalation": "URGENT: red-flag symptoms reported ({flags}). Session {session_id}. Attend now.",
    "approval_expired": "Approval {approval_id} ({kind}) expired without a decision. Please review.",
    "welcome": "Welcome to CityCare Hospital. Your patient id is {patient_id}.",
}


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    dedupe_key: Mapped[str] = mapped_column(String(128), unique=True)
    recipient_type: Mapped[str] = mapped_column(String(16))  # patient | doctor | staff
    recipient_id: Mapped[str] = mapped_column(String(16), index=True)
    channel: Mapped[str] = mapped_column(String(8), default="sms")
    template: Mapped[str] = mapped_column(String(48))
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="scheduled")  # scheduled | sent | failed
    attempts: Mapped[int] = mapped_column(default=0)
    priority: Mapped[str] = mapped_column(String(8), default="normal")
    scheduled_for: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MockOutbox(Base):
    """What the mock SMS / e-mail provider 'delivered' (for demos and tests)."""
    __tablename__ = "mock_outbox"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    notification_id: Mapped[str] = mapped_column(String(16), index=True)
    channel: Mapped[str] = mapped_column(String(8))
    to_masked: Mapped[str] = mapped_column(String(64))
    body: Mapped[str] = mapped_column(Text)
    delivered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


def schedule(s: Session, dedupe_key: str, recipient_type: str, recipient_id: str, template: str, params: dict,
             when: datetime | None = None, priority: str = "normal", channel: str = "sms") -> Notification | None:
    """Idempotent insert: returns None if this notification already exists."""
    if s.scalars(select(Notification).where(Notification.dedupe_key == dedupe_key)).first():
        return None
    n = Notification(id=new_id("NT"), dedupe_key=dedupe_key, recipient_type=recipient_type, recipient_id=recipient_id,
                     template=template, params=params, scheduled_for=when or utcnow(), priority=priority,
                     channel=channel)
    try:
        with s.begin_nested():
            s.add(n)
            s.flush()
    except IntegrityError:
        return None
    return n


def _mask(v: str) -> str:
    return v[:3] + "****" + v[-2:] if v and len(v) > 5 else "****"


def deliver(n: Notification) -> None:
    """Mock provider. Contact details are fetched at send time and never logged."""
    params = dict(n.params)
    to = f"{n.recipient_type}:{n.recipient_id}"
    if n.recipient_type == "patient":
        contact = patients_api.get(f"/v1/patients/{n.recipient_id}/contact", token=service_tokens.get())
        params.setdefault("first_name", contact.get("first_name", ""))
        to = contact.get("email") if n.channel == "email" else contact.get("phone")
    if MOCK_FAILURE_RATE and random.random() < MOCK_FAILURE_RATE:
        raise RuntimeError("mock provider failure")
    body = TEMPLATES[n.template].format_map(_Safe(params))
    with get_db().session() as s:
        s.add(MockOutbox(notification_id=n.id, channel=n.channel, to_masked=_mask(to or ""), body=body))


class _Safe(dict):
    def __missing__(self, key):
        return "-"


def send_due(limit: int = 20) -> int:
    sent = 0
    with get_db().session() as s:
        due = s.scalars(select(Notification).where(Notification.status == "scheduled",
                                                   Notification.scheduled_for <= utcnow())
                        .order_by(case((Notification.priority == "high", 0), else_=1), Notification.scheduled_for).limit(limit)).all()
        ids = [n.id for n in due]
    for nid in ids:
        with get_db().session() as s:
            n = s.get(Notification, nid)
            if n is None or n.status != "scheduled":
                continue
            with span("notification.send", template=n.template, channel=n.channel, attempt=n.attempts + 1):
                try:
                    deliver(n)
                    n.status, n.sent_at = "sent", utcnow()
                    n.attempts += 1
                    M.add("sh.notifications.sent", template=n.template, status="sent")
                    log.info("notification.sent", extra={"notification_id": n.id, "kind": n.template,
                                                         "patient_ref": patient_ref(n.recipient_id)
                                                         if n.recipient_type == "patient" else None})
                    sent += 1
                except Exception as exc:
                    n.attempts += 1
                    n.last_error = type(exc).__name__[:64]
                    if n.attempts >= MAX_ATTEMPTS:
                        n.status = "failed"
                        s.add(FailedWork(kind="notification", reference=n.id, error_code="NOTIFICATION_FAILED"))
                        M.add("sh.notifications.sent", template=n.template, status="failed")
                        log.error("notification.failed", extra={"notification_id": n.id, "attempt": n.attempts,
                                                                "error_code": "NOTIFICATION_FAILED"})
                    else:  # retry with exponential backoff
                        n.scheduled_for = utcnow() + timedelta(seconds=2 ** n.attempts)
                        log.warning("notification.retry", extra={"notification_id": n.id, "attempt": n.attempts})
    return sent


def scheduler() -> None:
    def _loop():
        while True:
            try:
                send_due()
            except Exception:
                log.exception("notification.scheduler_error")
            time.sleep(2)

    threading.Thread(target=_loop, daemon=True, name="notification-scheduler").start()


router = APIRouter(prefix="/v1", tags=["notifications"])


def nview(n: Notification) -> dict:
    return {"id": n.id, "recipient_type": n.recipient_type, "recipient_id": n.recipient_id, "channel": n.channel,
            "template": n.template, "status": n.status, "attempts": n.attempts,
            "scheduled_for": n.scheduled_for.isoformat(), "sent_at": n.sent_at.isoformat() if n.sent_at else None}


class NotificationIn(BaseModel):
    recipient_type: str = Field(pattern="^(patient|doctor|staff)$")
    recipient_id: str
    template: str
    params: dict = Field(default_factory=dict)
    priority: str = Field("normal", pattern="^(normal|high)$")
    dedupe_key: str | None = None
    channel: str = Field("sms", pattern="^(sms|email|pager)$")


@router.post("/notifications", status_code=201)
def create_notification(body: NotificationIn, principal: Principal = Depends(require_role(
        "service", "receptionist", "doctor", "nurse", "administrator", "billing_officer")),
        s: Session = Depends(get_session)):
    if body.template not in TEMPLATES:
        from shcommon.errors import ValidationFailed
        raise ValidationFailed("Unknown template")
    key = body.dedupe_key or new_id("manual")
    n = schedule(s, key, body.recipient_type, body.recipient_id, body.template, body.params,
                 priority=body.priority, channel=body.channel)
    if n is None:
        existing = s.scalars(select(Notification).where(Notification.dedupe_key == key)).first()
        return nview(existing) | {"duplicate": True}
    audit(s, principal, "create", "notification", n.id,
          n.recipient_id if n.recipient_type == "patient" else None)
    return nview(n)


@router.get("/notifications/{notification_id}")
def get_notification(notification_id: str, principal: Principal = Depends(require_role(
        "service", "receptionist", "doctor", "nurse", "administrator", "patient")), s: Session = Depends(get_session)):
    n = s.get(Notification, notification_id)
    if not n:
        raise NotFound("Notification not found")
    if n.recipient_type == "patient":
        ensure_patient_scope(principal, n.recipient_id)
    return nview(n)


@router.get("/notifications")
def list_notifications(recipient_id: str | None = None, status: str | None = None, limit: int = Query(50, le=200),
                       principal: Principal = Depends(require_role("service", "receptionist", "administrator",
                                                                   "patient", "doctor")),
                       s: Session = Depends(get_session)):
    if principal.role == "patient":
        recipient_id = principal.patient_id
    elif principal.role == "doctor":
        recipient_id = principal.staff_id
    stmt = select(Notification)
    if recipient_id:
        stmt = stmt.where(Notification.recipient_id == recipient_id)
    if status:
        stmt = stmt.where(Notification.status == status)
    return {"items": [nview(n) for n in s.scalars(stmt.order_by(Notification.created_at.desc()).limit(limit))]}


@router.get("/mock-outbox")
def mock_outbox(limit: int = Query(50, le=200), principal: Principal = Depends(require_role("administrator", "service")),
                s: Session = Depends(get_session)):
    rows = s.scalars(select(MockOutbox).order_by(MockOutbox.id.desc()).limit(limit)).all()
    return {"items": [{"notification_id": r.notification_id, "channel": r.channel, "to": r.to_masked, "body": r.body,
                       "delivered_at": r.delivered_at.isoformat()} for r in rows]}


@router.post("/failed-work/{fid}/redrive")
def redrive(fid: int, principal: Principal = Depends(require_role("administrator", "sre")),
            s: Session = Depends(get_session)):
    fw = s.get(FailedWork, fid)
    if not fw or fw.kind != "notification":
        raise NotFound("Failed work item not found")
    n = s.get(Notification, fw.reference)
    if n:
        n.status, n.attempts, n.scheduled_for = "scheduled", 0, utcnow()
    fw.status = "redriven"
    return {"id": fid, "status": fw.status}


# ----------------------------------------------------------- events
consumer = Consumer("notification")


def _slot_dt(slot: str) -> datetime:
    return datetime.fromisoformat(slot)


@consumer.on("PatientRegistered")
def on_registered(s: Session, env: dict) -> None:
    pid = env["data"]["patient_id"]
    schedule(s, f"{env['event_id']}:welcome", "patient", pid, "welcome", {"patient_id": pid})


@consumer.on("AppointmentBooked")
def on_booked(s: Session, env: dict) -> None:
    d = env["data"]
    params = {"appointment_id": d["appointment_id"], "slot": d["slot"].replace("T", " "),
              "department": d.get("department"), "doctor": d.get("doctor_name") or d.get("doctor_id")}
    schedule(s, f"{env['event_id']}:confirm", "patient", d["patient_id"], "appointment_confirmed", params)
    slot = _slot_dt(d["slot"])
    now = datetime.now()
    for hours, tpl in ((24, "appointment_reminder_24h"), (2, "appointment_reminder_2h")):
        when_local = slot - timedelta(hours=hours)
        if when_local > now:
            when_utc = utcnow() + (when_local - now)
            schedule(s, f"{d['appointment_id']}:{d['slot']}:{tpl}", "patient", d["patient_id"], tpl, params,
                     when=when_utc)


def _cancel_reminders(s: Session, appointment_id: str) -> None:
    for n in s.scalars(select(Notification).where(Notification.dedupe_key.like(f"{appointment_id}:%"),
                                                  Notification.status == "scheduled")):
        n.status = "cancelled"


@consumer.on("AppointmentRescheduled")
def on_rescheduled(s: Session, env: dict) -> None:
    d = env["data"]
    _cancel_reminders(s, d["appointment_id"])
    on_booked(s, env | {"event_id": env["event_id"] + ":r"})
    schedule(s, f"{env['event_id']}:resch", "patient", d["patient_id"], "appointment_rescheduled",
             {"appointment_id": d["appointment_id"], "slot": d["slot"].replace("T", " ")})


@consumer.on("AppointmentCancelled")
def on_cancelled(s: Session, env: dict) -> None:
    d = env["data"]
    _cancel_reminders(s, d["appointment_id"])
    schedule(s, f"{env['event_id']}:cancel", "patient", d["patient_id"], "appointment_cancelled",
             {"appointment_id": d["appointment_id"], "slot": d["slot"].replace("T", " ")})


@consumer.on("WaitingListSlotOffered")
def on_offer(s: Session, env: dict) -> None:
    d = env["data"]
    schedule(s, f"{env['event_id']}:offer", "patient", d["patient_id"], "waiting_list_offer",
             {"department": d["department"], "slot_id": d["slot_id"]})


@consumer.on("LabResultReady")
def on_lab_ready(s: Session, env: dict) -> None:
    d = env["data"]
    schedule(s, f"{env['event_id']}:lab", "patient", d["patient_id"], "lab_result_ready", {"order_id": d["order_id"]})


@consumer.on("LabExplanationReleased")
def on_lab_released(s: Session, env: dict) -> None:
    d = env["data"]
    schedule(s, f"{env['event_id']}:labrel", "patient", d["patient_id"], "lab_explanation_released",
             {"order_id": d["order_id"]})


@consumer.on("CriticalLabValueDetected")
def on_critical(s: Session, env: dict) -> None:
    """Backstop path: the Lab Results Agent also notifies the doctor (L3). The shared
    dedupe key means the doctor gets exactly one critical alert."""
    d = env["data"]
    schedule(s, f"critical:{d['alert_id']}", "doctor", d.get("doctor_id") or "on-call", "critical_lab_alert",
             {"order_id": d["order_id"], "test": d["test"], "alert_id": d["alert_id"]}, priority="high",
             channel="pager")


@consumer.on("InvoiceGenerated")
def on_invoice(s: Session, env: dict) -> None:
    d = env["data"]
    schedule(s, f"{env['event_id']}:inv", "patient", d["patient_id"], "invoice_generated",
             {"invoice_id": d["invoice_id"], "amount": d["amount"]})


@consumer.on("PaymentReceived")
def on_payment(s: Session, env: dict) -> None:
    d = env["data"]
    schedule(s, f"{env['event_id']}:pay", "patient", d["patient_id"], "payment_received",
             {"invoice_id": d["invoice_id"], "amount": d["amount"]})


@consumer.on("PatientAdmitted")
def on_admitted(s: Session, env: dict) -> None:
    d = env["data"]
    schedule(s, f"{env['event_id']}:adm", "patient", d["patient_id"], "admitted", {"ward": d["ward"], "bed_id": d["bed_id"]})


@consumer.on("PatientDischarged")
def on_discharged(s: Session, env: dict) -> None:
    d = env["data"]
    schedule(s, f"{env['event_id']}:dis", "patient", d["patient_id"], "discharged", {})


@consumer.on("StockBelowReorderLevel")
def on_stock(s: Session, env: dict) -> None:
    d = env["data"]
    schedule(s, f"{env['event_id']}:stock", "staff", "pharmacy", "stock_low", d)


app = create_app("notification-service", [router], consumer=consumer, background=[scheduler], relay=False,
                 description="Reminders and alerts through mock SMS and e-mail providers")
