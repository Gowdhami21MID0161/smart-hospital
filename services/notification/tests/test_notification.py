"""Notification Service unit tests: templates, dedupe/idempotency, event-driven scheduling, mock provider
delivery, retries -> failed work -> redrive, privacy of logs and role checks."""
import logging
from datetime import datetime, timedelta

import pytest
from conftest import make_event
from shcommon.testing import auth

SERVICE = auth("service", sub="svc-test")
RECEPTION = auth("receptionist", sub="u-r1")
ADMIN = auth("administrator", sub="u-a1")
SRE = auth("sre", sub="u-s1")
PATIENT = auth("patient", sub="u-p1", patient_id="P-1001")
OTHER_PATIENT = auth("patient", sub="u-p2", patient_id="P-1002")

CONTACT = {"first_name": "Zorblaxia", "phone": "+910000012345", "email": "zorblaxia@example.test"}


@pytest.fixture
def svc(load_service, monkeypatch):
    s = load_service("notification")
    calls = []

    def fake_get(path, token=None, **_):
        calls.append(path)
        return dict(CONTACT)

    monkeypatch.setattr(s.module.patients_api, "get", fake_get)
    monkeypatch.setattr(s.module.service_tokens, "get", lambda: "test-service-token")
    monkeypatch.setattr(s.module, "MOCK_FAILURE_RATE", 0.0)
    s.contact_calls = calls
    return s


def notify(svc, headers=SERVICE, **kw):
    body = {"recipient_type": "patient", "recipient_id": "P-1001", "template": "invoice_generated",
            "params": {"invoice_id": "INV-1", "amount": 500}} | kw
    return svc.client.post("/v1/notifications", headers=headers, json=body)


def rows(svc):
    from shcommon.db import get_db
    from sqlalchemy import select

    with get_db().session() as s:
        return [(n.template, n.recipient_type, n.recipient_id, n.priority, n.channel, n.status, n.scheduled_for)
                for n in s.scalars(select(svc.module.Notification).order_by(svc.module.Notification.created_at))]


def make_due(svc):
    """Pull every scheduled notification's time into the past (backoff/reminders) for deterministic sends."""
    from shcommon.db import get_db
    from sqlalchemy import update

    N = svc.module.Notification
    with get_db().session() as s:
        s.execute(update(N).where(N.status == "scheduled").values(scheduled_for=datetime(2000, 1, 1)))


def test_create_with_known_template_and_unknown_template_is_422(svc):
    r = notify(svc)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "scheduled" and body["template"] == "invoice_generated" and body["attempts"] == 0
    bad = notify(svc, template="does_not_exist")
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "VALIDATION_ERROR"
    assert len(rows(svc)) == 1


def test_dedupe_key_prevents_duplicate_notifications(svc):
    first = notify(svc, dedupe_key="inv-INV-1")
    second = notify(svc, dedupe_key="inv-INV-1", params={"invoice_id": "INV-1", "amount": 999})
    assert first.status_code == 201 and second.status_code == 201
    assert second.json()["duplicate"] is True and second.json()["id"] == first.json()["id"]
    assert len(rows(svc)) == 1


def test_send_due_delivers_through_mock_provider_and_masks_contact(svc):
    nid = notify(svc).json()["id"]
    assert svc.module.send_due() == 1
    n = svc.client.get(f"/v1/notifications/{nid}", headers=SERVICE).json()
    assert n["status"] == "sent" and n["attempts"] == 1 and n["sent_at"]
    out = svc.client.get("/v1/mock-outbox", headers=ADMIN).json()["items"]
    assert len(out) == 1
    assert out[0]["notification_id"] == nid
    assert out[0]["body"] == "Your invoice INV-1 for INR 500 is ready in the portal."
    assert out[0]["to"] == "+91****45" and CONTACT["phone"] not in str(out)
    assert svc.contact_calls == ["/v1/patients/P-1001/contact"]
    assert svc.module.send_due() == 0  # nothing left to send


def test_rendered_name_never_reaches_logs(svc, caplog):
    notify(svc, template="appointment_confirmed",
           params={"appointment_id": "A-1", "doctor": "Dr Test", "department": "cardiology", "slot": "x"})
    with caplog.at_level(logging.DEBUG):
        assert svc.module.send_due() == 1
    body = svc.client.get("/v1/mock-outbox", headers=ADMIN).json()["items"][0]["body"]
    assert body.startswith("Hello Zorblaxia,")  # the message itself is personalised...
    logged = " ".join(f"{r.getMessage()} {r.__dict__}" for r in caplog.records)
    assert "notification.sent" in logged
    for secret in ("Zorblaxia", CONTACT["phone"], CONTACT["email"], "P-1001"):  # ...the logs are not
        assert secret not in logged


def test_appointment_booked_schedules_confirmation_and_reminders(svc, assert_valid_event):
    slot = (datetime.now() + timedelta(days=3)).replace(second=0, microsecond=0).isoformat()
    env = make_event("AppointmentBooked", {"appointment_id": "A-1", "patient_id": "P-1001", "doctor_id": "D-17",
                                           "doctor_name": "Dr Test", "department": "cardiology", "slot_id": "S-1",
                                           "slot": slot, "channel": "portal"}, "P-1001")
    assert_valid_event(env)
    assert svc.deliver(env) == "processed"
    assert svc.deliver(env) == "duplicate"
    got = rows(svc)
    assert sorted(r[0] for r in got) == ["appointment_confirmed", "appointment_reminder_24h",
                                         "appointment_reminder_2h"]
    assert all(r[1:3] == ("patient", "P-1001") for r in got)
    times = {r[0]: r[6] for r in got}
    assert times["appointment_confirmed"] < times["appointment_reminder_24h"] < times["appointment_reminder_2h"]

    cancel = make_event("AppointmentCancelled", {"appointment_id": "A-1", "patient_id": "P-1001", "slot": slot,
                                                 "slot_id": "S-1"}, "P-1001")
    assert svc.deliver(cancel) == "processed"
    status = {r[0]: r[5] for r in rows(svc)}
    assert status["appointment_reminder_24h"] == status["appointment_reminder_2h"] == "cancelled"
    assert status["appointment_cancelled"] == "scheduled"


def test_appointment_soon_skips_past_reminders(svc):
    slot = (datetime.now() + timedelta(hours=5)).replace(second=0, microsecond=0).isoformat()
    svc.deliver(make_event("AppointmentBooked", {"appointment_id": "A-2", "patient_id": "P-1001",
                                                 "doctor_id": "D-17", "department": "ent", "slot_id": "S-2",
                                                 "slot": slot}, "P-1001"))
    assert sorted(r[0] for r in rows(svc)) == ["appointment_confirmed", "appointment_reminder_2h"]


def test_critical_lab_value_is_high_priority_pager_and_deduped_per_alert(svc, assert_valid_event):
    data = {"alert_id": "AL-1", "order_id": "LO-1", "test": "K", "value_ref": "R-1", "patient_id": "P-1001",
            "doctor_id": "D-17"}
    e1 = make_event("CriticalLabValueDetected", data, "P-1001")
    e2 = make_event("CriticalLabValueDetected", data, "P-1001")  # same alert, different event id
    assert_valid_event(e1)
    assert svc.deliver(e1) == "processed" and svc.deliver(e2) == "processed"
    got = rows(svc)
    assert len(got) == 1
    template, rtype, rid, priority, channel, status, _ = got[0]
    assert (template, rtype, rid, priority, channel) == ("critical_lab_alert", "doctor", "D-17", "high", "pager")
    assert svc.module.send_due() == 1
    assert svc.contact_calls == []  # doctors are not looked up in the patient service
    body = svc.client.get("/v1/mock-outbox", headers=ADMIN).json()["items"][0]["body"]
    assert body.startswith("CRITICAL lab value for order LO-1 (test K)")


def test_other_events_map_to_templates(svc):
    events = [
        make_event("PatientRegistered", {"patient_id": "P-1001"}, "P-1001"),
        make_event("LabResultReady", {"order_id": "LO-1", "result_ref": "R-1", "patient_id": "P-1001",
                                      "abnormal": True, "critical": False}, "P-1001"),
        make_event("InvoiceGenerated", {"invoice_id": "INV-1", "patient_id": "P-1001", "amount": 7000.0,
                                        "type": "ipd"}, "P-1001"),
        make_event("PatientDischarged", {"admission_id": "ADM-1", "bed_id": "GEN-A-01", "patient_id": "P-1001",
                                         "bed_days": 2}, "P-1001"),
    ]
    for e in events:
        assert svc.deliver(e) == "processed"
    assert [r[0] for r in rows(svc)] == ["welcome", "lab_result_ready", "invoice_generated", "discharged"]
    assert all(r[3] == "normal" for r in rows(svc))


def test_high_priority_is_sent_before_normal(svc):
    normal = notify(svc, dedupe_key="n1").json()["id"]
    high = notify(svc, dedupe_key="h1", priority="high", recipient_type="doctor", recipient_id="D-17",
                  template="critical_lab_alert", params={"order_id": "LO-1", "test": "K", "alert_id": "AL-1"}).json()["id"]
    assert svc.module.send_due(limit=1) == 1
    assert svc.client.get(f"/v1/notifications/{high}", headers=SERVICE).json()["status"] == "sent"
    assert svc.client.get(f"/v1/notifications/{normal}", headers=SERVICE).json()["status"] == "scheduled"


def test_mock_failure_retries_then_failed_work_and_redrive(svc, monkeypatch):
    nid = notify(svc).json()["id"]
    monkeypatch.setattr(svc.module, "MOCK_FAILURE_RATE", 1.0)
    for attempt in range(1, svc.module.MAX_ATTEMPTS + 1):
        make_due(svc)
        assert svc.module.send_due() == 0
        n = svc.client.get(f"/v1/notifications/{nid}", headers=SERVICE).json()
        assert n["attempts"] == attempt
        if attempt < svc.module.MAX_ATTEMPTS:
            assert n["status"] == "scheduled"
            assert datetime.fromisoformat(n["scheduled_for"]) > datetime(2001, 1, 1)  # backoff pushed it out
    assert n["status"] == "failed"
    assert svc.client.get("/v1/mock-outbox", headers=ADMIN).json()["items"] == []

    from shcommon.db import FailedWork, get_db
    from sqlalchemy import select
    with get_db().session() as s:
        fw = s.scalars(select(FailedWork).where(FailedWork.reference == nid)).one()
        assert fw.kind == "notification" and fw.error_code == "NOTIFICATION_FAILED"
        fid = fw.id

    assert svc.client.post(f"/v1/failed-work/{fid}/redrive", headers=RECEPTION).status_code == 403
    r = svc.client.post(f"/v1/failed-work/{fid}/redrive", headers=SRE)
    assert r.status_code == 200 and r.json()["status"] == "redriven"
    assert svc.client.post("/v1/failed-work/99999/redrive", headers=ADMIN).status_code == 404

    monkeypatch.setattr(svc.module, "MOCK_FAILURE_RATE", 0.0)
    assert svc.module.send_due() == 1
    n = svc.client.get(f"/v1/notifications/{nid}", headers=SERVICE).json()
    assert n["status"] == "sent" and n["attempts"] == 1


def test_role_and_patient_scope_checks(svc):
    assert notify(svc, headers=PATIENT).status_code == 403
    assert notify(svc, headers=auth("lab_technician", sub="u-l1")).status_code == 403
    assert svc.client.post("/v1/notifications", json={}).status_code == 401
    mine = notify(svc, headers=RECEPTION).json()["id"]
    theirs = notify(svc, recipient_id="P-1002", dedupe_key="other").json()["id"]
    assert svc.client.get(f"/v1/notifications/{mine}", headers=PATIENT).status_code == 200
    assert svc.client.get(f"/v1/notifications/{theirs}", headers=PATIENT).status_code == 403
    # listing as a patient is forced to the own recipient id, whatever is asked for
    listed = svc.client.get("/v1/notifications", headers=PATIENT, params={"recipient_id": "P-1002"}).json()["items"]
    assert [n["id"] for n in listed] == [mine]
    assert len(svc.client.get("/v1/notifications", headers=ADMIN).json()["items"]) == 2
    # mock outbox (contains message bodies) is admin/service only
    assert svc.client.get("/v1/mock-outbox", headers=PATIENT).status_code == 403
    assert svc.client.get("/v1/mock-outbox", headers=RECEPTION).status_code == 403
    assert svc.client.get("/v1/mock-outbox", headers=SERVICE).status_code == 200
