"""Lab Service: consumes LabOrdered, tracks samples and results, applies reference
ranges, flags abnormal values, raises CriticalLabValueDetected, tracks critical
alert acknowledgement and patient explanations released by doctors (LAB-1, AG-4)."""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import JSON, DateTime, String, Text, func, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from shcommon.app import create_app
from shcommon.audit import audit
from shcommon.auth import Principal, ensure_patient_scope, require_role
from shcommon.context import new_id
from shcommon.db import Base, get_db, get_session, utcnow
from shcommon.errors import Conflict, NotFound, ValidationFailed
from shcommon.events import Consumer, emit
from shcommon.telemetry import M

log = logging.getLogger("sh")
CRITICAL_ACK_SECONDS = int(os.environ.get("CRITICAL_ACK_SECONDS", "300"))


class ReferenceRange(Base):
    __tablename__ = "reference_ranges"
    code: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    unit: Mapped[str] = mapped_column(String(16))
    low: Mapped[float]
    high: Mapped[float]
    critical_low: Mapped[float | None]
    critical_high: Mapped[float | None]
    test_group: Mapped[str] = mapped_column(String(32))


class LabOrder(Base):
    __tablename__ = "lab_orders"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    encounter_id: Mapped[str] = mapped_column(String(16))
    patient_id: Mapped[str] = mapped_column(String(16), index=True)
    ordering_doctor_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    tests: Mapped[list] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="ordered")  # ordered | collected | resulted
    ordered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    collected_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resulted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Result(Base):
    __tablename__ = "results"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    order_id: Mapped[str] = mapped_column(String(16), index=True)
    test_code: Mapped[str] = mapped_column(String(16))
    value: Mapped[float]
    unit: Mapped[str] = mapped_column(String(16))
    flag: Mapped[str] = mapped_column(String(16))  # normal | low | high | critical_low | critical_high
    entered_by: Mapped[str] = mapped_column(String(32))
    entered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CriticalAlert(Base):
    __tablename__ = "critical_alerts"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    order_id: Mapped[str] = mapped_column(String(16), index=True)
    patient_id: Mapped[str] = mapped_column(String(16))
    doctor_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    test_code: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="detected")  # detected|sent|acknowledged|late
    detected_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Explanation(Base):
    __tablename__ = "explanations"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    order_id: Mapped[str] = mapped_column(String(16), index=True)
    patient_id: Mapped[str] = mapped_column(String(16), index=True)
    content: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft | released | rejected
    ai_generated: Mapped[bool] = mapped_column(default=True)
    released_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


REFERENCE = [  # synthetic reference ranges for the exercise (not clinical guidance)
    ("HB", "Haemoglobin", "g/dL", 12.0, 16.0, 7.0, 20.0, "haematology"),
    ("WBC", "White cell count", "10^9/L", 4.0, 11.0, 2.0, 30.0, "haematology"),
    ("PLT", "Platelets", "10^9/L", 150, 400, 50, 1000, "haematology"),
    ("GLU", "Glucose (fasting)", "mg/dL", 70, 100, 40, 400, "biochemistry"),
    ("K", "Potassium", "mmol/L", 3.5, 5.1, 2.8, 6.2, "biochemistry"),
    ("NA", "Sodium", "mmol/L", 135, 145, 120, 160, "biochemistry"),
    ("CREAT", "Creatinine", "mg/dL", 0.6, 1.2, None, 5.0, "biochemistry"),
    ("TROP", "Troponin I", "ng/mL", 0.0, 0.04, None, 0.4, "cardiac"),
    ("CRP", "C-reactive protein", "mg/L", 0.0, 5.0, None, 200, "immunology"),
    ("TSH", "Thyroid stimulating hormone", "mIU/L", 0.4, 4.0, None, None, "endocrine"),
]


def flag_value(rr: ReferenceRange, v: float) -> str:
    if rr.critical_low is not None and v <= rr.critical_low:
        return "critical_low"
    if rr.critical_high is not None and v >= rr.critical_high:
        return "critical_high"
    if v < rr.low:
        return "low"
    if v > rr.high:
        return "high"
    return "normal"


router = APIRouter(prefix="/v1/lab", tags=["lab"])
LAB_READ = ("lab_technician", "doctor", "nurse", "service")


def _order(s: Session, order_id: str) -> LabOrder:
    o = s.get(LabOrder, order_id)
    if not o:
        raise NotFound("Lab order not found")
    return o


def order_view(s: Session, o: LabOrder, include_results: bool = True) -> dict:
    out = {"id": o.id, "encounter_id": o.encounter_id, "patient_id": o.patient_id, "tests": o.tests,
           "status": o.status, "ordering_doctor_id": o.ordering_doctor_id, "ordered_at": o.ordered_at.isoformat()}
    if include_results:
        out["results"] = [{"id": r.id, "test_code": r.test_code, "value": r.value, "unit": r.unit, "flag": r.flag}
                          for r in s.scalars(select(Result).where(Result.order_id == o.id))]
    return out


@router.get("/orders")
def list_orders(status: str | None = None, patient_id: str | None = None, limit: int = Query(50, le=200),
                principal: Principal = Depends(require_role(*LAB_READ)), s: Session = Depends(get_session)):
    stmt = select(LabOrder)
    if status:
        stmt = stmt.where(LabOrder.status == status)
    if patient_id:
        stmt = stmt.where(LabOrder.patient_id == patient_id)
    rows = s.scalars(stmt.order_by(LabOrder.ordered_at.desc()).limit(limit)).all()
    return {"items": [order_view(s, o, include_results=False) for o in rows]}


@router.get("/orders/{order_id}")
def get_order(order_id: str, principal: Principal = Depends(require_role(*LAB_READ)), s: Session = Depends(get_session)):
    o = _order(s, order_id)
    audit(s, principal, "read", "lab_result", o.id, o.patient_id)
    return order_view(s, o)


@router.post("/orders/{order_id}/collect")
def collect(order_id: str, principal: Principal = Depends(require_role("lab_technician", "nurse")),
            s: Session = Depends(get_session)):
    o = _order(s, order_id)
    o.status, o.collected_at = "collected", utcnow()
    return {"id": o.id, "status": o.status}


class ResultItem(BaseModel):
    test_code: str
    value: float


class ResultsIn(BaseModel):
    results: list[ResultItem] = Field(min_length=1)


@router.post("/orders/{order_id}/results")
def enter_results(order_id: str, body: ResultsIn, principal: Principal = Depends(require_role("lab_technician")),
                  s: Session = Depends(get_session)):
    o = _order(s, order_id)
    if o.status == "resulted":
        raise Conflict("Results already entered for this order")
    flags, criticals = [], []
    for item in body.results:
        code = item.test_code.upper()
        rr = s.get(ReferenceRange, code)
        if rr is None:
            raise ValidationFailed(f"Unknown test code {code}")
        flag = flag_value(rr, item.value)
        r = Result(id=new_id("R"), order_id=o.id, test_code=code, value=item.value, unit=rr.unit, flag=flag,
                   entered_by=principal.sub)
        s.add(r)
        flags.append({"test_code": code, "flag": flag})
        if flag.startswith("critical"):
            alert = CriticalAlert(id=new_id("CA"), order_id=o.id, patient_id=o.patient_id,
                                  doctor_id=o.ordering_doctor_id, test_code=code)
            s.add(alert)
            criticals.append(alert)
    o.status, o.resulted_at = "resulted", utcnow()
    abnormal = any(f["flag"] != "normal" for f in flags)
    audit(s, principal, "create", "lab_result", o.id, o.patient_id)
    # events carry references, not values (no clinical data in events)
    emit(s, "LabResultReady", {"order_id": o.id, "result_ref": f"lab:{o.id}", "abnormal": abnormal,
                               "critical": bool(criticals), "patient_id": o.patient_id, "encounter_id": o.encounter_id,
                               "tests": [f["test_code"] for f in flags],
                               "ordering_doctor_id": o.ordering_doctor_id}, patient_id=o.patient_id)
    for a in criticals:
        emit(s, "CriticalLabValueDetected", {"order_id": o.id, "alert_id": a.id, "test": a.test_code,
                                             "value_ref": f"lab:{o.id}:{a.test_code}", "patient_id": o.patient_id,
                                             "doctor_id": o.ordering_doctor_id}, patient_id=o.patient_id)
        log.warning("lab.critical_detected", extra={"order_id": o.id, "test": a.test_code, "alert_id": a.id})
    group = s.get(ReferenceRange, flags[0]["test_code"]).test_group
    M.record("sh.lab.turnaround_ms", (o.resulted_at - o.ordered_at).total_seconds() * 1000, test_group=group)
    return {"order_id": o.id, "flags": flags, "abnormal": abnormal, "critical_alerts": [a.id for a in criticals]}


@router.get("/reference-ranges/{code}")
def reference_range(code: str, _: Principal = Depends(require_role(*LAB_READ, "patient")),
                    s: Session = Depends(get_session)):
    rr = s.get(ReferenceRange, code.upper())
    if not rr:
        raise NotFound("Unknown test")
    return {"code": rr.code, "name": rr.name, "unit": rr.unit, "low": rr.low, "high": rr.high,
            "critical_low": rr.critical_low, "critical_high": rr.critical_high, "test_group": rr.test_group}


@router.get("/reference-ranges")
def reference_ranges(s: Session = Depends(get_session)):
    return {"items": [{"code": r.code, "name": r.name, "unit": r.unit, "low": r.low, "high": r.high}
                      for r in s.scalars(select(ReferenceRange))]}


# --------------------------------------------------------- critical alerts
def alert_view(a: CriticalAlert) -> dict:
    return {"id": a.id, "order_id": a.order_id, "patient_id": a.patient_id, "doctor_id": a.doctor_id,
            "test_code": a.test_code, "status": a.status, "detected_at": a.detected_at.isoformat(),
            "sent_at": a.sent_at.isoformat() if a.sent_at else None,
            "acknowledged_at": a.acknowledged_at.isoformat() if a.acknowledged_at else None}


@router.get("/critical-alerts")
def list_alerts(status: str | None = None, principal: Principal = Depends(require_role("doctor", "lab_technician", "service",
                                                                                        "administrator")),
                s: Session = Depends(get_session)):
    stmt = select(CriticalAlert)
    if status:
        stmt = stmt.where(CriticalAlert.status == status)
    if principal.role == "doctor" and principal.staff_id:
        stmt = stmt.where(CriticalAlert.doctor_id == principal.staff_id)
    return {"items": [alert_view(a) for a in s.scalars(stmt.order_by(CriticalAlert.detected_at.desc()).limit(100))]}


@router.post("/critical-alerts/{alert_id}/sent")
def mark_sent(alert_id: str, _: Principal = Depends(require_role("service")), s: Session = Depends(get_session)):
    a = s.get(CriticalAlert, alert_id)
    if not a:
        raise NotFound("Alert not found")
    if a.status == "detected":
        a.status, a.sent_at = "sent", utcnow()
        M.add("sh.lab.critical_alerts", status="sent")
    return alert_view(a)


@router.post("/critical-alerts/{alert_id}/ack")
def acknowledge(alert_id: str, principal: Principal = Depends(require_role("doctor")), s: Session = Depends(get_session)):
    a = s.get(CriticalAlert, alert_id)
    if not a:
        raise NotFound("Alert not found")
    if a.status != "acknowledged":
        a.status, a.acknowledged_at = "acknowledged", utcnow()
        M.add("sh.lab.critical_alerts", status="acknowledged")
        log.info("lab.critical_acknowledged", extra={"alert_id": a.id, "wait_ms": int(
            (a.acknowledged_at - a.detected_at).total_seconds() * 1000)})
    audit(s, principal, "acknowledge", "critical_alert", a.id, a.patient_id)
    return alert_view(a)


def late_alert_watchdog() -> None:
    """Marks critical alerts not acknowledged in time as late (alert rule:
    'Critical lab alert late', Sev 1)."""
    def _loop():
        while True:
            time.sleep(15)
            try:
                with get_db().session() as s:
                    cutoff = utcnow() - timedelta(seconds=CRITICAL_ACK_SECONDS)
                    for a in s.scalars(select(CriticalAlert).where(CriticalAlert.status.in_(["detected", "sent"]),
                                                                   CriticalAlert.detected_at < cutoff)):
                        a.status = "late"
                        M.add("sh.lab.critical_alerts", status="late")
                        log.error("lab.critical_alert_late", extra={"alert_id": a.id, "order_id": a.order_id,
                                                                    "error_code": "CRITICAL_ALERT_LATE"})
            except Exception:
                log.exception("lab.watchdog_failed")

    threading.Thread(target=_loop, daemon=True, name="critical-watchdog").start()


# ------------------------------------------- patient explanations (L2)
class ExplanationIn(BaseModel):
    content: str = Field(min_length=1, max_length=5000)


@router.post("/orders/{order_id}/explanations", status_code=201)
def save_explanation(order_id: str, body: ExplanationIn, principal: Principal = Depends(require_role("service", "doctor")),
                     s: Session = Depends(get_session)):
    o = _order(s, order_id)
    e = Explanation(id=new_id("EX"), order_id=o.id, patient_id=o.patient_id, content=body.content)
    s.add(e)
    audit(s, principal, "create", "explanation_draft", e.id, o.patient_id)
    return {"id": e.id, "status": e.status}


class ReleaseIn(BaseModel):
    release: bool
    content: str | None = Field(None, max_length=5000)


@router.post("/explanations/{explanation_id}/decision")
def release_explanation(explanation_id: str, body: ReleaseIn, principal: Principal = Depends(require_role("doctor")),
                        s: Session = Depends(get_session)):
    e = s.get(Explanation, explanation_id)
    if not e:
        raise NotFound("Explanation not found")
    if e.status != "draft":
        raise Conflict(f"Explanation already {e.status}")
    if body.content:
        e.content = body.content
    e.status, e.released_by = ("released" if body.release else "rejected"), principal.sub
    audit(s, principal, "release" if body.release else "reject", "explanation", e.id, e.patient_id)
    if body.release:
        emit(s, "LabExplanationReleased", {"order_id": e.order_id, "explanation_id": e.id,
                                           "patient_id": e.patient_id}, patient_id=e.patient_id)
    return {"id": e.id, "status": e.status}


@router.get("/patients/{patient_id}/results")
def patient_results(patient_id: str, principal: Principal = Depends(require_role("patient", "doctor")),
                    s: Session = Depends(get_session)):
    """Patients see results only after the doctor released the explanation."""
    ensure_patient_scope(principal, patient_id)
    stmt = select(Explanation).where(Explanation.patient_id == patient_id)
    if principal.role == "patient":
        stmt = stmt.where(Explanation.status == "released")
    out = []
    for e in s.scalars(stmt):
        o = s.get(LabOrder, e.order_id)
        out.append({"order_id": e.order_id, "explanation": e.content, "status": e.status,
                    "results": order_view(s, o)["results"] if o else []})
    audit(s, principal, "read", "lab_result", patient_id=patient_id)
    return {"items": out}


@router.get("/stats")
def stats(_: Principal = Depends(require_role("administrator", "sre", "service")), s: Session = Depends(get_session)):
    today = datetime.combine(datetime.now().date(), datetime.min.time())
    done = s.scalars(select(LabOrder).where(LabOrder.resulted_at >= today)).all()
    tat = [(o.resulted_at - o.ordered_at).total_seconds() / 60 for o in done]
    pending = s.scalar(select(func.count()).select_from(LabOrder).where(LabOrder.status != "resulted")) or 0
    open_alerts = s.scalar(select(func.count()).select_from(CriticalAlert).where(
        CriticalAlert.status.in_(["detected", "sent", "late"]))) or 0
    return {"resulted_today": len(done), "avg_turnaround_min": round(sum(tat) / len(tat), 1) if tat else None,
            "pending_orders": pending, "open_critical_alerts": open_alerts, "source": "lab-service:/v1/lab/stats"}


consumer = Consumer("lab")


@consumer.on("LabOrdered")
def on_lab_ordered(s: Session, env: dict) -> None:
    d = env["data"]
    if s.get(LabOrder, d["order_id"]) is None:
        s.add(LabOrder(id=d["order_id"], encounter_id=d["encounter_id"], patient_id=d["patient_id"],
                       ordering_doctor_id=d.get("ordering_doctor_id"), tests=d["tests"]))


def seed() -> None:
    with get_db().session() as s:
        for code, name, unit, lo, hi, clo, chi, grp in REFERENCE:
            if not s.get(ReferenceRange, code):
                s.add(ReferenceRange(code=code, name=name, unit=unit, low=lo, high=hi, critical_low=clo,
                                     critical_high=chi, test_group=grp))


app = create_app("lab-service", [router], consumer=consumer, on_startup=seed, background=[late_alert_watchdog],
                 description="Lab orders, results, reference ranges and critical values")
