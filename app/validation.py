"""Strict validation of every number the scoring kernel consumes.

The rules live in this module and nowhere else: the API write path, the replay
path and the tests call the same functions, so a value that was refused once can
not come back through a stored snapshot.

Rules fixed for algo version match-scoring/1.0.0:

* weights: exactly the six factor keys, every value a finite number in [0, 1],
  no unknown key and no missing key; the sum is compared with Decimal
  arithmetic against 1 with an absolute tolerance (default 0.001), never with a
  float accumulation;
* penalties: only the blocks *exposure* and *recent_reject*, only the keys those
  blocks define, rate and cap finite numbers in [0, 1], threshold and window_days
  non negative integers, enabled a boolean;
* features: exactly the six factor keys, every value a finite number in [0, 1].
  NaN, Infinity, booleans and out of range values raise, so a dirty upstream
  payload answers 422 instead of being silently zeroed;
* score: clamped to [0, 1] and rounded half up to six decimals, so a stored
  score can never be negative and never exceed one, even when the weights sum
  to 1.001 (the tolerance limit) and every feature is 1.0.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Mapping

from .errors import MissingFeatureError

#: The six factors the requirement names, in their canonical order.
WEIGHT_KEYS: tuple[str, ...] = (
    "supply_demand",
    "industry_chain",
    "semantic",
    "market_geo",
    "activity",
    "historical",
)

#: Requirement baseline: these six values sum to exactly 1.00.
DEFAULT_WEIGHTS: dict[str, str] = {
    "supply_demand": "0.35",
    "industry_chain": "0.20",
    "semantic": "0.20",
    "market_geo": "0.10",
    "activity": "0.10",
    "historical": "0.05",
}

PENALTY_BLOCKS: tuple[str, ...] = ("exposure", "recent_reject")
PENALTY_KEYS: dict[str, tuple[str, ...]] = {
    "exposure": ("enabled", "threshold", "rate", "cap"),
    "recent_reject": ("enabled", "window_days", "rate", "cap"),
}

ZERO = Decimal("0")
ONE = Decimal("1")
#: Six decimal places, matching the NUMERIC(12, 6) column that stores the score.
SCORE_SCALE = Decimal("0.000001")


class SnapshotError(ValueError):
    """Raised when a weight, penalty or feature payload is out of contract."""


def to_decimal(value: Any, field: str) -> Decimal:
    """Convert a JSON scalar to Decimal without ever going through float math.

    JSON numbers arrive as int or float; a float is converted from its shortest
    round trip repr, which is exactly the literal the client wrote, so 0.35
    becomes Decimal("0.35") and not 0.35000000000000003. Booleans, nulls and
    NaN/Infinity are refused: a flag is not a weight and an infinity has no
    place in a stored score.
    """
    if isinstance(value, bool) or value is None:
        raise SnapshotError(field + " must be a decimal number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
        if value != value:
            raise SnapshotError(field + " must not be NaN")
        result = Decimal(repr(value))
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise SnapshotError(field + " is empty")
        try:
            result = Decimal(text)
        except InvalidOperation as exc:
            raise SnapshotError(field + " is not a decimal number: " + value) from exc
    else:
        raise SnapshotError(field + " has unsupported type " + type(value).__name__)
    if not result.is_finite():
        raise SnapshotError(field + " must be finite")
    return result


def normalise_weights(raw: Mapping[str, Any] | None) -> dict[str, Decimal]:
    """Validate the six weights and return them as Decimals.

    Missing key, unknown key and out of range value are all rejected: a partial
    weight set would silently change what an old run means.
    """
    if not isinstance(raw, Mapping):
        raise SnapshotError("weights must be a JSON object with the six factor keys")
    unknown = sorted(set(raw) - set(WEIGHT_KEYS))
    if unknown:
        raise SnapshotError("unknown weight key(s): " + ", ".join(unknown))
    missing = [key for key in WEIGHT_KEYS if key not in raw]
    if missing:
        raise SnapshotError("missing weight key(s): " + ", ".join(missing))
    weights: dict[str, Decimal] = {}
    for key in WEIGHT_KEYS:
        value = to_decimal(raw[key], "weights." + key)
        if value < ZERO or value > ONE:
            raise SnapshotError(
                "weights." + key + " must be between 0 and 1, got " + format(value, "f")
            )
        weights[key] = value
    return weights


def weights_sum(weights: Mapping[str, Decimal]) -> Decimal:
    """Exact Decimal sum of the six weights; never a float accumulation."""
    total = ZERO
    for key in WEIGHT_KEYS:
        total += weights[key]
    return total


def weights_within_tolerance(weights: Mapping[str, Decimal], tolerance: Decimal) -> bool:
    """True when the six weights sum to 1 with an absolute error of tolerance."""
    if tolerance < ZERO:
        raise SnapshotError("tolerance must not be negative")
    return abs(weights_sum(weights) - ONE) <= tolerance


def weights_to_json(weights: Mapping[str, Decimal]) -> dict[str, str]:
    return {key: format(weights[key], "f") for key in WEIGHT_KEYS}


def normalise_penalties(raw: Mapping[str, Any] | None, defaults: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the two penalty blocks and return a JSON safe copy.

    Unknown block names and unknown keys inside a block are rejected so a typo
    can not silently disable a penalty that an old run depended on. rate and cap
    are bounded to [0, 1]: an unbounded cap could swallow a whole score, and a
    rate above one would be a programming error rather than a policy.
    """
    source: Mapping[str, Any] = {} if raw is None else raw
    if not isinstance(source, Mapping):
        raise SnapshotError("penalties must be a JSON object")
    unknown = sorted(set(source) - set(PENALTY_BLOCKS))
    if unknown:
        raise SnapshotError("unknown penalty block(s): " + ", ".join(unknown))
    cleaned: dict[str, Any] = {}
    for block in PENALTY_BLOCKS:
        incoming = source.get(block, {})
        if not isinstance(incoming, Mapping):
            raise SnapshotError("penalties." + block + " must be an object")
        merged = dict(defaults[block])
        merged.update(incoming)
        unknown_keys = sorted(set(merged) - set(PENALTY_KEYS[block]))
        if unknown_keys:
            raise SnapshotError(
                "unknown key(s) in penalties." + block + ": " + ", ".join(unknown_keys)
            )
        enabled = merged["enabled"]
        if not isinstance(enabled, bool):
            raise SnapshotError("penalties." + block + ".enabled must be a boolean")
        rate = to_decimal(merged["rate"], "penalties." + block + ".rate")
        cap = to_decimal(merged["cap"], "penalties." + block + ".cap")
        if rate < ZERO or rate > ONE:
            raise SnapshotError(
                "penalties." + block + ".rate must be between 0 and 1, got " + format(rate, "f")
            )
        if cap < ZERO or cap > ONE:
            raise SnapshotError(
                "penalties." + block + ".cap must be between 0 and 1, got " + format(cap, "f")
            )
        block_out: dict[str, Any] = {"enabled": enabled}
        if block == "exposure":
            threshold = merged["threshold"]
            if isinstance(threshold, bool) or not isinstance(threshold, int) or threshold < 0:
                raise SnapshotError("penalties.exposure.threshold must be a non negative integer")
            block_out["threshold"] = threshold
        else:
            window = merged["window_days"]
            if isinstance(window, bool) or not isinstance(window, int) or window < 1:
                raise SnapshotError("penalties.recent_reject.window_days must be a positive integer")
            block_out["window_days"] = window
        block_out["rate"] = format(rate, "f")
        block_out["cap"] = format(cap, "f")
        cleaned[block] = block_out
    return cleaned


def normalise_features(raw: Mapping[str, Any] | None, candidate_id: str) -> dict[str, Decimal]:
    """Validate the six feature values of one candidate into Decimals.

    Out of range, NaN, Infinity and non numeric values are refused instead of
    clamped: a feature of 1.7 means the upstream contract was broken, and hiding
    that behind a clamp would make the stored score unexplainable.
    """
    if not isinstance(raw, Mapping):
        raise SnapshotError("candidate " + candidate_id + " has no features object")
    unknown = sorted(set(raw) - set(WEIGHT_KEYS))
    if unknown:
        raise SnapshotError(
            "candidate " + candidate_id + " has unknown feature(s): " + ", ".join(unknown)
        )
    missing = [key for key in WEIGHT_KEYS if key not in raw]
    if missing:
        raise SnapshotError("candidate " + candidate_id + " misses feature " + ", ".join(missing))
    features: dict[str, Decimal] = {}
    for key in WEIGHT_KEYS:
        value = to_decimal(raw[key], "candidate " + candidate_id + " feature " + key)
        if value < ZERO or value > ONE:
            raise SnapshotError(
                "candidate " + candidate_id + " feature " + key
                + " is outside 0..1: " + format(value, "f")
            )
        features[key] = value
    return features


def normalise_features_allow_missing(
    raw: Mapping[str, Any] | None, candidate_id: str, allow_missing: bool = False
) -> tuple[dict[str, Decimal], list[str]]:
    """Validate candidate features, failing closed on a missing key.

    A snapshot that lacks a factor means the stored data drifted or was
    corrupted; silently scoring it as zero would change what the historical
    recommendation means. So a missing key raises MissingFeatureError (mapped to
    422 with the offending keys in details) unless the caller explicitly passes
    allow_missing=True, which is reserved for replaying a snapshot that predates
    a factor. Even then the missing keys are returned, ordered like WEIGHT_KEYS,
    so the report can name them. Unknown keys, non numeric values and values
    outside 0..1 are refused in both modes.
    """
    if not isinstance(raw, Mapping):
        raise SnapshotError("candidate " + candidate_id + " has no features object")
    unknown = sorted(set(raw) - set(WEIGHT_KEYS))
    if unknown:
        raise SnapshotError(
            "candidate " + candidate_id + " has unknown feature(s): " + ", ".join(unknown)
        )
    features: dict[str, Decimal] = {}
    missing: list[str] = []
    for key in WEIGHT_KEYS:
        if key not in raw:
            missing.append(key)
            features[key] = ZERO
            continue
        value = to_decimal(raw[key], "candidate " + candidate_id + " feature " + key)
        if value < ZERO or value > ONE:
            raise SnapshotError(
                "candidate " + candidate_id + " feature " + key
                + " is outside 0..1: " + format(value, "f")
            )
        features[key] = value
    if missing and not allow_missing:
        raise MissingFeatureError(missing, candidate_id=candidate_id)
    return features, missing


def clamp_score(value: Decimal) -> tuple[Decimal, bool, bool]:
    """Clamp a raw score to [0, 1] and round half up to six decimals.

    Returns the stored score plus the two flags kept in factors: floored_at_zero
    and capped_at_one. Both bounds are reachable: a large penalty drives the raw
    value below zero, and a weight set summing to 1.001 with every feature at 1.0
    drives it above one.
    """
    if not value.is_finite():
        raise SnapshotError("score must be finite")
    floored = value < ZERO
    capped = value > ONE
    bounded = ZERO if floored else (ONE if capped else value)
    return bounded.quantize(SCORE_SCALE, rounding=ROUND_HALF_UP), floored, capped