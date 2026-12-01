"""Caller identity and permission checks.

S2-IAM is another ticket. Until it lands, the API trusts the two headers the
platform's gateway stamps on the request (actor id and permission list). The
check is deliberately a single function so replacing the source of truth with a
token introspection call touches one place.
"""
from __future__ import annotations

from dataclasses import dataclass

from .errors import ForbiddenError, UnauthorizedError

PERMISSION_WILDCARD = "*"


@dataclass(frozen=True)
class Principal:
    """The authenticated operator plus the tenant they act inside."""

    actor_id: str
    permissions: frozenset[str]
    org_id: str
    site_id: str
    request_id: str | None = None

    def has(self, permission: str) -> bool:
        return permission in self.permissions or PERMISSION_WILDCARD in self.permissions


def permissions_from_header(raw: str | None) -> frozenset[str]:
    if not raw:
        return frozenset()
    parts = [item.strip() for item in raw.split(",")]
    return frozenset(item for item in parts if item)


def principal_from_headers(
    *,
    actor_id: str | None,
    permissions: str | None,
    org_id: str | None,
    site_id: str | None,
    request_id: str | None = None,
) -> Principal:
    actor = (actor_id or "").strip()
    if not actor:
        raise UnauthorizedError("missing actor identity header")
    org = (org_id or "").strip()
    if not org:
        raise UnauthorizedError("missing tenant organisation header")
    site = (site_id or "").strip()
    if not site:
        raise UnauthorizedError("missing tenant site header")
    return Principal(
        actor_id=actor,
        permissions=permissions_from_header(permissions),
        org_id=org,
        site_id=site,
        request_id=request_id,
    )


def require(principal: Principal, permission: str) -> None:
    """Raise 403 unless the principal holds the permission."""
    if not principal.has(permission):
        raise ForbiddenError(
            "permission required: " + permission, required_permission=permission
        )
