"""Appointment Service: search free slots, book, reschedule, cancel, check in,
waiting list and no-shows (APP-1..3). Double booking is prevented by a primary
key on slot_locks.slot_id: concurrent requests for the same slot get 409."""
from __future__ import annotations

import logging
import threading
import time as _time
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import DateTime, String, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, Session, mapped_column

from shcommon.app import create_app
from shcommon.audit import audit
from shcommon.auth import Principal, ensure_patient_scope, require_role
from shcommon.context import new_id
from shcommon.db import Base, get_db, get_session, utcnow
from shcommon.errors import Conflict, NotFound, ValidationFailed
from shcommon.events import emit
from shcommon.http import ServiceClient
from shcommon.telemetry import M

log = logging.getLogger("sh")
doctors_api = ServiceClient("doctor_staff", timeout=3.0)


class Appointment(Base):
    __tablename__ = "appointments"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    patient_id: Mapped[str] = mapped_column(String(16), index=True)
    doctor_id: Mapped[str] = mapped_column(String(16))
    department: Mapped[str] = mapped_column(String(32), index=True)
    slot_id: Mapped[str] = mapped_column(String(48))
    slot_start: Mapped[datetime] = mapped_column(DateTime, index=True)
    status: Mapped[str] = mapped_column(String(16), default="booked")
    channel: Mapped[str] = mapped_column(String(16), default="portal")
    reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    checked_in_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class SlotLock(Base):
    """One row per booked slot. The primary key is the concurrency guard."""
    __tablename__ = "slot_locks"
    slot_id: Mapped[str] = mapped_column(String(48), primary_key=True)
    appointment_id: Mapped[str] = mapped_column(String(16))


class WaitingEntry(Base):
    __tablename__ = "waiting_list"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    patient_id: Mapped[str] = mapped_column(String(16))
    department: Mapped[str] = mapped_column(String(32))
    day: Mapped[date]
    status: Mapped[str] = mapped_column(String(16), default="waiting")  # waiting | offered
    offered_slot_id: Mapped[str | None] = mapped_column(String(48), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


def view(a: Appointment) -> dict:
    return {"id": a.id, "patient_id": a.patient_id, "doctor_id": a.doctor_id, "department": a.department,
            "slot_id": a.slot_id, "slot_start": a.slot_start.isoformat(timespec="minutes"), "status": a.status,
            "channel": a.channel, "checked_in_at": a.checked_in_at.isoformat() if a.checked_in_at else None}


def _event_data(a: Appointment, **extra) -> dict:
    return {"appointment_id": a.id, "patient_id": a.patient_id, "doctor_id": a.doctor_id,
            "department": a.department, "slot_id": a.slot_id, "slot": a.slot_start.isoformat(timespec="minutes"),
            **extra}


def _lock_slot(s: Session, slot_id: str, appointment_id: str) -> None:
    try:
        with s.begin_nested():
            s.add(SlotLock(slot_id=slot_id, appointment_id=appointment_id))
            s.flush()
    except IntegrityError:
        raise Conflict("This slot has just been booked by someone else. Please choose another slot.")


def _load_slot(slot_id: str, token: str) -> dict:
    slot = doctors_api.get(f"/v1/slots/{slot_id}", token=token)
    if slot["status"] == "blocked":
        raise Conflict("Slot is not available")
    if datetime.fromisoformat(slot["start"]) < datetime.now():
        raise ValidationFailed("Slot is in the past")
    return slot


def _get(s: Session, appointment_id: str, principal: Principal) -> Appointment:
    a = s.get(Appointment, appointment_id)
    if not a:
        raise NotFound("Appointment not found")
    ensure_patient_scope(principal, a.patient_id)
    return a


router = APIRouter(prefix="/v1", tags=["appointments"])
BOOKERS = ("patient", "receptionist", "administrator")


@router.get("/appointments/search-slots")
def search_slots(department: str, date_: date = Query(alias="date"), part_of_day: str | None = None,
                 limit: int = Query(10, le=50),
                 principal: Principal = Depends(require_role(*BOOKERS, "nurse", "doctor")),
                 s: Session = Depends(get_session)):
    params = {"department": department, "date": date_.isoformat(), "limit": 50}
    if part_of_day:
        params["part_of_day"] = part_of_day
    slots = doctors_api.get("/v1/slots/search", token=principal.token, params=params)["items"]
    locked = set(s.scalars(select(SlotLock.slot_id).where(SlotLock.slot_id.in_([x["slot_id"] for x in slots]))))
    return {"items": [x for x in slots if x["slot_id"] not in locked][:limit]}


class BookIn(BaseModel):
    patient_id: str
    slot_id: str
    channel: str = Field("portal", pattern="^(agent|portal|reception)$")
    reason: str | None = Field(None, max_length=128)


@router.post("/appointments", status_code=201)
def book(body: BookIn, principal: Principal = Depends(require_role(*BOOKERS)), s: Session = Depends(get_session)):
    ensure_patient_scope(principal, body.patient_id)
    slot = _load_slot(body.slot_id, principal.token)
    channel = "reception" if principal.role == "receptionist" else body.channel
    a = Appointment(id=new_id("A"), patient_id=body.patient_id, doctor_id=slot["doctor_id"],
                    department=slot["department"], slot_id=body.slot_id,
                    slot_start=datetime.fromisoformat(slot["start"]), channel=channel, reason=body.reason)
    _lock_slot(s, body.slot_id, a.id)
    s.add(a)
    audit(s, principal, "create", "appointment", a.id, a.patient_id)
    emit(s, "AppointmentBooked", _event_data(a, doctor_name=slot.get("doctor_name"), channel=channel),
         patient_id=a.patient_id)
    M.add("sh.appointments.booked", channel=channel, department=a.department)
    log.info("appointment.booked", extra={"appointment_id": a.id, "channel": channel, "department": a.department})
    return view(a) | {"doctor_name": slot.get("doctor_name")}


@router.get("/appointments")
def list_appointments(patient_id: str | None = None, date_: date | None = Query(None, alias="date"),
                      doctor_id: str | None = None, status: str | None = None, limit: int = Query(50, le=200),
                      offset: int = 0,
                      principal: Principal = Depends(require_role("patient", "receptionist", "doctor", "nurse",
                                                                  "administrator", "billing_officer", "service")),
                      s: Session = Depends(get_session)):
    if principal.role == "patient":
        patient_id = principal.patient_id
    stmt = select(Appointment)
    if patient_id:
        stmt = stmt.where(Appointment.patient_id == patient_id)
    if doctor_id:
        stmt = stmt.where(Appointment.doctor_id == doctor_id)
    if status:
        stmt = stmt.where(Appointment.status == status)
    if date_:
        start = datetime.combine(date_, datetime.min.time())
        stmt = stmt.where(Appointment.slot_start >= start, Appointment.slot_start < start + timedelta(days=1))
    rows = s.scalars(stmt.order_by(Appointment.slot_start).limit(limit).offset(offset)).all()
    return {"items": [view(a) for a in rows], "limit": limit, "offset": offset}


@router.get("/appointments/{appointment_id}")
def get_appointment(appointment_id: str, principal: Principal = Depends(require_role(
        "patient", "receptionist", "doctor", "nurse", "administrator", "billing_officer", "service")),
        s: Session = Depends(get_session)):
    return view(_get(s, appointment_id, principal))


class RescheduleIn(BaseModel):
    slot_id: str


@router.put("/appointments/{appointment_id}")
def reschedule(appointment_id: str, body: RescheduleIn, principal: Principal = Depends(require_role(*BOOKERS)),
               s: Session = Depends(get_session)):
    a = _get(s, appointment_id, principal)
    if a.status != "booked":
        raise Conflict(f"Cannot reschedule an appointment that is {a.status}")
    slot = _load_slot(body.slot_id, principal.token)
    _lock_slot(s, body.slot_id, a.id)
    old_slot = a.slot_id
    lock = s.get(SlotLock, old_slot)
    if lock:
        s.delete(lock)
    a.slot_id, a.slot_start = body.slot_id, datetime.fromisoformat(slot["start"])
    a.doctor_id, a.department = slot["doctor_id"], slot["department"]
    audit(s, principal, "update", "appointment", a.id, a.patient_id, purpose="reschedule")
    emit(s, "AppointmentRescheduled", _event_data(a, old_slot_id=old_slot, doctor_name=slot.get("doctor_name")),
         patient_id=a.patient_id)
    _offer_to_waiting(s, a.department, old_slot)
    return view(a)


@router.post("/appointments/{appointment_id}/cancel")
def cancel(appointment_id: str, principal: Principal = Depends(require_role(*BOOKERS)),
           s: Session = Depends(get_session)):
    a = _get(s, appointment_id, principal)
    if a.status != "booked":
        raise Conflict(f"Cannot cancel an appointment that is {a.status}")
    a.status = "cancelled"
    lock = s.get(SlotLock, a.slot_id)
    if lock:
        s.delete(lock)
    audit(s, principal, "update", "appointment", a.id, a.patient_id, purpose="cancel")
    emit(s, "AppointmentCancelled", _event_data(a), patient_id=a.patient_id)
    _offer_to_waiting(s, a.department, a.slot_id)
    return view(a)


def _offer_to_waiting(s: Session, department: str, slot_id: str) -> None:
    """APP-2: a released slot is offered to the first patient on the waiting list."""
    try:
        day = datetime.strptime(slot_id.split(":")[1][:8], "%Y%m%d").date()
    except Exception:
        return
    entry = s.scalars(select(WaitingEntry).where(WaitingEntry.department == department, WaitingEntry.day == day,
                                                 WaitingEntry.status == "waiting").order_by(WaitingEntry.id)).first()
    if entry:
        entry.status, entry.offered_slot_id = "offered", slot_id
        emit(s, "WaitingListSlotOffered", {"patient_id": entry.patient_id, "slot_id": slot_id,
                                           "department": department}, patient_id=entry.patient_id)


@router.post("/appointments/{appointment_id}/checkin")
def checkin(appointment_id: str, principal: Principal = Depends(require_role("receptionist", "nurse", "administrator")),
            s: Session = Depends(get_session)):
    a = _get(s, appointment_id, principal)
    if a.status != "booked":
        raise Conflict(f"Cannot check in an appointment that is {a.status}")
    a.status, a.checked_in_at = "checked_in", utcnow()
    audit(s, principal, "update", "appointment", a.id, a.patient_id, purpose="checkin")
    emit(s, "PatientCheckedIn", _event_data(a, time=a.checked_in_at.isoformat() + "Z"), patient_id=a.patient_id)
    return view(a)


class WalkInIn(BaseModel):
    patient_id: str
    department: str


@router.post("/appointments/walk-in", status_code=201)
def walk_in(body: WalkInIn, principal: Principal = Depends(require_role("receptionist", "administrator")),
            s: Session = Depends(get_session)):
    """Walk-in: book the next free slot today in the department and check in at once."""
    slots = doctors_api.get("/v1/slots/search", token=principal.token,
                            params={"department": body.department, "date": date.today().isoformat(), "limit": 50})["items"]
    locked = set(s.scalars(select(SlotLock.slot_id)))
    free = [x for x in slots if x["slot_id"] not in locked]
    if not free:
        raise Conflict("No free slot today in this department")
    slot = free[0]
    a = Appointment(id=new_id("A"), patient_id=body.patient_id, doctor_id=slot["doctor_id"],
                    department=slot["department"], slot_id=slot["slot_id"],
                    slot_start=datetime.fromisoformat(slot["start"]), channel="reception", status="checked_in",
                    checked_in_at=utcnow())
    _lock_slot(s, slot["slot_id"], a.id)
    s.add(a)
    audit(s, principal, "create", "appointment", a.id, a.patient_id, purpose="walk_in")
    emit(s, "AppointmentBooked", _event_data(a, doctor_name=slot.get("doctor_name"), channel="reception",
                                             walk_in=True), patient_id=a.patient_id)
    emit(s, "PatientCheckedIn", _event_data(a, time=a.checked_in_at.isoformat() + "Z"), patient_id=a.patient_id)
    M.add("sh.appointments.booked", channel="reception", department=a.department)
    return view(a) | {"doctor_name": slot.get("doctor_name")}


@router.post("/appointments/{appointment_id}/no-show")
def no_show(appointment_id: str, principal: Principal = Depends(require_role("receptionist", "administrator")),
            s: Session = Depends(get_session)):
    a = _get(s, appointment_id, principal)
    _mark_no_show(s, a)
    return view(a)


def _mark_no_show(s: Session, a: Appointment) -> None:
    if a.status != "booked":
        raise Conflict(f"Appointment is {a.status}")
    a.status = "no_show"
    emit(s, "AppointmentNoShow", _event_data(a), patient_id=a.patient_id)
    M.add("sh.appointments.noshow", department=a.department)


class WaitIn(BaseModel):
    patient_id: str
    department: str
    day: date


@router.post("/waiting-list", status_code=201)
def join_waiting_list(body: WaitIn, principal: Principal = Depends(require_role(*BOOKERS)),
                      s: Session = Depends(get_session)):
    ensure_patient_scope(principal, body.patient_id)
    e = WaitingEntry(patient_id=body.patient_id, department=body.department, day=body.day)
    s.add(e)
    s.flush()
    return {"id": e.id, "status": e.status}


@router.get("/stats")
def stats(date_: date | None = Query(None, alias="date"),
          _: Principal = Depends(require_role("administrator", "sre", "service", "receptionist")),
          s: Session = Depends(get_session)):
    """Aggregates for the Operations Agent (no patient data)."""
    d = date_ or date.today()
    start = datetime.combine(d, datetime.min.time())
    rows = s.execute(select(Appointment.department, Appointment.status, func.count()).where(
        Appointment.slot_start >= start, Appointment.slot_start < start + timedelta(days=1)).group_by(
        Appointment.department, Appointment.status)).all()
    by_dept: dict[str, dict[str, int]] = {}
    for dept, st, n in rows:
        by_dept.setdefault(dept, {})[st] = n
    total = sum(n for _, _, n in rows)
    no_shows = sum(n for _, st, n in rows if st == "no_show")
    completed = sum(n for _, st, n in rows if st in ("checked_in", "completed", "no_show"))
    return {"date": d.isoformat(), "total_booked": total, "no_shows": no_shows,
            "no_show_rate": round(no_shows / completed, 3) if completed else 0.0,
            "by_department": by_dept, "source": "appointment-service:/v1/stats"}


def no_show_sweeper() -> None:
    """Marks booked appointments as no-show two hours after the slot start."""
    def _loop():
        while True:
            _time.sleep(60)
            try:
                with get_db().session() as s:
                    cutoff = datetime.now() - timedelta(hours=2)
                    for a in s.scalars(select(Appointment).where(Appointment.status == "booked",
                                                                 Appointment.slot_start < cutoff).limit(50)):
                        _mark_no_show(s, a)
            except Exception:
                log.exception("noshow.sweep_failed")

    threading.Thread(target=_loop, daemon=True, name="noshow-sweeper").start()


app = create_app("appointment-service", [router], background=[no_show_sweeper],
                 description="Booking, rescheduling, cancellation, check-in and waiting list")
