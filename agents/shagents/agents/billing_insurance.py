"""Billing and Insurance Agent (AG-6, autonomy L2). Claim pre-check findings and
plain-language bill explanations that match the invoice exactly. Claim
submission needs billing-officer approval. Also exposable through Foundry
Agent Service (see infra/foundry)."""
from __future__ import annotations

import re

from ..base import BaseAgent, Ctx
from ..guardrails import filter_diagnosis
from ..llm import LLMUnavailable, get_llm


def explanation_template(inv: dict) -> str:
    lines = [f"Here is your bill {inv['id']} ({'inpatient' if inv['type'] == 'ipd' else 'outpatient'}):"]
    for it in inv["items"]:
        lines.append(f"- {it['description']}: {it['quantity']:g} x INR {it['unit_price']:.2f} = INR {it['amount']:.2f}")
    lines.append(f"Total: INR {inv['total']:.2f}. Paid: INR {inv['paid']:.2f}. Balance: INR {inv['balance']:.2f}.")
    return "\n".join(lines)


def invoice_numbers(inv: dict) -> set[str]:
    nums = set()
    for it in inv["items"]:
        for v in (it["quantity"], it["unit_price"], it["amount"]):
            nums |= {f"{v:g}", f"{v:.2f}", str(int(v)) if float(v).is_integer() else f"{v:g}"}
    for v in (inv["total"], inv["paid"], inv["balance"]):
        nums |= {f"{v:g}", f"{v:.2f}", str(int(v)) if float(v).is_integer() else f"{v:g}"}
    return nums


class BillingInsuranceAgent(BaseAgent):
    name = "billing_insurance"
    description = "Pre-checks insurance claims and explains bills in plain language using invoice data only."
    autonomy = "L2 (officer approves claim submission)"
    skills = {"precheck": "Claim pre-check", "explain": "Plain-language bill explanation"}

    def skill_precheck(self, data: dict, ctx: Ctx) -> dict:
        res = self.tool(ctx, "billing.precheck_claim", invoice_id=data["invoice_id"],
                        documents=data.get("documents", []), policy_number=data.get("policy_number"))
        blocking = [f for f in res["findings"] if f["severity"] == "blocking"]
        summary = ("Ready to submit after your approval." if not blocking else
                   "Not ready: " + "; ".join(f["message"] for f in blocking) + ".")
        return {"claim_id": res["claim_id"], "invoice_id": data["invoice_id"], "ready": res["ready"],
                "findings": res["findings"], "summary": summary, "sources": [res.get("rules_source")],
                "requires_approval": {"type": "claim_submission", "id": res["claim_id"], "role": "billing_officer"}
                if res["ready"] else None}

    def skill_explain(self, data: dict, ctx: Ctx) -> dict:
        inv = self.tool(ctx, "billing.get_invoice", invoice_id=data["invoice_id"])
        text, mode = explanation_template(inv), "template"
        llm = get_llm()
        if llm.enabled:
            try:
                cand = llm.chat(self.name, (
                    "Explain this hospital bill to the patient in plain language. Use ONLY the lines given, keep "
                    "every amount exactly as written, do not add, round or estimate any figure."), text)
                if set(re.findall(r"\d+(?:\.\d+)?", cand)) <= invoice_numbers(inv) | {inv["id"].split("-")[-1]}:
                    text, mode = cand.strip(), "llm_checked"
            except LLMUnavailable:
                pass
        text, blocked = filter_diagnosis(self.name, text)
        return {"invoice_id": inv["id"], "explanation": text, "generation": mode, "total": inv["total"],
                "patient_id": inv["patient_id"], "blocked": blocked}
