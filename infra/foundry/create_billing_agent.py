"""Publish the Billing and Insurance Agent to Azure AI Foundry Agent Service
("agent as a service").

Prerequisite (one-time, in the Azure AI Foundry portal): create a Foundry
project and deploy a chat model in it. Then:

    set FOUNDRY_PROJECT_ENDPOINT=https://<resource>.services.ai.azure.com/api/projects/<project>
    set FOUNDRY_MODEL=gpt-4o-mini
    python infra/foundry/create_billing_agent.py

Copy the printed FOUNDRY_AGENT_ID into the orchestrator's configuration. The
orchestrator then calls the hosted agent and falls back to the self-hosted
agent (A2A) if the hosted one fails. Only synthetic data is ever sent.
"""
from __future__ import annotations

import os
from pathlib import Path

from azure.ai.agents import AgentsClient
from azure.identity import DefaultAzureCredential

ROOT = Path(__file__).resolve().parents[2]
RULES = (ROOT / "data" / "kb" / "tariff_and_claim_rules.md").read_text(encoding="utf-8")

INSTRUCTIONS = f"""You are the CityCare Billing and Insurance Agent.
You receive a JSON message with "skill" ("precheck" or "explain") and invoice data.
Rules:
- Use ONLY the figures in the message and the rules below. Never invent amounts.
- For "precheck": list missing documents and items over insurer limits, each with the rule it comes from.
- For "explain": explain the bill in plain language; every amount must appear in the input.
- Never give medical advice or a diagnosis. Never ask for or repeat personal details.
- Reply with JSON only: {{"summary": str, "findings": [{{"type": str, "item": str, "source": str}}], "ready": bool}}.

Tariff and claim rules (source: kb/tariff_and_claim_rules.md):
{RULES}
"""


def main() -> None:
    client = AgentsClient(endpoint=os.environ["FOUNDRY_PROJECT_ENDPOINT"], credential=DefaultAzureCredential())
    agent = client.create_agent(model=os.environ.get("FOUNDRY_MODEL", "gpt-4o-mini"), name="citycare-billing-insurance",
                                description="Claim pre-check and bill explanation (synthetic data only)",
                                instructions=INSTRUCTIONS, temperature=0.1,
                                metadata={"project": "citycare-smart-hospital", "owner": "billing"})
    print(f"FOUNDRY_AGENT_ID={agent.id}")


if __name__ == "__main__":
    main()
