"""Patient Service unit tests, including acceptance test T2 (a patient cannot read another patient's record)."""
import json

import pytest
from shcommon.testing import auth

PATIENT = auth("patient", sub="u-p1", patient_id="P-1001")
OTHER_PATIENT = auth("patient", sub="u-p2", patient_id="P-1002")
RECEPTION = auth("receptionist", sub="u-r1", staff_id="S-01")
DOCTOR = auth("doctor", sub="u-d1", staff_id="D-17")
SERVICE = auth("service", sub="svc:notification")

NEW = {"first_name": "Testa", "last_name": "Synthetica", "dob": "1990-01-02", "phone": "+00-555-000-1234",
       "email": "testa@example.test", "insurance_id": "INS-TEST-9", "preferred_channel": "email"}


@pytest.fixture
def svc(load_service):
    return load_service("patient")


def register(svc, body=None, headers=RECEPTION):
    return svc.client.post("/v1/patients", headers=headers, json=body or NEW)


def audit_rows():
    from shcommon.db import AuditLog, get_db
    from sqlalchemy import select

    with get_db().session() as s:
        return [(r.actor, r.action, r.resource_type, r.patient_ref, r.purpose)
                for r in s.scalars(select(AuditLog).order_by(AuditLog.id)).all()]


def test_seed_patients_present(svc):
    r = svc.client.get("/v1/patients", headers=RECEPTION)
    assert r.status_code == 200
    ids = [p["id"] for p in r.json()["items"]]
    assert ids == ["P-1001", "P-1002"]
    kinds = {c["kind"] for c in svc.client.get("/v1/patients/P-1001/consents", headers=PATIENT).json()["items"]}
    assert kinds == {"treatment", "data_processing", "reminders"}


def test_register_emits_schema_valid_event_without_personal_data(svc, assert_valid_event):
    r = register(svc)
    assert r.status_code == 201, r.text
    pid = r.json()["id"]
    assert pid.startswith("P") and r.json()["consents"] == ["treatment", "data_processing"]
    events = svc.outbox("PatientRegistered")
    assert len(events) == 1
    env = events[0]
    assert_valid_event(env)
    assert env["data"] == {"patient_id": pid}
    assert env["patient_ref"].startswith("p_") and pid not in env["patient_ref"]
    raw = json.dumps(env)
    for pii in ("Testa", "Synthetica", "555-000", "testa@", "1990-01-02", "INS-TEST"):
        assert pii not in raw
    # audited as a registration, with a pseudonymous reference rather than the id
    assert ("u-r1", "create", "patient", env["patient_ref"], "registration") in audit_rows()


def test_register_duplicate_is_409_and_no_second_event(svc):
    first = register(svc).json()["id"]
    dup = dict(NEW, first_name="TESTA", last_name="synthetica")  # case-insensitive match
    r = register(svc, dup)
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "DB_CONFLICT" and err["details"] == {"patient_id": first}
    assert len(svc.outbox("PatientRegistered")) == 1
    # a different phone is a different person
    assert register(svc, dict(NEW, phone="+00-555-000-9999")).status_code == 201


@pytest.mark.parametrize("role", ["patient", "doctor", "nurse", "billing_officer"])
def test_only_reception_and_admin_can_register(svc, role):
    r = register(svc, headers=auth(role, sub="u-x", patient_id="P-1001"))
    assert r.status_code == 403 and r.json()["error"]["code"] == "AUTH_FORBIDDEN"
    assert register(svc, headers=auth("administrator", sub="u-a")).status_code == 201


def test_register_validation_does_not_echo_input(svc):
    bad = dict(NEW, phone="12", preferred_channel="pigeon", dob="not-a-date", first_name="Zyxwvutsrq")
    r = register(svc, bad)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert "Zyxwvutsrq" not in r.text and "pigeon" not in r.text
    assert svc.outbox("PatientRegistered") == []


def test_t2_patient_cannot_read_another_patients_record(svc):
    """T2: patient P-1001 reading P-1002 -> 403; own record -> 200."""
    own = svc.client.get("/v1/patients/P-1001", headers=PATIENT)
    assert own.status_code == 200 and own.json()["first_name"] == "Asha"
    r = svc.client.get("/v1/patients/P-1002", headers=PATIENT)
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "AUTH_FORBIDDEN"
    assert "Ravi" not in r.text and "Iyer" not in r.text
    assert svc.client.get("/v1/patients/P-1002/consents", headers=PATIENT).status_code == 403
    assert svc.client.put("/v1/patients/P-1002", headers=PATIENT, json={"phone": "+00-555-111-2222"}).status_code == 403
    assert svc.client.get("/v1/patients", headers=PATIENT).status_code == 403  # no search for patients
    assert svc.client.get("/v1/patients/P-1001").status_code == 401


def test_minimal_view_for_lab_pharmacy_and_billing(svc):
    lab = svc.client.get("/v1/patients/P-1001", headers=auth("lab_technician", sub="u-l")).json()
    assert lab == {"id": "P-1001", "name": "Asha V.", "dob": "1988-04-12", "insurance_id": None}
    billing = svc.client.get("/v1/patients/P-1001", headers=auth("billing_officer", sub="u-b")).json()
    assert billing["insurance_id"] == "INS-1001" and "phone" not in billing and "email" not in billing
    full = svc.client.get("/v1/patients/P-1001", headers=DOCTOR).json()
    assert full["phone"] == "+91-90000-01001" and full["last_name"] == "Verma"
    assert svc.client.get("/v1/patients/P-9999", headers=DOCTOR).status_code == 404


def test_contact_endpoint_is_service_only_and_audited(svc):
    for h in (PATIENT, RECEPTION, DOCTOR, auth("administrator", sub="u-a")):
        assert svc.client.get("/v1/patients/P-1001/contact", headers=h).status_code == 403
    r = svc.client.get("/v1/patients/P-1001/contact", headers=SERVICE)
    assert r.status_code == 200
    assert set(r.json()) == {"id", "first_name", "phone", "email", "preferred_channel", "preferred_language"}
    rows = [a for a in audit_rows() if a[2] == "patient_contact"]
    assert rows == [("svc:notification", "read", "patient_contact", rows[0][3], "notification")]
    assert rows[0][3].startswith("p_")


def test_patient_updates_own_contact_details_and_reads_are_audited(svc):
    r = svc.client.put("/v1/patients/P-1001", headers=PATIENT,
                       json={"phone": "+00-555-222-3333", "preferred_channel": "email"})
    assert r.status_code == 200, r.text
    assert r.json()["phone"] == "+00-555-222-3333" and r.json()["preferred_channel"] == "email"
    assert svc.client.put("/v1/patients/P-1001", headers=PATIENT,
                          json={"preferred_channel": "fax"}).status_code == 422
    svc.client.get("/v1/patients/P-1001", headers=DOCTOR)
    actions = [(a[0], a[1], a[4]) for a in audit_rows()]
    assert ("u-p1", "update", "contact_update:phone,preferred_channel") in actions
    assert ("u-d1", "read", "care") in actions
    assert not any("555" in str(a) for a in audit_rows())  # audit trail stores no contact values


def test_search_by_name_phone_and_id(svc):
    def ids(q):
        return [p["id"] for p in svc.client.get("/v1/patients", params={"q": q}, headers=DOCTOR).json()["items"]]

    assert ids("asha") == ["P-1001"]
    assert ids("01002") == ["P-1002"]
    assert ids("p-1002") == ["P-1002"]
    assert ids("nomatch") == []
    assert svc.client.get("/v1/patients", params={"limit": 101}, headers=DOCTOR).status_code == 422
