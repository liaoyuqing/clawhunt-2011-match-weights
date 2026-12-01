"""AC3: twenty fictional batches replay with identical scores and ordering."""
from __future__ import annotations

import json
import uuid
from decimal import Decimal

import pytest
import sqlalchemy as sa

from app import scoring
from app.config import ROLE_MATCH_ADMIN
from app.errors import ConflictError, MissingFeatureError, NotFoundError
from app.models import MatchRun, MatchRunItem
from app.replay import replay_run
from tests.conftest import (
    ORG,
    SITE,
    candidates,
    fresh_replay,
    headers,
    make_version,
)

def runner_headers():
    # Signed per call so a long suite cannot outlive the clock window.
    return headers(ROLE_MATCH_ADMIN)

BATCH_COUNT = 20
BATCH_SIZE = 12


def _create_batch_run(runs, index: int):
    batch = candidates(index * 7, BATCH_SIZE)
    return runs.create_run(
        org_id=ORG,
        site_id=SITE,
        actor="op-batch",
        request={
            "demand_id": "req-" + str(index).zfill(2),
            "industry": "industry-" + str(index % 5),
            "note": "fictional batch from the delivery evidence run",
        },
        candidates=batch,
        request_key="batch-" + str(index).zfill(2),
    )


def test_twenty_batches_replay_identically(session, runs, versions):
    make_version(session, code="w1", activate=True)
    outcomes = []
    for index in range(1, BATCH_COUNT + 1):
        run = _create_batch_run(runs, index)
        result = replay_run(session, run.id, ORG, SITE)
        outcomes.append((index, result.identical, result.compared))
    assert len(outcomes) == BATCH_COUNT
    for index, identical, compared in outcomes:
        assert identical is True, "batch " + str(index) + " diverged"
        assert compared == BATCH_SIZE


def test_replay_is_read_only(session, runs, versions, tenant):
    make_version(session, code="w1", activate=True)
    run = _create_batch_run(runs, 1)
    session.commit()
    before = _counts(tenant)
    for _ in range(5):
        result = replay_run(session, run.id, ORG, SITE)
        assert result.identical is True
    session.commit()
    after = _counts(tenant)
    assert after == before


def _counts(tenant) -> dict[str, int]:
    with tenant.engine.connect() as conn:
        return {
            table: conn.execute(sa.text("select count(*) from " + table)).scalar_one()
            for table in ("match_run", "match_run_item", "audit_log", "match_weight_version")
        }


def test_replay_twice_returns_the_same_digest(session, runs, versions):
    make_version(session, code="w1", activate=True)
    run = _create_batch_run(runs, 2)
    first = replay_run(session, run.id, ORG, SITE)
    second = replay_run(session, run.id, ORG, SITE)
    assert first.identical and second.identical
    assert first.replayed_digest == second.replayed_digest
    assert first.recorded_digest == first.replayed_digest


def test_run_snapshot_records_the_request_and_every_candidate(session, runs, versions):
    make_version(session, code="w1", activate=True)
    run = _create_batch_run(runs, 3)
    snapshot = run.input_snapshot
    assert snapshot["schema"] == scoring.SNAPSHOT_SCHEMA
    assert snapshot["request"]["demand_id"] == "req-03"
    assert len(snapshot["candidates"]) == BATCH_SIZE
    first = snapshot["candidates"][0]
    assert set(first["features"]) == set(scoring.WEIGHT_KEYS)
    assert all(isinstance(value, str) for value in first["features"].values())
    assert isinstance(first["exposure_count"], int)


def test_tampered_score_is_detected(session, runs, versions, tenant):
    make_version(session, code="w1", activate=True)
    run = _create_batch_run(runs, 4)
    session.commit()
    with tenant.engine.begin() as conn:
        conn.execute(
            sa.text(
                "update match_run_item set score_text = '0.999999' "
                "where run_id = :run and position = 1"
            ),
            {"run": run.id},
        )
    result = fresh_replay(tenant, run.id)
    assert result.identical is False
    assert [item.field for item in result.mismatches] == ["score"]
    assert result.mismatches[0].recorded == "0.999999"


def test_tampered_position_is_detected(session, runs, versions, tenant):
    make_version(session, code="w1", activate=True)
    run = _create_batch_run(runs, 5)
    session.commit()
    with tenant.engine.begin() as conn:
        conn.execute(
            sa.text(
                "update match_run_item set position = 90 where run_id = :run and position = 3"
            ),
            {"run": run.id},
        )
    result = fresh_replay(tenant, run.id)
    assert result.identical is False
    fields = sorted({item.field for item in result.mismatches})
    assert "position" in fields


def test_a_removed_item_is_detected(session, runs, versions, tenant):
    make_version(session, code="w1", activate=True)
    run = _create_batch_run(runs, 6)
    session.commit()
    with tenant.engine.begin() as conn:
        conn.execute(
            sa.text("delete from match_run_item where run_id = :run and position = 12"),
            {"run": run.id},
        )
    result = fresh_replay(tenant, run.id)
    assert result.identical is False
    assert result.mismatches[0].field == "candidate"
    assert result.mismatches[0].recorded == "absent"
    assert result.mismatches[0].replayed == "present"


def test_unknown_run_is_not_found(session):
    with pytest.raises(NotFoundError):
        replay_run(session, uuid.uuid4(), ORG, SITE)


def test_run_from_another_algo_version_is_refused(session, runs, versions, tenant):
    make_version(session, code="w1", activate=True)
    run = _create_batch_run(runs, 7)
    session.commit()
    with tenant.engine.begin() as conn:
        conn.execute(
            sa.text("update match_run set algo_version = 'match-scoring/0.9.0' where id = :id"),
            {"id": run.id},
        )
    with pytest.raises(ConflictError) as caught:
        fresh_replay(tenant, run.id)
    assert caught.value.details["recorded_algo_version"] == "match-scoring/0.9.0"


def test_equal_scores_are_ordered_by_candidate_id(session, runs, versions):
    make_version(session, code="w1", activate=True)
    features = {key: "0.5000" for key in scoring.WEIGHT_KEYS}
    batch = [
        {"candidate_id": "tie-b", "features": dict(features)},
        {"candidate_id": "tie-a", "features": dict(features)},
        {"candidate_id": "tie-c", "features": dict(features)},
    ]
    run = runs.create_run(
        org_id=ORG, site_id=SITE, actor="op-tie", request={"demand_id": "req-tie"}, candidates=batch
    )
    ordered = [(item.position, item.candidate_id) for item in sorted(run.items, key=lambda i: i.position)]
    assert ordered == [(1, "tie-a"), (2, "tie-b"), (3, "tie-c")]
    assert len({item.score_text for item in run.items}) == 1
    assert replay_run(session, run.id, ORG, SITE).identical is True


def test_snapshot_round_trip_keeps_the_digest(session, runs, versions):
    make_version(session, code="w1", activate=True)
    run = _create_batch_run(runs, 8)
    payload = json.dumps(
        {"weights": run.weight_snapshot["weights"], "penalties": run.weight_snapshot["penalties"], "snapshot": run.input_snapshot},
        sort_keys=True,
    )
    again = json.loads(payload)
    digest_a = scoring.snapshot_digest(run.weight_snapshot["weights"], run.weight_snapshot["penalties"], run.input_snapshot)
    digest_b = scoring.snapshot_digest(again["weights"], again["penalties"], again["snapshot"])
    assert digest_a == digest_b


def test_penalties_change_the_score_but_replay_still_matches(session, runs, versions):
    make_version(session, code="w1", activate=True)
    batch = candidates(99, 5)
    run = runs.create_run(org_id=ORG, site_id=SITE, actor="op-pen", request={"demand_id": "req-99"}, candidates=batch)
    scored = {item.candidate_id: item for item in run.items}
    penalised = batch[0]
    factors = scored[penalised["candidate_id"]].factors
    assert Decimal(factors["exposure_penalty"]) >= Decimal("0")
    assert any(
        Decimal(item.factors["exposure_penalty"]) > 0 or Decimal(item.factors["recent_reject_penalty"]) > 0
        for item in run.items
    )
    assert replay_run(session, run.id, ORG, SITE).identical is True


def test_kernel_source_never_casts_to_float(session):
    """The reproducibility claim rests on there being no float on the scoring path."""
    from pathlib import Path

    source = Path(scoring.__file__).read_text(encoding="utf-8")
    assert "float(" not in source
    assert "round(" not in source

def _legacy_run(runs, versions, session, *, code="w-legacy", features=None):
    make_version(session, code=code, activate=True)
    candidate = {
        "candidate_id": "legacy-01",
        "features": features
        or {
            "supply_demand": "0.5",
            "industry_chain": "0.4",
            "semantic": "0.9",
            "market_geo": "0.3",
            "activity": "0.6",
            "historical": "0.2",
        },
        "exposure_count": 0,
        "recent_reject_count": 0,
    }
    run = runs.create_run(
        org_id=ORG, site_id=SITE, actor="op-legacy", request={"demand_id": "req-legacy"},
        candidates=[candidate],
    )
    session.commit()
    return run


def _reload_run(tenant, run_id):
    with tenant.engine.connect() as conn:
        row = conn.execute(
            sa.text("select input_snapshot, weight_snapshot from match_run where id = :id"),
            {"id": run_id},
        ).one()
    return row.input_snapshot, row.weight_snapshot


def _drop_features(tenant, run_id, drop_sql: str) -> None:
    with tenant.engine.begin() as conn:
        conn.execute(
            sa.text(
                "update match_run set input_snapshot = jsonb_set(input_snapshot, '{candidates}', "
                "(select jsonb_agg(" + drop_sql + ") from jsonb_array_elements("
                "input_snapshot->'candidates') as elem)) where id = :id"
            ),
            {"id": run_id},
        )


def test_a_legacy_snapshot_missing_one_feature_still_replays(session, runs, versions, tenant):
    run = _legacy_run(runs, versions, session)
    recorded = run.items[0].score_text
    _drop_features(tenant, run.id, "jsonb_set(elem, '{features}', (elem->'features') - 'semantic')")
    with pytest.raises(MissingFeatureError) as default_call:
        fresh_replay(tenant, run.id)
    assert default_call.value.missing_keys == ["semantic"]
    result = fresh_replay(tenant, run.id, allow_missing_features=True)
    assert result.compared == 1
    assert result.relaxed is True
    assert result.relaxed_keys == ("semantic",)
    snapshot, weights = _reload_run(tenant, run.id)
    replayed = scoring.score_snapshot(
        weights["weights"], weights["penalties"], snapshot, allow_missing_features=True
    )
    expected = (
        Decimal("0.35") * Decimal("0.5")
        + Decimal("0.20") * Decimal("0.4")
        + Decimal("0.20") * Decimal("0")
        + Decimal("0.10") * Decimal("0.3")
        + Decimal("0.10") * Decimal("0.6")
        + Decimal("0.05") * Decimal("0.2")
    )
    assert replayed[0]["score_text"] == format(expected, ".6f") == "0.355000"
    assert replayed[0]["factors"]["missing_feature_keys"] == ["semantic"]
    assert run.items[0].factors["missing_feature_keys"] == []
    assert result.identical is False
    assert [(item.field, item.recorded, item.replayed) for item in result.mismatches] == [
        ("score", recorded, "0.355000")
    ]


def test_a_legacy_snapshot_missing_every_feature_scores_zero(session, runs, versions, tenant):
    run = _legacy_run(runs, versions, session, code="w-legacy-all")
    _drop_features(tenant, run.id, "jsonb_set(elem, '{features}', '{}'::jsonb)")
    result = fresh_replay(tenant, run.id, allow_missing_features=True)
    assert result.compared == 1
    assert result.relaxed is True
    assert result.relaxed_keys == scoring.WEIGHT_KEYS
    snapshot, weights = _reload_run(tenant, run.id)
    replayed = scoring.score_snapshot(
        weights["weights"], weights["penalties"], snapshot, allow_missing_features=True
    )
    assert replayed[0]["score_text"] == "0.000000"
    assert replayed[0]["factors"]["missing_feature_keys"] == list(scoring.WEIGHT_KEYS)
    assert Decimal(replayed[0]["factors"]["base"]) == 0


def test_restoring_the_missing_feature_raises_the_score(session, runs, versions, tenant):
    run = _legacy_run(runs, versions, session, code="w-legacy-restore")
    _drop_features(tenant, run.id, "jsonb_set(elem, '{features}', (elem->'features') - 'semantic')")
    snapshot, weights = _reload_run(tenant, run.id)
    without = scoring.score_snapshot(
        weights["weights"], weights["penalties"], snapshot, allow_missing_features=True
    )[0]
    _drop_features(tenant, run.id, "jsonb_set(elem, '{features}', (elem->'features') || '{\"semantic\": \"0.9\"}'::jsonb)")
    snapshot, weights = _reload_run(tenant, run.id)
    with_key = scoring.score_snapshot(weights["weights"], weights["penalties"], snapshot)[0]
    assert without["factors"]["missing_feature_keys"] == ["semantic"]
    assert with_key["factors"]["missing_feature_keys"] == []
    assert Decimal(with_key["score_text"]) > Decimal(without["score_text"])
    assert Decimal(with_key["score_text"]) - Decimal(without["score_text"]) == Decimal("0.180000")


def test_missing_features_fail_closed_by_default(session, runs, versions, tenant):
    run = _legacy_run(runs, versions, session, code="w-legacy-closed")
    _drop_features(tenant, run.id, "jsonb_set(elem, '{features}', (elem->'features') - 'semantic')")
    before = _run_count(tenant)
    with pytest.raises(MissingFeatureError) as caught:
        fresh_replay(tenant, run.id)
    assert caught.value.missing_keys == ["semantic"]
    assert caught.value.details["missing_feature_keys"] == ["semantic"]
    assert _run_count(tenant) == before


def test_the_api_fails_closed_and_relaxes_only_on_demand(session, runs, versions, tenant, client):
    run = _legacy_run(runs, versions, session, code="w-legacy-api")
    _drop_features(tenant, run.id, "jsonb_set(elem, '{features}', '{}'::jsonb)")
    url = "/api/match/runs/" + str(run.id) + "/replay"
    refused = client.post(url, headers=runner_headers())
    assert refused.status_code == 422, refused.text
    assert refused.json()["details"]["missing_feature_keys"] == list(scoring.WEIGHT_KEYS)
    relaxed = client.post(url, json={"allow_missing_features": True}, headers=runner_headers())
    assert relaxed.status_code == 200, relaxed.text
    body = relaxed.json()
    assert body["relaxed"] is True
    assert body["relaxed_keys"] == list(scoring.WEIGHT_KEYS)
    snapshot, weights = _reload_run(tenant, run.id)
    scored = scoring.score_snapshot(
        weights["weights"], weights["penalties"], snapshot, allow_missing_features=True
    )
    assert scored[0]["score_text"] == "0.000000"


def _run_count(tenant):
    with tenant.engine.connect() as conn:
        return conn.execute(sa.text("select count(*) from match_run")).scalar_one()