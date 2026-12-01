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

def _rank_features(values: dict[str, str]) -> list[dict]:
    """Rank candidates whose only non zero feature is supply_demand."""
    weights = {key: "0" for key in scoring.WEIGHT_KEYS}
    weights["supply_demand"] = "1"
    candidates = []
    for candidate_id, value in values.items():
        features = {key: "0" for key in scoring.WEIGHT_KEYS}
        features["supply_demand"] = value
        candidates.append(
            {
                "candidate_id": candidate_id,
                "features": features,
                "exposure_count": 0,
                "recent_reject_count": 0,
            }
        )
    snapshot = {"schema": scoring.SNAPSHOT_SCHEMA, "request": {}, "candidates": candidates}
    return scoring.score_snapshot(weights, scoring.DEFAULT_PENALTIES, snapshot)


def test_a_hidden_seventh_digit_never_decides_the_order() -> None:
    ranked = _rank_features({"cand-b": "0.49999996", "cand-a": "0.50000004"})
    assert [item["candidate_id"] for item in ranked] == ["cand-a", "cand-b"]
    assert [item["score_text"] for item in ranked] == ["0.500000", "0.500000"]
    raw = {item["candidate_id"]: item["factors"]["raw_score"] for item in ranked}
    assert raw["cand-a"] != raw["cand-b"]
    assert scoring.result_digest(ranked) == scoring.result_digest(
        _rank_features({"cand-a": "0.50000004", "cand-b": "0.49999996"})
    )


def test_digest_ignores_hidden_precision_and_input_order() -> None:
    first = scoring.result_digest(
        _rank_features({"cand-a": "0.50000004", "cand-b": "0.49999996"})
    )
    flipped = scoring.result_digest(
        _rank_features({"cand-b": "0.49999996", "cand-a": "0.50000004"})
    )
    assert first == flipped
