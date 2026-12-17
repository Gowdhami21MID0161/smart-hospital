"""Structured JSON logging following the schema in section 7.4 of the case study.

Personal data guard: keys listed in privacy.PII_KEYS are dropped and phone/e-mail
patterns are masked, so a careless log call cannot leak patient identity."""
from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone

from .context import correlation_id_var, user_role_var
from .privacy import PII_KEYS, scrub_text

_SERVICE = "unknown-service"
_STD_ATTRS = set(vars(logging.makeLogRecord({})).keys()) | {"message", "asctime", "taskName"}
ALLOWED_EXTRA = {
    "detail", "patient_ref", "user_role", "operation", "duration_ms", "status", "error_code", "audit",
    "event_type", "event_id", "topic", "subscription", "delivery_count", "agent", "tool", "rule",
    "outcome", "resource_type", "resource_id", "action", "purpose", "actor", "reason", "department",
    "channel", "count", "attempt", "target", "intent", "approval_id", "wait_ms", "urgency",
    "dependency", "state", "kind", "order_id", "appointment_id", "encounter_id", "invoice_id",
    "admission_id", "prescription_id", "alert_id", "notification_id", "bed_id", "slot_id",
    "doctor_id", "test", "flag", "source", "level", "correlation_id_override", "tokens",
    "deployment", "hits", "index", "session_id", "summary_id", "drug_id", "ward", "amount",
}


def _trace_ids() -> tuple[str | None, str | None]:
    try:
        from opentelemetry import trace

        ctx = trace.get_current_span().get_span_context()
        if ctx and ctx.is_valid:
            return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")
    except Exception:  # pragma: no cover - telemetry optional
        pass
    return None, None


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        trace_id, span_id = _trace_ids()
        out = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "level": record.levelname,
            "service": _SERVICE,
            "event": scrub_text(record.getMessage()),
            "trace_id": trace_id,
            "span_id": span_id,
            "correlation_id": correlation_id_var.get(),
        }
        role = user_role_var.get()
        if role:
            out["user_role"] = role
        for key, val in record.__dict__.items():
            if key in _STD_ATTRS or key.startswith("_"):
                continue
            if key in PII_KEYS:
                continue  # never log personal data
            if key in ALLOWED_EXTRA:
                out[key] = scrub_text(val) if key == "detail" and isinstance(val, str) else val
        if record.exc_info:
            # exception type and stack only; messages are scrubbed
            out["exception"] = scrub_text(self.formatException(record.exc_info))
        return json.dumps(out, default=str)


class ContextFilter(logging.Filter):
    """Adds correlation id and role as record attributes so the Azure Monitor
    exporter puts them into customDimensions (Properties)."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = correlation_id_var.get()
        if not hasattr(record, "user_role"):
            record.user_role = user_role_var.get()
        for key in list(record.__dict__.keys()):
            if key in PII_KEYS and key not in _STD_ATTRS:
                delattr(record, key)
        return True


def setup_logging(service_name: str, level: str = "INFO") -> None:
    global _SERVICE
    _SERVICE = service_name
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    handler.addFilter(ContextFilter())
    for name in ("sh", "sh.audit"):
        lg = logging.getLogger(name)
        lg.handlers = [handler]
        lg.setLevel(level)
        lg.propagate = False
        lg.addFilter(ContextFilter())
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)


def get_logger(name: str = "sh") -> logging.Logger:
    return logging.getLogger(name if name.startswith("sh") else f"sh.{name}")


log = logging.getLogger("sh")
audit_log = logging.getLogger("sh.audit")
