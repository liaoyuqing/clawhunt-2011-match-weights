"""Replay: recompute a stored run and compare it, item by item, with history.

replay(run_id) reads only: it never writes a row, so calling it a thousand times
leaves the historical recommendation exactly as it was recorded. Comparison is
done on the decimal *text* of the score, the position and the candidate id; a
score is considered equal only when its six decimal string is identical.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import scoring
from .errors import ConflictError, NotFoundError
from .models import MatchRun, MatchRunItem


@dataclass(frozen=True)
class Mismatch:
    candidate_id: str
    field: str
    recorded: str
    replayed: str


@dataclass(frozen=True)
class ReplayResult:
    run_id: str
    identical: bool
    compared: int
    algo_version: str
    recorded_algo_version: str
    weight_version_id: str
    weight_code: str
    recorded_digest: str
    replayed_digest: str
    mismatches: tuple[Mismatch, ...]
    relaxed: bool
    relaxed_keys: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "identical": self.identical,
            "compared": self.compared,
            "algo_version": self.algo_version,
            "recorded_algo_version": self.recorded_algo_version,
            "weight_version_id": self.weight_version_id,
            "weight_code": self.weight_code,
            "recorded_digest": self.recorded_digest,
            "replayed_digest": self.replayed_digest,
            "mismatches": [
                {
                    "candidate_id": item.candidate_id,
                    "field": item.field,
                    "recorded": item.recorded,
                    "replayed": item.replayed,
                }
                for item in self.mismatches
            ],
            "relaxed": self.relaxed,
            "relaxed_keys": list(self.relaxed_keys),
        }


def _recorded_rows(run: MatchRun) -> list[dict[str, Any]]:
    rows = sorted(run.items, key=lambda item: item.position)
    return [
        {
            "position": item.position,
            "candidate_id": item.candidate_id,
            "score_text": item.score_text,
        }
        for item in rows
    ]


def _compare(
    recorded: Sequence[dict[str, Any]], replayed: Sequence[dict[str, Any]]
) -> tuple[Mismatch, ...]:
    """Compare two ranked results; report every difference, not just the first."""
    mismatches: list[Mismatch] = []
    recorded_by_id = {item["candidate_id"]: item for item in recorded}
    replayed_by_id = {item["candidate_id"]: item for item in replayed}
    for candidate_id in sorted(set(recorded_by_id) | set(replayed_by_id)):
        left = recorded_by_id.get(candidate_id)
        right = replayed_by_id.get(candidate_id)
        if left is None:
            mismatches.append(Mismatch(candidate_id, "candidate", "absent", "present"))
            continue
        if right is None:
            mismatches.append(Mismatch(candidate_id, "candidate", "present", "absent"))
            continue
        if left["score_text"] != right["score_text"]:
            mismatches.append(
                Mismatch(candidate_id, "score", left["score_text"], right["score_text"])
            )
        if left["position"] != right["position"]:
            mismatches.append(
                Mismatch(candidate_id, "position", str(left["position"]), str(right["position"]))
            )
    return tuple(mismatches)


def replay_run(
    session: Session,
    run_id: uuid.UUID | str,
    org_id: str,
    site_id: str,
    allow_missing_features: bool = False,
) -> ReplayResult:
    """Recompute one stored run from its own snapshot and compare the outcome.

    A snapshot that lacks a feature key fails closed (MissingFeatureError -> 422)
    because that means the stored data drifted; passing allow_missing_features=True
    is the explicit, opt in relaxation for snapshots that predate a factor, and
    the returned report names the keys it zeroed in relaxed_keys.
    """
    try:
        key = run_id if isinstance(run_id, uuid.UUID) else uuid.UUID(str(run_id))
    except (TypeError, ValueError) as exc:
        raise NotFoundError("run not found", run_id=str(run_id)) from exc
    run = session.execute(
        select(MatchRun).where(
            MatchRun.id == key,
            MatchRun.org_id == org_id,
            MatchRun.site_id == site_id,
            MatchRun.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if run is None:
        raise NotFoundError("run not found", run_id=str(run_id))
    recorded_version = str(run.weight_snapshot.get("algo_version", ""))
    if run.algo_version != scoring.ALGO_VERSION:
        raise ConflictError(
            "run was produced by another algo version and can not be replayed here",
            recorded_algo_version=run.algo_version,
            supported_algo_version=scoring.ALGO_VERSION,
        )
    if recorded_version and recorded_version != scoring.ALGO_VERSION:
        raise ConflictError(
            "run snapshot names another algo version",
            recorded_algo_version=recorded_version,
            supported_algo_version=scoring.ALGO_VERSION,
        )
    weights = run.weight_snapshot.get("weights")
    penalties = run.weight_snapshot.get("penalties")
    if not isinstance(weights, dict) or not isinstance(penalties, dict):
        raise ConflictError("run snapshot is missing its weight bundle", run_id=str(run_id))
    replayed = scoring.score_snapshot(
        weights, penalties, run.input_snapshot,
        allow_missing_features=allow_missing_features,
    )
    recorded = _recorded_rows(run)
    mismatches = _compare(recorded, replayed)
    zeroed: set[str] = set()
    for item in replayed:
        zeroed.update(item["factors"].get("missing_feature_keys", []))
    relaxed_keys = tuple(key for key in scoring.WEIGHT_KEYS if key in zeroed)
    return ReplayResult(
        run_id=str(run.id),
        identical=not mismatches and len(recorded) == len(replayed),
        compared=len(replayed),
        algo_version=scoring.ALGO_VERSION,
        recorded_algo_version=run.algo_version,
        weight_version_id=str(run.weight_version_id),
        weight_code=str(run.weight_snapshot.get("version_code", "")),
        recorded_digest=scoring.result_digest(recorded),
        replayed_digest=scoring.result_digest(replayed),
        mismatches=mismatches,
        relaxed=bool(allow_missing_features),
        relaxed_keys=relaxed_keys,
    )
