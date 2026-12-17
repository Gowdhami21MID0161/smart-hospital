"""Bed and Ward Service unit tests: the admission saga (admit / transfer / discharge / cancel), one patient
per bed, occupancy and role checks."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from shcommon.testing import auth

NURSE = auth("nurse", sub="u-n1")
DOCTOR = auth("doctor", sub="u-d1", staff_id="D-17")
ADMIN = auth("administrator", sub="u-a1")
SRE = auth("sre", sub="u-s1")
PATIENT = auth("patient", sub="u-p1", patient_id="P-1001")


@pytest.fixture
def svc(load_service):
    return load_service("bed_ward")


def admit(svc, patient_id, headers=NURSE, **kw):
    return svc.client.post("/v1/admissions", headers=headers, json={"patient_id": patient_id, **kw})


def bed_status(svc, bed_id):
    items = svc.client.get("/v1/beds", headers=NURSE).json()["items"]
    return next(b for b in items if b["id"] == bed_id)


def test_admit_allocates_free_bed_and_emits_patient_admitted(svc, assert_valid_event):
    r = admit(svc, "P-1001", ward_id="ICU", reason="observation")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "admitted" and body["ward_id"] == "ICU" and body["bed_id"] == "ICU-01"
    bed = bed_status(svc, "ICU-01")
    assert bed["status"] == "occupied" and bed["occupied"] is True
    events = svc.outbox("PatientAdmitted")
    assert len(events) == 1
    assert_valid_event(events[0])
    d = events[0]["data"]
    assert d["admission_id"] == body["id"] and d["bed_id"] == "ICU-01" and d["ward"] == "ICU"
    assert events[0]["patient_ref"].startswith("p_") and "P-1001" not in events[0]["patient_ref"]


def test_ward_full_is_409_conflict(svc):
    for i in range(4):  # ICU has 4 beds
        assert admit(svc, f"P-20{i}", ward_id="ICU").status_code == 201
    r = admit(svc, "P-299", ward_id="ICU")
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "DB_CONFLICT" and err["correlation_id"]
    assert len(svc.outbox("PatientAdmitted")) == 4


def test_explicitly_requested_occupied_bed_is_conflict(svc):
    assert admit(svc, "P-1001", bed_id="GEN-A-03").status_code == 201
    r = admit(svc, "P-1002", bed_id="GEN-A-03")
    assert r.status_code == 409


def test_same_patient_cannot_be_admitted_twice(svc):
    assert admit(svc, "P-1001").status_code == 201
    assert admit(svc, "P-1001", ward_id="GEN-B").status_code == 409


def test_parallel_admissions_never_share_a_bed(svc):
    """Ten concurrent admissions to a 6-bed ward: 6 succeed on distinct beds, the rest get 409."""
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda i: admit(svc, f"P-3{i:02d}", ward_id="PED"), range(10)))
    ok = [r.json() for r in results if r.status_code == 201]
    assert sorted(r.status_code for r in results) == [201] * 6 + [409] * 4
    beds = [a["bed_id"] for a in ok]
    assert len(set(beds)) == len(beds) == 6
    assert len(svc.outbox("PatientAdmitted")) == 6


def test_transfer_moves_patient_and_old_bed_goes_to_cleaning(svc):
    adm = admit(svc, "P-1001", bed_id="GEN-A-01").json()
    r = svc.client.put(f"/v1/admissions/{adm['id']}/transfer", headers=NURSE, json={"bed_id": "ICU-02"})
    assert r.status_code == 200, r.text
    assert r.json()["bed_id"] == "ICU-02" and r.json()["ward_id"] == "ICU"
    assert bed_status(svc, "GEN-A-01")["status"] == "cleaning"
    assert bed_status(svc, "ICU-02")["status"] == "occupied"


def test_transfer_to_occupied_bed_is_conflict_and_rolls_back(svc):
    a1 = admit(svc, "P-1001", bed_id="GEN-A-01").json()
    admit(svc, "P-1002", bed_id="GEN-A-02")
    r = svc.client.put(f"/v1/admissions/{a1['id']}/transfer", headers=NURSE, json={"bed_id": "GEN-A-02"})
    assert r.status_code == 409
    # the original bed must not have been released by the failed transfer
    assert bed_status(svc, "GEN-A-01")["status"] == "occupied"
    assert svc.client.get(f"/v1/admissions/{a1['id']}", headers=NURSE).json()["bed_id"] == "GEN-A-01"


def test_discharge_sets_bed_cleaning_and_emits_patient_discharged(svc, assert_valid_event):
    adm = admit(svc, "P-1001", bed_id="GEN-B-05").json()
    r = svc.client.post(f"/v1/admissions/{adm['id']}/discharge", headers=DOCTOR)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "discharged" and r.json()["bed_days"] == 1
    assert bed_status(svc, "GEN-B-05") == {"id": "GEN-B-05", "ward_id": "GEN-B", "status": "cleaning",
                                           "occupied": False}
    ev = svc.outbox("PatientDischarged")
    assert len(ev) == 1
    assert_valid_event(ev[0])
    assert ev[0]["data"]["bed_days"] == 1 and ev[0]["data"]["admission_id"] == adm["id"]
    # discharging again is not allowed
    assert svc.client.post(f"/v1/admissions/{adm['id']}/discharge", headers=DOCTOR).status_code == 409


def test_cancel_compensation_releases_bed_and_emits_admission_cancelled(svc, assert_valid_event):
    adm = admit(svc, "P-1001", bed_id="ICU-04").json()
    r = svc.client.post(f"/v1/admissions/{adm['id']}/cancel", headers=NURSE)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    assert bed_status(svc, "ICU-04")["status"] == "free"
    ev = svc.outbox("AdmissionCancelled")
    assert len(ev) == 1
    assert_valid_event(ev[0])
    assert ev[0]["data"] == {"admission_id": adm["id"], "bed_id": "ICU-04", "patient_id": "P-1001"}
    # bed is immediately reusable; the cancelled admission cannot be discharged
    assert admit(svc, "P-1002", bed_id="ICU-04").status_code == 201
    assert svc.client.post(f"/v1/admissions/{adm['id']}/discharge", headers=NURSE).status_code == 409


def test_occupancy_aggregate_and_roles(svc):
    admit(svc, "P-1001", ward_id="ICU")
    admit(svc, "P-1002", ward_id="ICU")
    for h in (SRE, ADMIN):
        r = svc.client.get("/v1/occupancy", headers=h)
        assert r.status_code == 200
    body = r.json()
    assert body["total_beds"] == 30 and body["occupied"] == 2
    assert body["wards"]["ICU"] == {"total": 4, "occupied": 2, "ratio": 0.5}
    assert body["overall_ratio"] == round(2 / 30, 3)
    assert "P-1001" not in r.text  # aggregate only, no patient identifiers
    assert svc.client.get("/v1/occupancy", headers=PATIENT).status_code == 403


def test_patient_cannot_see_admissions(svc):
    adm = admit(svc, "P-1002").json()
    assert svc.client.get(f"/v1/admissions/{adm['id']}", headers=PATIENT).status_code == 403
    assert svc.client.get("/v1/admissions", headers=PATIENT,
                          params={"patient_id": "P-1002"}).status_code == 403
    assert svc.client.get("/v1/admissions").status_code == 401


def test_role_checks_on_saga_steps(svc):
    assert admit(svc, "P-1001", headers=auth("receptionist", sub="u-r1")).status_code == 403
    adm = admit(svc, "P-1001").json()
    # doctors may discharge but not transfer or cancel
    assert svc.client.put(f"/v1/admissions/{adm['id']}/transfer", headers=DOCTOR,
                          json={"bed_id": "GEN-B-01"}).status_code == 403
    assert svc.client.post(f"/v1/admissions/{adm['id']}/cancel", headers=DOCTOR).status_code == 403


def test_occupied_bed_status_cannot_be_overwritten(svc):
    admit(svc, "P-1001", bed_id="PED-01")
    assert svc.client.put("/v1/beds/PED-01", headers=NURSE, json={"status": "free"}).status_code == 409
    assert svc.client.put("/v1/beds/PED-02", headers=NURSE, json={"status": "dirty"}).status_code == 422
    assert svc.client.put("/v1/beds/NOPE-1", headers=NURSE, json={"status": "blocked"}).status_code == 404
