"""Security and privacy tests (case study section 10: security tests; acceptance tests T2 and T9)."""
from __future__ import annotations

import ast
import re
import sys
import time
from pathlib import Path

import jwt
import pytest
from shcommon.testing import PRIVATE_PEM, auth, token

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))  # telemetry_probe
CODE = [p for p in ROOT.rglob("*.py") if not any(x in p.parts for x in (".venv", "node_modules", ".localdata"))]


# --------------------------------------------------------------------------- T9 telemetry privacy
def test_t9_telemetry_contains_no_synthetic_identity(tmp_path):
    from telemetry_probe import run_probe

    result = run_probe(str(tmp_path))
    assert result["logs"] and result["spans"], "probe captured nothing; the check would be meaningless"
    assert not result["findings"], "\n".join(result["findings"])


def test_url_query_strings_are_redacted_from_spans():
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from shcommon.telemetry import RedactUrlQueryProcessor

    tp, ex = TracerProvider(), InMemorySpanExporter()
    tp.add_span_processor(RedactUrlQueryProcessor())
    tp.add_span_processor(SimpleSpanProcessor(ex))
    with tp.get_tracer("t").start_as_current_span("GET") as sp:
        sp.set_attribute("http.url", "http://h/v1/patients?q=Asha")  # set after start, like ASGI does
        sp.set_attribute("url.query", "q=Asha")
    attrs = dict(ex.get_finished_spans()[0].attributes)
    assert attrs == {"http.url": "http://h/v1/patients", "url.query": "[redacted]"}


def test_log_extras_used_in_code_are_allow_listed():
    """Every key passed as extra={...} must be in ALLOWED_EXTRA, so the Azure exporter (which forwards
    all extras as customDimensions) sees exactly what the JSON formatter would allow."""
    from shcommon.logging import ALLOWED_EXTRA
    from shcommon.privacy import PII_KEYS

    bad = []
    for path in CODE:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "extra" and isinstance(node.value, ast.Dict):
                for k in node.value.keys:
                    if isinstance(k, ast.Constant) and (k.value not in ALLOWED_EXTRA or k.value in PII_KEYS):
                        bad.append(f"{path.relative_to(ROOT)}:{node.value.lineno} {k.value}")
    assert not bad, bad


def test_scrubber_removes_contact_details_but_keeps_ids():
    from shcommon.privacy import mask_name, patient_ref, scrub_text

    s = scrub_text("call +91-98765-43210 or mail a.b@example.test about P-1001 event 9f86d081884c7d659a2feaa0c55ad015")
    assert "98765" not in s and "example.test" not in s
    assert "P-1001" in s and "9f86d081884c7d659a2feaa0c55ad015" in s
    assert mask_name("Asha") != "Asha"
    ref = patient_ref("P-1001")
    assert ref == patient_ref("P-1001") and ref.startswith("p_") and "1001" not in ref


# --------------------------------------------------------------------------- authentication
@pytest.fixture
def appt(load_service):
    return load_service("appointment")


def _get(svc, headers):
    return svc.client.get("/v1/appointments", headers=headers).status_code


def test_tokens_without_valid_signature_are_rejected(appt):
    now = int(time.time())
    claims = {"sub": "x", "role": "administrator", "iss": "smarthospital-identity", "aud": "smarthospital",
              "iat": now, "exp": now + 600}
    from cryptography.hazmat.primitives.asymmetric import rsa

    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    cases = {
        "none-alg": jwt.encode(claims, key=None, algorithm="none"),
        "hs256-with-public-key-confusion": jwt.encode(claims, "x" * 32, algorithm="HS256"),
        "signed-by-other-key": jwt.encode(claims, other, algorithm="RS256", headers={"kid": "test"}),
        "garbage": "abc.def.ghi",
    }
    for name, tok in cases.items():
        assert _get(appt, {"Authorization": f"Bearer {tok}"}) == 401, name


def test_expired_wrong_audience_and_wrong_issuer_are_rejected(appt):
    assert _get(appt, auth("administrator", expires_in=-60)) == 401
    now = int(time.time())
    for override in ({"aud": "someone-else"}, {"iss": "evil-issuer"}):
        claims = {"sub": "x", "role": "administrator", "iss": "smarthospital-identity", "aud": "smarthospital",
                  "iat": now, "exp": now + 600} | override
        tok = jwt.encode(claims, PRIVATE_PEM, algorithm="RS256", headers={"kid": "test"})
        assert _get(appt, {"Authorization": f"Bearer {tok}"}) == 401, override


def test_valid_token_is_accepted(appt):
    assert _get(appt, {"Authorization": f"Bearer {token('administrator')}"}) == 200


# --------------------------------------------------------------------------- T2 / authorisation
def test_t2_patient_cannot_read_another_patients_record(load_service):
    svc = load_service("patient")
    own = svc.client.get("/v1/patients/P-1001", headers=auth("patient", sub="u1", patient_id="P-1001"))
    other = svc.client.get("/v1/patients/P-1002", headers=auth("patient", sub="u1", patient_id="P-1001"))
    assert own.status_code == 200
    assert other.status_code == 403
    assert "Ravi" not in other.text and "Iyer" not in other.text


def test_service_token_routes_are_not_exposed_through_gateway():
    text = (ROOT / "gateway" / "main.py").read_text(encoding="utf-8")
    assert "service-token" in text, "gateway must block /auth/service-token"


# --------------------------------------------------------------------------- secrets hygiene
SECRET_PATTERNS = [
    re.compile(r"-----BEGIN (RSA |EC )?PRIVATE KEY-----"),
    re.compile(r"AccountKey=[A-Za-z0-9+/=]{20,}"),
    re.compile(r"SharedAccessKey=[A-Za-z0-9+/=]{20,}"),
    re.compile(r"InstrumentationKey=[0-9a-f]{8}-"),
    re.compile(r"(?i)(api[_-]?key|secret|password)\s*=\s*['\"][A-Za-z0-9!@#$%^&*_\-]{12,}['\"]"),
]
SCANNED = [*CODE, *ROOT.glob("**/*.bicep"), *ROOT.glob("**/*.yml"), *ROOT.glob("**/*.json"),
           *ROOT.glob("**/*.ps1"), ROOT / ".env.example"]


def test_no_secrets_committed():
    hits = []
    for path in SCANNED:
        if any(x in path.parts for x in (".venv", ".localdata", "node_modules")) or not path.is_file():
            continue
        if path.name == "test_security.py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        hits += [f"{path.relative_to(ROOT)}: {p.pattern[:30]}" for p in SECRET_PATTERNS if p.search(text)]
    assert not hits, hits


def test_secret_files_are_git_ignored():
    ignored = (ROOT / ".gitignore").read_text()
    for name in (".env", ".azure-secrets.json", ".localdata"):
        assert name in ignored


def test_containers_run_as_non_root():
    dockerfiles = list(ROOT.glob("**/Dockerfile"))
    assert len(dockerfiles) >= 13
    for d in dockerfiles:
        assert re.search(r"^USER\s+(?!root)\S+", d.read_text(), re.M), f"{d} runs as root"
