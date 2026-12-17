"""Doctor and Staff Service: departments, doctors, weekly schedules and slot
generation; slots can be created, blocked and queried by department and date (DOC-1)."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import DateTime, ForeignKey, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from shcommon.app import create_app
from shcommon.auth import Principal, require_role
from shcommon.db import Base, get_db, get_session
from shcommon.errors import Conflict, NotFound
from shcommon.events import Consumer

ANY_USER = ("patient", "receptionist", "doctor", "nurse", "administrator", "service", "billing_officer")


class Department(Base):
    __tablename__ = "departments"
    code: Mapped[str] = mapped_column(String(32), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    block: Mapped[str] = mapped_column(String(16), default="A")


class Doctor(Base):
    __tablename__ = "doctors"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    department: Mapped[str] = mapped_column(ForeignKey("departments.code"))
    weekly_days: Mapped[str] = mapped_column(String(32), default="0,1,2,3,4,5")  # Mon..Sat
    start_hour: Mapped[int] = mapped_column(default=9)
    end_hour: Mapped[int] = mapped_column(default=17)
    slot_minutes: Mapped[int] = mapped_column(default=30)


class Slot(Base):
    __tablename__ = "slots"
    id: Mapped[str] = mapped_column(String(48), primary_key=True)  # doctor:YYYYmmddHHMM
    doctor_id: Mapped[str] = mapped_column(ForeignKey("doctors.id"), index=True)
    department: Mapped[str] = mapped_column(String(32), index=True)
    start: Mapped[datetime] = mapped_column(DateTime, index=True)
    end: Mapped[datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(16), default="free")  # free | booked | blocked


DEPARTMENTS = [("general_medicine", "General Medicine", "A"), ("dermatology", "Dermatology", "B"),
               ("cardiology", "Cardiology", "C"), ("orthopedics", "Orthopedics", "C"),
               ("pediatrics", "Pediatrics", "D"), ("ent", "ENT", "B"), ("emergency", "Emergency", "ER")]
DOCTORS = [("D-17", "Dr. Meera Nair", "dermatology"), ("D-18", "Dr. Arjun Rao", "dermatology"),
           ("D-21", "Dr. Kavya Sen", "general_medicine"), ("D-22", "Dr. Vikram Das", "general_medicine"),
           ("D-31", "Dr. Farah Khan", "cardiology"), ("D-41", "Dr. Joseph Mathew", "orthopedics"),
           ("D-51", "Dr. Lata Pillai", "pediatrics"), ("D-61", "Dr. Sameer Gupta", "ent")]


def slot_id(doctor_id: str, start: datetime) -> str:
    return f"{doctor_id}:{start:%Y%m%d%H%M}"


def generate_slots(s: Session, doc: Doctor, start_day: date, days: int) -> int:
    created = 0
    for i in range(days):
        d = start_day + timedelta(days=i)
        if str(d.weekday()) not in doc.weekly_days.split(","):
            continue
        t = datetime.combine(d, time(doc.start_hour))
        end = datetime.combine(d, time(doc.end_hour))
        while t < end:
            sid = slot_id(doc.id, t)
            if s.get(Slot, sid) is None:
                s.add(Slot(id=sid, doctor_id=doc.id, department=doc.department, start=t,
                           end=t + timedelta(minutes=doc.slot_minutes)))
                created += 1
            t += timedelta(minutes=doc.slot_minutes)
    return created


def slot_view(sl: Slot, doctors: dict[str, str] | None = None) -> dict:
    return {"slot_id": sl.id, "doctor_id": sl.doctor_id, "doctor_name": (doctors or {}).get(sl.doctor_id),
            "department": sl.department, "start": sl.start.isoformat(timespec="minutes"),
            "end": sl.end.isoformat(timespec="minutes"), "status": sl.status}


PART_OF_DAY = {"morning": (6, 12), "afternoon": (12, 16), "evening": (16, 22)}

router = APIRouter(prefix="/v1", tags=["doctors"])


@router.get("/departments")
def departments(s: Session = Depends(get_session)):
    return {"items": [{"code": d.code, "name": d.name, "block": d.block} for d in s.scalars(select(Department))]}


@router.get("/doctors")
def doctors(department: str | None = None, _: Principal = Depends(require_role(*ANY_USER)),
            s: Session = Depends(get_session)):
    stmt = select(Doctor)
    if department:
        stmt = stmt.where(Doctor.department == department)
    return {"items": [{"id": d.id, "name": d.name, "department": d.department} for d in s.scalars(stmt)]}


@router.get("/doctors/{doctor_id}")
def doctor(doctor_id: str, _: Principal = Depends(require_role(*ANY_USER)), s: Session = Depends(get_session)):
    d = s.get(Doctor, doctor_id)
    if not d:
        raise NotFound("Doctor not found")
    return {"id": d.id, "name": d.name, "department": d.department, "weekly_days": d.weekly_days,
            "start_hour": d.start_hour, "end_hour": d.end_hour, "slot_minutes": d.slot_minutes}


@router.get("/doctors/{doctor_id}/slots")
def doctor_slots(doctor_id: str, date_: date = Query(alias="date"), _: Principal = Depends(require_role(*ANY_USER)),
                 s: Session = Depends(get_session)):
    start = datetime.combine(date_, time(0))
    rows = s.scalars(select(Slot).where(Slot.doctor_id == doctor_id, Slot.start >= start,
                                        Slot.start < start + timedelta(days=1)).order_by(Slot.start)).all()
    return {"items": [slot_view(r) for r in rows]}


@router.get("/slots/search")
def search_slots(department: str, date_: date = Query(alias="date"), part_of_day: str | None = None,
                 limit: int = Query(20, le=100), _: Principal = Depends(require_role(*ANY_USER)),
                 s: Session = Depends(get_session)):
    start = datetime.combine(date_, time(0))
    stmt = select(Slot).where(Slot.department == department, Slot.status == "free", Slot.start >= start,
                              Slot.start < start + timedelta(days=1), Slot.start > datetime.now())
    rows = s.scalars(stmt.order_by(Slot.start)).all()
    if part_of_day in PART_OF_DAY:
        lo, hi = PART_OF_DAY[part_of_day]
        rows = [r for r in rows if lo <= r.start.hour < hi]
    names = {d.id: d.name for d in s.scalars(select(Doctor))}
    return {"items": [slot_view(r, names) for r in rows[:limit]]}


@router.get("/slots/{sid}")
def get_slot(sid: str, _: Principal = Depends(require_role(*ANY_USER)), s: Session = Depends(get_session)):
    sl = s.get(Slot, sid)
    if not sl:
        raise NotFound("Slot not found")
    names = {d.id: d.name for d in s.scalars(select(Doctor))}
    return slot_view(sl, names)


class SlotIn(BaseModel):
    doctor_id: str
    start: datetime
    minutes: int = Field(30, ge=5, le=240)


@router.post("/slots", status_code=201)
def create_slot(body: SlotIn, _: Principal = Depends(require_role("administrator")),
                s: Session = Depends(get_session)):
    d = s.get(Doctor, body.doctor_id)
    if not d:
        raise NotFound("Doctor not found")
    sid = slot_id(d.id, body.start)
    if s.get(Slot, sid):
        raise Conflict("Slot already exists")
    sl = Slot(id=sid, doctor_id=d.id, department=d.department, start=body.start,
              end=body.start + timedelta(minutes=body.minutes))
    s.add(sl)
    return slot_view(sl)


class SlotStatus(BaseModel):
    status: str = Field(pattern="^(free|blocked)$")


@router.put("/slots/{sid}")
def set_slot_status(sid: str, body: SlotStatus, _: Principal = Depends(require_role("administrator", "receptionist")),
                    s: Session = Depends(get_session)):
    sl = s.get(Slot, sid)
    if not sl:
        raise NotFound("Slot not found")
    if sl.status == "booked" and body.status == "blocked":
        raise Conflict("Slot is booked; cancel the appointment first")
    sl.status = body.status
    return slot_view(sl)


class ScheduleIn(BaseModel):
    start_date: date
    days: int = Field(14, ge=1, le=60)


@router.post("/doctors/{doctor_id}/schedule")
def schedule(doctor_id: str, body: ScheduleIn, _: Principal = Depends(require_role("administrator")),
             s: Session = Depends(get_session)):
    d = s.get(Doctor, doctor_id)
    if not d:
        raise NotFound("Doctor not found")
    return {"created": generate_slots(s, d, body.start_date, body.days)}


# ---- events: keep slot status in step with appointments
consumer = Consumer("doctor-staff")


def _set(s: Session, sid: str | None, status: str) -> None:
    sl = s.get(Slot, sid) if sid else None
    if sl:
        sl.status = status


@consumer.on("AppointmentBooked")
def on_booked(s: Session, env: dict) -> None:
    _set(s, env["data"].get("slot_id"), "booked")


@consumer.on("AppointmentCancelled")
def on_cancelled(s: Session, env: dict) -> None:
    _set(s, env["data"].get("slot_id"), "free")


@consumer.on("AppointmentRescheduled")
def on_rescheduled(s: Session, env: dict) -> None:
    _set(s, env["data"].get("old_slot_id"), "free")
    _set(s, env["data"].get("slot_id"), "booked")


def seed() -> None:
    with get_db().session() as s:
        for code, name, block in DEPARTMENTS:
            if not s.get(Department, code):
                s.add(Department(code=code, name=name, block=block))
        s.flush()
        for did, name, dept in DOCTORS:
            if not s.get(Doctor, did):
                s.add(Doctor(id=did, name=name, department=dept, weekly_days="0,1,2,3,4,5,6"))
        s.flush()
        for d in s.scalars(select(Doctor)).all():
            generate_slots(s, d, date.today(), 14)


app = create_app("doctor-staff-service", [router], consumer=consumer, on_startup=seed, relay=False,
                 description="Doctors, departments, schedules and availability")
