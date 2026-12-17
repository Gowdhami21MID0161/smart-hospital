"""Pharmacy and Inventory Service: verification queue from PrescriptionIssued,
safety warnings from the Pharmacy Safety Agent, pharmacist approve / override
with reason, dispensing, stock and reorder alerts (PHA-1, AG-5)."""
from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import JSON, DateTime, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from shcommon.app import create_app
from shcommon.audit import audit
from shcommon.auth import Principal, require_role
from shcommon.db import Base, get_db, get_session, utcnow
from shcommon.errors import Conflict, NotFound, ValidationFailed
from shcommon.events import Consumer, emit
from shcommon.telemetry import M

log = logging.getLogger("sh")


class Drug(Base):
    __tablename__ = "drugs"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # lower-case generic name
    name: Mapped[str] = mapped_column(String(64))
    category: Mapped[str] = mapped_column(String(32))
    unit_price: Mapped[float]
    stock: Mapped[int]
    reorder_level: Mapped[int]
    max_daily_mg: Mapped[float | None]


class QueueItem(Base):
    __tablename__ = "rx_queue"
    prescription_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    patient_id: Mapped[str] = mapped_column(String(16), index=True)
    encounter_id: Mapped[str] = mapped_column(String(16))
    items: Mapped[list] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|verified|rejected|dispensed
    safety_warnings: Mapped[list] = mapped_column(JSON, default=list)
    safety_checked: Mapped[bool] = mapped_column(default=False)
    decision: Mapped[str | None] = mapped_column(String(16), nullable=True)  # approve | override | reject
    decision_reason: Mapped[str | None] = mapped_column(String(256), nullable=True)
    verified_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Dispense(Base):
    __tablename__ = "dispenses"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    prescription_id: Mapped[str] = mapped_column(String(16), unique=True)
    items: Mapped[list] = mapped_column(JSON)
    dispensed_by: Mapped[str] = mapped_column(String(32))
    dispensed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


DRUGS = [  # synthetic formulary; max_daily_mg values are illustrative only
    ("paracetamol", "Paracetamol 500mg", "analgesic", 2.0, 500, 100, 4000),
    ("ibuprofen", "Ibuprofen 400mg", "nsaid", 3.5, 300, 80, 2400),
    ("aspirin", "Aspirin 75mg", "antiplatelet", 1.5, 200, 60, 4000),
    ("warfarin", "Warfarin 5mg", "anticoagulant", 6.0, 60, 30, 10),
    ("amoxicillin", "Amoxicillin 500mg", "antibiotic", 8.0, 120, 50, 3000),
    ("azithromycin", "Azithromycin 500mg", "antibiotic", 25.0, 40, 20, 500),
    ("metformin", "Metformin 500mg", "antidiabetic", 2.5, 400, 100, 2550),
    ("atorvastatin", "Atorvastatin 20mg", "statin", 9.0, 150, 40, 80),
    ("clarithromycin", "Clarithromycin 500mg", "antibiotic", 30.0, 30, 20, 1000),
    ("cetirizine", "Cetirizine 10mg", "antihistamine", 1.0, 250, 60, 10),
    ("omeprazole", "Omeprazole 20mg", "ppi", 3.0, 200, 50, 40),
    ("lisinopril", "Lisinopril 10mg", "ace_inhibitor", 4.0, 100, 40, 40),
    ("spironolactone", "Spironolactone 25mg", "diuretic", 5.0, 25, 20, 400),
]


def queue_view(q: QueueItem) -> dict:
    return {"prescription_id": q.prescription_id, "patient_id": q.patient_id, "encounter_id": q.encounter_id,
            "items": q.items, "status": q.status, "safety_checked": q.safety_checked,
            "safety_warnings": q.safety_warnings, "decision": q.decision, "decision_reason": q.decision_reason,
            "received_at": q.received_at.isoformat()}


def drug_view(d: Drug) -> dict:
    return {"id": d.id, "name": d.name, "category": d.category, "unit_price": d.unit_price, "stock": d.stock,
            "reorder_level": d.reorder_level, "low": d.stock <= d.reorder_level, "max_daily_mg": d.max_daily_mg}


router = APIRouter(prefix="/v1/pharmacy", tags=["pharmacy"])


def _q(s: Session, rx_id: str) -> QueueItem:
    q = s.get(QueueItem, rx_id)
    if not q:
        raise NotFound("Prescription not in pharmacy queue")
    return q


@router.get("/queue")
def queue(status: str | None = "pending", principal: Principal = Depends(require_role("pharmacist", "service")),
          s: Session = Depends(get_session)):
    stmt = select(QueueItem)
    if status:
        stmt = stmt.where(QueueItem.status == status)
    return {"items": [queue_view(q) for q in s.scalars(stmt.order_by(QueueItem.received_at))]}


@router.get("/queue/{rx_id}")
def queue_item(rx_id: str, principal: Principal = Depends(require_role("pharmacist", "service", "doctor")),
               s: Session = Depends(get_session)):
    q = _q(s, rx_id)
    audit(s, principal, "read", "prescription", q.prescription_id, q.patient_id)
    return queue_view(q)


class SafetyIn(BaseModel):
    warnings: list[dict] = Field(default_factory=list)  # [{type, severity, message, source}]


@router.post("/queue/{rx_id}/safety-check")
def store_safety(rx_id: str, body: SafetyIn, principal: Principal = Depends(require_role("service", "pharmacist")),
                 s: Session = Depends(get_session)):
    """Pharmacy Safety Agent (L1) stores its warnings; it cannot verify or dispense."""
    q = _q(s, rx_id)
    q.safety_warnings, q.safety_checked = body.warnings, True
    audit(s, principal, "update", "safety_check", q.prescription_id, q.patient_id)
    return queue_view(q)


class VerifyIn(BaseModel):
    decision: str = Field(pattern="^(approve|override|reject)$")
    reason: str | None = Field(None, max_length=256)
    adjusted_items: list[dict] | None = None


@router.post("/queue/{rx_id}/verify")
def verify(rx_id: str, body: VerifyIn, principal: Principal = Depends(require_role("pharmacist")),
           s: Session = Depends(get_session)):
    q = _q(s, rx_id)
    if q.status != "pending":
        raise Conflict(f"Prescription already {q.status}")
    severe = [w for w in q.safety_warnings if w.get("severity") in ("high", "severe")]
    if body.decision == "approve" and severe and not body.adjusted_items:
        raise ValidationFailed("High-severity warnings present: adjust the items or override with a reason")
    if body.decision in ("override", "reject") and not body.reason:
        raise ValidationFailed("A reason is required to override or reject")
    if body.adjusted_items:
        q.items = body.adjusted_items
    q.decision, q.decision_reason, q.verified_by = body.decision, body.reason, principal.sub
    q.status = "rejected" if body.decision == "reject" else "verified"
    audit(s, principal, body.decision, "prescription", q.prescription_id, q.patient_id)
    log.info("pharmacy.verified", extra={"prescription_id": q.prescription_id, "outcome": body.decision})
    return queue_view(q)


class DispenseIn(BaseModel):
    prescription_id: str


@router.post("/dispense")
def dispense(body: DispenseIn, principal: Principal = Depends(require_role("pharmacist")),
             s: Session = Depends(get_session)):
    q = _q(s, body.prescription_id)
    if q.status != "verified":
        raise Conflict("Prescription must be verified before dispensing")
    lines = []
    for item in q.items:
        drug = s.get(Drug, item["drug"].lower())
        if drug is None:
            raise ValidationFailed(f"{item['drug']} is not in the formulary")
        qty = int(item.get("frequency_per_day", 1)) * int(item.get("days", 1))
        if drug.stock < qty:
            raise Conflict(f"Insufficient stock for {drug.name}")
        drug.stock -= qty
        lines.append({"drug": drug.id, "name": drug.name, "quantity": qty, "unit_price": drug.unit_price,
                      "amount": round(qty * drug.unit_price, 2)})
        if drug.stock <= drug.reorder_level:
            M.add("sh.pharmacy.stock_low", category=drug.category)
            emit(s, "StockBelowReorderLevel", {"drug_id": drug.id, "level": drug.stock,
                                               "reorder_level": drug.reorder_level})
            log.warning("pharmacy.stock_low", extra={"drug_id": drug.id, "level": drug.stock})
    q.status = "dispensed"
    s.add(Dispense(prescription_id=q.prescription_id, items=lines, dispensed_by=principal.sub))
    audit(s, principal, "dispense", "prescription", q.prescription_id, q.patient_id)
    emit(s, "MedicationDispensed", {"prescription_id": q.prescription_id, "patient_id": q.patient_id,
                                    "encounter_id": q.encounter_id, "items": lines}, patient_id=q.patient_id)
    return {"prescription_id": q.prescription_id, "status": q.status, "items": lines}


@router.get("/stock")
def stock(low: bool = Query(False), principal: Principal = Depends(require_role("pharmacist", "administrator", "sre", "service",
                                                                                "doctor")),
          s: Session = Depends(get_session)):
    rows = s.scalars(select(Drug).order_by(Drug.id)).all()
    items = [drug_view(d) for d in rows if not low or d.stock <= d.reorder_level]
    return {"items": items, "source": "pharmacy-service:/v1/pharmacy/stock"}


@router.get("/stock/{drug_id}")
def stock_item(drug_id: str, principal: Principal = Depends(require_role("pharmacist", "administrator", "service", "doctor")),
               s: Session = Depends(get_session)):
    d = s.get(Drug, drug_id.lower())
    if not d:
        raise NotFound("Drug not found")
    return drug_view(d)


class RestockIn(BaseModel):
    quantity: int = Field(gt=0, le=100000)


@router.post("/stock/{drug_id}/restock")
def restock(drug_id: str, body: RestockIn, principal: Principal = Depends(require_role("pharmacist", "administrator")),
            s: Session = Depends(get_session)):
    d = s.get(Drug, drug_id.lower())
    if not d:
        raise NotFound("Drug not found")
    d.stock += body.quantity
    return drug_view(d)


consumer = Consumer("pharmacy")


@consumer.on("PrescriptionIssued")
def on_prescription(s: Session, env: dict) -> None:
    d = env["data"]
    if s.get(QueueItem, d["prescription_id"]) is None:
        s.add(QueueItem(prescription_id=d["prescription_id"], patient_id=d["patient_id"],
                        encounter_id=d["encounter_id"], items=d["items"]))


def seed() -> None:
    with get_db().session() as s:
        for did, name, cat, price, stock_, reorder, maxmg in DRUGS:
            if not s.get(Drug, did):
                s.add(Drug(id=did, name=name, category=cat, unit_price=price, stock=stock_, reorder_level=reorder,
                           max_daily_mg=maxmg))


app = create_app("pharmacy-service", [router], consumer=consumer, on_startup=seed,
                 description="Prescription verification, dispensing, stock and reorder levels")
