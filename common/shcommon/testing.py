"""Helpers for unit tests: an RSA test key, token factory and in-memory bus."""
from __future__ import annotations

import os
import time

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_PEM = _key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                 serialization.NoEncryption())
PUBLIC_PEM = _key.public_key().public_bytes(serialization.Encoding.PEM,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)


def setup_test_env(service: str, tmp_path) -> None:
    os.environ["SERVICE_NAME"] = service
    os.environ["EVENT_BUS"] = "memory"
    os.environ["DISABLE_WORKERS"] = "1"
    os.environ["DATABASE_URL"] = f"sqlite:///{tmp_path}/test_{service}.db"
    from . import config, events
    from .auth import keys

    config.reset_settings()
    events._bus = None
    keys.set_static(PUBLIC_PEM)


def token(role: str, sub: str = "u-test", patient_id: str | None = None, staff_id: str | None = None,
          expires_in: int = 900) -> str:
    claims = {"sub": sub, "role": role, "iss": "smarthospital-identity", "aud": "smarthospital",
              "iat": int(time.time()), "exp": int(time.time()) + expires_in}
    if patient_id:
        claims["patient_id"] = patient_id
    if staff_id:
        claims["staff_id"] = staff_id
    return jwt.encode(claims, PRIVATE_PEM, algorithm="RS256", headers={"kid": "test"})


def auth(role: str, **kw) -> dict:
    return {"Authorization": f"Bearer {token(role, **kw)}"}
