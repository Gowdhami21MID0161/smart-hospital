"""Event envelope, outbox pattern, relay and idempotent consumers (section 4.3).

Bus back-ends:
  memory     - in-process, for unit tests
  local      - the local broker service (Service Bus emulator with topics,
               subscriptions, delivery count and dead-letter queues)
  servicebus - Azure Service Bus (managed identity or connection string)
"""
from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

import httpx
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import get_settings
from .context import correlation_id_var, get_correlation_id, set_correlation_id
from .db import Database, FailedWork, Outbox, ProcessedEvent, utcnow
from .privacy import patient_ref
from .telemetry import M, context_from_traceparent, current_traceparent, span

log = logging.getLogger("sh")

REQUIRED_FIELDS = ("event_id", "event_type", "event_version", "occurred_at", "producer", "data")

# Event type -> topic (the event catalogue, section 4.2)
EVENT_TOPICS = {
    "PatientRegistered": "patient-events",
    "AppointmentBooked": "appointment-events", "AppointmentRescheduled": "appointment-events",
    "AppointmentCancelled": "appointment-events", "PatientCheckedIn": "appointment-events",
    "WaitingListSlotOffered": "appointment-events", "AppointmentNoShow": "appointment-events",
    "LabOrdered": "emr-events", "PrescriptionIssued": "emr-events", "EncounterClosed": "emr-events",
    "LabResultReady": "lab-events", "CriticalLabValueDetected": "lab-events",
    "LabExplanationReleased": "lab-events",
    "MedicationDispensed": "pharmacy-events", "StockBelowReorderLevel": "pharmacy-events",
    "PatientAdmitted": "bed-events", "PatientDischarged": "bed-events", "AdmissionCancelled": "bed-events",
    "InvoiceGenerated": "billing-events", "PaymentReceived": "billing-events",
}


def build_envelope(event_type: str, data: dict, patient_id: str | None = None, version: int = 1) -> dict:
    return {
        "event_id": uuid.uuid4().hex,
        "event_type": event_type,
        "event_version": version,
        "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "producer": get_settings().service_name,
        "correlation_id": get_correlation_id(),
        "traceparent": current_traceparent(),
        "patient_ref": patient_ref(patient_id),
        "data": data,
    }


def emit(session: Session, event_type: str, data: dict, patient_id: str | None = None) -> dict:
    """Write the event to the outbox in the SAME transaction as the business change."""
    env = build_envelope(event_type, data, patient_id)
    topic = EVENT_TOPICS[event_type]
    session.add(Outbox(event_id=env["event_id"], topic=topic, event_type=event_type, payload=json.dumps(env)))
    return env


# --------------------------------------------------------------------------- buses
@dataclass
class Received:
    message_id: str
    body: str
    delivery_count: int
    token: object


class Bus:
    def publish(self, topic: str, message_id: str, body: str, props: dict) -> None: ...
    def receive(self, topic: str, sub: str, max_count: int = 10) -> list[Received]: ...
    def complete(self, topic: str, sub: str, r: Received) -> None: ...
    def abandon(self, topic: str, sub: str, r: Received) -> None: ...
    def dead_letter(self, topic: str, sub: str, r: Received, reason: str) -> None: ...
    def ping(self) -> None: ...


class MemoryBus(Bus):
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []
        self.queues: dict[tuple[str, str], list[Received]] = {}
        self.dead: list[tuple[str, str, Received, str]] = []

    def publish(self, topic, message_id, body, props):
        self.published.append((topic, json.loads(body)))

    def receive(self, topic, sub, max_count=10):
        q = self.queues.get((topic, sub), [])
        out, self.queues[(topic, sub)] = q[:max_count], q[max_count:]
        return out

    def complete(self, topic, sub, r):
        pass

    def abandon(self, topic, sub, r):
        r.delivery_count += 1
        self.queues.setdefault((topic, sub), []).append(r)

    def dead_letter(self, topic, sub, r, reason):
        self.dead.append((topic, sub, r, reason))

    def ping(self):
        pass


class LocalBrokerBus(Bus):
    def __init__(self, url: str) -> None:
        self.url = url.rstrip("/")
        self.client = httpx.Client(timeout=10.0)

    def publish(self, topic, message_id, body, props):
        r = self.client.post(f"{self.url}/topics/{topic}/messages",
                             json={"message_id": message_id, "body": body, "properties": props})
        r.raise_for_status()

    def receive(self, topic, sub, max_count=10):
        r = self.client.post(f"{self.url}/topics/{topic}/subscriptions/{sub}/receive",
                             params={"max": max_count, "lock_seconds": 30})
        r.raise_for_status()
        return [Received(m["message_id"], m["body"], m["delivery_count"], m["lock_token"]) for m in r.json()]

    def _settle(self, topic, sub, r, action, reason=None):
        self.client.post(f"{self.url}/topics/{topic}/subscriptions/{sub}/{action}/{r.token}",
                         json={"reason": reason} if reason else None).raise_for_status()

    def complete(self, topic, sub, r):
        self._settle(topic, sub, r, "complete")

    def abandon(self, topic, sub, r):
        self._settle(topic, sub, r, "abandon")

    def dead_letter(self, topic, sub, r, reason):
        self._settle(topic, sub, r, "deadletter", reason)

    def ping(self):
        self.client.get(f"{self.url}/health").raise_for_status()


class ServiceBusBus(Bus):  # pragma: no cover - needs Azure
    def __init__(self, namespace: str | None, conn_str: str | None) -> None:
        from azure.servicebus import ServiceBusClient

        if conn_str:
            self.client = ServiceBusClient.from_connection_string(conn_str)
        else:
            from azure.identity import DefaultAzureCredential

            fqdn = namespace if namespace and "." in namespace else f"{namespace}.servicebus.windows.net"
            self.client = ServiceBusClient(fqdn, credential=DefaultAzureCredential())
        self.senders: dict[str, object] = {}
        self.receivers: dict[tuple[str, str], object] = {}
        self.lock = threading.Lock()

    def publish(self, topic, message_id, body, props):
        from azure.servicebus import ServiceBusMessage

        with self.lock:
            if topic not in self.senders:
                self.senders[topic] = self.client.get_topic_sender(topic)
            sender = self.senders[topic]
        sender.send_messages(ServiceBusMessage(body, message_id=message_id, application_properties=props,
                                               content_type="application/json"))

    def _receiver(self, topic, sub):
        key = (topic, sub)
        if key not in self.receivers:
            self.receivers[key] = self.client.get_subscription_receiver(topic, sub, max_wait_time=5)
        return self.receivers[key]

    def receive(self, topic, sub, max_count=10):
        rec = self._receiver(topic, sub)
        msgs = rec.receive_messages(max_message_count=max_count, max_wait_time=5)
        return [Received(str(m.message_id), str(m), m.delivery_count or 1, m) for m in msgs]

    def complete(self, topic, sub, r):
        self._receiver(topic, sub).complete_message(r.token)

    def abandon(self, topic, sub, r):
        self._receiver(topic, sub).abandon_message(r.token)

    def dead_letter(self, topic, sub, r, reason):
        self._receiver(topic, sub).dead_letter_message(r.token, reason=reason[:200])

    def ping(self):
        pass


_bus: Bus | None = None


def get_bus() -> Bus:
    global _bus
    if _bus is None:
        s = get_settings()
        if s.event_bus == "memory":
            _bus = MemoryBus()
        elif s.event_bus == "servicebus":
            _bus = ServiceBusBus(s.servicebus_namespace, s.servicebus_connection_string)
        else:
            _bus = LocalBrokerBus(s.broker_url)
    return _bus


def set_bus(bus: Bus) -> None:
    global _bus
    _bus = bus


# --------------------------------------------------------------------------- outbox relay
def relay_once(db: Database, limit: int = 50) -> int:
    bus = get_bus()
    sent = 0
    with db.session() as s:
        rows = s.scalars(select(Outbox).where(Outbox.status == "pending").order_by(Outbox.created_at).limit(limit)).all()
        for row in rows:
            env = json.loads(row.payload)
            ctx = context_from_traceparent(env.get("traceparent"))
            try:
                with span("event.publish", context=ctx, event_type=row.event_type, event_id=row.event_id,
                          topic=row.topic):
                    bus.publish(row.topic, row.event_id, row.payload, {"event_type": row.event_type})
                row.status, row.sent_at = "sent", utcnow()
                M.add("sh.events.published", event_type=row.event_type, service=get_settings().service_name)
                sent += 1
            except Exception:
                row.attempts += 1
                log.warning("event.publish_failed", extra={"event_type": row.event_type, "event_id": row.event_id,
                                                           "error_code": "EVENT_PUBLISH_FAILED"})
                break  # keep ordering; retry on next tick
    return sent


def start_relay(db: Database, interval: float = 1.0) -> threading.Thread:
    def _backlog():  # outbox rows not yet published (dashboard 4: outbox backlog)
        with db.session() as s:
            n = s.scalar(select(func.count()).select_from(Outbox).where(Outbox.status == "pending")) or 0
        return [(n, {"service": get_settings().service_name})]

    M.gauge("sh.events.outbox_pending", _backlog)

    def _loop():
        while True:
            try:
                relay_once(db)
            except Exception:
                log.exception("outbox.relay_error", extra={"error_code": "EVENT_PUBLISH_FAILED"})
            time.sleep(interval)

    t = threading.Thread(target=_loop, name="outbox-relay", daemon=True)
    t.start()
    return t


# --------------------------------------------------------------------------- consumers
Handler = Callable[[Session, dict], None]


class Consumer:
    """Subscribes to topics; dispatches by event_type; idempotent; continues the trace."""

    def __init__(self, subscription: str) -> None:
        self.subscription = subscription
        self.handlers: dict[str, Handler] = {}
        self.topics: set[str] = set()

    def on(self, event_type: str):
        def deco(fn: Handler) -> Handler:
            self.handlers[event_type] = fn
            self.topics.add(EVENT_TOPICS[event_type])
            return fn
        return deco

    def validate(self, env: dict) -> str | None:
        if not isinstance(env, dict):
            return "envelope is not an object"
        missing = [f for f in REQUIRED_FIELDS if f not in env]
        if missing:
            return f"missing fields: {','.join(missing)}"
        if not isinstance(env.get("data"), dict):
            return "data must be an object"
        return None

    def dispatch(self, db: Database, env: dict, delivery_count: int = 1) -> str:
        """Process one envelope. Returns 'processed' | 'duplicate' | 'ignored'."""
        handler = self.handlers.get(env["event_type"])
        if handler is None:
            return "ignored"
        set_correlation_id(env.get("correlation_id"))
        ctx = context_from_traceparent(env.get("traceparent"))
        with span("event.consume", context=ctx, event_type=env["event_type"], event_id=env["event_id"],
                  delivery_count=delivery_count, subscription=self.subscription):
            with db.session() as s:
                if s.get(ProcessedEvent, env["event_id"]) is not None:
                    log.info("event.duplicate_ignored", extra={"event_type": env["event_type"], "event_id": env["event_id"]})
                    return "duplicate"
                handler(s, env)
                s.add(ProcessedEvent(event_id=env["event_id"], event_type=env["event_type"]))
        try:
            occurred = datetime.fromisoformat(env["occurred_at"].replace("Z", "+00:00"))
            M.record("sh.events.latency_ms", (datetime.now(timezone.utc) - occurred).total_seconds() * 1000,
                     event_type=env["event_type"])
        except Exception:
            pass
        M.add("sh.events.consumed", event_type=env["event_type"], service=get_settings().service_name)
        log.info("event.consumed", extra={"event_type": env["event_type"], "event_id": env["event_id"],
                                          "patient_ref": env.get("patient_ref")})
        return "processed"

    def poll_once(self, db: Database, topic: str) -> int:
        bus = get_bus()
        msgs = bus.receive(topic, self.subscription)
        for r in msgs:
            try:
                env = json.loads(r.body)
            except Exception:
                env = None
            problem = self.validate(env) if env is not None else "body is not valid JSON"
            if problem:
                M.add("sh.events.dead_lettered", event_type=str((env or {}).get("event_type", "unknown")),
                      service=get_settings().service_name)
                log.error("event.dead_lettered", extra={"error_code": "EVENT_DEAD_LETTER", "reason": problem,
                                                        "topic": topic, "subscription": self.subscription})
                with db.session() as s:
                    s.add(FailedWork(kind="dead_letter", reference=r.message_id, error_code="EVENT_DEAD_LETTER",
                                     payload=json.dumps({"topic": topic, "reason": problem})))
                bus.dead_letter(topic, self.subscription, r, problem)
                continue
            try:
                self.dispatch(db, env, r.delivery_count)
                bus.complete(topic, self.subscription, r)
            except Exception:
                log.exception("event.handler_failed", extra={"event_type": env.get("event_type"),
                                                             "event_id": env.get("event_id"),
                                                             "delivery_count": r.delivery_count})
                bus.abandon(topic, self.subscription, r)  # broker dead-letters after max deliveries
            finally:
                correlation_id_var.set(None)
        return len(msgs)

    def start(self, db: Database, interval: float = 0.5) -> list[threading.Thread]:
        threads = []
        for topic in sorted(self.topics):
            def _loop(topic=topic):
                backoff = interval
                while True:
                    try:
                        n = self.poll_once(db, topic)
                        backoff = interval if n else min(backoff * 1.5, 3.0)
                    except Exception:
                        log.warning("consumer.poll_failed", extra={"topic": topic, "subscription": self.subscription,
                                                                   "error_code": "DEP_UNAVAILABLE"})
                        backoff = 5.0
                    time.sleep(backoff)
            t = threading.Thread(target=_loop, name=f"consumer-{topic}", daemon=True)
            t.start()
            threads.append(t)
        return threads
