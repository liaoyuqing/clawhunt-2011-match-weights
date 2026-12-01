"""Signed caller identity: the S2-IAM stand-in.

The platform's IAM service is another ticket. Until it lands, a caller proves
who it is with one header:

    X-Principal: <agent_id>.<role>.<issued_at>.<key_id>.<signature>

where the signature is the hex HMAC-SHA256 of the string
"agent_id|role|issued_at|key_id" under the key named by key_id in the live key
ring: MATCH_IDENTITY_SIGNING_KEY (current) plus the optional
MATCH_IDENTITY_PREVIOUS_KEY. Rotation therefore moves the current value into
the previous slot and installs a new current value; callers that still present
the previous key id keep working until the rotation window ends, and any other
key id is refused. The header is verified with hmac.compare_digest, so a partial
match reveals nothing, and its timestamp must sit inside
+/-MATCH_IDENTITY_CLOCK_TOLERANCE_SECONDS of the server clock.

Two properties matter for this ticket:

* the role is part of the signed message, so a caller cannot rewrite it (for
  example to reach activation) without invalidating the signature;
* the permission set is looked up from the role catalogue, never read from a
  header, so a request cannot widen its own authority.

The key is mandatory at start up and re-read per request: if it disappears or
changes while the process is running, verification answers 503 instead of
falling back to an unauthenticated path.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import time
from dataclasses import dataclass
from typing import Mapping

from . import config
from .auth import Principal
from .errors import (
    ExpiredIdentityError,
    IdentityUnavailableError,
    InvalidIdentityError,
    LegacyIdentityHeaderError,
    MissingIdentityError,
    UnknownRoleError,
)

PART_COUNT = 5


@dataclass(frozen=True)
class SignedIdentity:
    """The claims carried by a verified X-Principal header."""

    agent_id: str
    role: str
    issued_at: int
    key_id: str
    signature: str


def signature_for(
    key: str, agent_id: str, role: str, issued_at: int, key_id: str
) -> str:
    """Hex HMAC-SHA256 over "agent_id|role|issued_at|key_id"."""
    message = "|".join((agent_id, role, str(issued_at), key_id))
    return hmac.new(
        key.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def signing_key_now(settings: config.Settings) -> str:
    """Return the live key, or refuse: never authenticate on a missing key."""
    captured = (settings.identity_signing_key or "").strip()
    current = (os.environ.get(config.IDENTITY_SIGNING_KEY_VAR) or "").strip()
    if not current or current != captured:
        raise IdentityUnavailableError(
            "the identity signing key is unavailable; refusing to authenticate",
            signing_key_configured=bool(current),
        )
    return current


def key_ring(settings: config.Settings) -> dict[str, str]:
    """Live key ring: current key id plus the optional previous one.

    Read per request, like the signed timestamps: a process that was started
    with one key must not keep accepting it after the operator rotates it, and
    a process whose current key vanished answers 503 rather than trusting the
    previous one.
    """
    current = signing_key_now(settings)
    current_id = (settings.identity_key_id or "").strip()
    live_id = (os.environ.get(config.IDENTITY_KEY_ID_VAR) or "").strip()
    if not current_id or live_id != current_id:
        raise IdentityUnavailableError(
            "the identity key id is unavailable; refusing to authenticate",
            key_id_configured=bool(live_id),
        )
    ring = {current_id: current}
    previous_key = (settings.identity_previous_key or "").strip()
    previous_id = (settings.identity_previous_key_id or "").strip()
    live_previous_key = (os.environ.get(config.IDENTITY_PREVIOUS_KEY_VAR) or "").strip()
    live_previous_id = (os.environ.get(config.IDENTITY_PREVIOUS_KEY_ID_VAR) or "").strip()
    if previous_key:
        if live_previous_key != previous_key or live_previous_id != previous_id:
            raise IdentityUnavailableError(
                "the previous identity key changed while running; refusing to authenticate",
                previous_key_configured=bool(live_previous_key),
            )
        ring[previous_id] = previous_key
    return ring


def reject_legacy_headers(headers: Mapping[str, str]) -> None:
    """Refuse the pre signature headers even when they accompany a valid one."""
    present = [name for name in config.LEGACY_IDENTITY_HEADERS if (headers.get(name) or "").strip()]
    if present:
        raise LegacyIdentityHeaderError(
            "legacy identity header(s) are not accepted: " + ", ".join(present),
            legacy_headers=present,
        )


def verify_principal(
    raw: str | None,
    *,
    settings: config.Settings,
    now: int | None = None,
) -> SignedIdentity:
    """Verify one X-Principal value, or raise the precise 401/403."""
    value = (raw or "").strip()
    if not value:
        raise MissingIdentityError(
            "missing signed identity header " + config.IDENTITY_PRINCIPAL_HEADER
        )
    parts = value.split(".")
    if len(parts) != PART_COUNT or not parts[0] or not parts[1] or not parts[3]:
        raise InvalidIdentityError(
            config.IDENTITY_PRINCIPAL_HEADER
            + " must be <agent_id>.<role>.<issued_at>.<key_id>.<signature>"
        )
    agent_id, role, raw_issued_at, key_id, signature = parts
    if "|" in agent_id or "|" in role:
        raise InvalidIdentityError("identity claims must not contain the field separator")
    try:
        issued_at = int(raw_issued_at)
    except ValueError as exc:
        raise InvalidIdentityError("identity issued_at is not an integer") from exc
    tolerance = settings.identity_clock_tolerance
    if tolerance is None:
        raise IdentityUnavailableError(
            "the identity clock tolerance is unavailable; refusing to authenticate"
        )
    moment = int(time.time()) if now is None else int(now)
    skew = moment - issued_at
    if abs(skew) > tolerance:
        raise ExpiredIdentityError(
            "identity timestamp is outside the accepted window",
            clock_skew_seconds=skew,
            tolerance_seconds=tolerance,
        )
    ring = key_ring(settings)
    key = ring.get(key_id)
    if key is None:
        raise InvalidIdentityError(
            "unknown identity key id", key_id=key_id, known_key_ids=sorted(ring)
        )
    expected = signature_for(key, agent_id, role, issued_at, key_id)
    # Compare bytes: a non ASCII signature must answer 401, not raise TypeError.
    if not hmac.compare_digest(expected.encode("utf-8"), signature.encode("utf-8")):
        raise InvalidIdentityError("identity signature does not match its claims")
    if role not in config.ROLE_PERMISSIONS:
        raise UnknownRoleError(
            "unknown role: " + role,
            role=role,
            allowed_roles=sorted(config.ROLE_PERMISSIONS),
        )
    return SignedIdentity(
        agent_id=agent_id, role=role, issued_at=issued_at, key_id=key_id, signature=signature
    )


def principal_from_request(
    headers: Mapping[str, str],
    *,
    settings: config.Settings,
    now: int | None = None,
) -> Principal:
    """Verify the caller and attach the tenant the request acts inside."""
    reject_legacy_headers(headers)
    identity = verify_principal(
        headers.get(config.IDENTITY_PRINCIPAL_HEADER), settings=settings, now=now
    )
    org_id = (headers.get("X-Org-Id") or "").strip()
    if not org_id:
        raise MissingIdentityError("missing tenant organisation header")
    site_id = (headers.get("X-Site-Id") or "").strip()
    if not site_id:
        raise MissingIdentityError("missing tenant site header")
    return Principal(
        actor_id=identity.agent_id,
        role=identity.role,
        permissions=config.ROLE_PERMISSIONS[identity.role],
        org_id=org_id,
        site_id=site_id,
        request_id=(headers.get("X-Request-Id") or "").strip() or None,
    )
