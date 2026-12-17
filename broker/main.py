"""Local event broker: a small Azure Service Bus emulator for development.

Topics fan out to subscriptions; receive uses peek-lock with a lock token;
abandon increments the delivery count; after max_delivery_count the message is
moved to the subscription's dead-letter queue. Duplicate detection on message_id.
In Azure the services switch to real Service Bus with EVENT_BUS=servicebus."""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Body, FastAPI, HTTPException

TOPOLOGY = Path(os.environ.get("TOPOLOGY_FILE", Path(__file__).resolve().parent.parent / "events" / "topology.json"))


@dataclass
class Msg:
    message_id: str
    body: str
    properties: dict
    enqueued_at: float = field(default_factory=time.time)
    delivery_count: int = 0
    lock_token: str | None = None
    locked_until: float = 0.0
    dead_letter_reason: str | None = None


@dataclass
class Sub:
    active: deque = field(default_factory=deque)
    locked: dict = field(default_factory=dict)  # token -> Msg
    dead: list = field(default_factory=list)


class Broker:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.topics: dict[str, dict[str, Sub]] = {}
        self.seen: dict[str, deque] = {}
        self.max_delivery = 5
        self.stats = {"published": 0, "completed": 0, "dead_lettered": 0, "duplicates": 0}
        if TOPOLOGY.exists():
            topo = json.loads(TOPOLOGY.read_text())
            self.max_delivery = topo.get("max_delivery_count", 5)
            for t, subs in topo["topics"].items():
                self.topics[t] = {s: Sub() for s in subs}

    def _sub(self, topic: str, sub: str) -> Sub:
        if topic not in self.topics or sub not in self.topics[topic]:
            raise HTTPException(404, "unknown topic or subscription")
        return self.topics[topic][sub]

    def _expire_locks(self, s: Sub) -> None:
        now = time.time()
        for tok, m in list(s.locked.items()):
            if m.locked_until < now:
                del s.locked[tok]
                self._requeue(s, m, "lock expired")

    def _requeue(self, s: Sub, m: Msg, reason: str) -> None:
        if m.delivery_count >= self.max_delivery:
            m.dead_letter_reason = f"MaxDeliveryCountExceeded: {reason}"
            s.dead.append(m)
            self.stats["dead_lettered"] += 1
        else:
            s.active.appendleft(m)


broker = Broker()
app = FastAPI(title="local-event-broker", version="1.0",
              description="Service Bus emulator: topics, subscriptions, peek-lock, dead-letter queues")


@app.get("/health")
def health():
    return {"status": "ok"}


@app.get("/ready")
def ready():
    return {"status": "ready"}


@app.put("/topics/{topic}/subscriptions/{sub}")
def create_subscription(topic: str, sub: str):
    with broker.lock:
        broker.topics.setdefault(topic, {}).setdefault(sub, Sub())
    return {"topic": topic, "subscription": sub}


@app.post("/topics/{topic}/messages")
def publish(topic: str, payload: dict = Body(...)):
    with broker.lock:
        if topic not in broker.topics:
            raise HTTPException(404, "unknown topic")
        mid = payload.get("message_id") or uuid.uuid4().hex
        seen = broker.seen.setdefault(topic, deque(maxlen=10000))
        if mid in seen:  # duplicate detection window
            broker.stats["duplicates"] += 1
            return {"message_id": mid, "duplicate": True}
        seen.append(mid)
        for s in broker.topics[topic].values():
            s.active.append(Msg(mid, payload.get("body", ""), payload.get("properties", {})))
        broker.stats["published"] += 1
    return {"message_id": mid}


@app.post("/topics/{topic}/subscriptions/{sub}/receive")
def receive(topic: str, sub: str, max: int = 10, lock_seconds: int = 30):
    out = []
    with broker.lock:
        s = broker._sub(topic, sub)
        broker._expire_locks(s)
        while s.active and len(out) < max:
            m = s.active.popleft()
            m.delivery_count += 1
            m.lock_token = uuid.uuid4().hex
            m.locked_until = time.time() + lock_seconds
            s.locked[m.lock_token] = m
            out.append({"message_id": m.message_id, "body": m.body, "properties": m.properties,
                        "delivery_count": m.delivery_count, "lock_token": m.lock_token,
                        "enqueued_at": m.enqueued_at})
    return out


def _take(topic: str, sub: str, token: str) -> tuple[Sub, Msg]:
    s = broker._sub(topic, sub)
    m = s.locked.pop(token, None)
    if m is None:
        raise HTTPException(410, "lock lost")
    return s, m


@app.post("/topics/{topic}/subscriptions/{sub}/complete/{token}")
def complete(topic: str, sub: str, token: str):
    with broker.lock:
        _take(topic, sub, token)
        broker.stats["completed"] += 1
    return {"ok": True}


@app.post("/topics/{topic}/subscriptions/{sub}/abandon/{token}")
def abandon(topic: str, sub: str, token: str):
    with broker.lock:
        s, m = _take(topic, sub, token)
        broker._requeue(s, m, "abandoned")
    return {"ok": True}


@app.post("/topics/{topic}/subscriptions/{sub}/deadletter/{token}")
def deadletter(topic: str, sub: str, token: str, payload: dict | None = Body(None)):
    with broker.lock:
        s, m = _take(topic, sub, token)
        m.dead_letter_reason = (payload or {}).get("reason", "dead-lettered by consumer")
        s.dead.append(m)
        broker.stats["dead_lettered"] += 1
    return {"ok": True}


@app.get("/topics/{topic}/subscriptions/{sub}/deadletter")
def list_deadletter(topic: str, sub: str):
    with broker.lock:
        s = broker._sub(topic, sub)
        return [{"message_id": m.message_id, "reason": m.dead_letter_reason, "delivery_count": m.delivery_count,
                 "age_s": round(time.time() - m.enqueued_at, 1)} for m in s.dead]


@app.post("/topics/{topic}/subscriptions/{sub}/deadletter/replay")
def replay(topic: str, sub: str):
    """Runbook: after fixing the consumer, replay dead-lettered messages."""
    with broker.lock:
        s = broker._sub(topic, sub)
        n = len(s.dead)
        for m in s.dead:
            m.delivery_count, m.dead_letter_reason = 0, None
            s.active.append(m)
        s.dead.clear()
    return {"replayed": n}


@app.delete("/topics/{topic}/subscriptions/{sub}/deadletter")
def purge(topic: str, sub: str):
    with broker.lock:
        s = broker._sub(topic, sub)
        n = len(s.dead)
        s.dead.clear()
    return {"purged": n}


@app.get("/stats")
def stats():
    now = time.time()
    out = {"totals": broker.stats, "subscriptions": []}
    with broker.lock:
        for t, subs in broker.topics.items():
            for name, s in subs.items():
                broker._expire_locks(s)
                ages = [now - m.enqueued_at for m in list(s.active) + list(s.locked.values())]
                out["subscriptions"].append({
                    "topic": t, "subscription": name, "active": len(s.active), "locked": len(s.locked),
                    "dead_letter": len(s.dead), "oldest_age_s": round(max(ages), 1) if ages else 0.0,
                    "oldest_dead_letter_age_s": round(max(now - m.enqueued_at for m in s.dead), 1) if s.dead else 0.0})
    return out
