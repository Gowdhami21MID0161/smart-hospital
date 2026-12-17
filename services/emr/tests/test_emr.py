"""EMR (Clinical Records) Service unit tests: encounter lifecycle, events, history, access control."""
import pytest
from conftest import make_event
from shcommon.testing import auth

DOCTOR = auth("doctor", sub="u-d1", staff_id="D-17")
NURSE = auth("nurse", sub="u-n1", staff_id="N-3")
PATIENT = auth("patient", sub="u-p1", patient_id="P-1001")
OTHER_PATIENT = auth("patient", sub="u-p2", patient_id="P-1002")
PHARMACIST = auth("pharmacist", sub="u-ph1")
LAB = auth("lab_technician", sub="u-l1")


@pytest.fixture
def svc(load_service):
    return load_service("emr")


def checked_in(appointment_id="A-1", patient_id="P-1001"):
    return make_event("PatientCheckedIn", {
        "appointment_id": appointment_id, "patient_id": patient_id, "doctor_id": "D-17",
        "department": "cardiology", "slot_id": "S-1", "slot": "2026-12-17T09:00:00",
        "time": "2026-12-17T08:55:00Z"}, patient_id)


def open_encounter(svc, appointment_id="A-1", patient_id="P-1001") -> str:
    assert svc.deliver(checked_in(appointment_id, patient_id)) == "processed"
    r = svc.client.get("/v1/encounters", headers=DOCTOR, params={"appointment_id": appointment_id})
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert len(items) == 1
    return items[0]["id"]


def test_checked_in_event_opens_encounter(svc, assert_valid_event):
    env = checked_in()
    assert_valid_event(env)
    eid = open_encounter(svc)
    body = svc.client.get(f"/v1/encounters/{eid}", headers=DOCTOR).json()
    assert body["patient_id"] == "P-1001"
    assert body["status"] == "open"
    assert body["department"] == "cardiology" and body["doctor_id"] == "D-17"


def test_checked_in_consumer_is_idempotent(svc):
    env = checked_in("A-2")
    assert svc.deliver(env) == "processed"
    assert svc.deliver(env) == "duplicate"
    # a re-published event (new event_id, same appointment) must not open a second encounter either
    assert svc.deliver(checked_in("A-2")) == "processed"
    items = svc.client.get("/v1/encounters", headers=DOCTOR, params={"appointment_id": "A-2"}).json()["items"]
    assert len(items) == 1


def test_unknown_event_type_is_ignored(svc):
    env = make_event("PaymentReceived", {"invoice_id": "I-1"}, "P-1001")
    assert svc.deliver(env) == "ignored"


def test_full_doctor_workflow_emits_schema_valid_events(svc, assert_valid_event):
    eid = open_encounter(svc)
    r = svc.client.post(f"/v1/encounters/{eid}/start", headers=DOCTOR)
    assert r.status_code == 200 and r.json()["status"] == "in_consultation"

    assert svc.client.post(f"/v1/encounters/{eid}/notes", headers=DOCTOR,
                           json={"text": "Chest pain on exertion."}).status_code == 201
    assert svc.client.post(f"/v1/encounters/{eid}/diagnoses", headers=DOCTOR,
                           json={"code": "I20.9", "description": "Angina, unspecified"}).status_code == 201

    r = svc.client.post(f"/v1/encounters/{eid}/orders", headers=DOCTOR, json={"tests": ["trop", "k"]})
    assert r.status_code == 201, r.text
    assert r.json()["tests"] == ["TROP", "K"]
    lab = svc.outbox("LabOrdered")
    assert len(lab) == 1
    assert_valid_event(lab[0])
    assert lab[0]["data"]["ordering_doctor_id"] == "D-17" and lab[0]["data"]["encounter_id"] == eid
    assert lab[0]["patient_ref"].startswith("p_") and "P-1001" not in lab[0]["patient_ref"]

    r = svc.client.post("/v1/prescriptions", headers=DOCTOR, json={
        "encounter_id": eid,
        "items": [{"drug": "aspirin", "dose_mg": 75, "frequency_per_day": 1, "days": 30}]})
    assert r.status_code == 201, r.text
    rx = svc.outbox("PrescriptionIssued")
    assert len(rx) == 1
    assert_valid_event(rx[0])
    assert rx[0]["data"]["prescription_id"] == r.json()["id"]

    r = svc.client.post(f"/v1/encounters/{eid}/close", headers=DOCTOR)
    assert r.status_code == 200 and r.json()["status"] == "closed"
    closed = svc.outbox("EncounterClosed")
    assert len(closed) == 1
    assert_valid_event(closed[0])
    assert closed[0]["data"]["services"] == ["consultation"]

    view = svc.client.get(f"/v1/encounters/{eid}", headers=DOCTOR).json()
    assert view["status"] == "closed"
    assert len(view["notes"]) == 1 and len(view["diagnoses"]) == 1
    assert len(view["lab_orders"]) == 1 and len(view["prescriptions"]) == 1

    # closed encounters cannot be closed again or edited
    assert svc.client.post(f"/v1/encounters/{eid}/close", headers=DOCTOR).json()["error"]["code"] == "DB_CONFLICT"
    assert svc.client.put(f"/v1/encounters/{eid}", headers=DOCTOR, json={"plan": "x"}).status_code == 409


def test_close_encounter_without_department_emits_valid_event(svc, assert_valid_event):
    eid = svc.client.post("/v1/encounters", headers=DOCTOR, json={"patient_id": "P-1001"}).json()["id"]
    assert svc.client.post(f"/v1/encounters/{eid}/close", headers=DOCTOR).status_code == 200
    assert_valid_event(svc.outbox("EncounterClosed")[0])


def test_note_amendments_keep_history(svc):
    eid = open_encounter(svc)
    nid = svc.client.post(f"/v1/encounters/{eid}/notes", headers=DOCTOR, json={"text": "v1 text"}).json()["id"]
    other_doc = auth("doctor", sub="u-d2", staff_id="D-18")
    r = svc.client.put(f"/v1/notes/{nid}", headers=other_doc, json={"text": "v2 text"})
    assert r.status_code == 200 and r.json()["version"] == 2

    hist = svc.client.get(f"/v1/notes/{nid}/history", headers=DOCTOR).json()["items"]
    assert [(h["version"], h["text"], h["author"]) for h in hist] == [(1, "v1 text", "u-d1"), (2, "v2 text", "u-d2")]
    note = svc.client.get(f"/v1/encounters/{eid}", headers=DOCTOR).json()["notes"][0]
    assert note["text"] == "v2 text" and note["version"] == 2

    assert svc.client.put(f"/v1/notes/{nid}", headers=NURSE, json={"text": "nurse edit"}).status_code == 403
    assert svc.client.put("/v1/notes/N-missing", headers=DOCTOR, json={"text": "x"}).status_code == 404


def test_t2_patient_cannot_read_another_patients_records(svc):
    eid = open_encounter(svc, "A-3", patient_id="P-1002")
    # encounters are clinical-staff only
    r = svc.client.get(f"/v1/encounters/{eid}", headers=PATIENT)
    assert r.status_code == 403 and r.json()["error"]["code"] == "AUTH_FORBIDDEN"
    assert svc.client.get("/v1/encounters", headers=PATIENT, params={"patient_id": "P-1002"}).status_code == 403
    # patient-facing summaries are scoped to the patient's own id
    r = svc.client.get("/v1/patients/P-1002/summaries", headers=PATIENT)
    assert r.status_code == 403 and r.json()["error"]["code"] == "AUTH_FORBIDDEN"
    assert svc.client.get("/v1/patients/P-1002/summaries", headers=OTHER_PATIENT).status_code == 200


def test_ai_summary_visible_to_patient_only_after_doctor_approval(svc):
    eid = open_encounter(svc)
    sid = svc.client.post(f"/v1/encounters/{eid}/summaries", headers=auth("service", sub="svc-agent"),
                          json={"kind": "encounter", "content": "Draft summary"}).json()["id"]
    assert svc.client.get(f"/v1/summaries/{sid}", headers=PATIENT).status_code == 404
    assert svc.client.get("/v1/patients/P-1001/summaries", headers=PATIENT).json()["items"] == []
    r = svc.client.post(f"/v1/summaries/{sid}/decision", headers=DOCTOR,
                        json={"approve": True, "content": "Edited summary"})
    assert r.status_code == 200 and r.json()["status"] == "approved"
    got = svc.client.get(f"/v1/summaries/{sid}", headers=PATIENT).json()
    assert got["content"] == "Edited summary" and got["status"] == "approved"
    assert svc.client.get(f"/v1/summaries/{sid}", headers=OTHER_PATIENT).status_code == 403
    assert svc.client.post(f"/v1/summaries/{sid}/decision", headers=DOCTOR, json={"approve": False}).status_code == 409


def test_nurse_records_vitals_and_triage_notes_only(svc):
    eid = open_encounter(svc)
    r = svc.client.post(f"/v1/encounters/{eid}/vitals", headers=NURSE,
                        json={"temperature_c": 37.2, "pulse": 88, "systolic": 130, "diastolic": 85, "spo2": 97})
    assert r.status_code == 201, r.text
    vit = svc.client.get(f"/v1/encounters/{eid}/vitals", headers=NURSE).json()["items"]
    assert len(vit) == 1 and vit[0]["pulse"] == 88 and vit[0]["spo2"] == 97

    # out-of-range vitals are rejected
    r = svc.client.post(f"/v1/encounters/{eid}/vitals", headers=NURSE, json={"spo2": 120})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"

    assert svc.client.post(f"/v1/encounters/{eid}/notes", headers=NURSE,
                           json={"text": "Triage: stable", "kind": "triage"}).status_code == 201
    assert svc.client.post(f"/v1/encounters/{eid}/notes", headers=NURSE,
                           json={"text": "Clinical opinion"}).status_code == 403


def test_role_checks_on_doctor_only_actions(svc):
    eid = open_encounter(svc)
    assert svc.client.get(f"/v1/encounters/{eid}").status_code == 401
    assert svc.client.post(f"/v1/encounters/{eid}/start", headers=NURSE).status_code == 403
    assert svc.client.post(f"/v1/encounters/{eid}/orders", headers=NURSE, json={"tests": ["K"]}).status_code == 403
    r = svc.client.post("/v1/prescriptions", headers=PHARMACIST, json={
        "encounter_id": eid, "items": [{"drug": "aspirin", "dose_mg": 75, "frequency_per_day": 1, "days": 1}]})
    assert r.status_code == 403
    assert svc.client.post(f"/v1/encounters/{eid}/close", headers=LAB).status_code == 403
    assert svc.client.post(f"/v1/encounters/{eid}/vitals", headers=PATIENT, json={"pulse": 70}).status_code == 403
    assert svc.outbox() == []


def test_missing_encounter_is_404_and_invalid_prescription_is_422(svc):
    r = svc.client.get("/v1/encounters/E-nope", headers=DOCTOR)
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"
    eid = open_encounter(svc)
    r = svc.client.post("/v1/prescriptions", headers=DOCTOR, json={
        "encounter_id": eid, "items": [{"drug": "aspirin", "dose_mg": 0, "frequency_per_day": 1, "days": 1}]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert svc.outbox("PrescriptionIssued") == []


def test_downstream_events_update_order_and_prescription(svc):
    eid = open_encounter(svc)
    oid = svc.client.post(f"/v1/encounters/{eid}/orders", headers=DOCTOR, json={"tests": ["K"]}).json()["id"]
    rxid = svc.client.post("/v1/prescriptions", headers=DOCTOR, json={
        "encounter_id": eid, "items": [{"drug": "aspirin", "dose_mg": 75, "frequency_per_day": 1, "days": 3}]}).json()["id"]
    assert svc.deliver(make_event("LabResultReady", {"order_id": oid, "result_ref": f"lab:{oid}", "abnormal": True,
                                                     "critical": False, "patient_id": "P-1001"}, "P-1001")) == "processed"
    assert svc.deliver(make_event("MedicationDispensed", {"prescription_id": rxid, "patient_id": "P-1001",
                                                          "items": [{"drug": "aspirin"}]}, "P-1001")) == "processed"
    view = svc.client.get(f"/v1/encounters/{eid}", headers=DOCTOR).json()
    assert view["lab_orders"][0]["status"] == "resulted" and view["lab_orders"][0]["abnormal"] is True
    assert view["prescriptions"][0]["status"] == "dispensed"
