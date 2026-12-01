"""Ties are broken by candidate_id, so ranking never depends on input order."""

from __future__ import annotations

import itertools

from app import scoring

IDS = ["cand-a", "cand-b", "cand-c"]


def _candidate(candidate_id: str) -> dict:
    return {
        "candidate_id": candidate_id,
        "features": {key: "0.500000" for key in scoring.WEIGHT_KEYS},
        "exposure_count": 0,
        "recent_reject_count": 0,
    }


def _rank(order) -> list[dict]:
    snapshot = {
        "schema": scoring.SNAPSHOT_SCHEMA,
        "request": {},
        "candidates": [_candidate(cid) for cid in order],
    }
    return scoring.score_snapshot(
        {key: str(scoring.DEFAULT_WEIGHTS[key]) for key in scoring.WEIGHT_KEYS},
        scoring.DEFAULT_PENALTIES,
        snapshot,
    )


def test_ties_are_ordered_by_candidate_id() -> None:
    ranked = _rank(["cand-c", "cand-a", "cand-b"])
    assert [item["candidate_id"] for item in ranked] == IDS
    assert [item["position"] for item in ranked] == [1, 2, 3]
    assert {item["score_text"] for item in ranked} == {"0.500000"}


def test_digest_is_independent_of_input_order() -> None:
    digest = scoring.result_digest(_rank(IDS))
    for order in itertools.permutations(IDS):
        assert scoring.result_digest(_rank(order)) == digest
    assert scoring.result_digest(_rank(list(reversed(IDS)))) == digest
