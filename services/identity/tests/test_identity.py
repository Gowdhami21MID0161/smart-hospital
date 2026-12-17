"""Identity Service unit tests: sign-in, RS256 tokens verifiable via JWKS, user admin, sign-in audit."""
import os

import jwt
import pytest
from shcommon.testing import auth

SEED_PASSWORD = os.environ.get("SEED_PASSWORD", "Passw0rd!")
ADMIN = auth("administrator", sub="u-a1")
RECEPTION = auth("receptionist", sub="u-r1")
DOCTOR = auth("doctor", sub="u-d1", staff_id="D-17")


@pytest.fixture
def svc(load_service):
    return load_service("identity")


def login(svc, username, password=SEED_PASSWORD):
    return svc.client.post("/v1/auth/login", json={"username": username, "password": password})


def audit_rows(action=None):
    from shcommon.db import AuditLog, get_db
    from sqlalchemy import select

    with get_db().session() as s:
        rows = s.scalars(select(AuditLog)).all()
        return [(r.action, r.allowed, r.actor, r.patient_ref) for r in rows if action is None or r.action == action]


def decode_with_jwks(svc, token):
    from shcommon.config import get_settings

    jwks = svc.client.get("/.well-known/jwks.json").json()
    kid = jwt.get_unverified_header(token)["kid"]
    jwk = next(k for k in jwks["keys"] if k["kid"] == kid)
    st = get_settings()
    return jwt.decode(token, jwt.PyJWK(jwk).key, algorithms=["RS256"], audience=st.jwt_audience, issuer=st.jwt_issuer)


def test_patient_login_issues_rs256_token_verifiable_with_jwks(svc):
    r = login(svc, "patient1")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_type"] == "bearer" and body["role"] == "patient" and body["patient_id"] == "P-1001"
    assert body["expires_in"] > 0 and "password" not in r.text.lower()
    claims = decode_with_jwks(svc, body["access_token"])
    assert claims["role"] == "patient" and claims["patient_id"] == "P-1001"
    assert claims["exp"] - claims["iat"] == body["expires_in"]
    assert claims["jti"] and "staff_id" not in claims


def test_jwks_exposes_public_rsa_key_only(svc):
    r = svc.client.get("/.well-known/jwks.json")
    assert r.status_code == 200
    keys = r.json()["keys"]
    assert len(keys) == 1
    k = keys[0]
    assert k["kty"] == "RSA" and k["alg"] == "RS256" and k["use"] == "sig" and k["kid"]
    assert k["e"] == "AQAB" and len(k["n"]) > 300  # 2048-bit modulus
    assert not ({"d", "p", "q", "dp", "dq", "qi"} & set(k))  # no private parts
    # doctor token carries staff_id and the same kid
    tok = login(svc, "doctor1").json()["access_token"]
    assert jwt.get_unverified_header(tok)["kid"] == k["kid"]
    assert decode_with_jwks(svc, tok)["staff_id"] == "D-17"


@pytest.mark.parametrize("username,password", [("patient1", "wrong-password"), ("nobody", SEED_PASSWORD)])
def test_bad_credentials_are_401_with_same_message(svc, username, password):
    r = login(svc, username, password)
    assert r.status_code == 401
    err = r.json()["error"]
    assert err["code"] == "AUTH_INVALID" and err["correlation_id"]
    assert err["message"] == "Invalid username or password"  # no user enumeration
    assert "access_token" not in r.text


def test_login_validation_error(svc):
    r = svc.client.post("/v1/auth/login", json={"username": "", "password": "x"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "VALIDATION_ERROR"


def test_successful_login_is_audited(svc):
    assert login(svc, "billing1").status_code == 200
    rows = audit_rows("login")
    assert len(rows) == 1 and rows[0][1] is True


def test_failed_login_is_audited(svc):
    assert login(svc, "patient1", "wrong-password").status_code == 401
    assert [r for r in audit_rows("login_failed") if r[1] is False]


def test_admin_disables_user_who_can_no_longer_log_in_and_reenables(svc):
    user_id = login(svc, "doctor2").json()["access_token"]
    user_id = jwt.decode(user_id, options={"verify_signature": False})["sub"]
    r = svc.client.patch(f"/v1/users/{user_id}", headers=ADMIN, json={"active": False})
    assert r.status_code == 200, r.text
    assert r.json() == {"id": user_id, "username": "doctor2", "role": "doctor", "active": False}
    r = login(svc, "doctor2")
    assert r.status_code == 401 and r.json()["error"]["code"] == "AUTH_INVALID"
    assert [a for a in audit_rows("disable") if a[2] == "u-a1"]
    # re-enable restores sign-in
    assert svc.client.patch(f"/v1/users/{user_id}", headers=ADMIN, json={"active": True}).json()["active"] is True
    assert login(svc, "doctor2").status_code == 200


@pytest.mark.parametrize("role", ["receptionist", "doctor", "sre", "patient", "service"])
def test_non_admin_cannot_disable_users(svc, role):
    user_id = jwt.decode(login(svc, "patient2").json()["access_token"], options={"verify_signature": False})["sub"]
    r = svc.client.patch(f"/v1/users/{user_id}", headers=auth(role, sub="u-x", patient_id="P-1002"),
                         json={"active": False})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "AUTH_FORBIDDEN"
    assert login(svc, "patient2").status_code == 200


def test_disable_unknown_user_404_and_no_token_401(svc):
    r = svc.client.patch("/v1/users/U-missing", headers=ADMIN, json={"active": False})
    assert r.status_code == 404 and r.json()["error"]["code"] == "NOT_FOUND"
    assert svc.client.patch("/v1/users/U-missing", json={"active": False}).status_code == 401
    assert svc.client.patch("/v1/users/U-missing", headers=ADMIN, json={"active": "maybe"}).status_code == 422


def test_receptionist_can_only_create_patient_users(svc):
    new = {"username": "patient9", "password": "Synthetic#123", "role": "patient", "patient_id": "P-1999"}
    r = svc.client.post("/v1/users", headers=RECEPTION, json=new)
    assert r.status_code == 201, r.text
    assert r.json()["role"] == "patient" and "password" not in r.json()
    assert login(svc, "patient9", "Synthetic#123").json()["patient_id"] == "P-1999"
    for role in ("doctor", "administrator", "billing_officer"):
        r = svc.client.post("/v1/users", headers=RECEPTION,
                            json={"username": f"x_{role}", "password": "Synthetic#123", "role": role})
        assert r.status_code == 403, role
    assert svc.client.post("/v1/users", headers=DOCTOR, json=new | {"username": "p10"}).status_code == 403


def test_admin_user_creation_rules(svc):
    base = {"password": "Synthetic#123"}
    r = svc.client.post("/v1/users", headers=ADMIN, json=base | {"username": "nurse9", "role": "nurse"})
    assert r.status_code == 201
    assert svc.client.post("/v1/users", headers=ADMIN,
                           json=base | {"username": "nurse9", "role": "nurse"}).status_code == 409
    assert svc.client.post("/v1/users", headers=ADMIN,
                           json=base | {"username": "svc9", "role": "service"}).status_code == 422
    assert svc.client.post("/v1/users", headers=ADMIN,
                           json=base | {"username": "god9", "role": "superuser"}).status_code == 422
    assert svc.client.post("/v1/users", headers=ADMIN,
                           json={"username": "short", "password": "1234567", "role": "nurse"}).status_code == 422


def test_service_token_and_roles(svc):
    from shcommon.config import get_settings

    st = get_settings()
    r = svc.client.post("/v1/auth/service-token",
                        json={"client_id": st.service_client_id, "client_secret": st.service_client_secret,
                              "service": "notification"})
    assert r.status_code == 200
    claims = decode_with_jwks(svc, r.json()["access_token"])
    assert claims["role"] == "service" and claims["sub"] == "svc:notification"
    bad = svc.client.post("/v1/auth/service-token",
                          json={"client_id": st.service_client_id, "client_secret": "nope"})
    assert bad.status_code == 401
    roles = svc.client.get("/v1/roles").json()["roles"]
    assert {"patient", "doctor", "administrator", "service"} <= set(roles)


def test_me_returns_principal_claims(svc):
    r = svc.client.get("/v1/auth/me", headers=auth("patient", sub="u-p1", patient_id="P-1001"))
    assert r.status_code == 200
    assert r.json()["role"] == "patient" and r.json()["patient_id"] == "P-1001"
    assert svc.client.get("/v1/auth/me").status_code == 401
    assert svc.client.get("/v1/auth/me", headers={"Authorization": "Bearer garbage"}).status_code == 401
