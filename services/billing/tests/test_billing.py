"""Billing Service unit tests: charges from events (idempotent consumer), invoices, payments, PDF,
claim pre-check, patient scope (T2) and role checks."""
import pytest
from conftest import make_event
from shcommon.testing import auth

OFFICER = auth("billing_officer", sub="u-b1")
PATIENT = auth("patient", sub="u-p1", patient_id="P-1001")
OTHER_PATIENT = auth("patient", sub="u-p2", patient_id="P-1002")
NURSE = auth("nurse", sub="u-n1")


@pytest.fixture
def svc(load_service, monkeypatch, tmp_path):
    s = load_service("billing")
    monkeypatch.setattr(s.module, "PDF_DIR", tmp_path / "invoices")
    return s


def encounter(pid="P-1001", services=("consultation",), admission_id=None, enc="E-1"):
    return make_event("EncounterClosed", {"encounter_id": enc, "patient_id": pid, "department": "cardiology",
                                          "services": list(services), "doctor_id": "D-17",
                                          "admission_id": admission_id}, pid)


def lab(pid="P-1001", tests=("HB", "TROP"), order="LO-1"):
    return make_event("LabResultReady", {"order_id": order, "result_ref": "R-1", "patient_id": pid,
                                         "abnormal": False, "critical": False, "tests": list(tests)}, pid)


def dispensed(pid="P-1001"):
    return make_event("MedicationDispensed", {
        "prescription_id": "RX-1", "patient_id": pid,
        "items": [{"drug": "paracetamol", "name": "Paracetamol 500mg", "quantity": 10, "unit_price": 2.5,
                   "amount": 25.0}]}, pid)


def admitted(pid="P-1001", adm="ADM-1"):
    return make_event("PatientAdmitted", {"admission_id": adm, "bed_id": "GEN-A-01", "ward": "GEN-A",
                                          "patient_id": pid, "admitted_at": "2026-12-10T08:00:00Z"}, pid)


def discharged(pid="P-1001", adm="ADM-1", days=3):
    return make_event("PatientDischarged", {"admission_id": adm, "bed_id": "GEN-A-01", "ward": "GEN-A",
                                            "patient_id": pid, "bed_days": days}, pid)


def charges(svc, pid="P-1001", uninvoiced=True):
    r = svc.client.get("/v1/charges", headers=OFFICER, params={"patient_id": pid, "uninvoiced": uninvoiced})
    assert r.status_code == 200, r.text
    return r.json()["items"]


def invoice(svc, pid="P-1001", type_="opd", headers=OFFICER):
    return svc.client.post("/v1/invoices", headers=headers, json={"patient_id": pid, "type": type_})


def test_events_used_in_tests_are_schema_valid(assert_valid_event):
    for env in (encounter(), lab(), dispensed(), admitted(), discharged()):
        assert_valid_event(env)


def test_opd_events_create_tariffed_charges(svc):
    assert svc.deliver(encounter()) == "processed"
    assert svc.deliver(lab()) == "processed"
    assert svc.deliver(dispensed()) == "processed"
    items = charges(svc)
    by_code = {c["code"]: c for c in items}
    assert by_code["CONS-OPD"]["amount"] == 500.0
    assert by_code["LAB-HB"]["amount"] == 150.0 and by_code["LAB-TROP"]["amount"] == 900.0
    assert by_code["DRUG-PARACETA"]["amount"] == 25.0 and by_code["DRUG-PARACETA"]["quantity"] == 10
    assert {c["context"] for c in items} == {"opd"}


def test_idempotent_consumer_same_envelope_twice_charges_once(svc):
    """Acceptance: re-delivery of the same event is a 'duplicate' and never double-charges."""
    env = lab(tests=("CRP",))
    assert svc.deliver(env) == "processed"
    assert svc.deliver(env) == "duplicate"
    assert svc.deliver(dict(env)) == "duplicate"
    items = charges(svc)
    assert len(items) == 1 and items[0]["amount"] == 400.0


def test_unknown_event_type_is_ignored(svc):
    env = make_event("AppointmentNoShow", {"appointment_id": "A-1", "patient_id": "P-1001"}, "P-1001")
    assert svc.deliver(env) == "ignored"
    assert charges(svc) == []


def test_admission_lifecycle_builds_ipd_final_invoice(svc, assert_valid_event):
    svc.deliver(admitted())
    svc.deliver(encounter(services=("inpatient_review",), admission_id="ADM-1", enc="E-2"))
    svc.deliver(lab(tests=("K",)))  # while admitted -> ipd context
    svc.deliver(discharged(days=3))
    items = charges(svc)
    assert {c["context"] for c in items} == {"ipd"}
    bed = next(c for c in items if c["code"] == "BED-GEN")
    assert bed["quantity"] == 3 and bed["amount"] == 6000.0

    r = invoice(svc, type_="ipd")
    assert r.status_code == 201, r.text
    inv = r.json()
    assert inv["type"] == "ipd" and inv["total"] == inv["subtotal"] == 800.0 + 200.0 + 6000.0
    assert inv["paid"] == 0 and inv["balance"] == inv["total"] and inv["status"] == "issued"
    assert len(inv["items"]) == 3
    ev = svc.outbox("InvoiceGenerated")
    assert len(ev) == 1
    assert_valid_event(ev[0])
    assert ev[0]["data"] == {"invoice_id": inv["id"], "patient_id": "P-1001", "amount": 7000.0, "type": "ipd"}
    # all charges now invoiced; a second invoice has nothing to bill
    assert charges(svc) == []
    assert invoice(svc, type_="ipd").status_code == 422


def test_after_discharge_new_labs_are_opd_again(svc):
    svc.deliver(admitted())
    svc.deliver(discharged())
    svc.deliver(lab(tests=("GLU",), order="LO-9"))
    glu = next(c for c in charges(svc) if c["code"] == "LAB-GLU")
    assert glu["context"] == "opd"


def test_admission_cancelled_removes_uninvoiced_ipd_charges(svc):
    svc.deliver(admitted())
    svc.deliver(lab(tests=("HB",)))
    assert [c["context"] for c in charges(svc)] == ["ipd"]
    svc.deliver(make_event("AdmissionCancelled", {"admission_id": "ADM-1", "bed_id": "GEN-A-01",
                                                  "patient_id": "P-1001"}, "P-1001"))
    assert [c for c in charges(svc) if c["context"] == "ipd"] == []


def test_payments_emit_event_update_totals_and_reject_overpayment(svc, assert_valid_event):
    svc.deliver(encounter())
    inv = invoice(svc).json()
    assert inv["total"] == 500.0
    r = svc.client.post("/v1/payments", headers=OFFICER, json={"invoice_id": inv["id"], "amount": 200, "method": "upi"})
    assert r.status_code == 201, r.text
    assert r.json()["invoice"]["paid"] == 200.0 and r.json()["invoice"]["balance"] == 300.0
    assert r.json()["invoice"]["status"] == "issued"

    over = svc.client.post("/v1/payments", headers=OFFICER, json={"invoice_id": inv["id"], "amount": 300.01})
    assert over.status_code == 422 and over.json()["error"]["code"] == "VALIDATION_ERROR"

    r = svc.client.post("/v1/payments", headers=OFFICER, json={"invoice_id": inv["id"], "amount": 300})
    assert r.status_code == 201
    assert r.json()["invoice"]["status"] == "paid" and r.json()["invoice"]["balance"] == 0
    ev = svc.outbox("PaymentReceived")
    assert [e["data"]["amount"] for e in ev] == [200.0, 300.0]
    for e in ev:
        assert_valid_event(e)
    # paid in full -> any further payment is an overpayment
    assert svc.client.post("/v1/payments", headers=OFFICER,
                           json={"invoice_id": inv["id"], "amount": 1}).status_code == 422
    # invalid amount / method
    assert svc.client.post("/v1/payments", headers=OFFICER,
                           json={"invoice_id": inv["id"], "amount": 0}).status_code == 422
    assert svc.client.post("/v1/payments", headers=OFFICER,
                           json={"invoice_id": "INV-NOPE", "amount": 1}).status_code == 404


def test_t2_patient_sees_only_own_invoices(svc):
    svc.deliver(encounter(pid="P-1001"))
    svc.deliver(encounter(pid="P-1002", enc="E-2"))
    mine = invoice(svc, pid="P-1001").json()
    theirs = invoice(svc, pid="P-1002").json()

    assert svc.client.get(f"/v1/invoices/{mine['id']}", headers=PATIENT).status_code == 200
    r = svc.client.get(f"/v1/invoices/{theirs['id']}", headers=PATIENT)
    assert r.status_code == 403 and r.json()["error"]["code"] == "AUTH_FORBIDDEN"
    assert svc.client.get(f"/v1/invoices/{theirs['id']}/pdf", headers=PATIENT).status_code == 403
    listing = svc.client.get("/v1/patients/P-1001/invoices", headers=PATIENT).json()["items"]
    assert [i["id"] for i in listing] == [mine["id"]]
    assert svc.client.get("/v1/patients/P-1002/invoices", headers=PATIENT).status_code == 403
    assert svc.client.get(f"/v1/invoices/{theirs['id']}", headers=OTHER_PATIENT).status_code == 200


def test_role_checks(svc):
    svc.deliver(encounter())
    assert invoice(svc, headers=PATIENT).status_code == 403
    assert invoice(svc, headers=NURSE).status_code == 403
    assert svc.client.post("/v1/invoices", json={"patient_id": "P-1001"}).status_code == 401
    inv = invoice(svc).json()
    # only billing officers record payments; patients cannot pay via staff endpoint or read charges
    assert svc.client.post("/v1/payments", headers=PATIENT,
                           json={"invoice_id": inv["id"], "amount": 10}).status_code == 403
    assert svc.client.get("/v1/charges", headers=PATIENT, params={"patient_id": "P-1001"}).status_code == 403
    assert svc.client.post("/v1/claims/precheck", headers=NURSE, json={"invoice_id": inv["id"]}).status_code == 403


def test_pdf_endpoint_returns_pdf_with_invoice_lines(svc):
    svc.deliver(encounter())
    inv = invoice(svc).json()
    r = svc.client.get(f"/v1/invoices/{inv['id']}/pdf", headers=PATIENT)
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/pdf"
    assert r.content.startswith(b"%PDF") and b"%%EOF" in r.content[-32:]
    assert inv["id"].encode() in r.content and b"CONS-OPD" in r.content
    assert (svc.module.PDF_DIR / f"{inv['id']}.pdf").exists()


def test_claim_precheck_flags_missing_documents_then_submits(svc):
    svc.deliver(encounter())
    svc.deliver(dispensed())
    inv = invoice(svc).json()
    r = svc.client.post("/v1/claims/precheck", headers=OFFICER, json={"invoice_id": inv["id"],
                                                                      "documents": ["policy_card"]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ready"] is False
    missing = {f["item"] for f in body["findings"] if f["severity"] == "blocking"}
    assert missing == {"id_proof", "prescription", "policy_number"}
    blocked = svc.client.post("/v1/claims/submit", headers=OFFICER,
                              json={"claim_id": body["claim_id"], "approved_by_officer": True})
    assert blocked.status_code == 409

    ok = svc.client.post("/v1/claims/precheck", headers=OFFICER, json={
        "invoice_id": inv["id"], "documents": ["policy_card", "id_proof", "prescription"],
        "policy_number": "POL-TEST-1"}).json()
    assert ok["ready"] is True
    assert svc.client.post("/v1/claims/submit", headers=OFFICER,
                           json={"claim_id": ok["claim_id"], "approved_by_officer": False}).status_code == 422
    r = svc.client.post("/v1/claims/submit", headers=OFFICER,
                        json={"claim_id": ok["claim_id"], "approved_by_officer": True})
    assert r.status_code == 200 and r.json()["status"] == "accepted"
