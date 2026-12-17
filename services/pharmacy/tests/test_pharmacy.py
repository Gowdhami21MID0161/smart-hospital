"""Pharmacy Service unit tests: queue from events, safety warnings, verify/override, dispensing and stock."""
import pytest
from conftest import make_event
from shcommon.testing import auth

PHARMACIST = auth("pharmacist", sub="u-ph1")
SERVICE = auth("service", sub="svc-safety-agent")
DOCTOR = auth("doctor", sub="u-d1", staff_id="D-17")
NURSE = auth("nurse", sub="u-n1")
PATIENT = auth("patient", sub="u-p1", patient_id="P-1001")


@pytest.fixture
def svc(load_service):
    return load_service("pharmacy")


def rx_event(rx_id="RX-1", items=None, patient_id="P-1001"):
    items = items or [{"drug": "paracetamol", "dose_mg": 500, "frequency_per_day": 3, "days": 5}]
    return make_event("PrescriptionIssued", {"prescription_id": rx_id, "encounter_id": "E-1", "patient_id": patient_id,
                                             "items": items, "doctor_id": "D-17"}, patient_id)


def queue_rx(svc, rx_id="RX-1", items=None) -> str:
    assert svc.deliver(rx_event(rx_id, items)) == "processed"
    return rx_id


def verify(svc, rx_id, decision="approve", reason=None, adjusted_items=None, headers=PHARMACIST):
    body = {"decision": decision}
    if reason:
        body["reason"] = reason
    if adjusted_items:
        body["adjusted_items"] = adjusted_items
    return svc.client.post(f"/v1/pharmacy/queue/{rx_id}/verify", headers=headers, json=body)


def dispense(svc, rx_id, headers=PHARMACIST):
    return svc.client.post("/v1/pharmacy/dispense", headers=headers, json={"prescription_id": rx_id})


def stock_of(svc, drug):
    return svc.client.get(f"/v1/pharmacy/stock/{drug}", headers=PHARMACIST).json()["stock"]


def test_prescription_issued_is_queued_idempotently(svc):
    env = rx_event()
    assert svc.deliver(env) == "processed"
    assert svc.deliver(env) == "duplicate"
    assert svc.deliver(rx_event()) == "processed"  # re-published copy, same prescription
    items = svc.client.get("/v1/pharmacy/queue", headers=PHARMACIST).json()["items"]
    assert len(items) == 1
    q = items[0]
    assert q["prescription_id"] == "RX-1" and q["status"] == "pending" and q["safety_checked"] is False


def test_verify_and_dispense_decrements_stock_and_emits_event(svc, assert_valid_event):
    rx = queue_rx(svc)
    before = stock_of(svc, "paracetamol")
    r = verify(svc, rx)
    assert r.status_code == 200 and r.json()["status"] == "verified"
    r = dispense(svc, rx)
    assert r.status_code == 200, r.text
    line = r.json()["items"][0]
    assert line["quantity"] == 15 and line["amount"] == 30.0
    assert stock_of(svc, "paracetamol") == before - 15

    events = svc.outbox("MedicationDispensed")
    assert len(events) == 1
    assert_valid_event(events[0])
    assert events[0]["data"]["prescription_id"] == rx
    assert events[0]["patient_ref"].startswith("p_") and "P-1001" not in events[0]["patient_ref"]
    assert svc.outbox("StockBelowReorderLevel") == []  # 485 > reorder level 100

    # cannot dispense twice
    r = dispense(svc, rx)
    assert r.status_code == 409 and r.json()["error"]["code"] == "DB_CONFLICT"
    assert len(svc.outbox("MedicationDispensed")) == 1


def test_dispense_requires_verification(svc):
    rx = queue_rx(svc)
    assert dispense(svc, rx).status_code == 409
    assert svc.outbox() == []
    assert dispense(svc, "RX-missing").status_code == 404


def test_stock_falling_to_reorder_level_emits_alert(svc, assert_valid_event):
    # spironolactone: stock 25, reorder level 20 -> dispensing 6 leaves 19
    rx = queue_rx(svc, items=[{"drug": "Spironolactone", "dose_mg": 25, "frequency_per_day": 1, "days": 6}])
    verify(svc, rx)
    assert dispense(svc, rx).status_code == 200
    low = svc.outbox("StockBelowReorderLevel")
    assert len(low) == 1
    assert_valid_event(low[0])
    assert low[0]["data"] == {"drug_id": "spironolactone", "level": 19, "reorder_level": 20}
    assert_valid_event(svc.outbox("MedicationDispensed")[0])
    low_list = svc.client.get("/v1/pharmacy/stock", headers=PHARMACIST, params={"low": True}).json()["items"]
    assert "spironolactone" in [d["id"] for d in low_list]


def test_insufficient_stock_is_conflict_and_atomic(svc):
    # first line would succeed, second exceeds stock (clarithromycin stock 30): nothing must change
    items = [{"drug": "paracetamol", "dose_mg": 500, "frequency_per_day": 2, "days": 5},
             {"drug": "clarithromycin", "dose_mg": 500, "frequency_per_day": 2, "days": 20}]
    rx = queue_rx(svc, items=items)
    verify(svc, rx)
    para, clar = stock_of(svc, "paracetamol"), stock_of(svc, "clarithromycin")
    r = dispense(svc, rx)
    assert r.status_code == 409 and r.json()["error"]["code"] == "DB_CONFLICT"
    assert stock_of(svc, "paracetamol") == para and stock_of(svc, "clarithromycin") == clar
    assert svc.outbox() == []
    assert svc.client.get(f"/v1/pharmacy/queue/{rx}", headers=PHARMACIST).json()["status"] == "verified"

    # after restocking, the same prescription dispenses
    assert svc.client.post("/v1/pharmacy/stock/clarithromycin/restock", headers=PHARMACIST,
                           json={"quantity": 50}).json()["stock"] == clar + 50
    assert dispense(svc, rx).status_code == 200


def test_drug_not_in_formulary_is_validation_error(svc):
    rx = queue_rx(svc, items=[{"drug": "unobtainium", "dose_mg": 1, "frequency_per_day": 1, "days": 1}])
    verify(svc, rx)
    r = dispense(svc, rx)
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert svc.outbox() == []


def test_high_severity_warning_blocks_plain_approval(svc):
    """Allergy / interaction warnings from the Safety Agent: approve needs adjusted items, else override + reason."""
    rx = queue_rx(svc, "RX-2", items=[{"drug": "amoxicillin", "dose_mg": 500, "frequency_per_day": 3, "days": 7}])
    warn = [{"type": "allergy", "severity": "high", "message": "Patient allergic to penicillins", "source": "emr"}]
    r = svc.client.post(f"/v1/pharmacy/queue/{rx}/safety-check", headers=SERVICE, json={"warnings": warn})
    assert r.status_code == 200 and r.json()["safety_checked"] is True

    r = verify(svc, rx)
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"
    assert verify(svc, rx, decision="override").status_code == 422  # reason required
    r = verify(svc, rx, decision="override", reason="Allergy history disproven by skin test")
    assert r.status_code == 200
    assert r.json()["status"] == "verified" and r.json()["decision"] == "override"


def test_high_severity_warning_approve_with_adjusted_items(svc):
    rx = queue_rx(svc, "RX-3", items=[{"drug": "amoxicillin", "dose_mg": 500, "frequency_per_day": 3, "days": 7}])
    svc.client.post(f"/v1/pharmacy/queue/{rx}/safety-check", headers=SERVICE,
                    json={"warnings": [{"type": "allergy", "severity": "severe", "message": "penicillin"}]})
    adjusted = [{"drug": "azithromycin", "dose_mg": 500, "frequency_per_day": 1, "days": 3}]
    r = verify(svc, rx, adjusted_items=adjusted)
    assert r.status_code == 200 and r.json()["items"] == adjusted
    r = dispense(svc, rx)
    assert r.status_code == 200 and r.json()["items"][0]["drug"] == "azithromycin"


def test_reject_requires_reason_and_blocks_dispense(svc):
    rx = queue_rx(svc)
    assert verify(svc, rx, decision="reject").status_code == 422
    r = verify(svc, rx, decision="reject", reason="Duplicate therapy")
    assert r.status_code == 200 and r.json()["status"] == "rejected"
    assert verify(svc, rx).status_code == 409  # already decided
    assert dispense(svc, rx).status_code == 409
    assert verify(svc, rx, decision="maybe").status_code == 422


def test_only_pharmacist_can_verify_and_dispense(svc):
    rx = queue_rx(svc)
    for h in (SERVICE, DOCTOR, NURSE, PATIENT):
        r = verify(svc, rx, headers=h)
        assert r.status_code == 403 and r.json()["error"]["code"] == "AUTH_FORBIDDEN"
    assert svc.client.post(f"/v1/pharmacy/queue/{rx}/verify", json={"decision": "approve"}).status_code == 401
    verify(svc, rx)
    for h in (SERVICE, DOCTOR, NURSE):
        assert dispense(svc, rx, headers=h).status_code == 403
    assert svc.client.get("/v1/pharmacy/queue", headers=PATIENT).status_code == 403
    assert svc.client.post("/v1/pharmacy/stock/paracetamol/restock", headers=DOCTOR,
                           json={"quantity": 10}).status_code == 403
    assert svc.outbox() == []
    assert dispense(svc, rx).status_code == 200
