"""Pseudonymisation helpers. Telemetry carries patient_ref (keyed hash), never identity."""
from __future__ import annotations

import hashlib
import hmac
import re

from .config import get_settings

# keys that must never reach logs, traces or metric dimensions
PII_KEYS = {
    "name", "first_name", "last_name", "full_name", "display_name", "phone", "email", "address",
    "dob", "date_of_birth", "insurance_id", "policy_number", "password", "note", "notes", "text",
    "content", "message_text", "symptoms", "value", "values", "prompt", "response", "body",
}

_PHONE = re.compile(r"(?<![\w-])\+?\d[\d\s-]{8,}\d(?![\w-])")  # not inside ids/hex
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")


def patient_ref(patient_id: str | None) -> str | None:
    if not patient_id:
        return None
    key = get_settings().patient_ref_hmac_key.encode()
    return "p_" + hmac.new(key, patient_id.encode(), hashlib.sha256).hexdigest()[:10]


def scrub_text(text: str) -> str:
    """Mask phone numbers and e-mail addresses in free text."""
    text = _EMAIL.sub("[email]", text)
    return _PHONE.sub("[phone]", text)


def mask_name(name: str | None) -> str | None:
    if not name:
        return name
    return name[0] + "*" * max(len(name) - 1, 1)
