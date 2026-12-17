"""Minimal, dependency-free implementations of the two open agent protocols:

* MCP (Model Context Protocol) over Streamable HTTP, stateless JSON responses:
  initialize, tools/list, tools/call (JSON-RPC 2.0)
* A2A (Agent2Agent): agent card at /.well-known/agent.json and JSON-RPC
  message/send returning a Task with artifacts.

The official SDKs can talk to these endpoints; we keep our own thin layer so the
wire format is visible and testable in the exercise."""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, Callable

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel

from shcommon.context import get_correlation_id
from shcommon.telemetry import inject_headers, span

log = logging.getLogger("sh")
MCP_PROTOCOL = "2025-06-18"


# ===================================================================== MCP
class ToolError(Exception):
    pass


class MCPServer:
    def __init__(self, name: str, version: str = "1.0") -> None:
        self.name, self.version = name, version
        self.tools: dict[str, tuple[type[BaseModel], Callable, str, bool]] = {}

    def tool(self, name: str, args_model: type[BaseModel], description: str, write: bool = False):
        def deco(fn):
            self.tools[name] = (args_model, fn, description, write)
            return fn
        return deco

    def _invoke(self, name: str, fn: Callable, args, ctx: dict, write: bool):
        start = time.perf_counter()
        with span("tool.call", tool=f"{self.name}.{name}", agent=ctx.get("agent"), write=write) as sp:
            try:
                data = fn(args, ctx)
                sp.set_attribute("status", "ok")
                is_error = False
            except ToolError as exc:
                data, is_error = {"error": str(exc)}, True
                sp.set_attribute("status", "error")
            sp.set_attribute("duration_ms", round((time.perf_counter() - start) * 1000, 1))
        return data, is_error

    def router(self, prefix: str, authorize: Callable[[Request, str, str], dict]) -> APIRouter:
        r = APIRouter()
        key = prefix.rstrip("/").rsplit("/", 1)[-1]  # allow-list key, e.g. "appointment"

        @r.post(prefix)
        async def endpoint(request: Request):
            msg = await request.json()
            mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
            if mid is None:  # notification
                return Response(status_code=202)
            try:
                if method == "initialize":
                    result = {"protocolVersion": MCP_PROTOCOL, "capabilities": {"tools": {"listChanged": False}},
                              "serverInfo": {"name": self.name, "version": self.version}}
                elif method == "tools/list":
                    result = {"tools": [{"name": n, "description": d, "inputSchema": m.model_json_schema(),
                                         "annotations": {"readOnlyHint": not w}}
                                        for n, (m, _, d, w) in self.tools.items()]}
                elif method == "tools/call":
                    name = params.get("name")
                    if name not in self.tools:
                        return _rpc_error(mid, -32602, f"Unknown tool {name}")
                    model, fn, _, write = self.tools[name]
                    ctx = await run_in_threadpool(authorize, request, key, name)
                    args = model(**(params.get("arguments") or {}))
                    data, is_error = await run_in_threadpool(self._invoke, name, fn, args, ctx, write)
                    result = {"content": [{"type": "text", "text": json.dumps(data, default=str)}],
                              "structuredContent": data, "isError": is_error}
                else:
                    return _rpc_error(mid, -32601, f"Method not found: {method}")
            except PermissionError as exc:
                return _rpc_error(mid, -32001, str(exc))
            except Exception as exc:
                log.exception("mcp.call_failed", extra={"tool": params.get("name")})
                return _rpc_error(mid, -32603, type(exc).__name__)
            return JSONResponse({"jsonrpc": "2.0", "id": mid, "result": result})

        return r


def _rpc_error(mid, code: int, message: str) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}})


class MCPClient:
    """Calls a tool on an MCP server with the caller's identity (token) and agent name."""

    def __init__(self, url: str, agent: str, token: str | None) -> None:
        self.url, self.agent, self.token = url.rstrip("/"), agent, token

    def _post(self, method: str, params: dict) -> dict:
        headers = {"content-type": "application/json", "accept": "application/json, text/event-stream",
                   "mcp-protocol-version": MCP_PROTOCOL, "x-agent-name": self.agent,
                   "x-correlation-id": get_correlation_id()}
        if self.token:
            headers["authorization"] = f"Bearer {self.token}"
        inject_headers(headers)
        r = httpx.post(self.url, json={"jsonrpc": "2.0", "id": uuid.uuid4().hex[:8], "method": method,
                                       "params": params}, headers=headers, timeout=15.0)
        r.raise_for_status()
        body = r.json()
        if "error" in body:
            raise ToolError(body["error"]["message"])
        return body["result"]

    def list_tools(self) -> list[dict]:
        return self._post("tools/list", {})["tools"]

    def call(self, tool: str, **arguments) -> Any:
        result = self._post("tools/call", {"name": tool, "arguments": arguments})
        data = result.get("structuredContent")
        if data is None:
            data = json.loads(result["content"][0]["text"])
        if result.get("isError"):
            raise ToolError(data.get("error", "tool failed") if isinstance(data, dict) else "tool failed")
        return data


# ===================================================================== A2A
def agent_card(name: str, description: str, url: str, skills: list[dict]) -> dict:
    return {"protocolVersion": "0.3.0", "name": name, "description": description, "url": url, "version": "1.0.0",
            "preferredTransport": "JSONRPC", "capabilities": {"streaming": False, "pushNotifications": False},
            "defaultInputModes": ["application/json", "text/plain"],
            "defaultOutputModes": ["application/json"], "skills": skills}


def a2a_task_result(task_id: str, data: dict, state: str = "completed") -> dict:
    return {"kind": "task", "id": task_id, "contextId": task_id, "status": {"state": state},
            "artifacts": [{"artifactId": uuid.uuid4().hex[:8], "parts": [{"kind": "data", "data": data}]}]}


class A2AClient:
    def __init__(self, base_url: str, timeout: float = 30.0) -> None:
        self.base_url, self.timeout = base_url.rstrip("/"), timeout

    def card(self) -> dict:
        return httpx.get(self.base_url + "/.well-known/agent.json", timeout=5.0).json()

    def send(self, skill: str, data: dict, token: str | None) -> dict:
        headers = {"x-correlation-id": get_correlation_id()}
        if token:
            headers["authorization"] = f"Bearer {token}"
        inject_headers(headers)
        msg = {"jsonrpc": "2.0", "id": uuid.uuid4().hex[:8], "method": "message/send",
               "params": {"message": {"role": "user", "messageId": uuid.uuid4().hex,
                                      "parts": [{"kind": "data", "data": {"skill": skill, **data}}]}}}
        r = httpx.post(self.base_url + "/a2a", json=msg, headers=headers, timeout=self.timeout)
        r.raise_for_status()
        body = r.json()
        if "error" in body:
            raise RuntimeError(body["error"].get("message", "agent error"))
        task = body["result"]
        if task["status"]["state"] == "failed":
            raise RuntimeError(task["artifacts"][0]["parts"][0]["data"].get("error", "agent failed"))
        return task["artifacts"][0]["parts"][0]["data"]
