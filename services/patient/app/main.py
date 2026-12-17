"""Patient Service: registration with duplicate check and consent, demographics,
search (PAT-1, PAT-2). Publishes PatientRegistered."""
from __future__ import annotations

from datetime import date, datetime

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import Date, DateTime, ForeignKey, String, func, or_, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from shcommon.app import create_app
from shcommon.audit import audit
from shcommon.auth import Principal, ensure_patient_scope, require_role
from shcommon.context import new_id
from shcommon.db import Base, get_db, get_session, utcnow
from shcommon.errors import Conflict, NotFound
from shcommon.events import emit


class Patient(Base):
    __tablename__ = "patients"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    first_name: Mapped[str] = mapped_column(String(64))
    last_name: Mapped[str] = mapped_column(String(64))
    dob: Mapped[date] = mapped_column(Date)
    gender: Mapped[str] = mapped_column(String(16), default="unspecified")
    phone: Mapped[str] = mapped_column(String(32), index=True)
    email: Mapped[str | None] = mapped_column(String(128), nullable=True)
    address: Mapped[str | None] = mapped_column(String(256), nullable=True)
    insurance_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    preferred_channel: Mapped[str] = mapped_column(String(8), default="sms")
    preferred_language: Mapped[str] = mapped_column(String(8), default="en")


class Consent(Base):
    __tablename__ = "consents"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    patient_id: Mapped[str] = mapped_column(ForeignKey("patients.id"))
    kind: Mapped[str] = mapped_column(String(32))  # treatment | data_processing | reminders
    granted: Mapped[bool] = mapped_column(default=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PatientIn(BaseModel):
    first_name: str = Field(min_length=1, max_length=64)
    last_name: str = Field(min_length=1, max_length=64)
    dob: date
    gender: str = "unspecified"
    phone: str = Field(min_length=7, max_length=32)
    email: str | None = None
    address: str | None = None
    insurance_id: str | None = None
    preferred_channel: str = Field("sms", pattern="^(sms|email)$")
    consents: list[str] = Field(default_factory=lambda: ["treatment", "data_processing"])


class PatientUpdate(BaseModel):
    phone: str | None = Field(None, min_length=7, max_length=32)
    email: str | None = None
    address: str | None = None
    insurance_id: str | None = None
    preferred_channel: str | None = Field(None, pattern="^(sms|email)$")
    preferred_language: str | None = None


MINIMAL_ROLES = {"lab_technician", "pharmacist", "billing_officer"}


def view(p: Patient, principal: Principal) -> dict:
    if principal.role in MINIMAL_ROLES:  # "R minimal" in the access matrix
        return {"id": p.id, "name": f"{p.first_name} {p.last_name[0]}.", "dob": p.dob.isoformat(),
                "insurance_id": p.insurance_id if principal.role == "billing_officer" else None}
    return {"id": p.id, "first_name": p.first_name, "last_name": p.last_name, "dob": p.dob.isoformat(),
            "gender": p.gender, "phone": p.phone, "email": p.email, "address": p.address,
            "insurance_id": p.insurance_id, "preferred_channel": p.preferred_channel,
            "preferred_language": p.preferred_language}


router = APIRouter(prefix="/v1", tags=["patients"])


@router.post("/patients", status_code=201)
# "service": patient self-registration through identity (POST /v1/auth/register)
def register(body: PatientIn, principal: Principal = Depends(require_role("receptionist", "administrator", "service")),
             s: Session = Depends(get_session)):
    dup = s.scalars(select(Patient).where(
        func.lower(Patient.first_name) == body.first_name.lower(),
        func.lower(Patient.last_name) == body.last_name.lower(),
        Patient.dob == body.dob, Patient.phone == body.phone)).first()
    if dup:
        raise Conflict("A patient with the same name, date of birth and phone exists", details={"patient_id": dup.id})
    p = Patient(id=new_id("P"), **body.model_dump(exclude={"consents"}))
    s.add(p)
    s.flush()
    for kind in body.consents:
        s.add(Consent(patient_id=p.id, kind=kind, granted=True))
    audit(s, principal, "create", "patient", p.id, p.id, purpose="registration")
    emit(s, "PatientRegistered", {"patient_id": p.id}, patient_id=p.id)
    return {"id": p.id, "consents": body.consents}


@router.get("/patients")
def search(q: str = Query("", max_length=64), limit: int = Query(20, le=100), offset: int = 0,
           principal: Principal = Depends(require_role("receptionist", "doctor", "nurse", "administrator")),
           s: Session = Depends(get_session)):
    stmt = select(Patient)
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(or_(func.lower(Patient.first_name).like(like), func.lower(Patient.last_name).like(like),
                              Patient.phone.like(f"%{q}%"), Patient.id == q.upper()))
    rows = s.scalars(stmt.order_by(Patient.id).limit(limit).offset(offset)).all()
    audit(s, principal, "search", "patient", purpose="lookup")
    return {"items": [view(p, principal) for p in rows], "limit": limit, "offset": offset}


@router.get("/patients/{patient_id}")
def get_patient(patient_id: str, principal: Principal = Depends(require_role(
        "patient", "receptionist", "doctor", "nurse", "lab_technician", "pharmacist", "billing_officer",
        "administrator", "service")), s: Session = Depends(get_session)):
    ensure_patient_scope(principal, patient_id)
    p = s.get(Patient, patient_id)
    if not p:
        raise NotFound("Patient not found")
    audit(s, principal, "read", "patient", p.id, p.id)
    return view(p, principal)


@router.put("/patients/{patient_id}")
def update_patient(patient_id: str, body: PatientUpdate,
                   principal: Principal = Depends(require_role("patient", "receptionist", "administrator")),
                   s: Session = Depends(get_session)):
    ensure_patient_scope(principal, patient_id)
    p = s.get(Patient, patient_id)
    if not p:
        raise NotFound("Patient not found")
    changed = []
    for k, v in body.model_dump(exclude_none=True).items():
        setattr(p, k, v)
        changed.append(k)
    audit(s, principal, "update", "patient", p.id, p.id, purpose="contact_update:" + ",".join(changed))
    return view(p, principal)


@router.get("/patients/{patient_id}/contact")
def contact(patient_id: str, principal: Principal = Depends(require_role("service")),
            s: Session = Depends(get_session)):
    """Internal: contact details for the Notification Service at send time."""
    p = s.get(Patient, patient_id)
    if not p:
        raise NotFound("Patient not found")
    audit(s, principal, "read", "patient_contact", p.id, p.id, purpose="notification")
    return {"id": p.id, "first_name": p.first_name, "phone": p.phone, "email": p.email,
            "preferred_channel": p.preferred_channel, "preferred_language": p.preferred_language}


@router.get("/patients/{patient_id}/consents")
def consents(patient_id: str, principal: Principal = Depends(require_role("patient", "receptionist", "doctor",
                                                                            "administrator", "service")),
             s: Session = Depends(get_session)):
    ensure_patient_scope(principal, patient_id)
    rows = s.scalars(select(Consent).where(Consent.patient_id == patient_id)).all()
    return {"items": [{"kind": c.kind, "granted": c.granted} for c in rows]}


def seed() -> None:
    """Synthetic demo patients linked to the seeded patient users."""
    with get_db().session() as s:
        for pid, fn, ln, dob, phone in [("P-1001", "Asha", "Verma", date(1988, 4, 12), "+91-90000-01001"),
                                        ("P-1002", "Ravi", "Iyer", date(1975, 9, 30), "+91-90000-01002")]:
            if not s.get(Patient, pid):
                s.add(Patient(id=pid, first_name=fn, last_name=ln, dob=dob, phone=phone,
                              email=f"{fn.lower()}@example.test", insurance_id=f"INS-{pid[-4:]}"))
                s.flush()  # parent row first (foreign key)
                s.add(Consent(patient_id=pid, kind="treatment"))
                s.add(Consent(patient_id=pid, kind="data_processing"))
                s.add(Consent(patient_id=pid, kind="reminders"))


app = create_app("patient-service", [router], on_startup=seed,
                 description="Registration, demographics, consent and patient search")
