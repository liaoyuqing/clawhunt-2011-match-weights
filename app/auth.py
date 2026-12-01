"""Caller identity and permission checks.

The signature is verified in :mod:'app.identity'; this module only carries the
resulting principal and the one permission gate every handler uses. Keeping the
gate in one function is what makes an operation's authority auditable: the role
catalogue lives in :mod:'app.config', never in the request.
"""
from __future__ import annotations

from dataclasses import dataclass

from .errors import ForbiddenError

PERMISSION_WILDCARD = "*"


@dataclass(frozen=True)
class Principal:
    """The authenticated operator plus the tenant they act inside."""

    actor_id: str
    permissions: frozenset[str]
    org_id: str
    site_id: str
    request_id: str | None = None
    role: str | None = None

    def has(self, permission: str) -> bool:
        return permission in self.permissions or PERMISSION_WILDCARD in self.permissions


def require(principal: Principal, permission: str) -> None:
    """Raise 403 unless the principal holds the permission."""
    if not principal.has(permission):
        raise ForbiddenError(
            "permission required: " + permission, required_permission=permission
        )
