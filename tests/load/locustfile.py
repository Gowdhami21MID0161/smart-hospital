"""Load test (case study section 10: 200 concurrent users, booking p95 < 800 ms, error rate < 1%).

    locust -f tests/load/locustfile.py --host http://localhost:8088 --headless -u 200 -r 20 -t 5m \
           --csv reports/load --html reports/load.html

Traffic mix: patients searching slots, listing appointments, reading invoices and booking (a 409 for a
slot someone else just took is a correct answer, not an error); staff reading queues and occupancy.
Tokens are fetched once per seeded user and shared, so the login rate limiter is not what is measured.
Synthetic users only (SEED_PASSWORD, default Passw0rd!).
"""
from __future__ import annotations

import os
import random
import threading
import uuid
from datetime import date, timedelta

import httpx
from locust import HttpUser, between, events, task

PASSWORD = os.environ.get("SEED_PASSWORD", "Passw0rd!")
DEPARTMENTS = ["general_medicine", "dermatology", "cardiology", "orthopedics", "pediatrics", "ent"]
_tokens: dict[str, str] = {}
_lock = threading.Lock()


def token(host: str, user: str) -> str:
    with _lock:
        if user not in _tokens:
            r = httpx.post(f"{host}/api/identity/v1/auth/login", json={"username": user, "password": PASSWORD},
                           timeout=30)
            r.raise_for_status()
            _tokens[user] = r.json()["access_token"]
        return _tokens[user]


def headers(host: str, user: str) -> dict:
    return {"Authorization": f"Bearer {token(host, user)}", "x-correlation-id": f"c-load-{uuid.uuid4().hex[:10]}"}


class PatientUser(HttpUser):
    weight = 8
    wait_time = between(1, 3)

    def on_start(self):
        self.user, self.pid = random.choice([("patient1", "P-1001"), ("patient2", "P-1002")])

    def _day(self) -> str:
        return (date.today() + timedelta(days=random.randint(1, 10))).isoformat()

    @task(6)
    def search_slots(self):
        self.client.get("/api/appointment/v1/appointments/search-slots", name="GET search-slots",
                        params={"department": random.choice(DEPARTMENTS), "date": self._day()},
                        headers=headers(self.host, self.user))

    @task(3)
    def my_appointments(self):
        self.client.get("/api/appointment/v1/appointments", name="GET my appointments",
                        params={"patient_id": self.pid}, headers=headers(self.host, self.user))

    @task(2)
    def my_invoices(self):
        self.client.get(f"/api/billing/v1/patients/{self.pid}/invoices", name="GET my invoices",
                        headers=headers(self.host, self.user))

    @task(2)
    def book(self):
        h = headers(self.host, self.user)
        r = self.client.get("/api/appointment/v1/appointments/search-slots", name="GET search-slots",
                            params={"department": random.choice(DEPARTMENTS), "date": self._day()}, headers=h)
        items = r.json().get("items", []) if r.status_code == 200 else []
        if not items:
            return
        slot = random.choice(items)
        with self.client.post("/api/appointment/v1/appointments", name="POST appointments", catch_response=True,
                              json={"patient_id": self.pid, "slot_id": slot["slot_id"], "channel": "portal"},
                              headers=h) as resp:
            if resp.status_code in (201, 409):  # 409 = someone else took it: correct behaviour
                resp.success()
                if resp.status_code == 201:  # free the slot again so the test can run for long
                    self.client.post(f"/api/appointment/v1/appointments/{resp.json()['id']}/cancel",
                                     name="POST cancel", headers=h)


class StaffUser(HttpUser):
    weight = 2
    wait_time = between(1, 3)

    @task(3)
    def doctor_encounters(self):
        self.client.get("/api/emr/v1/encounters", name="GET encounters", headers=headers(self.host, "doctor1"))

    @task(2)
    def lab_queue(self):
        self.client.get("/api/lab/v1/lab/orders", name="GET lab orders", headers=headers(self.host, "labtech1"))

    @task(2)
    def occupancy(self):
        self.client.get("/api/bed_ward/v1/occupancy", name="GET occupancy", headers=headers(self.host, "nurse1"))

    @task(1)
    def pharmacy_queue(self):
        self.client.get("/api/pharmacy/v1/pharmacy/queue", name="GET pharmacy queue",
                        headers=headers(self.host, "pharma1"))


@events.quitting.add_listener
def _gate(environment, **_):
    """Exit code 1 if the case-study targets are missed (used by CI)."""
    stats = environment.stats
    book = stats.get("POST appointments", "POST")
    fail_ratio = stats.total.fail_ratio
    p95 = book.get_response_time_percentile(0.95) if book.num_requests else 0
    print(f"[gate] requests={stats.total.num_requests} fail_ratio={fail_ratio:.4f} booking_p95_ms={p95}")
    if fail_ratio > 0.01 or p95 > 800:
        environment.process_exit_code = 1
