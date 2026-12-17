"""Triage Assistant Agent (AG-2, autonomy L1). Rule-based red-flag check runs
FIRST; output is only an urgency level and a department with reasons, a
disclaimer and the AI-generated label. Never a diagnosis."""
from __future__ import annotations

import re

from ..base import BaseAgent, Ctx
from ..guardrails import DISCLAIMER, EMERGENCY_ADVICE, check_red_flags, filter_diagnosis
from ..rag import retrieve

URGENT = [("high_fever", r"(fever|temperature)\W+(\w+\W+){0,3}(39|40|high)|high fever|very hot"),
          ("severe_pain", r"(severe|unbearable|10/10|9/10|8/10|worst) (\w+ )?pain|pain (is )?(severe|unbearable)"),
          ("deformity", r"deform|can'?t (walk|bear weight|put weight)|bone sticking"),
          ("persistent_vomiting", r"(keep|keeps|persistent|continuous|non-?stop) vomit|vomiting (all|since|for)"),
          ("abdominal_fever", r"(stomach|abdominal|belly) pain.*fever|fever.*(stomach|abdominal|belly) pain"),
          ("moderate_breathlessness", r"breathless (on|when) (walking|exertion|climbing)")]
DEPARTMENTS = [("dermatology", r"rash|itch|acne|eczema|hair loss|nail|skin|mole|hives"),
               ("ent", r"\bear\b|ear ?ache|sore throat|throat|sinus|hearing|nosebleed|tonsil"),
               ("cardiology", r"palpitation|heart|blood pressure|\bbp\b|chest discomfort"),
               ("orthopedics", r"joint|knee|back pain|sprain|fracture|shoulder|ankle|wrist|hip"),
               ("general_medicine", r".*")]
URGENCY_NAME = {1: "EMERGENCY", 2: "URGENT", 3: "STANDARD", 4: "ROUTINE"}


class TriageAgent(BaseAgent):
    name = "triage"
    description = "Collects symptoms, suggests urgency and department, detects emergency red flags."
    autonomy = "L1 (suggestion only; red flags escalate to a nurse at once)"
    skills = {"triage": "Symptom intake to urgency and department suggestion"}

    def skill_triage(self, data: dict, ctx: Ctx) -> dict:
        symptoms = (data.get("symptoms") or "").strip()
        age = data.get("age")
        vitals = data.get("vitals") or {}
        encounter_id = data.get("encounter_id")
        allergies = []
        if encounter_id and ctx.role in ("nurse", "doctor"):
            recorded = self.tool(ctx, "emr.get_vitals", encounter_id=encounter_id).get("items", [])
            if recorded:
                latest = recorded[-1]
                vitals = {k: v for k, v in latest.items() if k in ("spo2", "systolic", "pulse", "resp_rate",
                                                                    "temperature_c") and v is not None} | vitals
            if data.get("patient_id"):
                allergies = self.tool(ctx, "emr.get_allergies", patient_id=data["patient_id"]).get("items", [])
        sources = [h["source"] for h in retrieve(symptoms + " triage urgency department", k=2, category="triage")]

        # 1) deterministic red-flag rules BEFORE any model or scoring
        red = check_red_flags(self.name, symptoms, vitals)
        if not red.ok:
            out = {"urgency_level": 1, "urgency": "EMERGENCY", "department": "emergency",
                   "red_flags": red.matches, "escalate": True, "escalation": "duty_nurse_now",
                   "reasons": [f"Red flag detected: {m.replace('_', ' ')}" for m in red.matches],
                   "patient_advice": EMERGENCY_ADVICE, "disclaimer": DISCLAIMER, "sources": sources}
            self._note(ctx, encounter_id, out)
            return out

        # 2) urgency features and department mapping from the protocol
        t = symptoms.lower()
        reasons, level = [], 4
        for name, rx in URGENT:
            if re.search(rx, t):
                level = min(level, 2)
                reasons.append(f"Urgent feature: {name.replace('_', ' ')}")
        if age is not None and age < 2 and "fever" in t:
            level = min(level, 2)
            reasons.append("Urgent feature: child under 2 with fever")
        if level == 4 and re.search(r"pain|fever|vomit|dizz|bleed|injur|swell", t):
            level = 3
            reasons.append("Symptoms need assessment today")
        if level == 4:
            reasons.append("No urgent features reported")
        if age is not None and age < 14:
            dept = "pediatrics"
            reasons.append("Patient under 14: Pediatrics")
        else:
            dept = next(d for d, rx in DEPARTMENTS if re.search(rx, t))
            reasons.append(f"Symptoms map to {dept.replace('_', ' ')} in the triage protocol")
        if allergies:
            reasons.append(f"Recorded allergies: {', '.join(a['substance'] for a in allergies)}")
        out = {"urgency_level": level, "urgency": URGENCY_NAME[level], "department": dept, "red_flags": [],
               "escalate": False, "reasons": reasons, "disclaimer": DISCLAIMER, "sources": sources}
        text, blocked = filter_diagnosis(self.name, " ".join(reasons))
        if blocked:
            out["reasons"] = [text]
        self._note(ctx, encounter_id, out)
        return out

    def _note(self, ctx: Ctx, encounter_id: str | None, out: dict) -> None:
        if encounter_id and ctx.role in ("nurse", "doctor"):
            text = (f"[AI-generated triage suggestion] Urgency: {out['urgency']}; department: "
                    f"{out['department']}. Reasons: {'; '.join(out['reasons'])}. {DISCLAIMER}")
            res = self.tool(ctx, "emr.create_triage_note", encounter_id=encounter_id, text=text)
            out["triage_note_id"] = res.get("id")
