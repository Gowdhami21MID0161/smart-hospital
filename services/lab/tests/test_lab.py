"""Lab Service unit tests: orders from events, results and flags, critical escalation, explanations (HITL)."""
import json

import pytest
from conftest import make_event
from shcommon.testing import auth

LABTECH = auth("lab_technician", sub="u-l1")
DOCTOR = auth("doctor", sub="u-d1", staff_id="D-17")
OTHER_DOCTOR = auth("doctor", sub="u-d2", staff_id="D-99")
NURSE = auth("nurse", sub="u-n1")
SERVICE = auth("service", sub="svc-agent")
PATIENT = auth("patient", sub="u-p1", patient_id="P-1001")
OTHER_PATIENT = auth("patient", sub="u-p2", patient_id="P-1002")


@pytest.fixture
def svc(load_service):
    return load_service("lab")


def lab_ordered(order_id="LO-1", patient_id="P-1001", tests=("K", "NA")):
    return make_event("LabOrdered", {"order_id": order_id, "encounter_id": "E-1", "patient_id": patient_id,
                                     "tests": list(tests), "ordering_doctor_id": "D-17"}, patient_id)


def order(svc, order_id="LO-1", patient_id="P-1001", tests=("K", "NA")) -> str:
    assert svc.deliver(lab_ordered(order_id, patient_id, tests)) == "processed"
    return order_id


def results(svc, order_id, values: dict, headers=LABTECH):
    return svc.client.post(f"/v1/lab/orders/{order_id}/results", headers=headers,
                           json={"results": [{"test_code": k, "value": v} for k, v in values.items()]})


def test_lab_ordered_event_creates_order_idempotently(svc):
    env = lab_ordered()
    assert svc.deliver(env) == "processed"
    assert svc.deliver(env) == "duplicate"
    r = svc.client.get("/v1/lab/orders", headers=LABTECH, params={"status": "ordered"})
    items = r.json()["items"]
    assert [o["id"] for o in items] == ["LO-1"]
    assert items[0]["tests"] == ["K", "NA"] and items[0]["ordering_doctor_id"] == "D-17"


@pytest.mark.parametrize("code,value,flag", [
    ("K", 4.0, "normal"), ("K", 3.0, "low"), ("K", 5.5, "high"),
    ("K", 2.8, "critical_low"), ("K", 6.2, "critical_high"), ("TSH", 50.0, "high"),
])
def test_flag_value_against_reference_ranges(svc, code, value, flag):
    from shcommon.db import get_db

    with get_db().session() as s:
        rr = s.get(svc.module.ReferenceRange, code)
        assert svc.module.flag_value(rr, value) == flag


def test_normal_results_emit_lab_result_ready_without_alert(svc, assert_valid_event):
    oid = order(svc)
    assert svc.client.post(f"/v1/lab/orders/{oid}/collect", headers=NURSE).json()["status"] == "collected"
    r = results(svc, oid, {"k": 4.2, "na": 140})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["abnormal"] is False and body["critical_alerts"] == []
    assert {f["test_code"]: f["flag"] for f in body["flags"]} == {"K": "normal", "NA": "normal"}

    ready = svc.outbox("LabResultReady")
    assert len(ready) == 1
    assert_valid_event(ready[0])
    assert ready[0]["data"]["result_ref"] == f"lab:{oid}" and ready[0]["data"]["critical"] is False
    assert svc.outbox("CriticalLabValueDetected") == []
    detail = svc.client.get(f"/v1/lab/orders/{oid}", headers=DOCTOR).json()
    assert detail["status"] == "resulted" and len(detail["results"]) == 2


def test_critical_potassium_escalates_with_alert_and_event(svc, assert_valid_event):
    """Acceptance: critical values escalate (alert row + CriticalLabValueDetected)."""
    oid = order(svc)
    r = results(svc, oid, {"K": 6.8, "NA": 140})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["abnormal"] is True and len(body["critical_alerts"]) == 1
    alert_id = body["critical_alerts"][0]

    ready = svc.outbox("LabResultReady")
    assert len(ready) == 1 and ready[0]["data"]["critical"] is True and ready[0]["data"]["abnormal"] is True
    assert_valid_event(ready[0])
    crit = svc.outbox("CriticalLabValueDetected")
    assert len(crit) == 1
    assert_valid_event(crit[0])
    assert crit[0]["data"]["alert_id"] == alert_id and crit[0]["data"]["test"] == "K"
    assert crit[0]["data"]["doctor_id"] == "D-17" and crit[0]["data"]["value_ref"] == f"lab:{oid}:K"

    alerts = svc.client.get("/v1/lab/critical-alerts", headers=LABTECH, params={"status": "detected"}).json()["items"]
    assert [a["id"] for a in alerts] == [alert_id]


def test_events_carry_references_not_values_or_names(svc):
    oid = order(svc, tests=["K", "GLU"])
    results(svc, oid, {"K": 6.83, "GLU": 412.5})
    events = svc.outbox()
    assert {e["event_type"] for e in events} == {"LabResultReady", "CriticalLabValueDetected"}
    for env in events:
        raw = json.dumps(env)
        for forbidden in ("6.83", "412.5", "Potassium", "Glucose", "mmol/L", "mg/dL", "critical_high"):
            assert forbidden not in raw, (forbidden, env["event_type"])
        assert "value" not in env["data"]
        assert env["patient_ref"].startswith("p_") and "P-1001" not in env["patient_ref"]


def test_critical_alert_ack_flow(svc):
    oid = order(svc)
    alert_id = results(svc, oid, {"K": 2.5}).json()["critical_alerts"][0]

    # only the notification service marks sent; only doctors acknowledge
    assert svc.client.post(f"/v1/lab/critical-alerts/{alert_id}/sent", headers=LABTECH).status_code == 403
    assert svc.client.post(f"/v1/lab/critical-alerts/{alert_id}/sent", headers=SERVICE).json()["status"] == "sent"
    assert svc.client.post(f"/v1/lab/critical-alerts/{alert_id}/ack", headers=LABTECH).status_code == 403

    # the ordering doctor sees their alert; another doctor does not
    assert [a["id"] for a in svc.client.get("/v1/lab/critical-alerts", headers=DOCTOR).json()["items"]] == [alert_id]
    assert svc.client.get("/v1/lab/critical-alerts", headers=OTHER_DOCTOR).json()["items"] == []

    r = svc.client.post(f"/v1/lab/critical-alerts/{alert_id}/ack", headers=DOCTOR)
    assert r.status_code == 200
    assert r.json()["status"] == "acknowledged" and r.json()["acknowledged_at"]
    # sent after ack does not regress status
    assert svc.client.post(f"/v1/lab/critical-alerts/{alert_id}/sent", headers=SERVICE).json()["status"] == "acknowledged"
    assert svc.client.post("/v1/lab/critical-alerts/CA-nope/ack", headers=DOCTOR).status_code == 404


def test_results_conflict_unknown_code_and_role(svc):
    oid = order(svc)
    r = results(svc, oid, {"XYZ": 1.0})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert svc.outbox() == []  # nothing emitted on a rejected entry
    assert results(svc, oid, {"K": 4.0}, headers=DOCTOR).status_code == 403
    assert results(svc, oid, {"K": 4.0}).status_code == 200
    r = results(svc, oid, {"K": 4.1})
    assert r.status_code == 409 and r.json()["error"]["code"] == "DB_CONFLICT"
    assert results(svc, "LO-missing", {"K": 4.0}).status_code == 404
    assert len(svc.outbox("LabResultReady")) == 1


def test_explanation_needs_doctor_release_before_patient_sees_it(svc, assert_valid_event):
    """Human-in-the-loop: AI drafts are invisible to the patient until a doctor releases them."""
    oid = order(svc)
    results(svc, oid, {"K": 5.4})
    exp = svc.client.post(f"/v1/lab/orders/{oid}/explanations", headers=SERVICE,
                          json={"content": "Your potassium is slightly high."})
    assert exp.status_code == 201 and exp.json()["status"] == "draft"
    exp_id = exp.json()["id"]

    assert svc.client.get("/v1/lab/patients/P-1001/results", headers=PATIENT).json()["items"] == []
    doc_view = svc.client.get("/v1/lab/patients/P-1001/results", headers=DOCTOR).json()["items"]
    assert len(doc_view) == 1 and doc_view[0]["status"] == "draft"

    # the agent (service) cannot release its own draft
    assert svc.client.post(f"/v1/lab/explanations/{exp_id}/decision", headers=SERVICE,
                           json={"release": True}).status_code == 403
    assert svc.outbox("LabExplanationReleased") == []

    r = svc.client.post(f"/v1/lab/explanations/{exp_id}/decision", headers=DOCTOR,
                        json={"release": True, "content": "Potassium is a little above range; we will recheck."})
    assert r.status_code == 200 and r.json()["status"] == "released"
    released = svc.outbox("LabExplanationReleased")
    assert len(released) == 1
    assert_valid_event(released[0])

    items = svc.client.get("/v1/lab/patients/P-1001/results", headers=PATIENT).json()["items"]
    assert len(items) == 1
    assert items[0]["explanation"].startswith("Potassium is a little above range")
    assert items[0]["results"][0]["test_code"] == "K"
    assert svc.client.post(f"/v1/lab/explanations/{exp_id}/decision", headers=DOCTOR,
                           json={"release": False}).status_code == 409


def test_rejected_explanation_never_reaches_patient(svc):
    oid = order(svc)
    results(svc, oid, {"K": 4.0})
    exp_id = svc.client.post(f"/v1/lab/orders/{oid}/explanations", headers=SERVICE,
                             json={"content": "draft"}).json()["id"]
    assert svc.client.post(f"/v1/lab/explanations/{exp_id}/decision", headers=DOCTOR,
                           json={"release": False}).json()["status"] == "rejected"
    assert svc.client.get("/v1/lab/patients/P-1001/results", headers=PATIENT).json()["items"] == []
    assert svc.outbox("LabExplanationReleased") == []


def test_patient_sees_only_own_results_and_no_staff_endpoints(svc):
    oid = order(svc, "LO-2", patient_id="P-1002")
    results(svc, oid, {"K": 4.0})
    exp_id = svc.client.post(f"/v1/lab/orders/{oid}/explanations", headers=DOCTOR, json={"content": "ok"}).json()["id"]
    svc.client.post(f"/v1/lab/explanations/{exp_id}/decision", headers=DOCTOR, json={"release": True})

    r = svc.client.get("/v1/lab/patients/P-1002/results", headers=PATIENT)
    assert r.status_code == 403 and r.json()["error"]["code"] == "AUTH_FORBIDDEN"
    assert len(svc.client.get("/v1/lab/patients/P-1002/results", headers=OTHER_PATIENT).json()["items"]) == 1
    assert svc.client.get("/v1/lab/patients/P-1001/results", headers=PATIENT).json()["items"] == []
    assert svc.client.get(f"/v1/lab/orders/{oid}", headers=PATIENT).status_code == 403
    assert svc.client.get("/v1/lab/orders", headers=PATIENT).status_code == 403
    assert svc.client.get("/v1/lab/orders").status_code == 401
