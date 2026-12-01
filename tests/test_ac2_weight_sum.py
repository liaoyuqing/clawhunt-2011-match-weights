"""AC2: activation is refused unless the six weights sum to 1 within 0.001."""
from __future__ import annotations

from decimal import Decimal

import pytest

from app import scoring
from app.errors import ValidationFailure
from tests.conftest import ORG, SITE, make_version, weights_json


def test_baseline_weights_sum_to_exactly_one():
    weights = scoring.normalise_weights(scoring.DEFAULT_WEIGHTS)
    assert scoring.weights_sum(weights) == Decimal("1.00")
    assert scoring.weights_to_json(weights) == dict(scoring.DEFAULT_WEIGHTS)


def test_tolerance_is_one_thousandth():
    assert scoring.weights_within_tolerance(
        scoring.normalise_weights(scoring.DEFAULT_WEIGHTS), Decimal("0.001")
    )


@pytest.mark.parametrize(
    "historical, expected_sum, accepted",
    [
        ("0.048", "0.998", False),
        ("0.049", "0.999", True),
        ("0.050", "1.000", True),
        ("0.051", "1.001", True),
        ("0.0505", "1.0005", True),
        ("0.052", "1.002", False),
    ],
)
def test_boundary_matrix(session, versions, historical, expected_sum, accepted):
    """0.999 and 1.001 sit exactly on the tolerance and must pass; a step further fails."""
    weights = weights_json(historical=historical)
    total = scoring.weights_sum(scoring.normalise_weights(weights))
    assert format(total, "f") == expected_sum
    row = make_version(session, code="w-" + expected_sum.replace(".", "-"), weights=weights)
    if accepted:
        versions.activate(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
        session.refresh(row)
        assert row.status == "active"
    else:
        with pytest.raises(ValidationFailure) as caught:
            versions.activate(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
        assert caught.value.status_code == 422
        assert caught.value.details["weights_sum"] == expected_sum
        session.refresh(row)
        assert row.status == "draft"


def test_activation_error_names_the_sum_and_the_tolerance(session, versions):
    row = make_version(session, code="w-bad", weights=weights_json(historical="0.048"))
    with pytest.raises(ValidationFailure) as caught:
        versions.activate(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    payload = caught.value.payload()
    assert payload["error"] == "invalid_configuration"
    assert payload["details"]["weights_sum"] == "0.998"
    assert payload["details"]["tolerance"] == "0.001"


def test_draft_may_hold_an_invalid_sum_until_activation(session, versions):
    row = make_version(session, code="w-draft", weights=weights_json(historical="0.040"))
    assert row.status == "draft"
    session.refresh(row)
    assert row.weights["historical"] == "0.040"
    with pytest.raises(ValidationFailure):
        versions.activate(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")


def test_missing_weight_key_is_rejected(session, versions):
    weights = weights_json()
    del weights["semantic"]
    with pytest.raises(ValidationFailure) as caught:
        make_version(session, code="w-missing", weights=weights)
    assert "missing weight key" in str(caught.value)


def test_unknown_weight_key_is_rejected(session, versions):
    weights = weights_json()
    weights["popularity"] = "0.01"
    with pytest.raises(ValidationFailure) as caught:
        make_version(session, code="w-extra", weights=weights)
    assert "unknown weight key" in str(caught.value)


@pytest.mark.parametrize("value", ["1.20", "-0.10"])
def test_weight_outside_zero_one_is_rejected(session, versions, value):
    with pytest.raises(ValidationFailure):
        make_version(session, code="w-range", weights=weights_json(semantic=value))


def test_weights_must_be_numbers(session, versions):
    with pytest.raises(ValidationFailure):
        make_version(session, code="w-text", weights=weights_json(semantic="high"))


def test_penalty_parameters_are_validated(session, versions):
    with pytest.raises(ValidationFailure) as caught:
        make_version(session, code="w-pen1", penalties={"decay": {"enabled": True}})
    assert "unknown penalty block" in str(caught.value)
    with pytest.raises(ValidationFailure):
        make_version(session, code="w-pen2", penalties={"exposure": {"rate": "-1"}})
    with pytest.raises(ValidationFailure):
        make_version(session, code="w-pen3", penalties={"exposure": {"threshold": 2.5}})


def test_default_penalty_blocks_are_complete():
    penalties = scoring.normalise_penalties(scoring.default_penalties())
    assert penalties["exposure"]["enabled"] is True
    assert penalties["exposure"]["threshold"] == 3
    assert penalties["exposure"]["cap"] == "0.100"
    assert penalties["recent_reject"]["window_days"] == 14
    assert penalties["recent_reject"]["cap"] == "0.200"


def test_float_input_is_stored_as_exact_decimal_text(session, versions):
    """A JSON body may carry 0.7 or 0.03; the stored value is the decimal literal."""
    weights = {
        "supply_demand": 0.7,
        "industry_chain": 0.1,
        "semantic": 0.1,
        "market_geo": 0.05,
        "activity": 0.03,
        "historical": 0.02,
    }
    row = make_version(session, code="w-float", weights=weights)
    session.refresh(row)
    assert row.weights == {
        "supply_demand": "0.7",
        "industry_chain": "0.1",
        "semantic": "0.1",
        "market_geo": "0.05",
        "activity": "0.03",
        "historical": "0.02",
    }
    stored = scoring.normalise_weights(row.weights)
    assert scoring.weights_sum(stored) == Decimal("1.00")
    versions.activate(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.refresh(row)
    assert row.status == "active"


def test_single_weight_of_one_is_valid_but_imbalanced(session, versions):
    weights = {
        "supply_demand": "1",
        "industry_chain": "0",
        "semantic": "0",
        "market_geo": "0",
        "activity": "0",
        "historical": "0",
    }
    row = make_version(session, code="w-single", weights=weights)
    versions.activate(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.refresh(row)
    assert row.status == "active"
