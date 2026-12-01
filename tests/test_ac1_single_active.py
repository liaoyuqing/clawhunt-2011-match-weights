"""AC1: there can never be two active weight versions, and activation swaps atomically."""
from __future__ import annotations

import threading
import time
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

from app.config import Settings
from app.errors import ConflictError, NotFoundError, ValidationFailure
from app.models import ONE_ACTIVE_INDEX, MatchWeightVersion
from app.service import WeightVersionService
from tests.conftest import ORG, SITE, insert_version, make_version, weights_json


def active_rows(tenant) -> list[tuple[str, str]]:
    with tenant.engine.connect() as conn:
        return list(
            conn.execute(
                sa.text(
                    "select code, status from match_weight_version "
                    "where org_id = :org and site_id = :site and status = 'active'"
                ),
                {"org": ORG, "site": SITE},
            ).all()
        )


def test_activate_retires_the_previous_active_row(session, versions):
    first = make_version(session, code="w1", activate=True)
    second = make_version(session, code="w2")
    result = versions.activate(version_id=second.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    assert result.changed is True
    assert result.retired_code == "w1"
    assert result.retired_version_id == str(first.id)
    session.refresh(first)
    session.refresh(second)
    assert first.status == "retired"
    assert second.status == "active"
    assert second.activated_by == "op-supervisor"
    assert second.activated_at is not None


def test_activate_keeps_exactly_one_active_row_after_many_switches(session, versions, tenant):
    codes = ["w1", "w2", "w3", "w4"]
    rows = [make_version(session, code=code) for code in codes]
    for row in rows:
        versions.activate(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.commit()
    active = active_rows(tenant)
    assert len(active) == 1
    assert active[0][0] == "w4"


def test_activate_twice_is_idempotent_and_writes_no_second_audit(session, versions, tenant):
    row = make_version(session, code="w1", activate=True)
    session.commit()
    with tenant.engine.connect() as conn:
        audit_before = conn.execute(sa.text("select count(*) from audit_log")).scalar_one()
    again = versions.activate(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    assert again.changed is False
    assert again.retired_version_id is None
    session.commit()
    with tenant.engine.connect() as conn:
        audit_after = conn.execute(sa.text("select count(*) from audit_log")).scalar_one()
    assert audit_after == audit_before


def test_retired_version_can_not_be_activated_again(session, versions):
    first = make_version(session, code="w1", activate=True)
    second = make_version(session, code="w2")
    versions.activate(version_id=second.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    with pytest.raises(ConflictError) as caught:
        versions.activate(version_id=first.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    assert caught.value.status_code == 409
    assert caught.value.details["status"] == "retired"


def test_a_failed_activation_leaves_the_current_active_row_in_place(session, versions, tenant):
    keep = make_version(session, code="w1", activate=True)
    broken = make_version(session, code="w2", weights=weights_json(historical="0.048"))
    with pytest.raises(ValidationFailure):
        versions.activate(version_id=broken.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.commit()
    active = active_rows(tenant)
    assert [row[0] for row in active] == ["w1"]
    still = session.get(MatchWeightVersion, keep.id)
    assert still.status == "active"


def test_activation_is_scoped_to_one_tenant(tenant, session, versions):
    own = make_version(session, code="w1", activate=True)
    other = make_version(session, code="w9", activate=True, org="org-other")
    session.commit()
    assert {row[0] for row in active_rows(tenant)} == {"w1"}
    with tenant.engine.connect() as conn:
        other_active = conn.execute(
            sa.text("select code from match_weight_version where org_id = 'org-other' and status = 'active'")
        ).scalars().all()
    assert other_active == ["w9"]
    assert own.status == "active" and other.status == "active"


def test_activate_unknown_version_raises_not_found(session, versions):
    with pytest.raises(NotFoundError):
        versions.activate(version_id=uuid.uuid4(), org_id=ORG, site_id=SITE, actor="op-supervisor")


def test_activate_version_of_another_tenant_raises_not_found(session, versions):
    row = make_version(session, code="w1", org="org-other")
    with pytest.raises(NotFoundError):
        versions.activate(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")


def test_activate_soft_deleted_version_raises_not_found(session, versions):
    row = make_version(session, code="w1")
    versions.soft_delete(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    with pytest.raises(NotFoundError):
        versions.activate(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")


def _waiters(engine, expected: int, timeout: float = 20.0) -> int:
    """Wait until at least expected backends are parked on a lock, then report."""
    deadline = time.time() + timeout
    seen = 0
    while time.time() < deadline:
        with engine.connect() as conn:
            seen = conn.execute(
                sa.text(
                    "select count(*) from pg_stat_activity "
                    "where datname = current_database() and wait_event_type = 'Lock'"
                )
            ).scalar_one()
        if seen >= expected:
            return seen
        time.sleep(0.1)
    return seen


def test_concurrent_activation_yields_one_success_and_one_conflict(tenant):
    """Two operators activate two different drafts at the same moment.

    A row lock on the current active row is taken first, so both workers are
    guaranteed to be parked inside the retire statement - statement snapshots
    already taken - before either can commit. That is exactly the interleaving a
    pair of real requests produces, and it must end with one success and one
    conflict, never two active rows.
    """
    setup = tenant.session()
    try:
        make_version(setup, code="w1", activate=True)
        second = make_version(setup, code="w2")
        third = make_version(setup, code="w3")
        setup.commit()
        second_id, third_id = second.id, third.id
    finally:
        setup.close()

    gate_engine = tenant.extra_engine()
    gate = sessionmaker(bind=gate_engine, expire_on_commit=False)()
    gate.execute(sa.text("select id from match_weight_version where status = 'active' for update")).all()

    outcomes: dict[int, tuple[str, dict | None]] = {}
    barrier = threading.Barrier(2)
    parked = threading.Event()

    def worker(index: int, version_id) -> None:
        engine = sa.create_engine(
            tenant.engine.url,
            future=True,
            connect_args={
                "options": "-csearch_path=" + tenant.schema + " -clock_timeout=20000"
            },
        )
        engine.connect().close()  # warm the pool before the rendezvous
        local = sessionmaker(bind=engine, expire_on_commit=False)()
        try:
            barrier.wait(timeout=30)
            try:
                WeightVersionService(local, settings=Settings()).activate(
                    version_id=version_id,
                    org_id=ORG,
                    site_id=SITE,
                    actor="op-race-" + str(index),
                )
                local.commit()
                outcomes[index] = ("ok", None)
            except ConflictError as exc:
                local.rollback()
                outcomes[index] = ("conflict", exc.payload())
            except Exception as exc:  # pragma: no cover - reported through assert
                local.rollback()
                outcomes[index] = ("unexpected:" + type(exc).__name__, {"message": str(exc)})
        finally:
            local.close()
            engine.dispose()

    threads = [
        threading.Thread(target=worker, args=(1, second_id), daemon=True),
        threading.Thread(target=worker, args=(2, third_id), daemon=True),
    ]
    for thread in threads:
        thread.start()
    parked_count = _waiters(tenant.engine, 2)
    gate.commit()
    gate.close()
    gate_engine.dispose()
    assert parked_count >= 2, "workers never parked on the active row lock"
    for thread in threads:
        thread.join(timeout=45)

    result = sorted(value[0] for value in outcomes.values())
    assert result == ["conflict", "ok"], outcomes
    conflict_payload = [value[1] for value in outcomes.values() if value[0] == "conflict"][0]
    assert conflict_payload is not None
    details = conflict_payload.get("details", {})
    assert details.get("constraint") == ONE_ACTIVE_INDEX
    assert details.get("sqlstate") == "23505"

    active = active_rows(tenant)
    assert len(active) == 1
    assert active[0][0] in {"w2", "w3"}
    with tenant.engine.connect() as conn:
        statuses = dict(conn.execute(sa.text("select code, status from match_weight_version")).all())
    # the winner retired w1; the loser rolled back and left its own draft untouched
    assert statuses["w1"] == "retired"
    assert list(statuses.values()).count("active") == 1
    assert list(statuses.values()).count("draft") == 1


def test_partial_index_is_the_last_line_of_defence(tenant):
    """Even a careless direct insert can not create a second active row."""
    insert_version(tenant.engine, code="w1", status="active")
    with pytest.raises(sa.exc.IntegrityError) as caught:
        insert_version(tenant.engine, code="w2", status="active")
    assert ONE_ACTIVE_INDEX in str(caught.value)
