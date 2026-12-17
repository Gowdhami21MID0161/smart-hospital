"""Event contracts: one JSON Schema per event type (events/schemas/<EventType>.v1.json).

    python events/build_schemas.py

The envelope is shared; `data` is per event. Data carries ids and codes only. Never names, phone numbers
or clinical free text: consumers look those up through the owning service's API (privacy rule 4.3).
tests/contract/test_event_contracts.py checks producers (emit() call sites) and consumers (handlers) against these.
"""
from __future__ import annotations

import json
from pathlib import Path

S, INT, N, B = {"type": "string"}, {"type": "integer"}, {"type": "number"}, {"type": "boolean"}
NS = {"type": ["string", "null"]}
STRS = {"type": "array", "items": S}
DT = {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}"}
ITEMS = {"type": "array", "items": {"type": "object", "required": ["drug"], "properties": {"drug": S}}}

APPT = {"appointment_id": S, "patient_id": S, "doctor_id": S, "department": S, "slot_id": S, "slot": DT}

# event type -> (required data fields, optional data fields, description)
EVENTS: dict[str, tuple[dict, dict, str]] = {
    "PatientRegistered": ({"patient_id": S}, {}, "A new patient record was created."),
    "AppointmentBooked": (APPT, {"doctor_name": NS, "channel": S, "walk_in": B}, "A slot was booked (portal, agent or reception)."),
    "AppointmentRescheduled": (APPT | {"old_slot_id": S}, {"doctor_name": NS}, "An appointment moved to a new slot."),
    "AppointmentCancelled": (APPT, {}, "An appointment was cancelled; its slot is free again."),
    "PatientCheckedIn": (APPT | {"time": DT}, {}, "The patient arrived; EMR opens an encounter."),
    "WaitingListSlotOffered": ({"patient_id": S, "slot_id": S, "department": S}, {}, "A freed slot was offered to a waiting patient."),
    "AppointmentNoShow": (APPT, {}, "The patient did not arrive within the grace period."),
    "LabOrdered": ({"order_id": S, "encounter_id": S, "patient_id": S, "tests": STRS}, {"ordering_doctor_id": NS}, "A doctor ordered lab tests."),
    "PrescriptionIssued": ({"prescription_id": S, "encounter_id": S, "patient_id": S, "items": ITEMS}, {"doctor_id": NS}, "A doctor issued a prescription."),
    "EncounterClosed": ({"encounter_id": S, "patient_id": S, "department": S}, {"services": STRS, "doctor_id": NS, "admission_id": NS}, "A consultation ended; billing adds charges."),
    "LabResultReady": ({"order_id": S, "result_ref": S, "patient_id": S, "abnormal": B, "critical": B}, {"encounter_id": NS, "tests": STRS, "ordering_doctor_id": NS}, "Results were entered. Values are not in the event: fetch them by result_ref."),
    "CriticalLabValueDetected": ({"order_id": S, "alert_id": S, "test": S, "value_ref": S, "patient_id": S}, {"doctor_id": NS}, "A result is outside the critical range; urgent doctor alert."),
    "LabExplanationReleased": ({"order_id": S, "explanation_id": S, "patient_id": S}, {}, "A doctor approved a patient-friendly explanation."),
    "MedicationDispensed": ({"prescription_id": S, "patient_id": S, "items": ITEMS}, {"encounter_id": NS}, "Pharmacy dispensed medicines; billing charges them."),
    "StockBelowReorderLevel": ({"drug_id": S, "level": INT, "reorder_level": INT}, {}, "Stock of a drug fell below its reorder level."),
    "PatientAdmitted": ({"admission_id": S, "bed_id": S, "ward": S, "patient_id": S, "admitted_at": DT}, {}, "Saga step 1: a bed was allocated."),
    "PatientDischarged": ({"admission_id": S, "bed_id": S, "patient_id": S}, {"ward": S, "bed_days": INT}, "Saga step 2: discharge; billing builds the final invoice."),
    "AdmissionCancelled": ({"admission_id": S, "bed_id": S, "patient_id": S}, {}, "Saga compensation: the admission was undone, the bed released."),
    "InvoiceGenerated": ({"invoice_id": S, "patient_id": S, "amount": N, "type": S}, {}, "An invoice was created."),
    "PaymentReceived": ({"invoice_id": S, "patient_id": S, "amount": N}, {}, "A payment was recorded."),
}

ENVELOPE_REQUIRED = ["event_id", "event_type", "event_version", "occurred_at", "producer", "data"]


def schema(event_type: str) -> dict:
    req, opt, desc = EVENTS[event_type]
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": f"https://citycare.example.test/events/{event_type}.v1.json",
        "title": event_type, "description": desc, "type": "object",
        "required": ENVELOPE_REQUIRED,
        "properties": {
            "event_id": {"type": "string", "minLength": 8},
            "event_type": {"const": event_type},
            "event_version": {"const": 1},
            "occurred_at": DT,
            "producer": {"type": "string", "pattern": "-service$|-agent$|^orchestrator"},
            "correlation_id": NS, "traceparent": NS,
            "patient_ref": {"type": ["string", "null"], "pattern": "^p_[0-9a-f]{10}$",
                            "description": "Pseudonymous HMAC reference: never the patient id or name"},
            "data": {"type": "object", "required": sorted(req), "properties": req | opt, "additionalProperties": False},
        },
        "additionalProperties": False,
    }


def main() -> None:
    out = Path(__file__).parent / "schemas"
    out.mkdir(exist_ok=True)
    for et in EVENTS:
        (out / f"{et}.v1.json").write_text(json.dumps(schema(et), indent=2) + "\n", encoding="utf-8")
    print(f"{len(EVENTS)} schemas written to {out}")


if __name__ == "__main__":
    main()
