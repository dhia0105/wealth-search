import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.models import AuditEvent
from app.observability import client_ip_hash_var, request_id_var


def record_audit(
    session: Session,
    action: str,
    resource_type: str,
    resource_id: uuid.UUID | None,
    *,
    advisor_id: uuid.UUID | None,
    **details: Any,
) -> None:
    """Add an audit entry to the current transaction; the caller commits.

    `advisor_id` is the advisor who acted (or owns the resource, for background jobs).
    Never put personal data (names, emails, document text, search queries) in `details`:
    audit entries are kept after the client is deleted.
    """
    session.add(
        AuditEvent(
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            advisor_id=advisor_id,
            request_id=request_id_var.get(),
            # Hashed by RequestContextMiddleware with the app's AUDIT_IP_KEY; None outside
            # requests (worker, admin CLI) and when no key is configured.
            client_ip=client_ip_hash_var.get(),
            details=details,
        )
    )
