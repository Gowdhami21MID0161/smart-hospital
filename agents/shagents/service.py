"""Agent-as-a-service runtime. Runs the agent named by AGENT_NAME (or all agents
under /agents/{name} when AGENT_NAME=all) with an A2A endpoint and agent card.

    uvicorn shagents.service:app      (AGENT_NAME=concierge)"""
from __future__ import annotations

import logging
import os
import uuid

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from shcommon.auth import decode_token
from shcommon.context import set_correlation_id, user_role_var
from shcommon.errors import AppError
from shcommon.logging import setup_logging
from shcommon.telemetry import instrument_app, setup_telemetry

from .agents import AGENTS
from .base import Ctx
from .protocols import a2a_task_result, agent_card

log = logging.getLogger("sh")
AGENT_NAME = os.environ.get("AGENT_NAME", "all")
SERVICE = f"agent-{AGENT_NAME.replace('_', '-')}" if AGENT_NAME != "all" else "agents"
os.environ.setdefault("SERVICE_NAME", SERVICE)
setup_logging(SERVICE)
setup_telemetry(SERVICE)
PUBLIC_URL = os.environ.get("AGENT_PUBLIC_URL", "http://127.0.0.1:8110")


def build_router(name: str, prefix: str = "") -> APIRouter:
    agent = AGENTS[name]
    r = APIRouter(prefix=prefix, tags=[name])

    @r.get("/.well-known/agent.json")
    def card():
        return agent_card(name, f"{agent.description} Autonomy: {agent.autonomy}.", f"{PUBLIC_URL}{prefix}",
                          [{"id": k, "name": k, "description": v, "tags": [name]} for k, v in agent.skills.items()])

    @r.post("/a2a")
    async def a2a(request: Request):
        msg = await request.json()
        mid = msg.get("id")
        set_correlation_id(request.headers.get("x-correlation-id"))
        if msg.get("method") != "message/send":
            return JSONResponse({"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found"}})
        auth = request.headers.get("authorization", "")
        try:
            p = await run_in_threadpool(decode_token, auth.split(" ", 1)[1]) if auth.lower().startswith("bearer ") else None
        except AppError:
            p = None
        if p is None:
            return JSONResponse({"jsonrpc": "2.0", "id": mid, "error": {"code": -32001, "message": "Unauthorized"}})
        user_role_var.set(p.role)
        ctx = Ctx(token=p.token, role=p.role, sub=p.sub, patient_id=p.patient_id, staff_id=p.staff_id)
        parts = msg["params"]["message"]["parts"]
        data = next((pt["data"] for pt in parts if pt.get("kind") == "data"), None) or {
            "message": " ".join(pt.get("text", "") for pt in parts)}
        skill = data.pop("skill", next(iter(agent.skills)))
        task_id = uuid.uuid4().hex[:12]
        try:
            out = await run_in_threadpool(agent.run, skill, data, ctx)
        except Exception as exc:
            return JSONResponse({"jsonrpc": "2.0", "id": mid,
                                 "result": a2a_task_result(task_id, {"error": type(exc).__name__}, "failed")})
        state = "failed" if out.get("failed") else "completed"
        return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": a2a_task_result(task_id, out, state)})

    return r


app = FastAPI(title=f"Smart Hospital {SERVICE}", version="1.0")
instrument_app(app)


@app.get("/health")
def health():
    return {"status": "ok", "agent": AGENT_NAME}


@app.get("/ready")
def ready():
    return {"status": "ready"}


if AGENT_NAME == "all":
    for n in AGENTS:
        app.include_router(build_router(n, f"/agents/{n}"))
else:
    app.include_router(build_router(AGENT_NAME))
