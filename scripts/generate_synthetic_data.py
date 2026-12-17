"""Synthetic data generator (case study: synthetic data only, reproducible with a fixed seed).

    python scripts/generate_synthetic_data.py                     # write data/synthetic/*.json
    python scripts/generate_synthetic_data.py --patients 200 --load --base http://localhost:8088

Writes patients, symptom texts, lab results (some critical) and insurance policies with Faker
(locale en_IN, seed 2026), so every run produces the same people. Phone numbers use the reserved
+91-90000-xxxxx block and e-mails the .test domain, so no real person can be contacted.
With --load, patients are registered through the gateway as `reception1`. Their names are later used
by tests/security/check_telemetry_privacy.py to prove they never reach telemetry (T9).
"""
from __future__ import annotations

import argparse
import json
import os
import random
from datetime import date
from pathlib import Path

from faker import Faker

SEED = 2026
ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "synthetic"

SYMPTOMS = {
    "routine": ["mild rash on the arm for two days", "runny nose and sneezing", "knee pain after jogging",
                "itchy scalp", "ear pain since yesterday", "need a routine diabetes check-up",
                "back ache from sitting at a desk", "mild sore throat"],
    "urgent": ["high fever of 39.5 for two days", "persistent vomiting since morning",
               "deep cut on the hand that needs stitches", "severe abdominal pain on the right side"],
    "emergency": ["crushing chest pain spreading to the left arm", "sudden difficulty breathing",
                  "face drooping and slurred speech", "vomiting blood"],
}
LAB_TESTS = {  # code: (low, high, critical_low, critical_high, unit)
    "HB": (12.0, 16.0, 7.0, 20.0, "g/dL"), "WBC": (4.0, 11.0, 2.0, 30.0, "10^9/L"),
    "K": (3.5, 5.1, 2.8, 6.2, "mmol/L"), "NA": (135, 145, 120, 160, "mmol/L"),
    "GLU": (70, 140, 40, 400, "mg/dL"), "CREAT": (0.6, 1.3, None, 4.0, "mg/dL"),
}


def generate(n_patients: int) -> dict:
    fake = Faker("en_IN")
    Faker.seed(SEED)
    rnd = random.Random(SEED)
    patients, policies, symptoms, labs = [], [], [], []
    for i in range(n_patients):
        first, last = fake.first_name(), fake.last_name()
        dob = fake.date_between(date(1936, 1, 1), date(2024, 12, 31))  # fixed bounds: reproducible on any day
        p = {"ref": f"SYN-{i + 1:04d}", "first_name": first, "last_name": last, "dob": dob.isoformat(),
             "gender": rnd.choice(["female", "male", "unspecified"]),
             "phone": f"+91-90000-{10000 + i:05d}",
             "email": f"{first.lower()}.{last.lower()}.{i}@example.test".replace(" ", ""),
             "address": f"{fake.building_number()} {fake.street_name()}, {fake.city()}",
             "preferred_channel": rnd.choice(["sms", "email"]),
             "consents": ["treatment", "data_processing"] + (["reminders"] if rnd.random() < 0.8 else [])}
        if rnd.random() < 0.6:
            p["insurance_id"] = f"POL-{rnd.randint(100000, 999999)}"
            policies.append({"patient_ref": p["ref"], "policy_number": p["insurance_id"],
                             "insurer": rnd.choice(["MockCare Insurance", "Synthetic Health Co"]),
                             "plan": rnd.choice(["OPD-10K", "IPD-2L"]), "valid_until": "2027-03-31"})
        patients.append(p)
        level = rnd.choices(["routine", "urgent", "emergency"], weights=[75, 18, 7])[0]
        symptoms.append({"patient_ref": p["ref"], "expected": level, "text": rnd.choice(SYMPTOMS[level]),
                         "age": 2026 - dob.year})
        for code in rnd.sample(list(LAB_TESTS), k=2):
            lo, hi, clo, chi, unit = LAB_TESTS[code]
            roll = rnd.random()
            if roll < 0.05 and chi:
                value = round(chi * rnd.uniform(1.02, 1.15), 1)
                flag = "critical"
            elif roll < 0.25:
                value = round(hi * rnd.uniform(1.05, 1.3), 1)
                flag = "high"
            else:
                value = round(rnd.uniform(lo, hi), 1)
                flag = "normal"
            labs.append({"patient_ref": p["ref"], "test_code": code, "value": value, "unit": unit, "flag": flag})
    return {"patients": patients, "insurance_policies": policies, "symptoms": symptoms, "lab_results": labs}


def load_into_platform(base: str, patients: list[dict]) -> None:
    import httpx

    pw = os.environ.get("SEED_PASSWORD", "Passw0rd!")
    tok = httpx.post(f"{base}/api/identity/v1/auth/login", json={"username": "reception1", "password": pw},
                     timeout=30).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}
    created = dup = 0
    for p in patients:
        body = {k: v for k, v in p.items() if k != "ref"}
        r = httpx.post(f"{base}/api/patient/v1/patients", json=body, headers=h, timeout=30)
        if r.status_code == 201:
            created += 1
        elif r.status_code == 409:
            dup += 1
        else:
            print(f"{p['ref']}: HTTP {r.status_code}")
    print(f"registered {created} patients ({dup} already existed)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--patients", type=int, default=100)
    ap.add_argument("--load", action="store_true", help="register the patients through the gateway")
    ap.add_argument("--base", default="http://127.0.0.1:8088")
    a = ap.parse_args()
    data = generate(a.patients)
    OUT.mkdir(parents=True, exist_ok=True)
    for name, rows in data.items():
        (OUT / f"{name}.json").write_text(json.dumps(rows, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"{name}: {len(rows)} rows -> {(OUT / f'{name}.json').relative_to(ROOT)}")
    if a.load:
        load_into_platform(a.base, data["patients"])


if __name__ == "__main__":
    main()
