"""Deterministic scoring kernel.

Everything in this module is a pure function of its arguments. Numbers travel as
decimal strings from the database snapshot to the arithmetic and back, so a
replay cannot drift: no binary floating point is involved anywhere on the path.

The scoring formula, fixed for algo version match-scoring/1.0.0:

    base      = sum(weight[k] * feature[k]) for the six weight keys
    penalty_e = min(rate_e * max(0, exposure_count - threshold), cap_e)
    penalty_r = min(rate_r * recent_reject_count, cap_r)
    score     = round_half_up(max(0, base - penalty_e - penalty_r), 6)

Candidates are ordered by score descending and, on a tie, by candidate id
ascending; the position column stores 1..n of that order.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Sequence

ALGO_VERSION = "match-scoring/1.0.0"
SNAPSHOT_SCHEMA = "match-run-snapshot/1"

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

#: Exposure penalty and recent rejection penalty parameters. Both are capped so
#: a single repeated candidate can not be pushed below zero.
DEFAULT_PENALTIES: dict[str, Any] = {
    "exposure": {
        "enabled": True,
        "threshold": 3,
        "rate": "0.020",
        "cap": "0.100",
    },
    "recent_reject": {
        "enabled": True,
        "window_days": 14,
        "rate": "0.050",
        "cap": "0.200",
    },
}

ZERO = Decimal("0")
ONE = Decimal("1")
#: Six decimal places, matching the NUMERIC(12, 6) column that stores the score.
SCORE_SCALE = Decimal("0.000001")
#: Twelve decimal places for the per factor contributions kept in factors JSON.
FACTOR_SCALE = Decimal("0.000000000001")


class SnapshotError(ValueError):
    """Raised when a weight, penalty or snapshot payload is malformed."""


def to_decimal(value: Any, field: str) -> Decimal:
    """Convert a JSON scalar to Decimal without ever going through float math.

    JSON numbers arrive as int or float; a float is converted from its shortest
    round trip repr, which is exactly the literal the client wrote, so 0.35
    becomes Decimal("0.35") and not 0.35000000000000003.
    """
    if isinstance(value, bool) or value is None:
        raise SnapshotError(field + " must be a decimal number")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, float):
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


def dec_text(value: Decimal, scale: Decimal = FACTOR_SCALE) -> str:
    """Render a Decimal as a fixed point string; the only JSON representation."""
    return format(value.quantize(scale, rounding=ROUND_HALF_UP), "f")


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
            raise SnapshotError("weights." + key + " must be between 0 and 1")
        weights[key] = value
    return weights


def weights_sum(weights: Mapping[str, Decimal]) -> Decimal:
    total = ZERO
    for key in WEIGHT_KEYS:
        total += weights[key]
    return total


def weights_within_tolerance(weights: Mapping[str, Decimal], tolerance: Decimal) -> bool:
    """True when the six weights sum to 1 with an absolute error of tolerance."""
    return abs(weights_sum(weights) - ONE) <= tolerance


def weights_to_json(weights: Mapping[str, Decimal]) -> dict[str, str]:
    return {key: format(weights[key], "f") for key in WEIGHT_KEYS}


def default_penalties() -> dict[str, Any]:
    return json.loads(json.dumps(DEFAULT_PENALTIES))


def normalise_penalties(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate the two penalty blocks and return a JSON safe copy.

    Unknown top level block names are rejected so a typo can not silently
    disable a penalty that an old run depended on.
    """
    source: Mapping[str, Any] = {} if raw is None else raw
    if not isinstance(source, Mapping):
        raise SnapshotError("penalties must be a JSON object")
    unknown = sorted(set(source) - {"exposure", "recent_reject"})
    if unknown:
        raise SnapshotError("unknown penalty block(s): " + ", ".join(unknown))
    base = default_penalties()
    cleaned: dict[str, Any] = {}
    for block in ("exposure", "recent_reject"):
        incoming = source.get(block, {})
        if not isinstance(incoming, Mapping):
            raise SnapshotError("penalties." + block + " must be an object")
        merged = dict(base[block])
        merged.update(incoming)
        unknown_keys = sorted(set(merged) - set(base[block]))
        if unknown_keys:
            raise SnapshotError(
                "unknown key(s) in penalties." + block + ": " + ", ".join(unknown_keys)
            )
        enabled = merged["enabled"]
        if not isinstance(enabled, bool):
            raise SnapshotError("penalties." + block + ".enabled must be a boolean")
        rate = to_decimal(merged["rate"], "penalties." + block + ".rate")
        cap = to_decimal(merged["cap"], "penalties." + block + ".cap")
        if rate < ZERO or cap < ZERO:
            raise SnapshotError("penalties." + block + " rate and cap must not be negative")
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


def exposure_penalty(penalties: Mapping[str, Any], candidate: Mapping[str, Any]) -> Decimal:
    block = penalties["exposure"]
    if not block["enabled"]:
        return ZERO
    count = _as_count(candidate.get("exposure_count", 0), "exposure_count")
    over = count - int(block["threshold"])
    if over <= 0:
        return ZERO
    raw = to_decimal(block["rate"], "penalties.exposure.rate") * over
    return min(raw, to_decimal(block["cap"], "penalties.exposure.cap"))


def recent_reject_penalty(penalties: Mapping[str, Any], candidate: Mapping[str, Any]) -> Decimal:
    block = penalties["recent_reject"]
    if not block["enabled"]:
        return ZERO
    count = _as_count(candidate.get("recent_reject_count", 0), "recent_reject_count")
    if count <= 0:
        return ZERO
    raw = to_decimal(block["rate"], "penalties.recent_reject.rate") * count
    return min(raw, to_decimal(block["cap"], "penalties.recent_reject.cap"))


def _as_count(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise SnapshotError(field + " must be an integer")
    if value < 0:
        raise SnapshotError(field + " must not be negative")
    return value


def _features(candidate: Mapping[str, Any], candidate_id: str) -> dict[str, Decimal]:
    raw = candidate.get("features")
    if not isinstance(raw, Mapping):
        raise SnapshotError("candidate " + candidate_id + " has no features object")
    features: dict[str, Decimal] = {}
    unknown = sorted(set(raw) - set(WEIGHT_KEYS))
    if unknown:
        raise SnapshotError("candidate " + candidate_id + " has unknown feature(s): " + ", ".join(unknown))
    for key in WEIGHT_KEYS:
        if key not in raw:
            raise SnapshotError("candidate " + candidate_id + " misses feature " + key)
        value = to_decimal(raw[key], "candidate " + candidate_id + " feature " + key)
        if value < ZERO or value > ONE:
            raise SnapshotError("candidate " + candidate_id + " feature " + key + " is outside 0..1")
        features[key] = value
    return features


def score_candidate(
    weights: Mapping[str, Decimal],
    penalties: Mapping[str, Any],
    candidate: Mapping[str, Any],
) -> tuple[Decimal, dict[str, Any]]:
    """Score one candidate and return the score plus its audit friendly breakdown."""
    candidate_id = str(candidate.get("candidate_id", "")).strip()
    if not candidate_id:
        raise SnapshotError("candidate without candidate_id")
    features = _features(candidate, candidate_id)
    base = ZERO
    contributions: dict[str, str] = {}
    for key in WEIGHT_KEYS:
        contribution = weights[key] * features[key]
        base += contribution
        contributions[key] = dec_text(contribution)
    penalty_e = exposure_penalty(penalties, candidate)
    penalty_r = recent_reject_penalty(penalties, candidate)
    raw = base - penalty_e - penalty_r
    floored = raw < ZERO
    score = (ZERO if floored else raw).quantize(SCORE_SCALE, rounding=ROUND_HALF_UP)
    factors = {
        "algo_version": ALGO_VERSION,
        "base": dec_text(base),
        "contributions": contributions,
        "exposure_penalty": dec_text(penalty_e),
        "recent_reject_penalty": dec_text(penalty_r),
        "floored_at_zero": floored,
        "score": format(score, "f"),
    }
    return score, factors


def normalise_snapshot(
    request: Mapping[str, Any] | None, candidates: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Freeze the inputs of a run: request summary plus one entry per candidate.

    The stored snapshot keeps only what scoring needs plus the summaries the
    operators use when reading an old run back. Feature numbers are written as
    decimal strings so the JSONB payload has no float in it.
    """
    if not isinstance(candidates, Sequence) or isinstance(candidates, (str, bytes)):
        raise SnapshotError("candidates must be a list")
    if not candidates:
        raise SnapshotError("candidates must not be empty")
    seen: set[str] = set()
    stored: list[dict[str, Any]] = []
    for raw in candidates:
        if not isinstance(raw, Mapping):
            raise SnapshotError("each candidate must be an object")
        candidate_id = str(raw.get("candidate_id", "")).strip()
        if not candidate_id:
            raise SnapshotError("candidate without candidate_id")
        if candidate_id in seen:
            raise SnapshotError("duplicate candidate_id: " + candidate_id)
        seen.add(candidate_id)
        features = _features(raw, candidate_id)
        supply_summary = raw.get("supply_summary") or {}
        if not isinstance(supply_summary, Mapping):
            raise SnapshotError("candidate " + candidate_id + " supply_summary must be an object")
        stored.append(
            {
                "candidate_id": candidate_id,
                "supply_summary": dict(supply_summary),
                "features": {key: format(features[key], "f") for key in WEIGHT_KEYS},
                "exposure_count": _as_count(raw.get("exposure_count", 0), "exposure_count"),
                "recent_reject_count": _as_count(
                    raw.get("recent_reject_count", 0), "recent_reject_count"
                ),
            }
        )
    request_summary = {} if request is None else dict(request)
    return {
        "schema": SNAPSHOT_SCHEMA,
        "request": request_summary,
        "candidates": stored,
    }


def score_snapshot(
    weights_json: Mapping[str, Any],
    penalties_json: Mapping[str, Any],
    snapshot: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Score a frozen snapshot; the single code path used by runs and replays."""
    weights = normalise_weights(weights_json)
    penalties = normalise_penalties(penalties_json)
    candidates = snapshot.get("candidates")
    if not isinstance(candidates, Sequence) or isinstance(candidates, (str, bytes)):
        raise SnapshotError("snapshot.candidates must be a list")
    scored: list[dict[str, Any]] = []
    for candidate in candidates:
        score, factors = score_candidate(weights, penalties, candidate)
        scored.append(
            {
                "candidate_id": candidate["candidate_id"],
                "score": score,
                "score_text": format(score, "f"),
                "factors": factors,
            }
        )
    scored.sort(key=lambda item: (-item["score"], item["candidate_id"]))
    for position, item in enumerate(scored, start=1):
        item["position"] = position
    return scored


def snapshot_digest(
    weights_json: Mapping[str, Any],
    penalties_json: Mapping[str, Any],
    snapshot: Mapping[str, Any],
) -> str:
    """Stable fingerprint of everything a replay depends on."""
    payload = json.dumps(
        {"weights": weights_json, "penalties": penalties_json, "snapshot": snapshot},
        sort_keys=True,
        ensure_ascii=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def result_digest(items: Iterable[Mapping[str, Any]]) -> str:
    """Fingerprint of a ranked result: position, candidate id and score text."""
    lines = [
        str(item["position"]) + ":" + item["candidate_id"] + ":" + item["score_text"]
        for item in items
    ]
    return hashlib.sha256(chr(10).join(lines).encode("utf-8")).hexdigest()
