"""Appointment Service unit tests, including acceptance test T1 (no double booking)."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import pytest
from shcommon.testing import auth

PATIENT = auth("patient", sub="u-p1", patient_id="P-1001")
OTHER_PATIENT = auth("patient", sub="u-p2", patient_id="P-1002")
RECEPTION = auth("receptionist", sub="u-r1")


def _slot(slot_id: str, hours_ahead: int = 24, status: str = "free") -> dict:
    start = (datetime.now() + timedelta(hours=hours_ahead)).replace(minute=0, second=0, microsecond=0)
    return {"slot_id": slot_id, "doctor_id": "D-17", "doctor_name": "Dr Test", "department": "cardiology",
            "start": start.isoformat(), "status": status}


@pytest.fixture
def svc(load_service, monkeypatch):
    s = load_service("appointment")
    slots = {sid: _slot(sid) for sid in ("S-1", "S-2", "S-3", "S-RACE")}
    slots["S-PAST"] = _slot("S-PAST", hours_ahead=-2)
    slots["S-BLOCKED"] = _slot("S-BLOCKED", status="blocked")

    def fake_get(path, token=None, params=None, **_):
        if path.startswith("/v1/slots/search"):
            return {"items": [v for v in slots.values() if v["status"] == "free"]}
        return slots[path.rsplit("/", 1)[-1]]

    monkeypatch.setattr(s.module.doctors_api, "get", fake_get)
    return s


def book(svc, slot_id, headers=PATIENT, patient_id="P-1001"):
    return svc.client.post("/v1/appointments", headers=headers,
                           json={"patient_id": patient_id, "slot_id": slot_id, "channel": "portal"})


def test_book_writes_appointment_and_outbox_event(svc, assert_valid_event):
    r = book(svc, "S-1")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "booked" and body["slot_id"] == "S-1"
    events = svc.outbox("AppointmentBooked")
    assert len(events) == 1
    assert_valid_event(events[0])
    assert events[0]["patient_ref"].startswith("p_") and "P-1001" not in events[0]["patient_ref"]


def test_t1_twenty_parallel_bookings_exactly_one_succeeds(svc):
    """T1: 20 parallel requests for the same slot -> exactly 1 x 201 and 19 x 409, one AppointmentBooked."""
    with ThreadPoolExecutor(max_workers=20) as pool:
        codes = list(pool.map(lambda _: book(svc, "S-RACE").status_code, range(20)))
    assert codes.count(201) == 1, codes
    assert codes.count(409) == 19, codes
    assert len([e for e in svc.outbox("AppointmentBooked") if e["data"]["slot_id"] == "S-RACE"]) == 1


def test_second_booking_of_same_slot_is_409_with_error_body(svc):
    assert book(svc, "S-2").status_code == 201
    r = book(svc, "S-2", headers=OTHER_PATIENT, patient_id="P-1002")
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "DB_CONFLICT" and err["correlation_id"]


def test_patient_cannot_book_for_another_patient(svc):
    r = book(svc, "S-3", headers=PATIENT, patient_id="P-1002")
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "AUTH_FORBIDDEN"


def test_receptionist_booking_is_reception_channel(svc):
    r = book(svc, "S-3", headers=RECEPTION, patient_id="P-1002")
    assert r.status_code == 201
    assert svc.outbox("AppointmentBooked")[-1]["data"]["channel"] == "reception"


def test_past_and_blocked_slots_rejected(svc):
    assert book(svc, "S-PAST").status_code == 422
    assert book(svc, "S-BLOCKED").status_code == 409


def test_cancel_frees_slot_and_emits_event(svc, assert_valid_event):
    appt = book(svc, "S-1").json()
    r = svc.client.post(f"/v1/appointments/{appt['id']}/cancel", headers=PATIENT)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    assert_valid_event(svc.outbox("AppointmentCancelled")[0])
    assert book(svc, "S-1", headers=OTHER_PATIENT, patient_id="P-1002").status_code == 201


def test_no_token_is_401_and_wrong_role_is_403(svc):
    assert svc.client.post("/v1/appointments", json={"patient_id": "P-1001", "slot_id": "S-1"}).status_code == 401
    lab = auth("lab_technician", sub="u-l1")
    assert book(svc, "S-1", headers=lab).status_code == 403


def test_validation_error_does_not_echo_input(svc):
    r = svc.client.post("/v1/appointments", headers=PATIENT,
                        json={"patient_id": "P-1001", "slot_id": "S-1", "channel": "fax", "reason": "x" * 500})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "xxxxxxxx" not in r.text
