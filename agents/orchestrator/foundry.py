"""Optional: call the Billing and Insurance Agent hosted in Azure AI Foundry
Agent Service (Phase 14, 'agent as a service').

Set FOUNDRY_PROJECT_ENDPOINT and FOUNDRY_AGENT_ID (created by
infra/foundry/create_billing_agent.py). Without them the orchestrator uses the
self-hosted agent over A2A. SDK names evolve: confirm against the installed
azure-ai-agents version."""
from __future__ import annotations

import json
import os


def foundry_enabled() -> bool:
    return bool(os.environ.get("FOUNDRY_PROJECT_ENDPOINT") and os.environ.get("FOUNDRY_AGENT_ID"))


def run_foundry_agent(skill: str, data: dict) -> dict:  # pragma: no cover - needs Azure
    from azure.ai.agents import AgentsClient
    from azure.identity import DefaultAzureCredential

    client = AgentsClient(endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"], credential=DefaultAzureCredential())
    thread = client.threads.create()
    client.messages.create(thread_id=thread.id, role="user",
                           content=json.dumps({"skill": skill, **data}))
    run = client.runs.create_and_process(thread_id=thread.id, agent_id=os.environ["FOUNDRY_AGENT_ID"])
    if run.status != "completed":
        raise RuntimeError(f"Foundry run {run.status}")
    for msg in client.messages.list(thread_id=thread.id):
        if msg.role == "assistant":
            text = msg.text_messages[-1].text.value
            try:
                return json.loads(text) | {"hosted_in": "foundry"}
            except ValueError:
                return {"summary": text, "hosted_in": "foundry"}
    raise RuntimeError("no reply from Foundry agent")
