"""AC4: switching the active version never rewrites an existing recommendation."""
from __future__ import annotations

from decimal import Decimal

import pytest
import sqlalchemy as sa

from app import scoring
from app.errors import NotFoundError
from app.models import MatchRun, MatchRunItem
from app.replay import replay_run
from tests.conftest import ORG, SITE, candidates, make_version

ALT_WEIGHTS = {
    "supply_demand": "0.20",
    "industry_chain": "0.30",
    "semantic": "0.10",
    "market_geo": "0.20",
    "activity": "0.15",
    "historical": "0.05",
}


def _ranking(run) -> list[tuple[int, str, str]]:
    return [(item.position, item.candidate_id, item.score_text) for item in sorted(run.items, key=lambda i: i.position)]


def _fresh(session, model, identifier):
    session.expire_all()
    return session.get(model, identifier)


def test_switching_the_active_version_keeps_historical_scores(session, runs, versions, tenant):
    first = make_version(session, code="w1", activate=True)
    batch = candidates(2011, 10)
    run = runs.create_run(
        org_id=ORG, site_id=SITE, actor="op-run", request={"demand_id": "req-hist"}, candidates=batch
    )
    session.commit()
    before = _ranking(_fresh(session, MatchRun, run.id))

    second = make_version(session, code="w2", weights=ALT_WEIGHTS)
    versions.activate(version_id=second.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.commit()

    after = _ranking(_fresh(session, MatchRun, run.id))
    assert before == after
    assert len(before) == len(batch)


def test_historical_run_still_points_at_its_own_weight_version(session, runs, versions):
    first = make_version(session, code="w1", activate=True)
    run = runs.create_run(org_id=ORG, site_id=SITE, actor="op-run", request={"demand_id": "req-1"}, candidates=candidates(7, 6))
    session.commit()
    second = make_version(session, code="w2", weights=ALT_WEIGHTS)
    versions.activate(version_id=second.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.commit()
    stored = _fresh(session, MatchRun, run.id)
    assert stored.weight_version_id == first.id
    assert stored.weight_snapshot["version_code"] == "w1"
    assert stored.weight_snapshot["weights"] == dict(first.weights)


def test_replay_of_an_old_run_still_matches_after_the_switch(session, runs, versions):
    make_version(session, code="w1", activate=True)
    run = runs.create_run(org_id=ORG, site_id=SITE, actor="op-run", request={"demand_id": "req-2"}, candidates=candidates(11, 8))
    second = make_version(session, code="w2", weights=ALT_WEIGHTS)
    versions.activate(version_id=second.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    result = replay_run(session, run.id, ORG, SITE)
    assert result.identical is True
    assert result.weight_code == "w1"
    assert result.recorded_digest == result.replayed_digest


def test_switch_does_not_touch_the_item_rows(session, runs, versions, tenant):
    make_version(session, code="w1", activate=True)
    run = runs.create_run(org_id=ORG, site_id=SITE, actor="op-run", request={"demand_id": "req-3"}, candidates=candidates(13, 5))
    session.commit()
    with tenant.engine.connect() as conn:
        stamps_before = conn.execute(
            sa.text("select candidate_id, updated_at, score_text from match_run_item where run_id = :run order by position"),
            {"run": run.id},
        ).all()
    second = make_version(session, code="w2", weights=ALT_WEIGHTS)
    versions.activate(version_id=second.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.commit()
    with tenant.engine.connect() as conn:
        stamps_after = conn.execute(
            sa.text("select candidate_id, updated_at, score_text from match_run_item where run_id = :run order by position"),
            {"run": run.id},
        ).all()
    assert stamps_before == stamps_after


def test_new_runs_after_the_switch_use_the_new_weights(session, runs, versions):
    make_version(session, code="w1", activate=True)
    batch = candidates(17, 9)
    old_run = runs.create_run(org_id=ORG, site_id=SITE, actor="op-run", request={"demand_id": "req-4"}, candidates=batch)
    second = make_version(session, code="w2", weights=ALT_WEIGHTS)
    versions.activate(version_id=second.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    new_run = runs.create_run(org_id=ORG, site_id=SITE, actor="op-run", request={"demand_id": "req-4"}, candidates=batch)
    assert new_run.weight_version_id == second.id
    old_scores = {item.candidate_id: item.score_text for item in old_run.items}
    new_scores = {item.candidate_id: item.score_text for item in new_run.items}
    assert old_scores != new_scores
    assert replay_run(session, new_run.id, ORG, SITE).identical is True


def test_retired_version_and_its_runs_remain_readable(session, runs, versions):
    first = make_version(session, code="w1", activate=True)
    run = runs.create_run(org_id=ORG, site_id=SITE, actor="op-run", request={"demand_id": "req-5"}, candidates=candidates(19, 4))
    second = make_version(session, code="w2", weights=ALT_WEIGHTS)
    versions.activate(version_id=second.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.commit()
    retired = versions.get(first.id, org_id=ORG, site_id=SITE)
    assert retired.status == "retired"
    assert retired.activated_at is not None
    assert len(versions.list_versions(org_id=ORG, site_id=SITE, status="retired")) == 1
    assert replay_run(session, run.id, ORG, SITE).identical is True


def test_a_run_cannot_be_created_without_an_active_version(session, runs, versions):
    make_version(session, code="w1")
    with pytest.raises(Exception) as caught:
        runs.create_run(org_id=ORG, site_id=SITE, actor="op-run", request={}, candidates=candidates(23, 3))
    assert "no active weight version" in str(caught.value)


def test_a_run_cannot_use_a_draft_version(session, runs, versions):
    make_version(session, code="w1", activate=True)
    draft = make_version(session, code="w2")
    with pytest.raises(Exception) as caught:
        runs.create_run(
            org_id=ORG,
            site_id=SITE,
            actor="op-run",
            request={},
            candidates=candidates(29, 3),
            weight_version_id=draft.id,
        )
    assert "active weight version" in str(caught.value)
