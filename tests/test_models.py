"""Schema level guarantees: platform columns, checks, unique keys, the index."""
from __future__ import annotations

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError

from app import scoring
from app.models import ONE_ACTIVE_INDEX, ONE_ACTIVE_PREDICATE, UNIQUE_CODE_CONSTRAINT

BUSINESS_TABLES = ("match_weight_version", "match_run", "match_run_item", "audit_log")
PLATFORM_COLUMNS = {
    "id",
    "org_id",
    "site_id",
    "created_at",
    "created_by",
    "updated_at",
    "deleted_at",
}


def test_every_business_table_carries_the_seven_platform_columns(tenant):
    inspector = sa.inspect(tenant.engine)
    for table in BUSINESS_TABLES:
        columns = {column["name"] for column in inspector.get_columns(table)}
        missing = PLATFORM_COLUMNS - columns
        assert not missing, table + " misses " + ", ".join(sorted(missing))


def test_soft_delete_column_is_nullable_and_empty(tenant):
    inspector = sa.inspect(tenant.engine)
    for table in BUSINESS_TABLES:
        deleted = [c for c in inspector.get_columns(table) if c["name"] == "deleted_at"][0]
        assert deleted["nullable"] is True
        with tenant.engine.connect() as conn:
            remaining = conn.execute(
                sa.text("select count(*) from " + table + " where deleted_at is not null")
            ).scalar_one()
        assert remaining == 0


def test_status_check_rejects_unknown_value(tenant):
    with pytest.raises(IntegrityError) as caught:
        with tenant.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "insert into match_weight_version "
                    "(org_id, site_id, created_by, code, weights, penalties, status) "
                    "values ('org-demo', 'site-demo', 'fixture', 'w9', '{}'::jsonb, '{}'::jsonb, 'paused')"
                )
            )
    assert "ck_match_weight_version_status" in str(caught.value)


def test_code_is_unique_inside_a_tenant(tenant):
    with pytest.raises(IntegrityError) as caught:
        with tenant.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "insert into match_weight_version "
                    "(org_id, site_id, created_by, code, weights, penalties, status) "
                    "values ('org-demo', 'site-demo', 'fixture', 'w1', '{}'::jsonb, '{}'::jsonb, 'draft'), "
                    "('org-demo', 'site-demo', 'fixture', 'w1', '{}'::jsonb, '{}'::jsonb, 'draft')"
                )
            )
    assert UNIQUE_CODE_CONSTRAINT in str(caught.value)


def test_same_code_is_allowed_in_another_tenant(tenant):
    with tenant.engine.begin() as conn:
        conn.execute(
            sa.text(
                "insert into match_weight_version "
                "(org_id, site_id, created_by, code, weights, penalties, status) "
                "values ('org-a', 'site-1', 'fixture', 'w1', '{}'::jsonb, '{}'::jsonb, 'active'), "
                "('org-b', 'site-1', 'fixture', 'w1', '{}'::jsonb, '{}'::jsonb, 'active')"
            )
        )
        rows = conn.execute(sa.text("select count(*) from match_weight_version")).scalar_one()
    assert rows == 2


def test_partial_unique_index_exists_with_active_predicate(tenant):
    with tenant.engine.connect() as conn:
        definitions = conn.execute(
            sa.text(
                "select indexdef from pg_indexes "
                "where schemaname = current_schema() and indexname = :name"
            ),
            {"name": ONE_ACTIVE_INDEX},
        ).scalars().all()
    assert len(definitions) == 1
    definition = definitions[0]
    assert "UNIQUE INDEX" in definition
    assert "(org_id, site_id)" in definition
    assert "WHERE" in definition
    assert "'active'" in definition


def test_partial_index_leaves_drafts_and_retired_rows_unconstrained(tenant):
    with tenant.engine.begin() as conn:
        conn.execute(
            sa.text(
                "insert into match_weight_version "
                "(org_id, site_id, created_by, code, weights, penalties, status) values "
                "('org-demo', 'site-demo', 'fixture', 'd1', '{}'::jsonb, '{}'::jsonb, 'draft'), "
                "('org-demo', 'site-demo', 'fixture', 'd2', '{}'::jsonb, '{}'::jsonb, 'draft'), "
                "('org-demo', 'site-demo', 'fixture', 'r1', '{}'::jsonb, '{}'::jsonb, 'retired'), "
                "('org-demo', 'site-demo', 'fixture', 'r2', '{}'::jsonb, '{}'::jsonb, 'retired')"
            )
        )
        assert conn.execute(sa.text("select count(*) from match_weight_version")).scalar_one() == 4


def test_second_active_row_is_rejected_by_the_database(tenant):
    with tenant.engine.begin() as conn:
        conn.execute(
            sa.text(
                "insert into match_weight_version "
                "(org_id, site_id, created_by, code, weights, penalties, status) "
                "values ('org-demo', 'site-demo', 'fixture', 'w1', '{}'::jsonb, '{}'::jsonb, 'active')"
            )
        )
    with pytest.raises(IntegrityError) as caught:
        with tenant.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "insert into match_weight_version "
                    "(org_id, site_id, created_by, code, weights, penalties, status) "
                    "values ('org-demo', 'site-demo', 'fixture', 'w2', '{}'::jsonb, '{}'::jsonb, 'active')"
                )
            )
    assert ONE_ACTIVE_INDEX in str(caught.value)


def test_one_active_row_per_tenant_but_two_tenants_may_each_have_one(tenant):
    with tenant.engine.begin() as conn:
        conn.execute(
            sa.text(
                "insert into match_weight_version "
                "(org_id, site_id, created_by, code, weights, penalties, status) values "
                "('org-demo', 'site-demo', 'fixture', 'w1', '{}'::jsonb, '{}'::jsonb, 'active'), "
                "('org-other', 'site-demo', 'fixture', 'w1', '{}'::jsonb, '{}'::jsonb, 'active')"
            )
        )
        assert conn.execute(sa.text("select count(*) from match_weight_version")).scalar_one() == 2


def test_score_column_keeps_six_decimals(tenant):
    inspector = sa.inspect(tenant.engine)
    columns = {c["name"]: c for c in inspector.get_columns("match_run_item")}
    score = columns["score"]
    assert isinstance(score["type"], sa.Numeric)
    assert score["type"].precision == 12
    assert score["type"].scale == 6


def test_snapshot_columns_are_jsonb(tenant):
    inspector = sa.inspect(tenant.engine)
    version_types = {c["name"]: str(c["type"]) for c in inspector.get_columns("match_weight_version")}
    run_types = {c["name"]: str(c["type"]) for c in inspector.get_columns("match_run")}
    assert version_types["weights"].upper().startswith("JSONB")
    assert version_types["penalties"].upper().startswith("JSONB")
    assert run_types["weight_snapshot"].upper().startswith("JSONB")
    assert run_types["input_snapshot"].upper().startswith("JSONB")


def test_run_item_rejects_two_rows_on_the_same_position(tenant):
    version_id = None
    from tests.conftest import insert_version

    version_id = insert_version(tenant.engine, code="w1", status="active")
    with tenant.engine.begin() as conn:
        run_id = conn.execute(
            sa.text(
                "insert into match_run (org_id, site_id, created_by, weight_version_id, algo_version, "
                "weight_snapshot, input_snapshot, candidate_count) values "
                "('org-demo', 'site-demo', 'fixture', :vid, :algo, '{}'::jsonb, '{}'::jsonb, 1) returning id"
            ),
            {"vid": version_id, "algo": scoring.ALGO_VERSION},
        ).scalar_one()
        conn.execute(
            sa.text(
                "insert into match_run_item (org_id, site_id, created_by, run_id, candidate_id, "
                "position, score, score_text, factors) values "
                "('org-demo', 'site-demo', 'fixture', :rid, 'c-01', 1, 0.5, '0.500000', '{}'::jsonb)"
            ),
            {"rid": run_id},
        )
    with pytest.raises(IntegrityError):
        with tenant.engine.begin() as conn:
            conn.execute(
                sa.text(
                    "insert into match_run_item (org_id, site_id, created_by, run_id, candidate_id, "
                    "position, score, score_text, factors) values "
                    "('org-demo', 'site-demo', 'fixture', :rid, 'c-02', 1, 0.4, '0.400000', '{}'::jsonb)"
                ),
                {"rid": run_id},
            )
