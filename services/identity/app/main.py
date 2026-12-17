"""Identity and Access Service: sign-in, RS256 token issue with role claims,
JWKS for validation, service tokens, sign-in audit (IAM-1, Phase 4)."""
from __future__ import annotations

import base64
import hmac
import logging
import os
import time
import uuid

import bcrypt
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field
from sqlalchemy import String, Text, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from shcommon.app import create_app
from shcommon.audit import audit
from shcommon.auth import ROLES, Principal, get_principal
from shcommon.config import get_settings
from shcommon.db import Base, get_db, get_session
from shcommon.errors import Conflict, Unauthorized
from shcommon.http import ServiceClient
from shcommon.telemetry import M

log = logging.getLogger("sh")
TOKEN_TTL = int(os.environ.get("TOKEN_TTL_SECONDS", "900"))  # short lifetime


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(128))
    role: Mapped[str] = mapped_column(String(32))
    patient_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    staff_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    active: Mapped[bool] = mapped_column(default=True)


class SigningKey(Base):
    __tablename__ = "signing_keys"
    kid: Mapped[str] = mapped_column(String(32), primary_key=True)
    private_pem: Mapped[str] = mapped_column(Text)


# Synthetic users for every persona. Passwords are test values (SEED_PASSWORD).
SEED_USERS = [
    ("patient1", "patient", "P-1001", None), ("patient2", "patient", "P-1002", None),
    ("reception1", "receptionist", None, "S-01"), ("doctor1", "doctor", None, "D-17"),
    ("doctor2", "doctor", None, "D-21"), ("nurse1", "nurse", None, "S-02"),
    ("labtech1", "lab_technician", None, "S-03"), ("pharma1", "pharmacist", None, "S-04"),
    ("billing1", "billing_officer", None, "S-05"), ("admin1", "administrator", None, "S-06"),
    ("sre1", "sre", None, "S-07"),
]

_key_cache: dict[str, object] = {}


def _load_or_create_key(s: Session) -> tuple[str, rsa.RSAPrivateKey]:
    if "key" in _key_cache:
        return _key_cache["kid"], _key_cache["key"]
    pem = os.environ.get("JWT_PRIVATE_KEY")  # from Key Vault in Azure
    if pem:
        kid = "kv-1"
        key = serialization.load_pem_private_key(pem.encode(), password=None)
    else:
        row = s.scalars(select(SigningKey)).first()
        if row is None:
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            row = SigningKey(kid=uuid.uuid4().hex[:8], private_pem=key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()).decode())
            s.add(row)
            s.flush()
        kid = row.kid
        key = serialization.load_pem_private_key(row.private_pem.encode(), password=None)
    _key_cache.update(kid=kid, key=key)
    return kid, key


def _issue(s: Session, sub: str, role: str, patient_id=None, staff_id=None) -> dict:
    kid, key = _load_or_create_key(s)
    st = get_settings()
    now = int(time.time())
    claims = {"sub": sub, "role": role, "iss": st.jwt_issuer, "aud": st.jwt_audience, "iat": now,
              "exp": now + TOKEN_TTL, "jti": uuid.uuid4().hex}
    if patient_id:
        claims["patient_id"] = patient_id
    if staff_id:
        claims["staff_id"] = staff_id
    tok = jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})
    return {"access_token": tok, "token_type": "bearer", "expires_in": TOKEN_TTL, "role": role}


def seed() -> None:
    pwd = os.environ.get("SEED_PASSWORD", "Passw0rd!")
    with get_db().session() as s:
        _load_or_create_key(s)
        for username, role, pid, sid in SEED_USERS:
            if s.scalars(select(User).where(User.username == username)).first() is None:
                s.add(User(id="U-" + uuid.uuid4().hex[:8], username=username, role=role, patient_id=pid,
                           staff_id=sid, password_hash=bcrypt.hashpw(pwd.encode(), bcrypt.gensalt(rounds=10)).decode()))


router = APIRouter(prefix="/v1", tags=["identity"])


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class ServiceTokenIn(BaseModel):
    client_id: str
    client_secret: str
    service: str = "service"


class UserIn(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=8, max_length=128)
    role: str
    patient_id: str | None = None
    staff_id: str | None = None


@router.post("/auth/login")
def login(body: LoginIn, request: Request, s: Session = Depends(get_session)):
    user = s.scalars(select(User).where(User.username == body.username, User.active.is_(True))).first()
    ok = user is not None and bcrypt.checkpw(body.password.encode(), user.password_hash.encode())
    if not ok:
        M.add("sh.auth.failures", reason="bad_credentials", service="identity-service")
        log.warning("auth.login_failed", extra={"reason": "bad_credentials", "error_code": "AUTH_INVALID"})
        # own transaction: the request session is rolled back when Unauthorized is raised
        with get_db().session() as s2:
            audit(s2, None, "login_failed", "session", source_ip=request.client.host if request.client else None,
                  allowed=False)
        raise Unauthorized("Invalid username or password")
    p = Principal(sub=user.id, role=user.role)
    audit(s, p, "login", "session", resource_id=user.id, purpose="sign_in",
          source_ip=request.client.host if request.client else None)
    log.info("auth.login_ok", extra={"user_role": user.role})
    out = _issue(s, user.id, user.role, user.patient_id, user.staff_id)
    out.update(patient_id=user.patient_id, staff_id=user.staff_id, username=user.username)
    return out


@router.post("/auth/service-token")
def service_token(body: ServiceTokenIn, s: Session = Depends(get_session)):
    st = get_settings()
    if body.client_id != st.service_client_id or not hmac.compare_digest(body.client_secret, st.service_client_secret):
        M.add("sh.auth.failures", reason="bad_client", service="identity-service")
        raise Unauthorized("Invalid client credentials")
    return _issue(s, f"svc:{body.service}", "service")


class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    password: str = Field(min_length=8, max_length=128)
    first_name: str = Field(min_length=1, max_length=64)
    last_name: str = Field(min_length=1, max_length=64)
    dob: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    gender: str = "unspecified"
    phone: str = Field(min_length=7, max_length=32)
    email: str | None = None


@router.post("/auth/register", status_code=201)
def register(body: RegisterIn, s: Session = Depends(get_session)):
    """Patient self-registration: creates the patient record (patient service) and a patient login."""
    if s.scalars(select(User).where(User.username == body.username)).first():
        raise Conflict("This username is already taken")
    svc_token = _issue(s, "svc:identity", "service")["access_token"]
    payload = body.model_dump(exclude={"username", "password"})
    r = ServiceClient("patient").request("POST", "/v1/patients", token=svc_token, json=payload)
    pid = r["id"]
    u = User(id="U-" + uuid.uuid4().hex[:8], username=body.username, role="patient", patient_id=pid,
             password_hash=bcrypt.hashpw(body.password.encode(), bcrypt.gensalt(rounds=10)).decode())
    s.add(u)
    s.flush()
    audit(s, None, "self_register", "user", resource_id=u.id, patient_id=pid)
    log.info("user.registered", extra={"user_role": "patient"})
    out = _issue(s, u.id, u.role, pid, None)
    out.update(patient_id=pid, staff_id=None, username=u.username)
    return out


@router.get("/auth/me")
def me(principal: Principal = Depends(get_principal), s: Session = Depends(get_session)):
    user = s.get(User, principal.sub)
    return {"id": principal.sub, "role": principal.role, "patient_id": principal.patient_id,
            "staff_id": principal.staff_id, "username": user.username if user else principal.sub}


@router.get("/roles")
def roles():
    return {"roles": ROLES}


@router.post("/users", status_code=201)
def create_user(body: UserIn, principal: Principal = Depends(get_principal), s: Session = Depends(get_session)):
    from shcommon.auth import deny
    from shcommon.errors import Conflict, ValidationFailed

    if principal.role not in ("administrator", "receptionist"):
        deny(principal, "role_not_allowed")
    if principal.role == "receptionist" and body.role != "patient":
        deny(principal, "receptionist_can_only_create_patients")
    if body.role not in ROLES or body.role == "service":
        raise ValidationFailed("Unknown role")
    if s.scalars(select(User).where(User.username == body.username)).first():
        raise Conflict("Username already exists")
    u = User(id="U-" + uuid.uuid4().hex[:8], username=body.username, role=body.role, patient_id=body.patient_id,
             staff_id=body.staff_id, password_hash=bcrypt.hashpw(body.password.encode(), bcrypt.gensalt(rounds=10)).decode())
    s.add(u)
    audit(s, principal, "create", "user", resource_id=u.id, patient_id=body.patient_id)
    return {"id": u.id, "username": u.username, "role": u.role}


class UserPatch(BaseModel):
    active: bool


@router.patch("/users/{user_id}")
def set_user_active(user_id: str, body: UserPatch, principal: Principal = Depends(get_principal),
                    s: Session = Depends(get_session)):
    """Runbook 'suspicious-access': an administrator disables (or re-enables) an account.
    A disabled user cannot sign in; issued tokens expire after TOKEN_TTL_SECONDS."""
    from shcommon.auth import deny
    from shcommon.errors import NotFound

    if principal.role != "administrator":
        deny(principal, "role_not_allowed")
    u = s.get(User, user_id)
    if not u:
        raise NotFound("User not found")
    u.active = body.active
    audit(s, principal, "enable" if body.active else "disable", "user", resource_id=u.id, patient_id=u.patient_id)
    log.warning("user.status_changed", extra={"resource_id": u.id, "action": "enable" if body.active else "disable"})
    return {"id": u.id, "username": u.username, "role": u.role, "active": u.active}


def _b64(n: int) -> str:
    b = n.to_bytes((n.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


well_known = APIRouter(tags=["identity"])


@well_known.get("/.well-known/jwks.json")
def jwks(s: Session = Depends(get_session)):
    kid, key = _load_or_create_key(s)
    pub = key.public_key().public_numbers()
    return {"keys": [{"kty": "RSA", "kid": kid, "use": "sig", "alg": "RS256", "n": _b64(pub.n), "e": _b64(pub.e)}]}


app = create_app("identity-service", [router, well_known], on_startup=seed, relay=False,
                 description="Sign-in, roles, token issue and access audit")
