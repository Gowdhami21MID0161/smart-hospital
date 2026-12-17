"""JWT validation and role / patient-scope checks (defence in depth: every
service validates the token itself, not only the gateway)."""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

import httpx
import jwt
from fastapi import Depends, Request

from .config import get_settings
from .context import user_role_var
from .errors import Forbidden, Unauthorized
from .privacy import patient_ref
from .telemetry import M

log = logging.getLogger("sh")
audit_log = logging.getLogger("sh.audit")

ROLES = ["patient", "receptionist", "doctor", "nurse", "lab_technician", "pharmacist",
         "billing_officer", "administrator", "sre", "service"]
STAFF_ROLES = ["receptionist", "doctor", "nurse", "lab_technician", "pharmacist", "billing_officer",
               "administrator"]


@dataclass
class Principal:
    sub: str
    role: str
    patient_id: str | None = None
    staff_id: str | None = None
    token: str | None = None

    @property
    def is_patient(self) -> bool:
        return self.role == "patient"


class _KeyCache:
    def __init__(self) -> None:
        self.keys: dict[str, object] = {}
        self.static_key = None
        self.fetched_at = 0.0
        self.lock = threading.Lock()

    def set_static(self, public_pem: str | bytes) -> None:
        from cryptography.hazmat.primitives.serialization import load_pem_public_key

        self.static_key = load_pem_public_key(public_pem if isinstance(public_pem, bytes) else public_pem.encode())

    def get(self, kid: str | None):
        if self.static_key is not None:
            return self.static_key
        if kid in self.keys:
            return self.keys[kid]
        with self.lock:
            if kid not in self.keys and time.time() - self.fetched_at > 5:
                self._fetch()
        if kid in self.keys:
            return self.keys[kid]
        raise Unauthorized("Unknown signing key")

    def _fetch(self) -> None:
        url = get_settings().jwt_public_key_url
        try:
            resp = httpx.get(url, timeout=3.0)
            resp.raise_for_status()
            for jwk in resp.json().get("keys", []):
                self.keys[jwk["kid"]] = jwt.PyJWK(jwk).key
            self.fetched_at = time.time()
        except Exception:
            self.fetched_at = time.time()
            log.error("auth.jwks_unavailable", extra={"error_code": "DEP_UNAVAILABLE", "dependency": "identity"})


keys = _KeyCache()


def _failure(reason: str) -> None:
    M.add("sh.auth.failures", reason=reason, service=get_settings().service_name)
    log.warning("auth.failed", extra={"reason": reason, "error_code": "AUTH_INVALID"})


def decode_token(token: str) -> Principal:
    s = get_settings()
    try:
        header = jwt.get_unverified_header(token)
        key = keys.get(header.get("kid"))
        claims = jwt.decode(token, key=key, algorithms=["RS256"], audience=s.jwt_audience, issuer=s.jwt_issuer)
    except jwt.ExpiredSignatureError:
        _failure("expired")
        raise Unauthorized("Token expired")
    except Unauthorized:
        _failure("unknown_key")
        raise
    except Exception:
        _failure("invalid")
        raise Unauthorized("Invalid token")
    return Principal(sub=claims["sub"], role=claims.get("role", ""), patient_id=claims.get("patient_id"),
                     staff_id=claims.get("staff_id"), token=token)


def get_principal(request: Request) -> Principal:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        _failure("missing")
        raise Unauthorized("Missing bearer token")
    principal = decode_token(auth.split(" ", 1)[1].strip())
    user_role_var.set(principal.role)
    request.state.principal = principal
    return principal


def deny(principal: Principal, reason: str, resource: str = "", patient_id: str | None = None) -> None:
    """Log access.denied as an audit event and raise 403."""
    M.add("sh.auth.failures", reason="forbidden", service=get_settings().service_name)
    audit_log.warning("access.denied", extra={"audit": True, "user_role": principal.role, "reason": reason,
                                               "resource_type": resource, "actor": principal.sub,
                                               "patient_ref": patient_ref(patient_id)})
    raise Forbidden("You do not have permission for this action")


def require_role(*roles: str):
    allowed = set(roles)

    def _dep(principal: Principal = Depends(get_principal)) -> Principal:
        if principal.role not in allowed:
            deny(principal, "role_not_allowed")
        return principal

    return _dep


def ensure_patient_scope(principal: Principal, patient_id: str) -> None:
    """A patient may only touch their own records."""
    if principal.role == "patient" and principal.patient_id != patient_id:
        deny(principal, "patient_scope", "patient", patient_id)
