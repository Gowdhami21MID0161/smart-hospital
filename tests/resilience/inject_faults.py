"""Fault injection for the incident drill (monitoring/runbook.md, case study 7.11).

    python tests/resilience/inject_faults.py forged-tokens  --base http://localhost:8088 --count 20
    python tests/resilience/inject_faults.py malformed-event --broker http://localhost:8090
    python tests/resilience/inject_faults.py malformed-event --servicebus-namespace sh-abc123-sb   # Azure (az login)
    python tests/resilience/inject_faults.py lab-orders     --base http://localhost:8088 --count 10
    python tests/resilience/inject_faults.py slow-db        --seconds 300    # PGHOST/PGUSER/PGPASSWORD/PGDATABASE

Scenario 1 (stop lab) and 3 (wrong model deployment) are platform changes; see the runbook commands.
Each sub-command prints what it did and the expected signal, so the drill report can be filled in.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import uuid

import httpx

PASSWORD = os.environ.get("SEED_PASSWORD", "Passw0rd!")


def _b64(d: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()


def forged_tokens(a) -> int:
    """Drill 4: 20 requests with forged or expired tokens. Every one must get 401 and return no data."""
    now = int(time.time())
    header = _b64({"alg": "RS256", "typ": "JWT", "kid": "forged"})
    expired = _b64({"sub": "U-forged", "role": "administrator", "exp": now - 3600, "iss": "smarthospital-identity"})
    elevated = _b64({"sub": "U-forged", "role": "administrator", "exp": now + 3600, "patient_id": None})
    tokens = [f"{header}.{expired}.c2lnbmF0dXJl", f"{header}.{elevated}.c2lnbmF0dXJl",
              "eyJhbGciOiJub25lIn0.eyJyb2xlIjoiYWRtaW5pc3RyYXRvciJ9.", "not-a-jwt"]
    targets = ["/api/patient/v1/patients", "/api/emr/v1/encounters", "/api/billing/v1/invoices",
               "/api/lab/v1/lab/orders"]
    codes, leaked = {}, 0
    for i in range(a.count):
        r = httpx.get(a.base + targets[i % len(targets)], timeout=10,
                      headers={"authorization": f"Bearer {tokens[i % len(tokens)]}",
                               "x-correlation-id": f"c-drill4-{i:02d}"})
        codes[r.status_code] = codes.get(r.status_code, 0) + 1
        leaked += int(r.status_code < 400)
    print(f"sent {a.count} forged/expired-token requests: status counts {codes}")
    print("no data returned" if not leaked else f"WARNING: {leaked} requests were not rejected")
    print("expected signal: auth.failed logs, sh.auth.failures, suspicious-access alert")
    return 0 if not leaked else 1


def malformed_event(a) -> int:
    """Drill 5: publish a malformed event; the consumer must dead-letter it (not crash, not loop)."""
    body = json.dumps({"bad": True, "note": "drill-5 malformed event"})
    mid = f"drill5-{uuid.uuid4().hex[:8]}"
    if a.servicebus_namespace:
        from azure.identity import DefaultAzureCredential
        from azure.servicebus import ServiceBusClient, ServiceBusMessage

        with ServiceBusClient(f"{a.servicebus_namespace}.servicebus.windows.net", DefaultAzureCredential()) as c:
            with c.get_topic_sender(a.topic) as s:
                s.send_messages(ServiceBusMessage(body, message_id=mid, application_properties={"event_type": "Bogus"}))
        print(f"sent malformed message {mid} to Service Bus topic {a.topic}")
        print("check: portal > Service Bus > topic > subscription > Service Bus Explorer > Dead-letter")
        return 0
    r = httpx.post(f"{a.broker}/topics/{a.topic}/messages", timeout=10,
                   json={"message_id": mid, "body": body, "properties": {"event_type": "Bogus"}})
    r.raise_for_status()
    print(f"published malformed message {mid} to local topic {a.topic}")
    deadline = time.time() + 30
    subs = json.load(open(os.path.join(os.path.dirname(__file__), "..", "..", "events", "topology.json")))["topics"][a.topic]
    found = set()
    while time.time() < deadline and len(found) < len(subs):
        for sub in subs:
            dl = httpx.get(f"{a.broker}/topics/{a.topic}/subscriptions/{sub}/deadletter", timeout=10).json()
            items = dl if isinstance(dl, list) else dl.get("items", [])
            if any(m.get("message_id") == mid for m in items):
                found.add(sub)
        time.sleep(1)
    print(f"dead-lettered on {sorted(found)} of {subs}")
    print("expected signal: event.dead_lettered (EVENT_DEAD_LETTER), dead-letter-messages alert")
    return 0 if found == set(subs) else 1


def lab_orders(a) -> int:
    """Drill 1 traffic: create lab orders while the lab service is stopped; they must not be lost."""
    tok = httpx.post(f"{a.base}/api/identity/v1/auth/login", json={"username": "doctor1", "password": PASSWORD},
                     timeout=10).json()["access_token"]
    h = {"authorization": f"Bearer {tok}"}
    ids = []
    for i in range(a.count):
        cid = f"c-drill1-{i:02d}"
        enc = httpx.post(f"{a.base}/api/emr/v1/encounters", headers={**h, "x-correlation-id": cid}, timeout=30,
                         json={"patient_id": "P-1001", "department": "general_medicine", "complaints": "Drill"}).json()
        r = httpx.post(f"{a.base}/api/emr/v1/encounters/{enc['id']}/orders", headers={**h, "x-correlation-id": cid},
                       json={"tests": ["HB"]}, timeout=30)
        ids.append(r.json().get("id") if r.status_code == 201 else f"HTTP {r.status_code}")
    print(f"created {a.count} lab orders: {ids}")
    print("expected: LabOrdered events wait in lab-events/emr-events until the lab service is back; "
          "then GET /api/lab/v1/lab/orders lists all of them (no lost events)")
    return 0


def slow_db(a) -> int:
    """Drill 2: hold an exclusive lock on the appointment tables so bookings queue behind it."""
    import psycopg

    dsn = os.environ.get("APPOINTMENT_DSN") or ""  # falls back to PG* environment variables
    with psycopg.connect(dsn or None, dbname=os.environ.get("PGDATABASE", "appointment_db")) as conn:
        with conn.cursor() as cur:
            cur.execute("BEGIN")
            cur.execute("LOCK TABLE slot_locks IN ACCESS EXCLUSIVE MODE")
            print(f"holding slot_locks lock for {a.seconds}s; bookings will be slow (Ctrl+C to release early)")
            try:
                cur.execute("SELECT pg_sleep(%s)", (a.seconds,))
            except KeyboardInterrupt:
                pass
            conn.rollback()
    print("lock released. expected signal: booking-latency alert, slow database spans in booking traces")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("fault", choices=["forged-tokens", "malformed-event", "lab-orders", "slow-db"])
    ap.add_argument("--base", default="http://127.0.0.1:8088")
    ap.add_argument("--broker", default="http://127.0.0.1:8090")
    ap.add_argument("--servicebus-namespace", default="")
    ap.add_argument("--topic", default="lab-events")
    ap.add_argument("--count", type=int, default=20)
    ap.add_argument("--seconds", type=int, default=300)
    a = ap.parse_args()
    return {"forged-tokens": forged_tokens, "malformed-event": malformed_event, "lab-orders": lab_orders,
            "slow-db": slow_db}[a.fault](a)


if __name__ == "__main__":
    sys.exit(main())
