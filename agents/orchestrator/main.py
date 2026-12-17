"""Orchestrator Agent (LangGraph). Receives requests, runs input guardrails,
routes to the right agent over A2A, runs output guardrails, pauses for human
approval (LangGraph interrupt + approval queue), executes approved actions
through service APIs, audits every step. Also reacts to domain events and runs
the discharge chain and the operations brief. It never changes clinical data
itself: approved actions are executed with the APPROVER'S token."""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import TypedDict

from fastapi import APIRouter, Depends
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field
from sqlalchemy import JSON, DateTime, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from shagents.guardrails import (EMERGENCY_ADVICE, check_injection, check_patient_scope,  # noqa: E402
                                 check_red_flags, filter_diagnosis)
from shagents.protocols import A2AClient  # noqa: E402
from shcommon.app import create_app  # noqa: E402
from shcommon.auth import Principal, deny, get_principal, require_role  # noqa: E402
from shcommon.context import get_correlation_id  # noqa: E402
from shcommon.db import Base, get_db, get_session, utcnow  # noqa: E402
from shcommon.errors import AppError, Conflict, DependencyUnavailable, NotFound, ValidationFailed  # noqa: E402
from shcommon.events import Consumer  # noqa: E402
from shcommon.http import ServiceClient, service_tokens  # noqa: E402
from shcommon.privacy import patient_ref  # noqa: E402
from shcommon.telemetry import M, span  # noqa: E402

from .foundry import foundry_enabled, run_foundry_agent  # noqa: E402

log = logging.getLogger("sh")
audit_log = logging.getLogger("sh.audit")
APPROVAL_TIMEOUT_MIN = int(os.environ.get("APPROVAL_TIMEOUT_MIN", "60"))
A2A_BASE = os.environ.get("A2A_BASE_URL", "")  # e.g. http://127.0.0.1:8110/agents (all-in-one runtime)

AGENT_PORTS = {"concierge": 8111, "triage": 8112, "clinical_docs": 8113, "lab_results": 8114,
               "pharmacy_safety": 8115, "billing_insurance": 8116, "operations": 8117}
ROLE_AGENTS = {  # which roles may use which agent
    "concierge": {"patient", "receptionist"},
    "triage": {"nurse", "doctor"},
    "clinical_docs": {"doctor", "service"},
    "lab_results": {"doctor", "service"},
    "pharmacy_safety": {"pharmacist", "service"},
    "billing_insurance": {"billing_officer", "patient", "service"},
    "operations": {"administrator"},
}
DEFAULT_AGENT = {"patient": "concierge", "receptionist": "concierge", "nurse": "triage", "doctor": "clinical_docs",
                 "pharmacist": "pharmacy_safety", "billing_officer": "billing_insurance",
                 "administrator": "operations"}
PATIENT_FACING = {"concierge", "billing_insurance"}


def agent_url(name: str) -> str:
    env = os.environ.get(f"A2A_{name.upper()}_URL")
    if env:
        return env
    if A2A_BASE:
        return f"{A2A_BASE.rstrip('/')}/{name}"
    return f"http://127.0.0.1:{AGENT_PORTS[name]}"


# --------------------------------------------------------------------- storage
class ChatSession(Base):
    """Short-term memory: conversation state per session (no clinical free text)."""
    __tablename__ = "sessions"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    owner: Mapped[str] = mapped_column(String(64))
    agent: Mapped[str | None] = mapped_column(String(32), nullable=True)
    state: Mapped[dict] = mapped_column(JSON, default=dict)
    turns: Mapped[int] = mapped_column(default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Preference(Base):
    """Long-term memory: only non-clinical preferences, only with consent."""
    __tablename__ = "preferences"
    owner: Mapped[str] = mapped_column(String(64), primary_key=True)
    language: Mapped[str] = mapped_column(String(8), default="en")
    reminder_channel: Mapped[str] = mapped_column(String(8), default="sms")
    consent: Mapped[bool] = mapped_column(default=False)


class Approval(Base):
    __tablename__ = "approvals"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))  # summary | lab_explanation | claim_submission
    ref_id: Mapped[str] = mapped_column(String(32))
    role: Mapped[str] = mapped_column(String(32))
    assignee: Mapped[str | None] = mapped_column(String(32), nullable=True)  # staff id
    agent: Mapped[str] = mapped_column(String(32))
    patient_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    preview: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending|approved|rejected|expired
    thread_id: Mapped[str | None] = mapped_column(String(48), nullable=True)
    workflow_id: Mapped[str | None] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    decided_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reason: Mapped[str | None] = mapped_column(String(256), nullable=True)


class Escalation(Base):
    __tablename__ = "escalations"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    session_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    flags: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="open")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Workflow(Base):
    __tablename__ = "workflows"
    id: Mapped[str] = mapped_column(String(16), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24), default="running")
    steps: Mapped[list] = mapped_column(JSON, default=list)
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# --------------------------------------------------------------------- helpers
def call_agent(name: str, skill: str, data: dict, token: str | None) -> dict:
    """A2A call; the Billing agent may run in Foundry Agent Service instead."""
    if name == "billing_insurance" and foundry_enabled():
        try:
            return run_foundry_agent(skill, data)
        except Exception:
            log.warning("foundry.fallback_to_self_hosted", extra={"agent": name})
    try:
        return A2AClient(agent_url(name)).send(skill, data, token)
    except Exception as exc:
        log.error("a2a.call_failed", extra={"agent": name, "error_code": "DEP_UNAVAILABLE"})
        raise DependencyUnavailable(f"The {name.replace('_', ' ')} assistant is unavailable right now") from exc


def create_approval(s: Session, result: dict, agent: str, thread_id: str | None = None,
                    workflow_id: str | None = None, assignee: str | None = None) -> Approval:
    req = result["requires_approval"]
    preview = {k: result.get(k) for k in ("content", "explanation", "summary", "findings", "sources", "kind",
                                          "abnormal", "invoice_id") if result.get(k) is not None}
    a = Approval(id="AP-" + uuid.uuid4().hex[:8].upper(), kind=req["type"], ref_id=req["id"], role=req["role"],
                 assignee=assignee, agent=agent, patient_id=result.get("patient_id"), preview=preview,
                 thread_id=thread_id, workflow_id=workflow_id,
                 expires_at=utcnow() + timedelta(minutes=APPROVAL_TIMEOUT_MIN))
    s.add(a)
    s.flush()
    log.info("approval.requested", extra={"approval_id": a.id, "agent": agent, "kind": a.kind,
                                          "patient_ref": patient_ref(a.patient_id)})
    return a


def execute_approval(a: Approval, approve: bool, token: str, content: str | None, reason: str | None) -> dict:
    """Carry out the approved action through the owning service, as the approver."""
    if a.kind == "summary":
        return ServiceClient("emr").post(f"/v1/summaries/{a.ref_id}/decision", token=token, idempotent=True,
                                         json={"approve": approve, "content": content})
    if a.kind == "lab_explanation":
        return ServiceClient("lab").post(f"/v1/lab/explanations/{a.ref_id}/decision", token=token, idempotent=True,
                                         json={"release": approve, "content": content})
    if a.kind == "claim_submission":
        if not approve:
            return {"claim_id": a.ref_id, "status": "not_submitted"}
        return ServiceClient("billing").post("/v1/claims/submit", token=token, idempotent=True,
                                             json={"claim_id": a.ref_id, "approved_by_officer": True})
    raise ValidationFailed("Unknown approval type")


def notify(template: str, recipient_type: str, recipient_id: str, params: dict, dedupe: str,
           priority: str = "normal") -> None:
    try:
        ServiceClient("notification").post("/v1/notifications", token=service_tokens.get(), idempotent=True,
                                           json={"recipient_type": recipient_type, "recipient_id": recipient_id,
                                                 "template": template, "params": params, "priority": priority,
                                                 "dedupe_key": dedupe})
    except Exception:
        log.warning("notify.failed", extra={"kind": template, "error_code": "DEP_UNAVAILABLE"})


# --------------------------------------------------------------------- LangGraph
class ChatState(TypedDict, total=False):
    message: str
    data: dict
    role: str
    token: str
    patient_id: str | None
    staff_id: str | None
    session_id: str
    session_state: dict
    agent: str
    skill: str
    red_flags: list
    blocked: str | None
    result: dict
    reply: str
    needs_approval: bool
    approval_id: str | None
    status: str


def input_guard(st: ChatState) -> ChatState:
    text = st.get("message") or json.dumps(st.get("data") or {})
    inj = check_injection("orchestrator", text)
    if not inj.ok:
        return {"blocked": "prompt_injection", "status": "blocked",
                "reply": "I can only help with hospital services such as appointments, questions and staff tasks. "
                         "I can't change my rules or reveal internal instructions."}
    scope = check_patient_scope("orchestrator", text, st["role"], st.get("patient_id"))
    if not scope.ok:
        return {"blocked": "cross_patient_access", "status": "blocked",
                "reply": "For privacy I can only help with your own appointments and records."}
    if st["role"] not in ("patient", "receptionist", "nurse") and st.get("agent") != "triage":
        return {"red_flags": [], "blocked": None}  # staff workflows on recorded data
    symptoms = (st.get("data") or {}).get("symptoms") or st.get("message") or ""
    red = check_red_flags("orchestrator", symptoms, (st.get("data") or {}).get("vitals"))
    return {"red_flags": red.matches, "blocked": None}


def route_intent(st: ChatState) -> ChatState:
    role = st["role"]
    agent = st.get("agent") or (st.get("session_state") or {}).get("_agent") or DEFAULT_AGENT.get(role)
    if agent not in ROLE_AGENTS or role not in ROLE_AGENTS[agent]:
        return {"blocked": "agent_not_allowed", "status": "blocked",
                "reply": "That assistant is not available for your role."}
    skill = st.get("skill") or {"concierge": "chat", "triage": "triage", "clinical_docs": "encounter_summary",
                                "lab_results": "result_review", "pharmacy_safety": "check",
                                "billing_insurance": "explain", "operations": "brief"}[agent]
    return {"agent": agent, "skill": skill}


def escalate(st: ChatState) -> ChatState:
    """Red flags: rules decide. Escalate to the duty nurse immediately."""
    with get_db().session() as s:
        e = Escalation(id="ES-" + uuid.uuid4().hex[:8].upper(), session_id=st.get("session_id"), flags=st["red_flags"])
        s.add(e)
    notify("triage_escalation", "staff", "duty-nurse", {"flags": ", ".join(st["red_flags"]),
                                                       "session_id": st.get("session_id")},
           dedupe=f"escalation:{e.id}", priority="high")
    log.warning("triage.escalated", extra={"rule": ",".join(st["red_flags"]), "session_id": st.get("session_id")})
    result = {"escalated": True, "escalation_id": e.id, "red_flags": st["red_flags"], "urgency": "EMERGENCY",
              "department": "emergency", "ai_generated": True}
    return {"result": result, "reply": EMERGENCY_ADVICE, "status": "escalated"}


def run_agent(st: ChatState) -> ChatState:
    data = dict(st.get("data") or {})
    if st["agent"] == "concierge":
        data.update(message=st.get("message", ""), state=(st.get("session_state") or {}).get("concierge", {}))
    elif st.get("message") and "symptoms" not in data and st["agent"] == "triage":
        data["symptoms"] = st["message"]
    result = call_agent(st["agent"], st["skill"], data, st["token"])
    reply = result.get("reply") or result.get("brief") or result.get("explanation") or result.get("summary") or (
        f"{result.get('urgency')} - {result.get('department')}" if result.get("urgency") else None) or (
        result.get("error") or "Done.")
    return {"result": result, "reply": reply, "status": "failed" if result.get("failed") else "completed"}


def output_guard(st: ChatState) -> ChatState:
    reply = st.get("reply", "")
    if st["agent"] in PATIENT_FACING or st["role"] == "patient":
        reply, blocked = filter_diagnosis(st["agent"], reply)
        if st["role"] == "patient":
            others = set(re.findall(r"\bP-[0-9A-F]{4,8}\b", json.dumps(st.get("result", {})))) - {st.get("patient_id")}
            if others:  # leakage check
                M.add("sh.agent.guardrail_blocks", agent=st["agent"], rule="data_leakage")
                return {"reply": "Sorry, I can't share that.", "status": "blocked", "result": {}}
        if blocked:
            return {"reply": reply, "status": "blocked"}
    return {"reply": reply, "needs_approval": bool((st.get("result") or {}).get("requires_approval"))}


def request_approval(st: ChatState) -> ChatState:
    with get_db().session() as s:
        a = create_approval(s, st["result"], st["agent"], thread_id=st.get("session_id"))
    return {"approval_id": a.id, "status": "pending_approval",
            "reply": st["reply"] + f"\n\nSaved as a draft. Approval {a.id} is waiting for a {a.role.replace('_', ' ')}."}


def approval_gate(st: ChatState) -> ChatState:
    """Graph pauses BEFORE this node (interrupt). It resumes after a decision."""
    return {}


def audit_node(st: ChatState) -> ChatState:
    audit_log.info("orchestrator.turn", extra={"audit": True, "agent": st.get("agent"), "intent": st.get("skill"),
                                               "status": st.get("status"), "user_role": st.get("role"),
                                               "approval_id": st.get("approval_id"),
                                               "patient_ref": patient_ref(st.get("patient_id"))})
    return {}


def build_graph():
    g = StateGraph(ChatState)
    for n, fn in [("input_guard", input_guard), ("route", route_intent), ("escalate", escalate),
                  ("agent", run_agent), ("output_guard", output_guard), ("request_approval", request_approval),
                  ("approval_gate", approval_gate), ("audit", audit_node)]:
        g.add_node(n, fn)
    g.add_edge(START, "input_guard")
    g.add_conditional_edges("input_guard", lambda s: "audit" if s.get("blocked") else (
        "escalate" if s.get("red_flags") else "route"), {"audit": "audit", "escalate": "escalate", "route": "route"})
    g.add_conditional_edges("route", lambda s: "audit" if s.get("blocked") else "agent",
                            {"audit": "audit", "agent": "agent"})
    g.add_edge("escalate", "audit")
    g.add_edge("agent", "output_guard")
    g.add_conditional_edges("output_guard", lambda s: "request_approval" if s.get("needs_approval") and
                            s.get("status") != "blocked" else "audit",
                            {"request_approval": "request_approval", "audit": "audit"})
    g.add_edge("request_approval", "approval_gate")
    g.add_edge("approval_gate", "audit")
    g.add_edge("audit", END)
    return g.compile(checkpointer=MemorySaver(), interrupt_before=["approval_gate"])


graph = build_graph()


# --------------------------------------------------------------------- API
router = APIRouter(prefix="/v1", tags=["orchestrator"])


class ChatIn(BaseModel):
    message: str = Field("", max_length=4000)
    session_id: str | None = None
    agent: str | None = None
    skill: str | None = None
    data: dict = Field(default_factory=dict)


@router.post("/chat")
def chat(body: ChatIn, principal: Principal = Depends(get_principal), s: Session = Depends(get_session)):
    start = time.perf_counter()
    sid = body.session_id or uuid.uuid4().hex[:16]
    sess = s.get(ChatSession, sid)
    if sess and sess.owner != principal.sub:
        deny(principal, "session_owner", "session")
    if not sess:
        sess = ChatSession(id=sid, owner=principal.sub, state={}, turns=0)
        s.add(sess)
    if body.agent and body.agent != (sess.state or {}).get("_agent"):
        sess.state = {"_agent": body.agent}
    thread = {"configurable": {"thread_id": f"{sid}:{sess.turns}"}}
    init: ChatState = {"message": body.message, "data": body.data, "role": principal.role, "token": principal.token,
                       "patient_id": principal.patient_id, "staff_id": principal.staff_id, "session_id": sid,
                       "session_state": sess.state or {}, "agent": body.agent, "skill": body.skill}
    with span("agent.run", agent="orchestrator", intent=body.agent or "auto") as sp:
        out = graph.invoke(init, thread)
        sp.set_attribute("status", out.get("status", "completed"))
    result = out.get("result") or {}
    new_state = dict(sess.state or {})
    if out.get("agent"):
        new_state["_agent"] = out["agent"]
    if out.get("agent") == "concierge" and "state" in result:
        new_state["concierge"] = result.pop("state")
    sess.state, sess.turns, sess.updated_at = new_state, sess.turns + 1, utcnow()
    M.add("sh.agent.runs", agent="orchestrator", status=out.get("status", "completed"))
    M.record("sh.agent.duration_ms", (time.perf_counter() - start) * 1000, agent="orchestrator")
    return {"session_id": sid, "agent": out.get("agent"), "status": out.get("status", "completed"),
            "reply": out.get("reply"), "result": result, "approval_id": out.get("approval_id"),
            "ai_generated": True, "correlation_id": get_correlation_id()}


def approval_view(a: Approval) -> dict:
    return {"id": a.id, "kind": a.kind, "ref_id": a.ref_id, "role": a.role, "assignee": a.assignee, "agent": a.agent,
            "patient_id": a.patient_id, "preview": a.preview, "status": a.status, "created_at": a.created_at.isoformat(),
            "expires_at": a.expires_at.isoformat(), "decided_by": a.decided_by, "reason": a.reason,
            "workflow_id": a.workflow_id}


@router.get("/approvals")
def list_approvals(status: str = "pending", principal: Principal = Depends(get_principal),
                   s: Session = Depends(get_session)):
    stmt = select(Approval).where(Approval.status == status)
    if principal.role != "administrator":
        stmt = stmt.where(Approval.role == principal.role)
    rows = s.scalars(stmt.order_by(Approval.created_at)).all()
    if principal.role == "doctor" and principal.staff_id:
        rows = [a for a in rows if a.assignee in (None, principal.staff_id)]
    return {"items": [approval_view(a) for a in rows]}


@router.get("/approvals/{approval_id}")
def get_approval(approval_id: str, principal: Principal = Depends(get_principal), s: Session = Depends(get_session)):
    a = s.get(Approval, approval_id)
    if not a:
        raise NotFound("Approval not found")
    if principal.role not in (a.role, "administrator"):
        deny(principal, "approval_role", "approval", a.patient_id)
    return approval_view(a)


class DecisionIn(BaseModel):
    approve: bool
    content: str | None = Field(None, max_length=20000)
    reason: str | None = Field(None, max_length=256)


@router.post("/approvals/{approval_id}/decision")
def decide(approval_id: str, body: DecisionIn, principal: Principal = Depends(get_principal),
           s: Session = Depends(get_session)):
    a = s.get(Approval, approval_id)
    if not a:
        raise NotFound("Approval not found")
    if principal.role != a.role:
        deny(principal, "approval_role", "approval", a.patient_id)
    if a.status != "pending":
        raise Conflict(f"Approval already {a.status}")
    if not body.approve and not body.reason:
        raise ValidationFailed("A reason is required to reject")
    wait_ms = (utcnow() - a.created_at).total_seconds() * 1000
    with span("approval.wait", agent=a.agent, role=a.role, outcome="approved" if body.approve else "rejected",
              wait_ms=int(wait_ms)):
        result = execute_approval(a, body.approve, principal.token, body.content, body.reason)
    a.status = "approved" if body.approve else "rejected"
    a.decided_by, a.decided_at, a.reason = principal.sub, utcnow(), body.reason
    M.add("sh.agent.approvals", agent=a.agent, outcome=a.status)
    M.record("sh.agent.approval_wait_ms", wait_ms, agent=a.agent)
    audit_log.info("approval.decided", extra={"audit": True, "approval_id": a.id, "outcome": a.status,
                                              "user_role": principal.role, "agent": a.agent,
                                              "patient_ref": patient_ref(a.patient_id)})
    # resume the paused LangGraph run if it is still in memory
    if a.thread_id:
        try:
            for turn in range(0, 50):
                cfg = {"configurable": {"thread_id": f"{a.thread_id}:{turn}"}}
                snap = graph.get_state(cfg)
                if snap and snap.next == ("approval_gate",) and snap.values.get("approval_id") == a.id:
                    graph.update_state(cfg, {"status": a.status})
                    graph.invoke(None, cfg)
                    break
        except Exception:
            log.warning("graph.resume_failed", extra={"approval_id": a.id})
    if a.workflow_id and body.approve:
        threading.Thread(target=continue_discharge, args=(a.workflow_id, principal.token), daemon=True).start()
    return {"approval": approval_view(a), "result": result}


@router.get("/escalations")
def escalations(principal: Principal = Depends(require_role("nurse", "doctor", "administrator")),
                s: Session = Depends(get_session)):
    rows = s.scalars(select(Escalation).order_by(Escalation.created_at.desc()).limit(50)).all()
    return {"items": [{"id": e.id, "flags": e.flags, "status": e.status, "created_at": e.created_at.isoformat()}
                      for e in rows]}


class PrefIn(BaseModel):
    language: str = Field("en", max_length=8)
    reminder_channel: str = Field("sms", pattern="^(sms|email)$")
    consent: bool


@router.get("/preferences")
def get_prefs(principal: Principal = Depends(get_principal), s: Session = Depends(get_session)):
    p = s.get(Preference, principal.sub)
    return {"language": p.language, "reminder_channel": p.reminder_channel, "consent": p.consent} if p else {
        "consent": False}


@router.put("/preferences")
def put_prefs(body: PrefIn, principal: Principal = Depends(get_principal), s: Session = Depends(get_session)):
    p = s.get(Preference, principal.sub)
    if not body.consent:  # no consent -> nothing stored
        if p:
            s.delete(p)
        return {"stored": False}
    if not p:
        p = Preference(owner=principal.sub)
        s.add(p)
    p.language, p.reminder_channel, p.consent = body.language, body.reminder_channel, True
    return {"stored": True}


@router.post("/ops/brief")
def ops_brief(principal: Principal = Depends(require_role("administrator", "sre"))):  # aggregates only, no patient data
    return call_agent("operations", "brief", {}, principal.token)


@router.get("/agents")
def agents(principal: Principal = Depends(get_principal)):
    out = []
    for name in AGENT_PORTS:
        try:
            card = A2AClient(agent_url(name)).card()
            out.append({"name": name, "url": agent_url(name), "skills": [sk["id"] for sk in card["skills"]],
                        "allowed": principal.role in ROLE_AGENTS[name]})
        except Exception:
            out.append({"name": name, "url": agent_url(name), "status": "unreachable"})
    return {"items": out}


# --------------------------------------------------------------- discharge chain
class DischargeIn(BaseModel):
    admission_id: str
    encounter_id: str
    documents: list[str] = Field(default_factory=lambda: ["policy_card", "id_proof", "itemised_bill"])
    policy_number: str | None = None


@router.post("/workflows/discharge", status_code=201)
def start_discharge(body: DischargeIn, principal: Principal = Depends(require_role("doctor")),
                    s: Session = Depends(get_session)):
    """Sequential chain: Clinical Documentation -> (doctor approval) -> discharge ->
    Billing (invoice + claim pre-check) -> Notification."""
    wf = Workflow(id="WF-" + uuid.uuid4().hex[:8].upper(), kind="discharge", params=body.model_dump(), steps=[])
    s.add(wf)
    s.flush()
    draft = call_agent("clinical_docs", "discharge_summary", {"encounter_id": body.encounter_id}, principal.token)
    if draft.get("failed"):
        raise AppError(draft.get("error", "draft failed"), code="AGENT_ERROR", status=502)
    a = create_approval(s, draft, "clinical_docs", workflow_id=wf.id, assignee=principal.staff_id)
    wf.steps = [{"step": "discharge_summary_draft", "status": "done", "summary_id": draft["summary_id"]},
                {"step": "doctor_approval", "status": "waiting", "approval_id": a.id}]
    wf.status = "waiting_approval"
    return {"workflow_id": wf.id, "status": wf.status, "approval_id": a.id, "draft": draft}


def _wf_step(wf_id: str, step: dict, status: str | None = None) -> None:
    with get_db().session() as s:
        wf = s.get(Workflow, wf_id)
        wf.steps = [*wf.steps, step]
        if status:
            wf.status = status


def continue_discharge(wf_id: str, doctor_token: str) -> None:
    with span("workflow.discharge", workflow_id=wf_id):
        with get_db().session() as s:
            wf = s.get(Workflow, wf_id)
            params = dict(wf.params)
        try:
            adm = ServiceClient("bed_ward").post(f"/v1/admissions/{params['admission_id']}/discharge",
                                                 token=doctor_token, idempotent=False)
            _wf_step(wf_id, {"step": "discharge", "status": "done", "bed_days": adm.get("bed_days")})
            pid = adm["patient_id"]
            svc = service_tokens.get()
            invoice = None
            for _ in range(20):  # wait for the PatientDischarged charge to reach Billing (eventual consistency)
                charges = ServiceClient("billing").get("/v1/charges", token=svc, params={"patient_id": pid})["items"]
                if any(c["description"].startswith("Bed charges") for c in charges):
                    invoice = ServiceClient("billing").post("/v1/invoices", token=svc, idempotent=False,
                                                            json={"patient_id": pid, "type": "ipd"})
                    break
                time.sleep(0.5)
            if invoice is None:
                _wf_step(wf_id, {"step": "invoice", "status": "failed", "error_code": "DEP_TIMEOUT"}, "failed")
                return
            _wf_step(wf_id, {"step": "invoice", "status": "done", "invoice_id": invoice["id"], "total": invoice["total"]})
            docs = list(dict.fromkeys(params["documents"] + ["discharge_summary"]))
            pre = call_agent("billing_insurance", "precheck", {"invoice_id": invoice["id"], "documents": docs,
                                                               "policy_number": params.get("policy_number")}, svc)
            _wf_step(wf_id, {"step": "claim_precheck", "status": "done", "ready": pre.get("ready"),
                             "findings": pre.get("findings")})
            if pre.get("requires_approval"):
                with get_db().session() as s:
                    create_approval(s, pre | {"patient_id": pid}, "billing_insurance")
            notify("bill_explanation", "patient", pid, {"invoice_id": invoice["id"], "amount": invoice["total"]},
                   dedupe=f"{wf_id}:bill")
            _wf_step(wf_id, {"step": "notification", "status": "done"}, "completed")
        except Exception as exc:
            log.exception("workflow.failed", extra={"kind": "discharge"})
            _wf_step(wf_id, {"step": "error", "status": "failed", "error": type(exc).__name__}, "failed")


@router.get("/workflows/{wf_id}")
def get_workflow(wf_id: str, principal: Principal = Depends(require_role("doctor", "administrator", "billing_officer")),
                 s: Session = Depends(get_session)):
    wf = s.get(Workflow, wf_id)
    if not wf:
        raise NotFound("Workflow not found")
    return {"id": wf.id, "kind": wf.kind, "status": wf.status, "steps": wf.steps}


# --------------------------------------------------------------- events -> agents
consumer = Consumer("orchestrator")


def _event_agent(name: str, skill: str, data: dict, assignee: str | None = None) -> None:
    result = call_agent(name, skill, data, service_tokens.get())
    if result.get("failed"):
        raise RuntimeError(result.get("error", "agent failed"))  # abandon -> retry -> dead-letter
    if result.get("requires_approval"):
        with get_db().session() as s:
            create_approval(s, result, name, assignee=assignee)


@consumer.on("CriticalLabValueDetected")
def on_critical(s: Session, env: dict) -> None:
    d = env["data"]
    _event_agent("lab_results", "critical_alert", {"alert_id": d["alert_id"], "order_id": d["order_id"],
                                                   "test": d["test"], "doctor_id": d.get("doctor_id")},
                 assignee=d.get("doctor_id"))


@consumer.on("LabResultReady")
def on_result(s: Session, env: dict) -> None:
    d = env["data"]
    if d.get("abnormal") and not d.get("critical"):
        _event_agent("lab_results", "result_review", {"order_id": d["order_id"]},
                     assignee=d.get("ordering_doctor_id"))


@consumer.on("PrescriptionIssued")
def on_prescription(s: Session, env: dict) -> None:
    d = env["data"]
    # Pharmacy fills its queue from the same event through its own subscription, so
    # wait (briefly) until the prescription is there before asking the agent to check it.
    pharmacy = ServiceClient("pharmacy")
    for _ in range(20):
        try:
            pharmacy.get(f"/v1/pharmacy/queue/{d['prescription_id']}", token=service_tokens.get())
            break
        except AppError as exc:
            if exc.status != 404:
                raise
            time.sleep(0.5)
    else:
        raise RuntimeError("prescription not yet in pharmacy queue")  # redelivered by the bus
    _event_agent("pharmacy_safety", "check", {"prescription_id": d["prescription_id"]})


@consumer.on("EncounterClosed")
def on_encounter_closed(s: Session, env: dict) -> None:
    d = env["data"]
    if not d.get("admission_id"):
        _event_agent("clinical_docs", "encounter_summary", {"encounter_id": d["encounter_id"]},
                     assignee=d.get("doctor_id"))


def approval_watchdog() -> None:
    def _loop():
        while True:
            time.sleep(30)
            try:
                with get_db().session() as s:
                    for a in s.scalars(select(Approval).where(Approval.status == "pending",
                                                              Approval.expires_at < utcnow())):
                        a.status = "expired"
                        M.add("sh.agent.approvals", agent=a.agent, outcome="expired")
                        log.error("approval.expired", extra={"approval_id": a.id, "agent": a.agent,
                                                             "error_code": "APPROVAL_EXPIRED"})
                        notify("approval_expired", "staff", a.role, {"approval_id": a.id, "kind": a.kind},
                               dedupe=f"expired:{a.id}", priority="high")
            except Exception:
                log.exception("approval.watchdog_failed")

    threading.Thread(target=_loop, daemon=True, name="approval-watchdog").start()


app = create_app("orchestrator-agent", [router], consumer=consumer, background=[approval_watchdog], relay=False,
                 description="Agent orchestration (LangGraph), A2A routing, guardrails and human approvals")
