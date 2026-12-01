"""Strict input validation: weights, penalties, features and the score bounds.

The scoring kernel is the only place that decides what a valid weight set, a
valid penalty block and a valid feature vector are; these cases pin each rule
down, including the two score bounds that Decimal arithmetic alone does not
remove (a weight sum of 1.001 with every feature at 1.0 scores above one, and a
capped penalty can push a candidate below zero).
"""
from __future__ import annotations

from decimal import Decimal

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from app import scoring
from app.config import ROLE_MATCH_ADMIN
from app.errors import ValidationFailure
from tests.conftest import ORG, SITE, headers, make_version, weights_json


def _draft(versions, code, *, weights=None, penalties=None):
    return versions.create_draft(
        org_id=ORG,
        site_id=SITE,
        actor="op-1001",
        code=code,
        weights=weights,
        penalties=penalties,
    )


def test_missing_weight_key_is_refused(session, versions):
    payload = dict(scoring.DEFAULT_WEIGHTS)
    payload.pop("semantic")
    with pytest.raises(ValidationFailure) as caught:
        _draft(versions, "w-missing", weights=payload)
    assert caught.value.status_code == 422
    assert "missing weight key(s): semantic" in str(caught.value)


def test_unknown_weight_key_is_refused(session, versions):
    payload = weights_json(vibes="0.10")
    with pytest.raises(ValidationFailure) as caught:
        _draft(versions, "w-extra", weights=payload)
    assert "unknown weight key(s): vibes" in str(caught.value)


@pytest.mark.parametrize("value", ["-0.10", "1.10", "2"])
def test_weight_outside_zero_one_is_refused(session, versions, value):
    with pytest.raises(ValidationFailure) as caught:
        _draft(versions, "w-range", weights=weights_json(historical=value))
    assert "weights.historical must be between 0 and 1" in str(caught.value)


def test_non_numeric_weight_is_refused(session, versions):
    with pytest.raises(ValidationFailure) as caught:
        _draft(versions, "w-text", weights=weights_json(semantic="high"))
    assert "weights.semantic is not a decimal number" in str(caught.value)


def test_boolean_is_not_a_number(session, versions):
    with pytest.raises(ValidationFailure) as caught:
        _draft(versions, "w-bool", weights=weights_json(semantic=True))
    assert "must be a decimal number" in str(caught.value)


def test_sums_outside_the_tolerance_are_refused_and_the_edge_passes(session, versions):
    refused = make_version(session, code="w-998", weights=weights_json(historical="0.048"))
    with pytest.raises(ValidationFailure) as caught:
        versions.activate(version_id=refused.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    assert caught.value.details["weights_sum"] == "0.998"
    assert caught.value.details["tolerance"] == "0.001"
    accepted = make_version(session, code="w-10005", weights=weights_json(historical="0.0505"))
    versions.activate(version_id=accepted.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.refresh(accepted)
    assert accepted.status == "active"
    assert scoring.weights_sum(scoring.normalise_weights(accepted.weights)) == Decimal("1.0005")


@pytest.mark.parametrize(
    "block, field, value, expected",
    [
        ("exposure", "rate", "-0.01", "penalties.exposure.rate must be between 0 and 1"),
        ("exposure", "rate", "1.50", "penalties.exposure.rate must be between 0 and 1"),
        ("exposure", "cap", "2.00", "penalties.exposure.cap must be between 0 and 1"),
        ("recent_reject", "rate", "-1", "penalties.recent_reject.rate must be between 0 and 1"),
        ("recent_reject", "cap", "1.5", "penalties.recent_reject.cap must be between 0 and 1"),
    ],
)
def test_penalty_rate_and_cap_are_bounded(session, versions, block, field, value, expected):
    penalties = scoring.default_penalties()
    penalties[block][field] = value
    with pytest.raises(ValidationFailure) as caught:
        _draft(versions, "w-pen-" + field, penalties=penalties)
    assert expected in str(caught.value)


def test_unknown_penalty_key_and_block_are_refused(session, versions):
    penalties = scoring.default_penalties()
    penalties["exposure"]["window"] = 3
    with pytest.raises(ValidationFailure) as caught:
        _draft(versions, "w-pen-key", penalties=penalties)
    assert "unknown key(s) in penalties.exposure: window" in str(caught.value)
    other = scoring.default_penalties()
    other["decay"] = {"rate": "0.01"}
    with pytest.raises(ValidationFailure) as caught:
        _draft(versions, "w-pen-block", penalties=other)
    assert "unknown penalty block(s): decay" in str(caught.value)


def test_penalty_counts_must_be_integers(session, versions):
    penalties = scoring.default_penalties()
    penalties["exposure"]["threshold"] = "3"
    with pytest.raises(ValidationFailure) as caught:
        _draft(versions, "w-pen-int", penalties=penalties)
    assert "threshold must be a non negative integer" in str(caught.value)


def test_non_finite_feature_is_refused(session, runs):
    make_version(session, code="w-run", activate=True)
    candidates = [{"candidate_id": "c-01", "features": {key: "0.5" for key in scoring.WEIGHT_KEYS}}]
    candidates[0]["features"]["semantic"] = "nan"
    with pytest.raises(ValidationFailure) as caught:
        runs.create_run(
            org_id=ORG, site_id=SITE, actor="op-1001", request={}, candidates=candidates
        )
    assert "must be finite" in str(caught.value) or "NaN" in str(caught.value)


def test_feature_outside_zero_one_is_refused(session, runs):
    make_version(session, code="w-run", activate=True)
    candidates = [{"candidate_id": "c-01", "features": {key: "0.5" for key in scoring.WEIGHT_KEYS}}]
    candidates[0]["features"]["market_geo"] = "1.7"
    with pytest.raises(ValidationFailure) as caught:
        runs.create_run(
            org_id=ORG, site_id=SITE, actor="op-1001", request={}, candidates=candidates
        )
    assert "feature market_geo is outside 0..1: 1.7" in str(caught.value)


def test_score_is_floored_at_zero_and_the_factor_says_why(session, runs):
    penalties = scoring.default_penalties()
    penalties["exposure"] = {"enabled": True, "threshold": 0, "rate": "1.0", "cap": "1.0"}
    make_version(session, code="w-floor", penalties=penalties, activate=True)
    candidates = [
        {
            "candidate_id": "c-01",
            "features": {key: "0.0" for key in scoring.WEIGHT_KEYS},
            "exposure_count": 5,
        }
    ]
    run = runs.create_run(
        org_id=ORG, site_id=SITE, actor="op-1001", request={}, candidates=candidates
    )
    item = run.items[0]
    assert item.score_text == "0.000000"
    assert Decimal(item.score) == Decimal("0.000000")
    assert item.factors["floored_at_zero"] is True
    assert item.factors["capped_at_one"] is False
    assert Decimal(item.factors["raw_score"]) < 0


def test_score_is_capped_at_one_even_when_the_weights_sum_to_1_001(session, runs):
    weights = weights_json(supply_demand="0.351")
    penalties = scoring.default_penalties()
    penalties["exposure"]["enabled"] = False
    penalties["recent_reject"]["enabled"] = False
    make_version(session, code="w-ceil", weights=weights, penalties=penalties, activate=True)
    candidates = [{"candidate_id": "c-01", "features": {key: "1.0" for key in scoring.WEIGHT_KEYS}}]
    run = runs.create_run(
        org_id=ORG, site_id=SITE, actor="op-1001", request={}, candidates=candidates
    )
    item = run.items[0]
    assert item.score_text == "1.000000"
    assert item.factors["capped_at_one"] is True
    assert item.factors["floored_at_zero"] is False
    assert Decimal(item.factors["raw_score"]) > 1


def test_database_refuses_a_non_object_weight_payload(tenant):
    with pytest.raises(IntegrityError) as caught:
        with tenant.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "insert into match_weight_version "
                    "(org_id, site_id, created_by, code, weights, penalties, status) "
                    "values ('org-demo', 'site-demo', 'fixture', 'w-bad', "
                    "'[]'::jsonb, '{}'::jsonb, 'draft')"
                )
            )
    assert "ck_match_weight_version_weights_object" in str(caught.value)


def test_api_answers_422_without_writing_a_row(client, session):
    payload = {"code": "w-api", "weights": weights_json(semantic="-0.2")}
    response = client.post(
        "/api/match/weight-versions", json=payload, headers=headers(ROLE_MATCH_ADMIN)
    )
    assert response.status_code == 422
    assert "weights.semantic must be between 0 and 1" in response.text
    assert session.execute(
        sa.text("select count(*) from match_weight_version")
    ).scalar_one() == 0