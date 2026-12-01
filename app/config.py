"""Runtime settings.

Every value that could differ between environments is read from an environment
variable; nothing sensitive has a default. The only defaults kept in code are
the ones the requirement itself fixes: the six weight names, their initial
values and the activation tolerance.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping

DATABASE_URL_VAR = "MATCH_DATABASE_URL"
TEST_DATABASE_URL_VAR = "MATCH_TEST_DATABASE_URL"
TOLERANCE_VAR = "MATCH_WEIGHT_SUM_TOLERANCE"
AUDIT_SINK_VAR = "MATCH_AUDIT_SINK"

#: Signed caller identity. The key is mandatory: a match service that starts
#: without one could authenticate nobody, so it refuses to start instead.
IDENTITY_SIGNING_KEY_VAR = "MATCH_IDENTITY_SIGNING_KEY"
IDENTITY_KEY_ID_VAR = "MATCH_IDENTITY_KEY_ID"
IDENTITY_PREVIOUS_KEY_VAR = "MATCH_IDENTITY_PREVIOUS_KEY"
IDENTITY_PREVIOUS_KEY_ID_VAR = "MATCH_IDENTITY_PREVIOUS_KEY_ID"
IDENTITY_CLOCK_TOLERANCE_VAR = "MATCH_IDENTITY_CLOCK_TOLERANCE_SECONDS"
IDENTITY_PRINCIPAL_HEADER = "X-Principal"
IDENTITY_MIN_TOLERANCE_SECONDS = 1
IDENTITY_MAX_TOLERANCE_SECONDS = 300

#: Headers from the pre signature integration. They are refused, never trusted.
LEGACY_IDENTITY_HEADERS = ("X-Actor-Id", "X-Permissions", "X-Role", "X-Roles")

#: Requirement text: the sum of the six weights must reach 1 with an error of at
#: most 0.001 on either side.
DEFAULT_SUM_TOLERANCE = Decimal("0.001")

WEIGHT_WRITE_PERMISSION = "match.weight.write"
WEIGHT_READ_PERMISSION = "match.weight.read"
WEIGHT_ACTIVATE_PERMISSION = "match.weight.activate"
RUN_EXECUTE_PERMISSION = "match.run.execute"
RUN_READ_PERMISSION = "match.run.read"

#: S2-IAM will own the role catalogue. Until it lands these two roles are the
#: whole catalogue, and the permission sets are fixed here rather than supplied
#: by the caller: a request can never widen its own authority.
ROLE_OPS_SUPERVISOR = "ops_supervisor"
ROLE_MATCH_ADMIN = "match_admin"
ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    ROLE_OPS_SUPERVISOR: frozenset(
        {
            WEIGHT_WRITE_PERMISSION,
            WEIGHT_READ_PERMISSION,
            WEIGHT_ACTIVATE_PERMISSION,
            RUN_READ_PERMISSION,
        }
    ),
    ROLE_MATCH_ADMIN: frozenset(
        {
            WEIGHT_WRITE_PERMISSION,
            WEIGHT_READ_PERMISSION,
            RUN_EXECUTE_PERMISSION,
            RUN_READ_PERMISSION,
        }
    ),
}

#: Integration points owned by other tickets.
S2_AUDIT_ENDPOINT_VAR = "S2_AUDIT_ENDPOINT"


class ConfigError(RuntimeError):
    """The process cannot run with the configuration it was given."""


@dataclass(frozen=True)
class Settings:
    """Immutable view of the process configuration."""

    sum_tolerance: Decimal = DEFAULT_SUM_TOLERANCE
    audit_sink: str = "db"
    max_page_size: int = 200
    default_page_size: int = 50
    identity_signing_key: str | None = None
    identity_key_id: str | None = None
    identity_previous_key: str | None = None
    identity_previous_key_id: str | None = None
    identity_clock_tolerance: int | None = None


def validate_identity_settings(settings: Settings) -> Settings:
    """Refuse a start up that cannot verify anybody.

    Both values are mandatory and neither has a default: a guessed clock
    tolerance silently widens the replay window, and an absent key would make
    every request unauthenticated. Called by the factory and by the env loader.
    """
    key = (settings.identity_signing_key or "").strip()
    if not key:
        raise ConfigError(
            IDENTITY_SIGNING_KEY_VAR
            + " is required: set it to the shared secret that signs callers"
        )
    key_id = (settings.identity_key_id or "").strip()
    if not key_id:
        raise ConfigError(
            IDENTITY_KEY_ID_VAR
            + " is required: set it to the identifier carried in X-Principal"
        )
    previous_key = (settings.identity_previous_key or "").strip()
    previous_key_id = (settings.identity_previous_key_id or "").strip()
    if previous_key and not previous_key_id:
        raise ConfigError(
            IDENTITY_PREVIOUS_KEY_ID_VAR
            + " is required when "
            + IDENTITY_PREVIOUS_KEY_VAR
            + " is set"
        )
    if previous_key_id and not previous_key:
        raise ConfigError(
            IDENTITY_PREVIOUS_KEY_VAR
            + " is required when "
            + IDENTITY_PREVIOUS_KEY_ID_VAR
            + " is set"
        )
    if previous_key_id and previous_key_id == key_id:
        raise ConfigError(
            IDENTITY_PREVIOUS_KEY_ID_VAR + " must differ from " + IDENTITY_KEY_ID_VAR
        )
    tolerance = settings.identity_clock_tolerance
    if tolerance is None:
        raise ConfigError(
            IDENTITY_CLOCK_TOLERANCE_VAR
            + " is required: set it to the accepted clock skew in seconds ("
            + str(IDENTITY_MIN_TOLERANCE_SECONDS)
            + "-"
            + str(IDENTITY_MAX_TOLERANCE_SECONDS)
            + ")"
        )
    if isinstance(tolerance, bool) or not isinstance(tolerance, int):
        raise ConfigError(IDENTITY_CLOCK_TOLERANCE_VAR + " must be an integer number of seconds")
    if not IDENTITY_MIN_TOLERANCE_SECONDS <= tolerance <= IDENTITY_MAX_TOLERANCE_SECONDS:
        raise ConfigError(
            IDENTITY_CLOCK_TOLERANCE_VAR
            + " must be between "
            + str(IDENTITY_MIN_TOLERANCE_SECONDS)
            + " and "
            + str(IDENTITY_MAX_TOLERANCE_SECONDS)
            + " seconds, got "
            + str(tolerance)
        )
    return settings


def settings_from_env(environ: Mapping[str, str] | None = None) -> Settings:
    """Build :class:'Settings' from the environment, validating as we go."""
    env = os.environ if environ is None else environ
    raw_tolerance = (env.get(TOLERANCE_VAR) or "").strip()
    tolerance = DEFAULT_SUM_TOLERANCE
    if raw_tolerance:
        tolerance = Decimal(raw_tolerance)
        if tolerance < 0:
            raise ConfigError(TOLERANCE_VAR + " must not be negative")
    sink = (env.get(AUDIT_SINK_VAR) or "db").strip().lower()
    if sink not in {"db", "null"}:
        raise ConfigError(AUDIT_SINK_VAR + " must be db or null")
    raw_key = (env.get(IDENTITY_SIGNING_KEY_VAR) or "").strip()
    raw_key_id = (env.get(IDENTITY_KEY_ID_VAR) or "").strip()
    raw_previous_key = (env.get(IDENTITY_PREVIOUS_KEY_VAR) or "").strip()
    raw_previous_key_id = (env.get(IDENTITY_PREVIOUS_KEY_ID_VAR) or "").strip()
    raw_clock = (env.get(IDENTITY_CLOCK_TOLERANCE_VAR) or "").strip()
    clock: int | None = None
    if raw_clock:
        try:
            clock = int(raw_clock)
        except ValueError as exc:
            raise ConfigError(
                IDENTITY_CLOCK_TOLERANCE_VAR + " must be an integer number of seconds"
            ) from exc
    return validate_identity_settings(
        Settings(
            sum_tolerance=tolerance,
            audit_sink=sink,
            identity_signing_key=raw_key or None,
            identity_key_id=raw_key_id or None,
            identity_previous_key=raw_previous_key or None,
            identity_previous_key_id=raw_previous_key_id or None,
            identity_clock_tolerance=clock,
        )
    )
