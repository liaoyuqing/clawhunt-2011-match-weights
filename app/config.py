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

#: Requirement text: the sum of the six weights must reach 1 with an error of at
#: most 0.001 on either side.
DEFAULT_SUM_TOLERANCE = Decimal("0.001")

WEIGHT_WRITE_PERMISSION = "match.weight.write"
WEIGHT_READ_PERMISSION = "match.weight.read"
WEIGHT_ACTIVATE_PERMISSION = "match.weight.activate"
RUN_EXECUTE_PERMISSION = "match.run.execute"
RUN_READ_PERMISSION = "match.run.read"

#: Integration points owned by other tickets. They are stubs here and are
#: documented in README so the wiring is a one line swap when they land.
S2_AUDIT_ENDPOINT_VAR = "S2_AUDIT_ENDPOINT"
S2_IAM_HEADER_ACTOR = "X-Actor-Id"
S2_IAM_HEADER_PERMISSIONS = "X-Permissions"


@dataclass(frozen=True)
class Settings:
    """Immutable view of the process configuration."""

    sum_tolerance: Decimal = DEFAULT_SUM_TOLERANCE
    audit_sink: str = "db"
    max_page_size: int = 200
    default_page_size: int = 50


def settings_from_env(environ: Mapping[str, str] | None = None) -> Settings:
    """Build :class:'Settings' from the environment, validating as we go."""
    env = os.environ if environ is None else environ
    raw_tolerance = (env.get(TOLERANCE_VAR) or "").strip()
    tolerance = DEFAULT_SUM_TOLERANCE
    if raw_tolerance:
        tolerance = Decimal(raw_tolerance)
        if tolerance < 0:
            raise RuntimeError(TOLERANCE_VAR + " must not be negative")
    sink = (env.get(AUDIT_SINK_VAR) or "db").strip().lower()
    if sink not in {"db", "null"}:
        raise RuntimeError(AUDIT_SINK_VAR + " must be db or null")
    return Settings(sum_tolerance=tolerance, audit_sink=sink)
