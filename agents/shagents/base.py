"""Base agent: telemetry (agent.run span, sh.agent.* metrics), tool allow-list,
MCP calls with the caller's identity, audit logging, AI-generated labelling."""
from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable

from shcommon.privacy import patient_ref
from shcommon.telemetry import M, span

from .guardrails import tool_allowed
from .protocols import MCPClient, ToolError

log = logging.getLogger("sh")
audit_log = logging.getLogger("sh.audit")
MCP_BASE = os.environ.get("MCP_URL", "http://127.0.0.1:8200")


@dataclass
class Ctx:
    token: str | None
    role: str
    sub: str = ""
    patient_id: str | None = None
    staff_id: str | None = None


class AgentError(Exception):
    pass


class BaseAgent:
    name = "base"
    description = ""
    autonomy = "L1"
    skills: dict[str, str] = {}

    def tool(self, ctx: Ctx, full_name: str, **args) -> Any:
        if not tool_allowed(self.name, full_name):
            M.add("sh.agent.guardrail_blocks", agent=self.name, rule="tool_not_allowed")
            raise AgentError(f"Tool {full_name} is not allowed for {self.name}")
        server, tool = full_name.split(".", 1)
        client = MCPClient(f"{MCP_BASE}/mcp/{server}", self.name, ctx.token)
        return client.call(tool, **args)

    def handler(self, skill: str) -> Callable[[dict, Ctx], dict]:
        fn = getattr(self, f"skill_{skill}", None)
        if fn is None:
            raise AgentError(f"Unknown skill {skill}")
        return fn

    def run(self, skill: str, data: dict, ctx: Ctx) -> dict:
        start = time.perf_counter()
        status = "ok"
        with span("agent.run", agent=self.name, intent=skill) as sp:
            try:
                out = self.handler(skill)(data, ctx)
                if out.get("blocked"):
                    status = "blocked"
                out.setdefault("ai_generated", True)
                out.setdefault("agent", self.name)
                out.setdefault("autonomy", self.autonomy)
                return out
            except (AgentError, ToolError) as exc:
                status = "failed"
                log.warning("agent.failed", extra={"agent": self.name, "intent": skill, "error_code": "AGENT_ERROR", "detail": str(exc)[:300]})
                return {"error": str(exc), "agent": self.name, "ai_generated": True, "failed": True}
            except Exception:
                status = "failed"
                log.exception("agent.crashed", extra={"agent": self.name, "intent": skill})
                raise
            finally:
                sp.set_attribute("status", status)
                M.add("sh.agent.runs", agent=self.name, status=status)
                M.record("sh.agent.duration_ms", (time.perf_counter() - start) * 1000, agent=self.name)
                audit_log.info("agent.action", extra={"audit": True, "agent": self.name, "intent": skill,
                                                      "status": status, "user_role": ctx.role,
                                                      "patient_ref": patient_ref(data.get("patient_id") or ctx.patient_id)})
