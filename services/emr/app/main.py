"""Clinical Records (EMR) Service: encounters, vitals, notes with amendment
history, diagnoses, allergies, lab orders, prescriptions, AI summary drafts that
need doctor approval (EMR-1, EMR-2, AG-3). Every read and write is audited."""
from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import JSON, DateTime, String, Text, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from shcommon.app import create_app
from shcommon.audit import audit
from shcommon.auth import Principal, ensure_patient_scope, require_role
from shcommon.context import new_id
from shcommon.db import Base, get_session, utcnow
from shcommon.errors import Conflict, NotFound
from shcommon.events import Consumer, emit
from shcommon.telemetry import M

log = logging.getLogger("sh")


class Encounter(Base):
    __tablename__ = "encounters"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    patient_id: Mapped[str] = mapped_column(String(16), index=True)
    appointment_id: Mapped[str | None] = mapped_column(String(16), nullable=True, unique=True)
    admission_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    doctor_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    department: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="open")  # open | in_consultation | closed
    complaints: Mapped[str | None] = mapped_column(Text, nullable=True)
    plan: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Vitals(Base):
    __tablename__ = "vitals"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    encounter_id: Mapped[str] = mapped_column(String(16), index=True)
    temperature_c: Mapped[float | None]
    pulse: Mapped[int | None]
    systolic: Mapped[int | None]
    diastolic: Mapped[int | None]
    resp_rate: Mapped[int | None]
    spo2: Mapped[int | None]
    recorded_by: Mapped[str] = mapped_column(String(32))
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Note(Base):
    __tablename__ = "notes"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    encounter_id: Mapped[str] = mapped_column(String(16), index=True)
    kind: Mapped[str] = mapped_column(String(16), default="clinical")  # clinical | triage
    text: Mapped[str] = mapped_column(Text)
    author: Mapped[str] = mapped_column(String(32))
    version: Mapped[int] = mapped_column(default=1)
    ai_generated: Mapped[bool] = mapped_column(default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class NoteVersion(Base):
    """Amendments keep history."""
    __tablename__ = "note_versions"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    note_id: Mapped[str] = mapped_column(String(16), index=True)
    version: Mapped[int]
    text: Mapped[str] = mapped_column(Text)
    author: Mapped[str] = mapped_column(String(32))
    saved_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Diagnosis(Base):
    __tablename__ = "diagnoses"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    encounter_id: Mapped[str] = mapped_column(String(16), index=True)
    code: Mapped[str] = mapped_column(String(16))  # ICD-10 style code
    description: Mapped[str] = mapped_column(String(128))
    author: Mapped[str] = mapped_column(String(32))


class Allergy(Base):
    __tablename__ = "allergies"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    patient_id: Mapped[str] = mapped_column(String(16), index=True)
    substance: Mapped[str] = mapped_column(String(64))
    reaction: Mapped[str] = mapped_column(String(64), default="")
    severity: Mapped[str] = mapped_column(String(16), default="moderate")


class LabOrder(Base):
    __tablename__ = "lab_orders"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    encounter_id: Mapped[str] = mapped_column(String(16), index=True)
    patient_id: Mapped[str] = mapped_column(String(16))
    tests: Mapped[list] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), default="ordered")  # ordered | resulted
    abnormal: Mapped[bool | None] = mapped_column(nullable=True)
    result_ref: Mapped[str | None] = mapped_column(String(32), nullable=True)
    ordered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    resulted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Prescription(Base):
    __tablename__ = "prescriptions"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    encounter_id: Mapped[str] = mapped_column(String(16), index=True)
    patient_id: Mapped[str] = mapped_column(String(16), index=True)
    doctor_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    items: Mapped[list] = mapped_column(JSON)  # [{drug, dose_mg, frequency_per_day, days}]
    status: Mapped[str] = mapped_column(String(16), default="issued")  # issued | dispensed
    issued_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Summary(Base):
    __tablename__ = "summaries"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    encounter_id: Mapped[str] = mapped_column(String(16), index=True)
    patient_id: Mapped[str] = mapped_column(String(16), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # encounter | discharge
    content: Mapped[str] = mapped_column(Text)
    sources: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="draft")  # draft | approved | rejected
    ai_generated: Mapped[bool] = mapped_column(default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    approved_by: Mapped[str | None] = mapped_column(String(32), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# ----------------------------------------------------------------- helpers
def _enc(s: Session, encounter_id: str) -> Encounter:
    e = s.get(Encounter, encounter_id)
    if not e:
        raise NotFound("Encounter not found")
    return e


def _allergies(s: Session, patient_id: str) -> list[dict]:
    return [{"substance": a.substance, "reaction": a.reaction, "severity": a.severity}
            for a in s.scalars(select(Allergy).where(Allergy.patient_id == patient_id))]


def encounter_view(s: Session, e: Encounter) -> dict:
    vit = s.scalars(select(Vitals).where(Vitals.encounter_id == e.id).order_by(Vitals.id)).all()
    notes = s.scalars(select(Note).where(Note.encounter_id == e.id).order_by(Note.updated_at)).all()
    dx = s.scalars(select(Diagnosis).where(Diagnosis.encounter_id == e.id)).all()
    orders = s.scalars(select(LabOrder).where(LabOrder.encounter_id == e.id)).all()
    rx = s.scalars(select(Prescription).where(Prescription.encounter_id == e.id)).all()
    return {
        "id": e.id, "patient_id": e.patient_id, "appointment_id": e.appointment_id, "admission_id": e.admission_id,
        "doctor_id": e.doctor_id, "department": e.department, "status": e.status,
        "allergies": _allergies(s, e.patient_id),  # shown prominently
        "complaints": e.complaints, "plan": e.plan,
        "opened_at": e.opened_at.isoformat(), "closed_at": e.closed_at.isoformat() if e.closed_at else None,
        "vitals": [{"id": f"vitals:{v.id}", "temperature_c": v.temperature_c, "pulse": v.pulse, "systolic": v.systolic,
                    "diastolic": v.diastolic, "resp_rate": v.resp_rate, "spo2": v.spo2,
                    "recorded_at": v.recorded_at.isoformat()} for v in vit],
        "notes": [{"id": n.id, "kind": n.kind, "text": n.text, "version": n.version, "author": n.author,
                   "ai_generated": n.ai_generated} for n in notes],
        "diagnoses": [{"id": f"dx:{d.id}", "code": d.code, "description": d.description} for d in dx],
        "lab_orders": [{"id": o.id, "tests": o.tests, "status": o.status, "abnormal": o.abnormal} for o in orders],
        "prescriptions": [{"id": p.id, "items": p.items, "status": p.status} for p in rx],
    }


CLINICAL_READ = ("doctor", "nurse", "service")
router = APIRouter(prefix="/v1", tags=["emr"])


class EncounterIn(BaseModel):
    patient_id: str
    appointment_id: str | None = None
    admission_id: str | None = None
    department: str | None = None
    complaints: str | None = Field(None, max_length=2000)


@router.post("/encounters", status_code=201)
def create_encounter(body: EncounterIn, principal: Principal = Depends(require_role("doctor", "nurse")),
                     s: Session = Depends(get_session)):
    e = Encounter(id=new_id("E"), doctor_id=principal.staff_id if principal.role == "doctor" else None,
                  **body.model_dump())
    s.add(e)
    audit(s, principal, "create", "encounter", e.id, e.patient_id)
    return {"id": e.id, "status": e.status}


@router.get("/encounters/{encounter_id}")
def get_encounter(encounter_id: str, request: Request, principal: Principal = Depends(require_role(*CLINICAL_READ)),
                  s: Session = Depends(get_session)):
    e = _enc(s, encounter_id)
    audit(s, principal, "read", "encounter", e.id, e.patient_id,
          source_ip=request.client.host if request.client else None)
    return encounter_view(s, e)


@router.get("/encounters")
def find_encounters(patient_id: str | None = None, appointment_id: str | None = None, status: str | None = None,
                    limit: int = Query(20, le=100),
                    principal: Principal = Depends(require_role(*CLINICAL_READ)), s: Session = Depends(get_session)):
    stmt = select(Encounter)
    if patient_id:
        stmt = stmt.where(Encounter.patient_id == patient_id)
    if appointment_id:
        stmt = stmt.where(Encounter.appointment_id == appointment_id)
    if status:
        stmt = stmt.where(Encounter.status == status)
    rows = s.scalars(stmt.order_by(Encounter.opened_at.desc()).limit(limit)).all()
    audit(s, principal, "search", "encounter", patient_id=patient_id)
    return {"items": [{"id": e.id, "patient_id": e.patient_id, "status": e.status, "department": e.department,
                       "opened_at": e.opened_at.isoformat()} for e in rows]}


@router.post("/encounters/{encounter_id}/start")
def start_consultation(encounter_id: str, principal: Principal = Depends(require_role("doctor")),
                       s: Session = Depends(get_session)):
    e = _enc(s, encounter_id)
    if e.started_at is None:
        e.started_at, e.status = utcnow(), "in_consultation"
        e.doctor_id = e.doctor_id or principal.staff_id
        if e.checked_in_at:
            wait = (e.started_at - e.checked_in_at).total_seconds() * 1000
            M.record("sh.opd.wait_ms", wait, department=e.department or "unknown")
    audit(s, principal, "update", "encounter", e.id, e.patient_id, purpose="start_consultation")
    return {"id": e.id, "status": e.status}


class EncounterUpdate(BaseModel):
    complaints: str | None = Field(None, max_length=2000)
    plan: str | None = Field(None, max_length=2000)


@router.put("/encounters/{encounter_id}")
def update_encounter(encounter_id: str, body: EncounterUpdate, principal: Principal = Depends(require_role("doctor")),
                     s: Session = Depends(get_session)):
    e = _enc(s, encounter_id)
    if e.status == "closed":
        raise Conflict("Encounter is closed")
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(e, k, v)
    audit(s, principal, "update", "encounter", e.id, e.patient_id)
    return {"id": e.id}


class VitalsIn(BaseModel):
    temperature_c: float | None = Field(None, ge=30, le=45)
    pulse: int | None = Field(None, ge=20, le=250)
    systolic: int | None = Field(None, ge=50, le=260)
    diastolic: int | None = Field(None, ge=30, le=160)
    resp_rate: int | None = Field(None, ge=4, le=60)
    spo2: int | None = Field(None, ge=50, le=100)


@router.post("/encounters/{encounter_id}/vitals", status_code=201)
def add_vitals(encounter_id: str, body: VitalsIn, principal: Principal = Depends(require_role("nurse", "doctor")),
               s: Session = Depends(get_session)):
    e = _enc(s, encounter_id)
    v = Vitals(encounter_id=e.id, recorded_by=principal.sub, **body.model_dump())
    s.add(v)
    audit(s, principal, "create", "vitals", e.id, e.patient_id)
    return {"encounter_id": e.id}


@router.get("/encounters/{encounter_id}/vitals")
def get_vitals(encounter_id: str, principal: Principal = Depends(require_role(*CLINICAL_READ)),
               s: Session = Depends(get_session)):
    e = _enc(s, encounter_id)
    audit(s, principal, "read", "vitals", e.id, e.patient_id)
    return {"items": encounter_view(s, e)["vitals"]}


class NoteIn(BaseModel):
    text: str = Field(min_length=1, max_length=8000)
    kind: str = Field("clinical", pattern="^(clinical|triage)$")
    ai_generated: bool = False


@router.post("/encounters/{encounter_id}/notes", status_code=201)
def add_note(encounter_id: str, body: NoteIn, principal: Principal = Depends(require_role("doctor", "nurse")),
             s: Session = Depends(get_session)):
    e = _enc(s, encounter_id)
    if principal.role == "nurse" and body.kind != "triage":
        from shcommon.auth import deny
        deny(principal, "nurse_can_only_write_triage_notes", "note", e.patient_id)
    n = Note(id=new_id("N"), encounter_id=e.id, kind=body.kind, text=body.text, author=principal.sub,
             ai_generated=body.ai_generated)
    s.add(n)
    s.add(NoteVersion(note_id=n.id, version=1, text=body.text, author=principal.sub))
    audit(s, principal, "create", "note", n.id, e.patient_id)
    return {"id": n.id, "version": 1}


class NoteAmend(BaseModel):
    text: str = Field(min_length=1, max_length=8000)


@router.put("/notes/{note_id}")
def amend_note(note_id: str, body: NoteAmend, principal: Principal = Depends(require_role("doctor")),
               s: Session = Depends(get_session)):
    n = s.get(Note, note_id)
    if not n:
        raise NotFound("Note not found")
    n.version += 1
    n.text, n.author, n.updated_at = body.text, principal.sub, utcnow()
    s.add(NoteVersion(note_id=n.id, version=n.version, text=body.text, author=principal.sub))
    e = _enc(s, n.encounter_id)
    audit(s, principal, "update", "note", n.id, e.patient_id, purpose="amend")
    return {"id": n.id, "version": n.version}


@router.get("/notes/{note_id}/history")
def note_history(note_id: str, principal: Principal = Depends(require_role("doctor")), s: Session = Depends(get_session)):
    rows = s.scalars(select(NoteVersion).where(NoteVersion.note_id == note_id).order_by(NoteVersion.version)).all()
    audit(s, principal, "read", "note_history", note_id)
    return {"items": [{"version": r.version, "text": r.text, "author": r.author, "saved_at": r.saved_at.isoformat()}
                      for r in rows]}


class DiagnosisIn(BaseModel):
    code: str = Field(max_length=16)
    description: str = Field(max_length=128)


@router.post("/encounters/{encounter_id}/diagnoses", status_code=201)
def add_diagnosis(encounter_id: str, body: DiagnosisIn, principal: Principal = Depends(require_role("doctor")),
                  s: Session = Depends(get_session)):
    e = _enc(s, encounter_id)
    s.add(Diagnosis(encounter_id=e.id, code=body.code, description=body.description, author=principal.sub))
    audit(s, principal, "create", "diagnosis", e.id, e.patient_id)
    return {"encounter_id": e.id}


class AllergyIn(BaseModel):
    substance: str = Field(max_length=64)
    reaction: str = Field("", max_length=64)
    severity: str = Field("moderate", pattern="^(mild|moderate|severe)$")


@router.get("/patients/{patient_id}/allergies")
def get_allergies(patient_id: str, principal: Principal = Depends(require_role("doctor", "nurse", "pharmacist", "service")),
                  s: Session = Depends(get_session)):
    audit(s, principal, "read", "allergy", patient_id=patient_id)
    return {"items": _allergies(s, patient_id)}


@router.post("/patients/{patient_id}/allergies", status_code=201)
def add_allergy(patient_id: str, body: AllergyIn, principal: Principal = Depends(require_role("doctor", "nurse")),
                s: Session = Depends(get_session)):
    s.add(Allergy(patient_id=patient_id, **body.model_dump()))
    audit(s, principal, "create", "allergy", patient_id=patient_id)
    return {"patient_id": patient_id}


class OrderIn(BaseModel):
    tests: list[str] = Field(min_length=1, max_length=20)


@router.post("/encounters/{encounter_id}/orders", status_code=201)
def order_tests(encounter_id: str, body: OrderIn, principal: Principal = Depends(require_role("doctor")),
                s: Session = Depends(get_session)):
    e = _enc(s, encounter_id)
    o = LabOrder(id=new_id("LO"), encounter_id=e.id, patient_id=e.patient_id, tests=[t.upper() for t in body.tests])
    s.add(o)
    audit(s, principal, "create", "lab_order", o.id, e.patient_id)
    emit(s, "LabOrdered", {"order_id": o.id, "encounter_id": e.id, "patient_id": e.patient_id, "tests": o.tests,
                           "ordering_doctor_id": principal.staff_id}, patient_id=e.patient_id)
    return {"id": o.id, "tests": o.tests}


class RxItem(BaseModel):
    drug: str = Field(max_length=64)
    dose_mg: float = Field(gt=0, le=10000)
    frequency_per_day: int = Field(ge=1, le=8)
    days: int = Field(ge=1, le=180)


class RxIn(BaseModel):
    encounter_id: str
    items: list[RxItem] = Field(min_length=1, max_length=20)


@router.post("/prescriptions", status_code=201)
def prescribe(body: RxIn, principal: Principal = Depends(require_role("doctor")), s: Session = Depends(get_session)):
    e = _enc(s, body.encounter_id)
    rx = Prescription(id=new_id("RX"), encounter_id=e.id, patient_id=e.patient_id, doctor_id=principal.staff_id,
                      items=[i.model_dump() for i in body.items])
    s.add(rx)
    audit(s, principal, "create", "prescription", rx.id, e.patient_id)
    emit(s, "PrescriptionIssued", {"prescription_id": rx.id, "encounter_id": e.id, "patient_id": e.patient_id,
                                   "items": rx.items, "doctor_id": principal.staff_id}, patient_id=e.patient_id)
    M.add("sh.prescriptions.issued")
    return {"id": rx.id, "items": rx.items}


@router.get("/prescriptions/{rx_id}")
def get_prescription(rx_id: str, principal: Principal = Depends(require_role("doctor", "nurse", "pharmacist", "service")),
                     s: Session = Depends(get_session)):
    rx = s.get(Prescription, rx_id)
    if not rx:
        raise NotFound("Prescription not found")
    audit(s, principal, "read", "prescription", rx.id, rx.patient_id)
    return {"id": rx.id, "encounter_id": rx.encounter_id, "patient_id": rx.patient_id, "items": rx.items,
            "status": rx.status, "doctor_id": rx.doctor_id}


@router.post("/encounters/{encounter_id}/close")
def close_encounter(encounter_id: str, principal: Principal = Depends(require_role("doctor")),
                    s: Session = Depends(get_session)):
    e = _enc(s, encounter_id)
    if e.status == "closed":
        raise Conflict("Encounter already closed")
    e.status, e.closed_at = "closed", utcnow()
    services = ["consultation"] if e.admission_id is None else ["inpatient_review"]
    audit(s, principal, "update", "encounter", e.id, e.patient_id, purpose="close")
    emit(s, "EncounterClosed", {"encounter_id": e.id, "patient_id": e.patient_id, "services": services,
                                "department": e.department or "unknown", "doctor_id": e.doctor_id,
                                "admission_id": e.admission_id}, patient_id=e.patient_id)
    return {"id": e.id, "status": e.status}


# ------------------------------------------------------- AI summary drafts (L2)
class SummaryIn(BaseModel):
    kind: str = Field(pattern="^(encounter|discharge)$")
    content: str = Field(min_length=1, max_length=20000)
    sources: list[str] = Field(default_factory=list)


@router.post("/encounters/{encounter_id}/summaries", status_code=201)
def save_summary_draft(encounter_id: str, body: SummaryIn,
                       principal: Principal = Depends(require_role("doctor", "service")),
                       s: Session = Depends(get_session)):
    """Agents may only save DRAFTS; a doctor approves before it is final."""
    e = _enc(s, encounter_id)
    sm = Summary(id=new_id("SM"), encounter_id=e.id, patient_id=e.patient_id, kind=body.kind, content=body.content,
                 sources=body.sources, status="draft", ai_generated=True)
    s.add(sm)
    audit(s, principal, "create", "summary_draft", sm.id, e.patient_id)
    return {"id": sm.id, "status": sm.status}


class SummaryDecision(BaseModel):
    approve: bool
    content: str | None = Field(None, max_length=20000)  # doctor edits


@router.post("/summaries/{summary_id}/decision")
def decide_summary(summary_id: str, body: SummaryDecision, principal: Principal = Depends(require_role("doctor")),
                   s: Session = Depends(get_session)):
    sm = s.get(Summary, summary_id)
    if not sm:
        raise NotFound("Summary not found")
    if sm.status != "draft":
        raise Conflict(f"Summary already {sm.status}")
    if body.content:
        sm.content = body.content
    sm.status = "approved" if body.approve else "rejected"
    sm.approved_by, sm.approved_at = principal.sub, utcnow()
    audit(s, principal, "approve" if body.approve else "reject", "summary", sm.id, sm.patient_id)
    return {"id": sm.id, "status": sm.status}


@router.get("/summaries/{summary_id}")
def get_summary(summary_id: str, principal: Principal = Depends(require_role("doctor", "patient", "service")),
                s: Session = Depends(get_session)):
    sm = s.get(Summary, summary_id)
    if not sm:
        raise NotFound("Summary not found")
    ensure_patient_scope(principal, sm.patient_id)
    if principal.role == "patient" and sm.status != "approved":
        raise NotFound("Summary not found")
    audit(s, principal, "read", "summary", sm.id, sm.patient_id)
    return {"id": sm.id, "encounter_id": sm.encounter_id, "kind": sm.kind, "content": sm.content,
            "sources": sm.sources, "status": sm.status, "ai_generated": sm.ai_generated}


@router.get("/patients/{patient_id}/summaries")
def patient_summaries(patient_id: str, principal: Principal = Depends(require_role("patient", "doctor")),
                      s: Session = Depends(get_session)):
    """Patients see approved summaries of their own records only."""
    ensure_patient_scope(principal, patient_id)
    stmt = select(Summary).where(Summary.patient_id == patient_id)
    if principal.role == "patient":
        stmt = stmt.where(Summary.status == "approved")
    rows = s.scalars(stmt.order_by(Summary.created_at.desc())).all()
    audit(s, principal, "read", "summary", patient_id=patient_id)
    return {"items": [{"id": r.id, "kind": r.kind, "status": r.status, "content": r.content,
                       "created_at": r.created_at.isoformat()} for r in rows]}


@router.get("/stats/waits")
def wait_stats(principal: Principal = Depends(require_role("administrator", "sre", "service")),
               s: Session = Depends(get_session)):
    """Average OPD wait (check-in to consultation start) per department today."""
    today = datetime.combine(datetime.now().date(), datetime.min.time())
    rows = s.scalars(select(Encounter).where(Encounter.checked_in_at >= today)).all()
    by: dict[str, list[float]] = {}
    waiting: dict[str, int] = {}
    for e in rows:
        d = e.department or "unknown"
        if e.started_at:
            by.setdefault(d, []).append((e.started_at - e.checked_in_at).total_seconds() / 60)
        elif e.status == "open":
            waiting[d] = waiting.get(d, 0) + 1
            by.setdefault(d, []).append((utcnow() - e.checked_in_at).total_seconds() / 60)
    return {"avg_wait_min": {d: round(sum(v) / len(v), 1) for d, v in by.items() if v},
            "currently_waiting": waiting, "source": "emr-service:/v1/stats/waits"}


# ---------------------------------------------------------------- events
consumer = Consumer("emr")


@consumer.on("PatientCheckedIn")
def on_checked_in(s: Session, env: dict) -> None:
    d = env["data"]
    if s.scalars(select(Encounter).where(Encounter.appointment_id == d["appointment_id"])).first():
        return
    checked = datetime.fromisoformat(d["time"].replace("Z", "")) if d.get("time") else utcnow()
    s.add(Encounter(id=new_id("E"), patient_id=d["patient_id"], appointment_id=d["appointment_id"],
                    doctor_id=d.get("doctor_id"), department=d.get("department"), checked_in_at=checked))


@consumer.on("LabResultReady")
def on_lab_result(s: Session, env: dict) -> None:
    d = env["data"]
    o = s.get(LabOrder, d["order_id"])
    if o:
        o.status, o.abnormal, o.result_ref, o.resulted_at = "resulted", d.get("abnormal"), d.get("result_ref"), utcnow()


@consumer.on("MedicationDispensed")
def on_dispensed(s: Session, env: dict) -> None:
    rx = s.get(Prescription, env["data"]["prescription_id"])
    if rx:
        rx.status = "dispensed"


@consumer.on("PatientAdmitted")
def on_admitted(s: Session, env: dict) -> None:
    d = env["data"]
    s.add(Encounter(id=new_id("E"), patient_id=d["patient_id"], admission_id=d["admission_id"],
                    department=d.get("ward"), status="open", checked_in_at=None))


@consumer.on("PatientDischarged")
def on_discharged(s: Session, env: dict) -> None:
    d = env["data"]
    for e in s.scalars(select(Encounter).where(Encounter.admission_id == d["admission_id"], Encounter.status != "closed")):
        e.status, e.closed_at = "closed", utcnow()


app = create_app("emr-service", [router], consumer=consumer,
                 description="Encounters, vitals, notes, diagnoses, allergies, orders, prescriptions")
