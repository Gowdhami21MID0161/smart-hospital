"""Lab Results Agent (AG-4). Critical-value alert to the ordering doctor is L3
(immediate); the patient-friendly explanation is L2 (doctor releases it)."""
from __future__ import annotations

import re

from ..base import AgentError, BaseAgent, Ctx
from ..guardrails import filter_diagnosis
from ..llm import LLMUnavailable, get_llm
from ..rag import retrieve

POSITION = {"normal": "within the usual range", "low": "below the usual range", "high": "above the usual range",
            "critical_low": "well below the usual range", "critical_high": "well above the usual range"}


class LabResultsAgent(BaseAgent):
    name = "lab_results"
    description = "Flags abnormal results, alerts critical values to the doctor, drafts patient explanations."
    autonomy = "L3 for critical alerts; L2 for patient explanations"
    skills = {"critical_alert": "Notify the ordering doctor of a critical value now",
              "result_review": "Review abnormal results and draft a patient explanation"}

    def skill_critical_alert(self, data: dict, ctx: Ctx) -> dict:
        alert_id, order_id = data["alert_id"], data["order_id"]
        doctor = data.get("doctor_id") or "on-call"
        sent = self.tool(ctx, "lab.notify_doctor", alert_id=alert_id, doctor_id=doctor, order_id=order_id,
                         test=data.get("test", ""))
        self.tool(ctx, "lab.mark_alert_sent", alert_id=alert_id)
        draft = self.skill_result_review({"order_id": order_id}, ctx)
        return {"critical_alert": {"alert_id": alert_id, "notified": doctor, "notification_id": sent.get("id"),
                                   "status": "sent"}, **draft}

    def skill_result_review(self, data: dict, ctx: Ctx) -> dict:
        order = self.tool(ctx, "lab.get_result", order_id=data["order_id"])
        results = order.get("results", [])
        if not results:
            raise AgentError("No results recorded for this order")
        abnormal = [r for r in results if r["flag"] != "normal"]
        lines, numbers, sources = [], set(), []
        for r in results:
            rr = self.tool(ctx, "lab.get_reference_range", code=r["test_code"])
            kb = retrieve(f"{rr['name']} {r['test_code']}", k=1, category="lab")
            if kb:
                sources.append(kb[0]["source"])
            plain = kb[0]["content"].split(".")[0] + "." if kb else ""
            lines.append(f"{rr['name']}: {r['value']:g} {r['unit']} (usual range {rr['low']:g}-{rr['high']:g}), "
                         f"{POSITION[r['flag']]}. {plain}")
            numbers |= {f"{r['value']:g}", f"{rr['low']:g}", f"{rr['high']:g}"}
        template = ("Your recent lab results:\n" + "\n".join(f"- {ln}" for ln in lines) +
                    "\nYour doctor will discuss what these results mean for you and any next steps.")
        text, mode = template, "template"
        llm = get_llm()
        if llm.enabled:
            try:
                cand = llm.chat(self.name, (
                    "Rewrite these lab results for a patient in plain, calm language. Keep every number exactly as "
                    "given. Do not diagnose, do not suggest causes or treatment. End by saying the doctor will "
                    "discuss the results."), "\n".join(lines))
                if set(re.findall(r"\d+(?:\.\d+)?", cand)) <= numbers | {"1", "2"}:
                    text, mode = cand.strip(), "llm_checked"
            except LLMUnavailable:
                pass
        text, blocked = filter_diagnosis(self.name, text)
        saved = self.tool(ctx, "lab.save_explanation_draft", order_id=data["order_id"], content=text)
        return {"order_id": data["order_id"], "abnormal": [{"test_code": r["test_code"], "flag": r["flag"]}
                                                           for r in abnormal],
                "explanation_id": saved["id"], "explanation_status": "draft", "explanation": text,
                "generation": mode, "sources": sorted(set(sources)), "blocked": blocked,
                "patient_id": order.get("patient_id"),
                "requires_approval": {"type": "lab_explanation", "id": saved["id"], "role": "doctor"}}
