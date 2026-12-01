"""Audit port: the S2-AUDIT ticket boundary.

The audit service is owned by another ticket and is not available yet, so this
module ships two implementations of the same port: one writing the S2-AUDIT
envelope into a local table (the default) and one that records nothing. Wiring
the real service later means adding a third class, not touching any service
code.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from sqlalchemy.orm import Session

from .models import AuditLog


@dataclass(frozen=True)
class AuditEvent:
    """The S2-AUDIT envelope: who did what, to which row, before and after."""

    event: str
    actor_id: str
    org_id: str
    site_id: str
    target_type: str
    target_id: str
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    request_id: str | None = None


class AuditPort(Protocol):
    def record(self, event: AuditEvent) -> None:
        """Persist one audit event inside the caller's transaction."""


class DbAuditSink:
    """Default sink: same envelope, written to the local audit_log table.

    It flushes but never commits; the audit row lands in the same transaction as
    the state change, so a rolled back activation leaves no audit trail behind.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def record(self, event: AuditEvent) -> None:
        self._session.add(
            AuditLog(
                org_id=event.org_id,
                site_id=event.site_id,
                created_by=event.actor_id,
                event=event.event,
                actor_id=event.actor_id,
                target_type=event.target_type,
                target_id=event.target_id,
                before=event.before,
                after=event.after,
                request_id=event.request_id,
            )
        )
        self._session.flush()


class NullAuditSink:
    """Sink used when MATCH_AUDIT_SINK=null; useful for read only deployments."""

    def record(self, event: AuditEvent) -> None:
        return None


def build_sink(session: Session, name: str = "db") -> AuditPort:
    if name == "null":
        return NullAuditSink()
    if name == "db":
        return DbAuditSink(session)
    raise ValueError("unsupported audit sink: " + name)
