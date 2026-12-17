"""Request-scoped context (correlation id, caller role) shared by logs, spans and outgoing calls."""
from __future__ import annotations

import contextvars
import uuid

correlation_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("correlation_id", default=None)
user_role_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("user_role", default=None)


def new_correlation_id() -> str:
    return "c-" + uuid.uuid4().hex[:12]


def get_correlation_id() -> str:
    cid = correlation_id_var.get()
    if not cid:
        cid = new_correlation_id()
        correlation_id_var.set(cid)
    return cid


def set_correlation_id(cid: str | None) -> None:
    correlation_id_var.set(cid or new_correlation_id())


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"
