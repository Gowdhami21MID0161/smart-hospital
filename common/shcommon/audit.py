"""Audit trail for every read or write of restricted (clinical) data."""
from __future__ import annotations

import logging

from sqlalchemy.orm import Session

from .auth import Principal
from .context import get_correlation_id
from .db import AuditLog
from .privacy import patient_ref

audit_log = logging.getLogger("sh.audit")


def audit(session: Session, principal: Principal | None, action: str, resource_type: str,
          resource_id: str | None = None, patient_id: str | None = None, purpose: str | None = None,
          source_ip: str | None = None, allowed: bool = True) -> None:
    actor = principal.sub if principal else "system"
    role = principal.role if principal else "system"
    pref = patient_ref(patient_id)
    session.add(AuditLog(actor=actor, role=role, action=action, resource_type=resource_type,
                         resource_id=resource_id, patient_ref=pref, purpose=purpose or "care",
                         source_ip=source_ip, correlation_id=get_correlation_id(), allowed=allowed))
    audit_log.info("audit.record", extra={"audit": True, "actor": actor, "user_role": role, "action": action,
                                          "resource_type": resource_type, "resource_id": resource_id,
                                          "patient_ref": pref, "purpose": purpose or "care"})
