"""Deterministic scoring kernel.

Everything in this module is a pure function of its arguments. Numbers travel as
decimal strings from the database snapshot to the arithmetic and back, so a
replay cannot drift: no binary floating point is involved anywhere on the path.
Input validation lives in app/validation.py and is applied here, so a run, a
replay and a test all refuse the same payloads.

The scoring formula, fixed for algo version match-scoring/1.0.0:

    base      = sum(weight[k] * feature[k]) for the six weight keys
    penalty_e = min(rate_e * max(0, exposure_count - threshold), cap_e)
    penalty_r = min(rate_r * recent_reject_count, cap_r)
    score     = clamp(round_half_up(base - penalty_e - penalty_r, 6), 0, 1)

Both bounds of the clamp are reachable and are recorded in the factors payload:
a large penalty drives the raw value below zero, and a weight set summing to
1.001 (the tolerance limit) with every feature at 1.0 drives it above one.

Candidates are ordered by score descending and, on a tie, by candidate id
ascending; the position column stores 1..n of that order.

A historical snapshot may predate a factor: a feature key that is absent scores
as zero and is listed in factors.missing_feature_keys, so a replay of an older
snapshot never raises and the absence stays visible in the result.
"""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Mapping, Sequence

from .validation import (
    DEFAULT_WEIGHTS,
    ONE,
    SCORE_SCALE,
    WEIGHT_KEYS,
    ZERO,
    SnapshotError,
    clamp_score,
    normalise_features,
    normalise_features_allow_missing,
    normalise_weights,
    to_decimal,
    weights_sum,
    weights_to_json,
    weights_within_tolerance,
)
from . import validation

ALGO_VERSION = "match-scoring/1.0.0"
SNAPSHOT_SCHEMA = "match-run-snapshot/1"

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

#: Twelve decimal places for the per factor contributions kept in factors JSON.
FACTOR_SCALE = Decimal("0.000000000001")


def dec_text(value: Decimal, scale: Decimal = FACTOR_SCALE) -> str:
    """Render a Decimal as a fixed point string; the only JSON representation."""
    return format(value.quantize(scale, rounding=ROUND_HALF_UP), "f")


def default_penalties() -> dict[str, Any]:
    return json.loads(json.dumps(DEFAULT_PENALTIES))


def normalise_penalties(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate the two penalty blocks against the built in defaults."""
    return validation.normalise_penalties(raw, DEFAULT_PENALTIES)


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


def score_candidate(
    weights: Mapping[str, Decimal],
    penalties: Mapping[str, Any],
    candidate: Mapping[str, Any],
    allow_missing_features: bool = False,
) -> tuple[Decimal, dict[str, Any]]:
    """Score one candidate and return the score plus its audit friendly breakdown.

    The score is clamped to [0, 1] and rounded half up to six decimals before it
    leaves this function, so neither a negative score nor a score above one can
    reach the database whatever the weights and penalties say.
    """
    candidate_id = str(candidate.get("candidate_id", "")).strip()
    if not candidate_id:
        raise SnapshotError("candidate without candidate_id")
    features, missing_keys = normalise_features_allow_missing(
        candidate.get("features"), candidate_id, allow_missing=allow_missing_features
    )
    base = ZERO
    contributions: dict[str, str] = {}
    for key in WEIGHT_KEYS:
        contribution = weights[key] * features[key]
        base += contribution
        contributions[key] = dec_text(contribution)
    penalty_e = exposure_penalty(penalties, candidate)
    penalty_r = recent_reject_penalty(penalties, candidate)
    raw = base - penalty_e - penalty_r
    score, floored, capped = clamp_score(raw)
    factors = {
        "algo_version": ALGO_VERSION,
        "base": dec_text(base),
        "contributions": contributions,
        "exposure_penalty": dec_text(penalty_e),
        "recent_reject_penalty": dec_text(penalty_r),
        "raw_score": dec_text(raw),
        "missing_feature_keys": missing_keys,
        "floored_at_zero": floored,
        "capped_at_one": capped,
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
        features = normalise_features(raw.get("features"), candidate_id)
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
    allow_missing_features: bool = False,
) -> list[dict[str, Any]]:
    """Score a frozen snapshot; the single code path used by runs and replays."""
    weights = normalise_weights(weights_json)
    penalties = normalise_penalties(penalties_json)
    candidates = snapshot.get("candidates")
    if not isinstance(candidates, Sequence) or isinstance(candidates, (str, bytes)):
        raise SnapshotError("snapshot.candidates must be a list")
    scored: list[dict[str, Any]] = []
    for candidate in candidates:
        score, factors = score_candidate(
            weights, penalties, candidate, allow_missing_features=allow_missing_features
        )
        scored.append(
            {
                "candidate_id": candidate["candidate_id"],
                "score": score,
                "score_text": format(score, "f"),
                "factors": factors,
            }
        )
    scored.sort(key=lambda item: (-Decimal(item["score_text"]), item["candidate_id"]))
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


__all__ = [
    "ALGO_VERSION",
    "SNAPSHOT_SCHEMA",
    "WEIGHT_KEYS",
    "DEFAULT_WEIGHTS",
    "DEFAULT_PENALTIES",
    "ZERO",
    "ONE",
    "SCORE_SCALE",
    "FACTOR_SCALE",
    "SnapshotError",
    "clamp_score",
    "dec_text",
    "default_penalties",
    "exposure_penalty",
    "normalise_features",
    "normalise_features_allow_missing",
    "normalise_penalties",
    "normalise_snapshot",
    "normalise_weights",
    "recent_reject_penalty",
    "result_digest",
    "score_candidate",
    "score_snapshot",
    "snapshot_digest",
    "to_decimal",
    "weights_sum",
    "weights_to_json",
    "weights_within_tolerance",
]