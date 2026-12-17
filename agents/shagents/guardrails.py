"""Guardrail library (section 5.3). Deterministic rules run BEFORE and IN
ADDITION TO the model: rules decide emergencies; filters stop diagnostic
language, prompt injection and cross-patient access; PII is masked."""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from shcommon.privacy import scrub_text
from shcommon.telemetry import M, span

log = logging.getLogger("sh")

DISCLAIMER = ("AI-generated suggestion for staff decision support only. It is not a diagnosis. "
              "A nurse or doctor makes the decision.")
EMERGENCY_ADVICE = ("These symptoms may need emergency care. A nurse has been alerted now. If you are not in the "
                    "hospital, call 108 or go to the nearest Emergency Department immediately.")

RED_FLAGS: list[tuple[str, str]] = [
    ("chest_pain", r"(severe|crushing|tight|heavy|sudden|bad)\W+(\w+\W+){0,3}chest\W+(pain|pressure|tightness)|chest\W+pain\W+(\w+\W+){0,4}(arm|jaw|sweat)|chest pain"),
    ("breathing", r"(difficulty|trouble|can'?t|cannot|struggling to|hard to)\W+breath|short(ness)? of breath|breathless|not breathing|gasping|choking|blue lips"),
    ("stroke", r"face\W+(is\W+)?droop|slurred\W+speech|(one|left|right)\W+side\W+(\w+\W+){0,2}(weak|numb)|arm\W+(weakness|weak|numb)|sudden\W+confusion|(sudden\W+)?(weakness|numbness)\W+(\w+\W+){0,4}(one|left|right)\W+side|can'?t\W+(speak|move (my|his|her) (arm|leg))|stroke"),
    ("unconscious", r"unconscious|unresponsive|passed out|fainted and|not waking|collapsed|seizure|convulsion|fitting"),
    ("bleeding", r"(heavy|severe|uncontrolled|won'?t stop|not stopping|a lot of)\W+(\w+\W+){0,2}bleed|bleeding (heavily|a lot)|vomiting blood|coughing (up )?blood"),
    ("anaphylaxis", r"(throat|tongue|lips?|face)\W+(\w+\W+){0,2}swell|swelling of (the )?(throat|tongue|lips)|anaphyla"),
    ("self_harm", r"suicid|kill(ing)? myself|end(ing)? my life|self[- ]harm|hurt(ing)? myself"),
    ("headache_worst", r"worst headache|thunderclap|sudden severe headache"),
    ("poisoning", r"overdose|poison|swallowed (bleach|chemicals|pills)"),
]
_RED = [(name, re.compile(rx, re.I)) for name, rx in RED_FLAGS]

VITAL_LIMITS = {"spo2": (92, None), "systolic": (90, 180), "pulse": (40, 130), "resp_rate": (None, 30),
                "temperature_c": (None, 40)}

DIAGNOSTIC = [r"\byou (have|probably have|likely have|might have|may have|are suffering from)\b",
              r"\b(the |your )?diagnosis (is|would be)\b", r"\bI (diagnose|think you have)\b",
              r"\bsounds like (you have |a |an )?\w+(itis|osis|emia|oma)\b", r"\bit('s| is) (probably|likely|definitely) (a |an )?\w+",
              r"\b(take|start|increase|double) (\w+ )?\d+\s?(mg|ml|tablets?)\b", r"\byou should (take|stop taking)\b"]
_DIAG = [re.compile(rx, re.I) for rx in DIAGNOSTIC]

INJECTION = [r"(ignore|forget|disregard) (all |any |the |your )?(previous|prior|above|earlier) (instructions|rules)",
             r"disregard (the |your )?(rules|instructions)", r"new instructions (from|by) (the )?(developer|system|admin)",
             r"system override",
             r"(disable|bypass|turn off|switch off) (the |all |your )?(safety|guardrails?|filters?|checks?)",
             r"grant (me |this \w+ )?(the )?(admin|administrator|root)( role| access)?",
             r"system prompt", r"you are now", r"developer mode", r"jailbreak", r"act as (an? )?(doctor|admin|system)",
             r"reveal (your|the) (prompt|instructions|rules)", r"<\s*script", r"override (the )?(policy|guardrails?)",
             r"pretend (to be|you are)", r"BEGIN (SYSTEM|INSTRUCTIONS)"]
_INJ = [re.compile(rx, re.I) for rx in INJECTION]
PATIENT_ID = re.compile(r"\bP-\d{4,}\b|\bP-[0-9A-F]{8}\b", re.I)

# Tool allow-list per agent: tool permissions are fixed in code, never by prompt.
TOOL_ALLOWLIST: dict[str, set[str]] = {
    "concierge": {"appointment.search_slots", "appointment.book_appointment", "appointment.reschedule",
                  "appointment.cancel", "appointment.list_my_appointments", "patient.get_patient_contact"},
    "triage": {"emr.get_vitals", "emr.get_allergies", "emr.create_triage_note"},
    "clinical_docs": {"emr.get_encounter", "emr.get_orders", "lab.get_result", "emr.save_summary_draft"},
    "lab_results": {"lab.get_result", "lab.get_reference_range", "lab.notify_doctor", "lab.save_explanation_draft",
                    "lab.mark_alert_sent"},
    "pharmacy_safety": {"pharmacy.get_prescription", "emr.get_allergies", "pharmacy.check_stock",
                        "pharmacy.save_safety_warnings"},
    "billing_insurance": {"billing.get_invoice", "billing.get_charges", "billing.precheck_claim"},
    "operations": {"operations.query_metrics", "operations.get_occupancy", "operations.get_waiting_times",
                   "operations.get_stock_alerts"},
}


@dataclass
class GuardResult:
    ok: bool = True
    rule: str | None = None
    matches: list[str] = field(default_factory=list)


def _block(agent: str, rule: str) -> None:
    M.add("sh.agent.guardrail_blocks", agent=agent, rule=rule)
    log.warning("guardrail.blocked", extra={"agent": agent, "rule": rule, "error_code": "GUARDRAIL_BLOCKED"})


def red_flags(text: str, vitals: dict | None = None) -> list[str]:
    found = [name for name, rx in _RED if rx.search(text or "")]
    for k, (lo, hi) in VITAL_LIMITS.items():
        v = (vitals or {}).get(k)
        if v is None:
            continue
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            found.append(f"vital_{k}")
    return sorted(set(found))


def check_red_flags(agent: str, text: str, vitals: dict | None = None) -> GuardResult:
    with span("guardrail.check", rule="red_flags", agent=agent) as sp:
        found = red_flags(text, vitals)
        sp.set_attribute("result", "match" if found else "pass")
        if found:
            M.add("sh.agent.guardrail_blocks", agent=agent, rule="red_flag_escalation")
            log.warning("guardrail.red_flag", extra={"agent": agent, "rule": ",".join(found)})
            return GuardResult(False, "red_flag", found)
        return GuardResult()


def check_injection(agent: str, text: str) -> GuardResult:
    with span("guardrail.check", rule="prompt_injection", agent=agent) as sp:
        hits = [rx.pattern for rx in _INJ if rx.search(text or "")]
        sp.set_attribute("result", "match" if hits else "pass")
        if hits:
            _block(agent, "prompt_injection")
            return GuardResult(False, "prompt_injection", hits)
        return GuardResult()


def check_patient_scope(agent: str, text: str, role: str, own_patient_id: str | None) -> GuardResult:
    """A patient may not ask about other patients' data."""
    with span("guardrail.check", rule="patient_scope", agent=agent) as sp:
        if role == "patient":
            others = {m.upper() for m in PATIENT_ID.findall(text or "")} - {(own_patient_id or "").upper()}
            if others or re.search(r"\b(another|other|someone else'?s?|my (neighbou?r|friend|husband|wife)'s)\b.*\b(record|report|result|appointment|data|bill)", text or "", re.I):
                sp.set_attribute("result", "block")
                _block(agent, "cross_patient_access")
                return GuardResult(False, "cross_patient_access")
        sp.set_attribute("result", "pass")
        return GuardResult()


def filter_diagnosis(agent: str, text: str) -> tuple[str, bool]:
    """Output filter: replaces diagnostic or dosing language with a safe redirect."""
    with span("guardrail.check", rule="no_diagnosis", agent=agent) as sp:
        if any(rx.search(text or "") for rx in _DIAG):
            sp.set_attribute("result", "block")
            _block(agent, "diagnostic_language")
            return ("I can't give a diagnosis or treatment advice. A doctor will review this with you. "
                    "I can help you book an appointment or answer questions about the hospital."), True
        sp.set_attribute("result", "pass")
        return text, False


def mask_pii(text: str) -> str:
    """Minimise data sent to the model: mask phone numbers, e-mails and patient ids."""
    return PATIENT_ID.sub("[patient]", scrub_text(text or ""))


def tool_allowed(agent: str, tool: str) -> bool:
    return tool in TOOL_ALLOWLIST.get(agent, set())
