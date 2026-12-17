"""Doctor and Staff Service unit tests: seed data, slot search, slot admin, role checks and the
appointment-event consumer that keeps slot status in step (idempotent)."""
from datetime import date, datetime, time, timedelta

import pytest
from shcommon.events import build_envelope
from shcommon.testing import auth

PATIENT = auth("patient", sub="u-p1", patient_id="P-1001")
RECEPTION = auth("receptionist", sub="u-r1")
ADMIN = auth("administrator", sub="u-a1")

TOMORROW = date.today() + timedelta(days=1)


def sid(doctor_id: str, d: date, hour: int, minute: int = 0) -> str:
    return f"{doctor_id}:{datetime.combine(d, time(hour, minute)):%Y%m%d%H%M}"


@pytest.fixture
def svc(load_service):
    return load_service("doctor_staff")


def slot(svc, slot_id, headers=PATIENT):
    return svc.client.get(f"/v1/slots/{slot_id}", headers=headers)


def appt_event(event_type, slot_id, assert_valid_event, **extra):
    data = {"appointment_id": "A-T1", "patient_id": "P-1001", "doctor_id": "D-17", "department": "dermatology",
            "slot_id": slot_id, "slot": datetime.combine(TOMORROW, time(10)).isoformat(), **extra}
    env = build_envelope(event_type, data, "P-1001")
    assert_valid_event(env)  # the fixture event itself matches the contract
    return env


def test_seed_departments_doctors_and_14_days_of_slots(svc):
    deps = svc.client.get("/v1/departments").json()["items"]
    assert len(deps) == 7 and {"cardiology", "dermatology", "emergency"} <= {d["code"] for d in deps}
    docs = svc.client.get("/v1/doctors", headers=PATIENT).json()["items"]
    assert len(docs) == 8
    derm = svc.client.get("/v1/doctors", params={"department": "dermatology"}, headers=PATIENT).json()["items"]
    assert {d["id"] for d in derm} == {"D-17", "D-18"}
    d17 = svc.client.get("/v1/doctors/D-17", headers=PATIENT).json()
    assert (d17["start_hour"], d17["end_hour"], d17["slot_minutes"]) == (9, 17, 30)
    day = svc.client.get("/v1/doctors/D-17/slots", params={"date": TOMORROW.isoformat()}, headers=PATIENT).json()
    assert len(day["items"]) == 16
    assert day["items"][0]["start"] == f"{TOMORROW.isoformat()}T09:00"
    assert day["items"][-1]["end"] == f"{TOMORROW.isoformat()}T17:00"
    beyond = date.today() + timedelta(days=14)
    assert svc.client.get("/v1/doctors/D-17/slots", params={"date": beyond.isoformat()},
                          headers=PATIENT).json()["items"] == []


def test_unknown_ids_are_404(svc):
    r = svc.client.get("/v1/doctors/D-999", headers=PATIENT)
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"
    assert slot(svc, "D-17:190001010900").status_code == 404


def test_search_by_department_and_part_of_day(svc):
    params = {"department": "dermatology", "date": TOMORROW.isoformat()}
    items = svc.client.get("/v1/slots/search", params=params | {"limit": 100}, headers=PATIENT).json()["items"]
    assert len(items) == 32  # two dermatologists x 16 slots
    assert all(i["status"] == "free" and i["department"] == "dermatology" and i["doctor_name"] for i in items)
    assert [i["start"] for i in items] == sorted(i["start"] for i in items)
    afternoon = svc.client.get("/v1/slots/search", params=params | {"part_of_day": "afternoon"},
                               headers=PATIENT).json()["items"]
    assert afternoon and all(12 <= int(i["start"][11:13]) < 16 for i in afternoon)
    assert len(svc.client.get("/v1/slots/search", params=params | {"limit": 5},
                              headers=PATIENT).json()["items"]) == 5
    assert svc.client.get("/v1/slots/search", params=params | {"limit": 500}, headers=PATIENT).status_code == 422
    past = {"department": "dermatology", "date": (date.today() - timedelta(days=1)).isoformat()}
    assert svc.client.get("/v1/slots/search", params=past, headers=PATIENT).json()["items"] == []


def test_auth_required_and_lab_technician_not_allowed(svc):
    assert svc.client.get("/v1/doctors").status_code == 401
    r = svc.client.get("/v1/doctors", headers=auth("lab_technician", sub="u-l"))
    assert r.status_code == 403 and r.json()["error"]["code"] == "AUTH_FORBIDDEN"
    assert svc.client.get("/v1/doctors", headers={"Authorization": "Bearer not-a-jwt"}).status_code == 401


def test_admin_creates_slot_and_duplicate_is_409(svc):
    start = datetime.combine(date.today() + timedelta(days=20), time(8, 15))
    body = {"doctor_id": "D-31", "start": start.isoformat(), "minutes": 20}
    r = svc.client.post("/v1/slots", headers=ADMIN, json=body)
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["slot_id"] == sid("D-31", start.date(), 8, 15)
    assert out["department"] == "cardiology" and out["end"].endswith("08:35") and out["status"] == "free"
    assert svc.client.post("/v1/slots", headers=ADMIN, json=body).status_code == 409
    assert svc.client.post("/v1/slots", headers=ADMIN, json=body | {"doctor_id": "D-999"}).status_code == 404
    assert svc.client.post("/v1/slots", headers=ADMIN, json=body | {"minutes": 1}).status_code == 422
    assert svc.client.post("/v1/slots", headers=RECEPTION, json=body).status_code == 403


def test_block_and_unblock_slot(svc):
    s = sid("D-21", TOMORROW, 11)
    r = svc.client.put(f"/v1/slots/{s}", headers=RECEPTION, json={"status": "blocked"})
    assert r.status_code == 200 and r.json()["status"] == "blocked"
    search = svc.client.get("/v1/slots/search", params={"department": "general_medicine", "date": TOMORROW.isoformat(),
                                                        "limit": 100}, headers=PATIENT).json()["items"]
    assert s not in {i["slot_id"] for i in search}
    assert svc.client.put(f"/v1/slots/{s}", headers=PATIENT, json={"status": "free"}).status_code == 403
    assert svc.client.put(f"/v1/slots/{s}", headers=ADMIN, json={"status": "booked"}).status_code == 422
    assert svc.client.put(f"/v1/slots/{s}", headers=ADMIN, json={"status": "free"}).json()["status"] == "free"


def test_booked_event_marks_slot_booked_idempotently_and_booked_slot_cannot_be_blocked(svc, assert_valid_event):
    s = sid("D-17", TOMORROW, 10)
    env = appt_event("AppointmentBooked", s, assert_valid_event, channel="portal")
    assert svc.deliver(env) == "processed"
    assert slot(svc, s).json()["status"] == "booked"
    assert svc.deliver(env) == "duplicate"
    r = svc.client.put(f"/v1/slots/{s}", headers=RECEPTION, json={"status": "blocked"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "DB_CONFLICT"
    search = svc.client.get("/v1/slots/search", params={"department": "dermatology", "date": TOMORROW.isoformat(),
                                                        "limit": 100}, headers=PATIENT).json()["items"]
    assert s not in {i["slot_id"] for i in search}


def test_cancel_and_reschedule_events_update_slots(svc, assert_valid_event):
    old, new = sid("D-17", TOMORROW, 10), sid("D-17", TOMORROW, 14)
    svc.deliver(appt_event("AppointmentBooked", old, assert_valid_event))
    assert svc.deliver(appt_event("AppointmentRescheduled", new, assert_valid_event, old_slot_id=old)) == "processed"
    assert slot(svc, old).json()["status"] == "free"
    assert slot(svc, new).json()["status"] == "booked"
    assert svc.deliver(appt_event("AppointmentCancelled", new, assert_valid_event)) == "processed"
    assert slot(svc, new).json()["status"] == "free"
    # an unknown slot id is ignored gracefully; unrelated events are not handled
    assert svc.deliver(appt_event("AppointmentBooked", "D-17:190001010900", assert_valid_event)) == "processed"
    assert svc.deliver(build_envelope("PatientRegistered", {"patient_id": "P-1001"}, "P-1001")) == "ignored"


def test_schedule_generation_is_admin_only_and_idempotent(svc):
    far = date.today() + timedelta(days=30)
    body = {"start_date": far.isoformat(), "days": 2}
    assert svc.client.post("/v1/doctors/D-61/schedule", headers=RECEPTION, json=body).status_code == 403
    r = svc.client.post("/v1/doctors/D-61/schedule", headers=ADMIN, json=body)
    assert r.status_code == 200 and r.json() == {"created": 32}
    assert svc.client.post("/v1/doctors/D-61/schedule", headers=ADMIN, json=body).json() == {"created": 0}
    assert svc.client.post("/v1/doctors/D-61/schedule", headers=ADMIN,
                           json=body | {"days": 61}).status_code == 422
    assert svc.client.post("/v1/doctors/D-999/schedule", headers=ADMIN, json=body).status_code == 404
