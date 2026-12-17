"""Bed and Ward Service: wards, beds, admission, transfer, discharge with one
patient per bed, occupancy, PatientAdmitted / PatientDischarged (BED-1).
Admission cancellation publishes AdmissionCancelled (saga compensation)."""
from __future__ import annotations

import logging
import math
from datetime import datetime

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import DateTime, ForeignKey, String, func, select, update
from sqlalchemy.orm import Mapped, Session, mapped_column

from shcommon.app import create_app
from shcommon.audit import audit
from shcommon.auth import Principal, require_role
from shcommon.context import new_id
from shcommon.db import Base, get_db, get_session, utcnow
from shcommon.errors import Conflict, NotFound
from shcommon.events import emit
from shcommon.telemetry import M

log = logging.getLogger("sh")


class Ward(Base):
    __tablename__ = "wards"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))


class Bed(Base):
    __tablename__ = "beds"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    ward_id: Mapped[str] = mapped_column(ForeignKey("wards.id"), index=True)
    status: Mapped[str] = mapped_column(String(16), default="free")  # free | occupied | cleaning | blocked
    patient_id: Mapped[str | None] = mapped_column(String(16), nullable=True, unique=True)


class Admission(Base):
    __tablename__ = "admissions"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    patient_id: Mapped[str] = mapped_column(String(16), index=True)
    bed_id: Mapped[str] = mapped_column(String(16))
    ward_id: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16), default="admitted")  # admitted | discharged | cancelled
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    admitted_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    discharged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


WARDS = [("GEN-A", "General Ward A", 10), ("GEN-B", "General Ward B", 10), ("ICU", "Intensive Care", 4),
         ("PED", "Paediatric Ward", 6)]

router = APIRouter(prefix="/v1", tags=["beds"])


def adm_view(a: Admission) -> dict:
    return {"id": a.id, "patient_id": a.patient_id, "bed_id": a.bed_id, "ward_id": a.ward_id, "status": a.status,
            "admitted_at": a.admitted_at.isoformat(),
            "discharged_at": a.discharged_at.isoformat() if a.discharged_at else None}


def _claim_bed(s: Session, bed_id: str, patient_id: str) -> bool:
    """Atomic conditional update: a bed can belong to one patient at a time."""
    res = s.execute(update(Bed).where(Bed.id == bed_id, Bed.status == "free")
                    .values(status="occupied", patient_id=patient_id))
    return res.rowcount == 1


class AdmitIn(BaseModel):
    patient_id: str
    ward_id: str | None = None
    bed_id: str | None = None
    reason: str | None = Field(None, max_length=128)


@router.post("/admissions", status_code=201)
def admit(body: AdmitIn, principal: Principal = Depends(require_role("nurse", "doctor", "administrator")),
          s: Session = Depends(get_session)):
    if s.scalars(select(Admission).where(Admission.patient_id == body.patient_id,
                                         Admission.status == "admitted")).first():
        raise Conflict("Patient is already admitted")
    candidates = [body.bed_id] if body.bed_id else [b.id for b in s.scalars(
        select(Bed).where(Bed.status == "free", *( [Bed.ward_id == body.ward_id] if body.ward_id else [])).order_by(Bed.id))]
    bed_id = next((b for b in candidates if _claim_bed(s, b, body.patient_id)), None)
    if bed_id is None:
        raise Conflict("No free bed available")
    bed = s.get(Bed, bed_id)
    a = Admission(id=new_id("ADM"), patient_id=body.patient_id, bed_id=bed_id, ward_id=bed.ward_id, reason=body.reason)
    s.add(a)
    s.flush()
    audit(s, principal, "create", "admission", a.id, a.patient_id)
    emit(s, "PatientAdmitted", {"admission_id": a.id, "bed_id": bed_id, "ward": bed.ward_id,
                                "patient_id": a.patient_id, "admitted_at": a.admitted_at.isoformat() + "Z"},
         patient_id=a.patient_id)
    return adm_view(a)


@router.get("/admissions/{admission_id}")
def get_admission(admission_id: str, principal: Principal = Depends(require_role("nurse", "doctor", "administrator",
                                                                                 "receptionist", "service")),
                  s: Session = Depends(get_session)):
    a = s.get(Admission, admission_id)
    if not a:
        raise NotFound("Admission not found")
    return adm_view(a)


@router.get("/admissions")
def list_admissions(status: str | None = "admitted", patient_id: str | None = None,
                    principal: Principal = Depends(require_role("nurse", "doctor", "administrator", "receptionist",
                                                                "service")),
                    s: Session = Depends(get_session)):
    stmt = select(Admission)
    if status:
        stmt = stmt.where(Admission.status == status)
    if patient_id:
        stmt = stmt.where(Admission.patient_id == patient_id)
    return {"items": [adm_view(a) for a in s.scalars(stmt.order_by(Admission.admitted_at.desc()).limit(200))]}


class TransferIn(BaseModel):
    bed_id: str


@router.put("/admissions/{admission_id}/transfer")
def transfer(admission_id: str, body: TransferIn, principal: Principal = Depends(require_role("nurse", "administrator")),
             s: Session = Depends(get_session)):
    a = s.get(Admission, admission_id)
    if not a or a.status != "admitted":
        raise NotFound("Active admission not found")
    old = s.get(Bed, a.bed_id)
    old.status, old.patient_id = "cleaning", None
    s.flush()
    if not _claim_bed(s, body.bed_id, a.patient_id):
        raise Conflict("Target bed is not free")
    a.bed_id, a.ward_id = body.bed_id, s.get(Bed, body.bed_id).ward_id
    audit(s, principal, "update", "admission", a.id, a.patient_id, purpose="transfer")
    return adm_view(a)


@router.post("/admissions/{admission_id}/discharge")
def discharge(admission_id: str, principal: Principal = Depends(require_role("nurse", "doctor", "administrator")),
              s: Session = Depends(get_session)):
    a = s.get(Admission, admission_id)
    if not a or a.status != "admitted":
        raise Conflict("Admission is not active")
    a.status, a.discharged_at = "discharged", utcnow()
    bed = s.get(Bed, a.bed_id)
    bed.status, bed.patient_id = "cleaning", None
    days = max(1, math.ceil((a.discharged_at - a.admitted_at).total_seconds() / 86400))
    audit(s, principal, "update", "admission", a.id, a.patient_id, purpose="discharge")
    emit(s, "PatientDischarged", {"admission_id": a.id, "bed_id": a.bed_id, "ward": a.ward_id,
                                  "patient_id": a.patient_id, "bed_days": days}, patient_id=a.patient_id)
    return adm_view(a) | {"bed_days": days}


@router.post("/admissions/{admission_id}/cancel")
def cancel_admission(admission_id: str, principal: Principal = Depends(require_role("nurse", "administrator")),
                     s: Session = Depends(get_session)):
    """Compensating action of the admission saga."""
    a = s.get(Admission, admission_id)
    if not a or a.status != "admitted":
        raise Conflict("Admission is not active")
    a.status = "cancelled"
    bed = s.get(Bed, a.bed_id)
    bed.status, bed.patient_id = "free", None
    audit(s, principal, "update", "admission", a.id, a.patient_id, purpose="cancel")
    emit(s, "AdmissionCancelled", {"admission_id": a.id, "bed_id": a.bed_id, "patient_id": a.patient_id},
         patient_id=a.patient_id)
    return adm_view(a)


@router.get("/beds")
def beds(ward_id: str | None = None, principal: Principal = Depends(require_role("nurse", "doctor", "administrator",
                                                                                 "receptionist", "service")),
         s: Session = Depends(get_session)):
    stmt = select(Bed)
    if ward_id:
        stmt = stmt.where(Bed.ward_id == ward_id)
    return {"items": [{"id": b.id, "ward_id": b.ward_id, "status": b.status,
                       "occupied": b.patient_id is not None} for b in s.scalars(stmt.order_by(Bed.id))]}


class BedStatus(BaseModel):
    status: str = Field(pattern="^(free|cleaning|blocked)$")


@router.put("/beds/{bed_id}")
def set_bed(bed_id: str, body: BedStatus, principal: Principal = Depends(require_role("nurse", "administrator")),
            s: Session = Depends(get_session)):
    b = s.get(Bed, bed_id)
    if not b:
        raise NotFound("Bed not found")
    if b.status == "occupied":
        raise Conflict("Bed is occupied; discharge or transfer first")
    b.status = body.status
    return {"id": b.id, "status": b.status}


def occupancy(s: Session) -> dict:
    rows = s.execute(select(Bed.ward_id, Bed.status, func.count()).group_by(Bed.ward_id, Bed.status)).all()
    wards: dict[str, dict[str, int]] = {}
    for w, st, n in rows:
        wards.setdefault(w, {})[st] = n
    out = {}
    for w, c in wards.items():
        total = sum(c.values())
        out[w] = {"total": total, "occupied": c.get("occupied", 0),
                  "ratio": round(c.get("occupied", 0) / total, 3) if total else 0.0}
    total = sum(v["total"] for v in out.values())
    occ = sum(v["occupied"] for v in out.values())
    return {"wards": out, "overall_ratio": round(occ / total, 3) if total else 0.0, "total_beds": total,
            "occupied": occ, "source": "bed-ward-service:/v1/occupancy"}


@router.get("/occupancy")
def get_occupancy(principal: Principal = Depends(require_role("nurse", "doctor", "administrator", "sre", "service")),
                  s: Session = Depends(get_session)):
    return occupancy(s)


def seed() -> None:
    with get_db().session() as s:
        for wid, name, n in WARDS:
            if not s.get(Ward, wid):
                s.add(Ward(id=wid, name=name))
                s.flush()  # parent row first (foreign key)
                for i in range(1, n + 1):
                    s.add(Bed(id=f"{wid}-{i:02d}", ward_id=wid))

    def _gauge():
        with get_db().session() as s:
            occ = occupancy(s)
        return [(v["ratio"], {"ward": w}) for w, v in occ["wards"].items()]

    M.gauge("sh.beds.occupancy_ratio", _gauge)


app = create_app("bed-ward-service", [router], on_startup=seed,
                 description="Wards, beds, admission, transfer, discharge and occupancy")
