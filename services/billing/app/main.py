"""Billing and Insurance Service: charges collected from events, itemised
invoices with stored PDF, payments, mock insurer and claim pre-check (BIL-1, BIL-2)."""
from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import JSON, DateTime, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from shcommon.app import create_app
from shcommon.audit import audit
from shcommon.auth import Principal, ensure_patient_scope, require_role
from shcommon.context import new_id
from shcommon.db import Base, get_session, utcnow
from shcommon.errors import Conflict, NotFound, ValidationFailed
from shcommon.events import Consumer, emit
from shcommon.telemetry import M

from .pdf import invoice_pdf

log = logging.getLogger("sh")
PDF_DIR = Path(os.environ.get("INVOICE_PDF_DIR", "./invoices"))

TARIFF = {  # synthetic tariff (INR); codes used for claim coding checks
    "consultation": ("CONS-OPD", 500.0), "inpatient_review": ("CONS-IPD", 800.0),
    "bed_day": ("BED-GEN", 2000.0),
    "lab:HB": ("LAB-HB", 150.0), "lab:WBC": ("LAB-WBC", 150.0), "lab:PLT": ("LAB-PLT", 150.0),
    "lab:GLU": ("LAB-GLU", 120.0), "lab:K": ("LAB-K", 200.0), "lab:NA": ("LAB-NA", 200.0),
    "lab:CREAT": ("LAB-CREAT", 250.0), "lab:TROP": ("LAB-TROP", 900.0), "lab:CRP": ("LAB-CRP", 400.0),
    "lab:TSH": ("LAB-TSH", 450.0),
}
INSURER_RULES = {  # mock insurer: required documents and limits
    "opd": {"required_documents": ["policy_card", "id_proof", "prescription"], "max_claim": 10000},
    "ipd": {"required_documents": ["policy_card", "id_proof", "discharge_summary", "itemised_bill"],
            "max_claim": 200000},
}


class Charge(Base):
    __tablename__ = "charges"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    patient_id: Mapped[str] = mapped_column(String(16), index=True)
    source_event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    context: Mapped[str] = mapped_column(String(8), default="opd")  # opd | ipd
    reference: Mapped[str | None] = mapped_column(String(32), nullable=True)
    code: Mapped[str | None] = mapped_column(String(16), nullable=True)
    description: Mapped[str] = mapped_column(String(128))
    quantity: Mapped[float]
    unit_price: Mapped[float]
    amount: Mapped[float]
    invoice_id: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Invoice(Base):
    __tablename__ = "invoices"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    patient_id: Mapped[str] = mapped_column(String(16), index=True)
    type: Mapped[str] = mapped_column(String(8))
    items: Mapped[list] = mapped_column(JSON)
    subtotal: Mapped[float]
    total: Mapped[float]
    paid: Mapped[float] = mapped_column(default=0.0)
    status: Mapped[str] = mapped_column(String(16), default="issued")  # issued | paid
    pdf_path: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Payment(Base):
    __tablename__ = "payments"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    invoice_id: Mapped[str] = mapped_column(String(16), index=True)
    amount: Mapped[float]
    method: Mapped[str] = mapped_column(String(16))
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Claim(Base):
    __tablename__ = "claims"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    invoice_id: Mapped[str] = mapped_column(String(16), index=True)
    status: Mapped[str] = mapped_column(String(16))  # prechecked | submitted | accepted | rejected
    findings: Mapped[list] = mapped_column(JSON, default=list)
    documents: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Admission(Base):
    """Local projection of admissions, built from bed events (no shared DB)."""
    __tablename__ = "admissions_projection"
    admission_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    patient_id: Mapped[str] = mapped_column(String(16))
    admitted_at: Mapped[datetime] = mapped_column(DateTime)


def _add_charge(s: Session, env: dict, patient_id: str, key: str | None, description: str, qty: float,
                unit_price: float | None = None, context: str = "opd", reference: str | None = None) -> None:
    code, price = TARIFF.get(key, (None, 0.0)) if key else (None, 0.0)
    unit = unit_price if unit_price is not None else price
    s.add(Charge(id=new_id("CH"), patient_id=patient_id, source_event_id=env["event_id"], context=context,
                 reference=reference, code=code, description=description, quantity=qty, unit_price=unit,
                 amount=round(qty * unit, 2)))


def invoice_view(inv: Invoice) -> dict:
    return {"id": inv.id, "patient_id": inv.patient_id, "type": inv.type, "items": inv.items,
            "subtotal": inv.subtotal, "total": inv.total, "paid": inv.paid, "balance": round(inv.total - inv.paid, 2),
            "status": inv.status, "created_at": inv.created_at.isoformat(), "currency": "INR"}


router = APIRouter(prefix="/v1", tags=["billing"])


class InvoiceIn(BaseModel):
    patient_id: str
    type: str = Field("opd", pattern="^(opd|ipd)$")


@router.post("/invoices", status_code=201)
def generate_invoice(body: InvoiceIn, principal: Principal = Depends(require_role("billing_officer", "service")),
                     s: Session = Depends(get_session)):
    charges = s.scalars(select(Charge).where(Charge.patient_id == body.patient_id, Charge.invoice_id.is_(None),
                                             Charge.context == body.type).order_by(Charge.created_at)).all()
    if not charges:
        raise ValidationFailed("No uninvoiced charges for this patient")
    inv_id = new_id("INV")
    items = []
    for c in charges:
        c.invoice_id = inv_id
        items.append({"charge_id": c.id, "code": c.code, "description": c.description, "quantity": c.quantity,
                      "unit_price": c.unit_price, "amount": c.amount, "reference": c.reference})
    subtotal = round(sum(i["amount"] for i in items), 2)
    inv = Invoice(id=inv_id, patient_id=body.patient_id, type=body.type, items=items, subtotal=subtotal, total=subtotal)
    PDF_DIR.mkdir(parents=True, exist_ok=True)
    path = PDF_DIR / f"{inv_id}.pdf"
    path.write_bytes(invoice_pdf(invoice_view(inv) | {"created_at": utcnow().isoformat()}))
    inv.pdf_path = str(path)
    s.add(inv)
    audit(s, principal, "create", "invoice", inv.id, inv.patient_id)
    emit(s, "InvoiceGenerated", {"invoice_id": inv.id, "patient_id": inv.patient_id, "amount": inv.total,
                                 "type": inv.type}, patient_id=inv.patient_id)
    M.add("sh.invoices.generated", type=body.type)
    return invoice_view(inv)


def _inv(s: Session, invoice_id: str, principal: Principal) -> Invoice:
    inv = s.get(Invoice, invoice_id)
    if not inv:
        raise NotFound("Invoice not found")
    ensure_patient_scope(principal, inv.patient_id)
    return inv


@router.get("/invoices/{invoice_id}")
def get_invoice(invoice_id: str, principal: Principal = Depends(require_role("billing_officer", "patient", "administrator",
                                                                             "service")),
                s: Session = Depends(get_session)):
    inv = _inv(s, invoice_id, principal)
    audit(s, principal, "read", "invoice", inv.id, inv.patient_id)
    return invoice_view(inv)


@router.get("/invoices/{invoice_id}/pdf")
def get_invoice_pdf(invoice_id: str, principal: Principal = Depends(require_role("billing_officer", "patient")),
                    s: Session = Depends(get_session)):
    inv = _inv(s, invoice_id, principal)
    data = Path(inv.pdf_path).read_bytes() if inv.pdf_path and Path(inv.pdf_path).exists() else invoice_pdf(invoice_view(inv))
    return Response(data, media_type="application/pdf")


@router.get("/patients/{patient_id}/invoices")
def patient_invoices(patient_id: str, principal: Principal = Depends(require_role("billing_officer", "patient", "service")),
                     s: Session = Depends(get_session)):
    ensure_patient_scope(principal, patient_id)
    rows = s.scalars(select(Invoice).where(Invoice.patient_id == patient_id).order_by(Invoice.created_at.desc())).all()
    return {"items": [invoice_view(i) for i in rows]}


@router.get("/charges")
def list_charges(patient_id: str, uninvoiced: bool = True, principal: Principal = Depends(require_role("billing_officer",
                                                                                                     "service")),
                 s: Session = Depends(get_session)):
    stmt = select(Charge).where(Charge.patient_id == patient_id)
    if uninvoiced:
        stmt = stmt.where(Charge.invoice_id.is_(None))
    return {"items": [{"id": c.id, "code": c.code, "description": c.description, "quantity": c.quantity,
                       "unit_price": c.unit_price, "amount": c.amount, "context": c.context}
                      for c in s.scalars(stmt.order_by(Charge.created_at))]}


class PaymentIn(BaseModel):
    invoice_id: str
    amount: float = Field(gt=0)
    method: str = Field("cash", pattern="^(cash|card|upi|insurance)$")


@router.post("/payments", status_code=201)
def record_payment(body: PaymentIn, principal: Principal = Depends(require_role("billing_officer")),
                   s: Session = Depends(get_session)):
    inv = _inv(s, body.invoice_id, principal)
    if body.amount > round(inv.total - inv.paid, 2) + 0.001:
        raise ValidationFailed("Payment exceeds balance")
    p = Payment(id=new_id("PAY"), invoice_id=inv.id, amount=body.amount, method=body.method)
    s.add(p)
    inv.paid = round(inv.paid + body.amount, 2)
    if inv.paid >= inv.total:
        inv.status = "paid"
    audit(s, principal, "create", "payment", p.id, inv.patient_id)
    emit(s, "PaymentReceived", {"invoice_id": inv.id, "patient_id": inv.patient_id, "amount": body.amount},
         patient_id=inv.patient_id)
    return {"payment_id": p.id, "invoice": invoice_view(inv)}


class PrecheckIn(BaseModel):
    invoice_id: str
    documents: list[str] = Field(default_factory=list)
    policy_number: str | None = None


def precheck(inv: Invoice, documents: list[str], policy_number: str | None) -> list[dict]:
    rules = INSURER_RULES[inv.type]
    findings = []
    for doc in rules["required_documents"]:
        if doc not in documents:
            findings.append({"type": "missing_document", "item": doc, "severity": "blocking",
                             "message": f"Missing document: {doc.replace('_', ' ')}"})
    if not policy_number:
        findings.append({"type": "missing_field", "item": "policy_number", "severity": "blocking",
                         "message": "Policy number is required"})
    for item in inv.items:
        if not item.get("code"):
            findings.append({"type": "coding", "item": item["description"], "severity": "warning",
                             "message": f"No tariff code for '{item['description']}'"})
    if inv.total > rules["max_claim"]:
        findings.append({"type": "limit", "item": "total", "severity": "warning",
                         "message": f"Total {inv.total} exceeds the plan limit {rules['max_claim']}"})
    return findings


@router.post("/claims/precheck")
def claim_precheck(body: PrecheckIn, principal: Principal = Depends(require_role("billing_officer", "service")),
                   s: Session = Depends(get_session)):
    inv = _inv(s, body.invoice_id, principal)
    findings = precheck(inv, body.documents, body.policy_number)
    c = Claim(id=new_id("CL"), invoice_id=inv.id, status="prechecked", findings=findings, documents=body.documents)
    s.add(c)
    audit(s, principal, "precheck", "claim", c.id, inv.patient_id)
    return {"claim_id": c.id, "invoice_id": inv.id, "ready": not any(f["severity"] == "blocking" for f in findings),
            "findings": findings, "rules_source": f"kb:tariff_and_claim_rules#{inv.type}"}


class SubmitIn(BaseModel):
    claim_id: str
    approved_by_officer: bool = Field(description="L2: the billing officer approves submission")


@router.post("/claims/submit")
def submit_claim(body: SubmitIn, principal: Principal = Depends(require_role("billing_officer")),
                 s: Session = Depends(get_session)):
    c = s.get(Claim, body.claim_id)
    if not c:
        raise NotFound("Claim not found")
    if not body.approved_by_officer:
        raise ValidationFailed("Officer approval is required")
    if any(f["severity"] == "blocking" for f in c.findings):
        raise Conflict("Resolve blocking findings before submission")
    c.status = mock_insurer_submit(c)
    audit(s, principal, "submit", "claim", c.id)
    return {"claim_id": c.id, "status": c.status}


def mock_insurer_submit(c: Claim) -> str:
    """Mock insurer (no real insurer connection in scope)."""
    return "accepted"


# ------------------------------------------------------------- events
consumer = Consumer("billing")


@consumer.on("EncounterClosed")
def on_encounter_closed(s: Session, env: dict) -> None:
    d = env["data"]
    ctx = "ipd" if d.get("admission_id") else "opd"
    for svc in d.get("services", ["consultation"]):
        _add_charge(s, env, d["patient_id"], svc, svc.replace("_", " ").title(), 1, context=ctx,
                    reference=d["encounter_id"])


@consumer.on("LabResultReady")
def on_lab(s: Session, env: dict) -> None:
    d = env["data"]
    ctx = "ipd" if s.scalars(select(Admission).where(Admission.patient_id == d["patient_id"])).first() else "opd"
    for t in d.get("tests", []):
        _add_charge(s, env, d["patient_id"], f"lab:{t}", f"Lab test {t}", 1, context=ctx, reference=d["order_id"])


@consumer.on("MedicationDispensed")
def on_dispensed(s: Session, env: dict) -> None:
    d = env["data"]
    ctx = "ipd" if s.scalars(select(Admission).where(Admission.patient_id == d["patient_id"])).first() else "opd"
    for item in d.get("items", []):
        s.add(Charge(id=new_id("CH"), patient_id=d["patient_id"], source_event_id=env["event_id"], context=ctx,
                     reference=d["prescription_id"], code=f"DRUG-{item['drug'].upper()[:8]}",
                     description=item["name"], quantity=item["quantity"], unit_price=item["unit_price"],
                     amount=item["amount"]))


@consumer.on("PatientAdmitted")
def on_admitted(s: Session, env: dict) -> None:
    d = env["data"]
    if not s.get(Admission, d["admission_id"]):
        s.add(Admission(admission_id=d["admission_id"], patient_id=d["patient_id"],
                        admitted_at=datetime.fromisoformat(d["admitted_at"].replace("Z", ""))))


@consumer.on("PatientDischarged")
def on_discharged(s: Session, env: dict) -> None:
    d = env["data"]
    days = max(1, int(d.get("bed_days", 1)))
    _add_charge(s, env, d["patient_id"], "bed_day", f"Bed charges ({d.get('ward', 'ward')})", days, context="ipd",
                reference=d["admission_id"])
    adm = s.get(Admission, d["admission_id"])
    if adm:
        s.delete(adm)


@consumer.on("AdmissionCancelled")
def on_admission_cancelled(s: Session, env: dict) -> None:
    """Saga compensation: remove uninvoiced IPD charges of a cancelled admission."""
    d = env["data"]
    adm = s.get(Admission, d["admission_id"])
    stale = s.scalars(select(Charge).where(Charge.patient_id == d["patient_id"], Charge.context == "ipd",
                                           Charge.invoice_id.is_(None))).all()
    for ch in stale:
        s.delete(ch)
    if adm:
        s.delete(adm)
    log.info("billing.admission_compensated", extra={"admission_id": d["admission_id"], "count": len(stale)})


app = create_app("billing-service", [router], consumer=consumer,
                 description="Charges, invoices, payments and claim pre-check (mock insurer)")
