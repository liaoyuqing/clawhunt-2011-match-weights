"""Audit trail: activation must be attributable, with before and after state."""
from __future__ import annotations

import json

import pytest
import sqlalchemy as sa

from app.config import Settings
from app.errors import ValidationFailure
from app.service import WeightVersionService
from tests.conftest import ORG, SITE, insert_version, make_version, weights_json


def events(tenant):
    with tenant.engine.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                sa.text(
                    "select seq, event, actor_id, target_type, target_id, before, after "
                    "from audit_log order by seq"
                )
            ).mappings()
        ]


def test_activation_records_before_and_after_state(session, versions, tenant):
    first = make_version(session, code="w1", activate=True)
    second = make_version(session, code="w2")
    versions.activate(version_id=second.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.commit()
    rows = [
        row
        for row in events(tenant)
        if row["event"] == "match.weight_version.activated"
        and row["target_id"] == str(second.id)
    ]
    assert len(rows) == 1
    row = rows[0]
    assert row["actor_id"] == "op-supervisor"
    assert row["target_type"] == "match_weight_version"
    assert row["target_id"] == str(second.id)
    assert row["before"]["active"]["code"] == "w1"
    assert row["before"]["active"]["status"] == "active"
    assert row["after"]["active"]["code"] == "w2"
    assert row["after"]["retired"]["code"] == "w1"


def test_a_refused_activation_writes_no_audit_row(session, versions, tenant):
    # Raw insert: the setup itself must not write an activation event, otherwise the
    # assertion below would only prove that the setup was quiet.
    insert_version(tenant.engine, code="w1", status="active")
    broken = make_version(session, code="w2", weights=weights_json(historical="0.048"))
    session.commit()
    before = events(tenant)
    with pytest.raises(ValidationFailure):
        versions.activate(version_id=broken.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.commit()
    assert [row for row in events(tenant) if row["event"].endswith("activated")] == []
    assert events(tenant) == before


def test_create_patch_and_delete_are_audited(session, versions, tenant):
    row = make_version(session, code="w1")
    versions.patch_draft(
        version_id=row.id, org_id=ORG, site_id=SITE, actor="op-editor", note="winter tuning"
    )
    versions.soft_delete(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-editor")
    session.commit()
    names = [entry["event"] for entry in events(tenant)]
    assert names == [
        "match.weight_version.created",
        "match.weight_version.updated",
        "match.weight_version.deleted",
    ]
    updated = [entry for entry in events(tenant) if entry["event"].endswith("updated")][0]
    assert updated["before"]["note"] is None
    assert updated["after"]["note"] == "winter tuning"
    deleted = [entry for entry in events(tenant) if entry["event"].endswith("deleted")][0]
    assert deleted["after"]["deleted_at"] is not None


def test_null_sink_writes_nothing(session, tenant):
    service = WeightVersionService(session, settings=Settings(audit_sink="null"))
    row = service.create_draft(org_id=ORG, site_id=SITE, actor="op-tools", code="w1")
    service.activate(version_id=row.id, org_id=ORG, site_id=SITE, actor="op-supervisor")
    session.commit()
    assert events(tenant) == []


def test_audit_payload_keeps_decimal_text_not_floats(session, versions, tenant):
    make_version(session, code="w1", activate=True)
    session.commit()
    created = [row for row in events(tenant) if row["event"].endswith("created")][0]
    raw = created["after"]
    payload = raw if isinstance(raw, dict) else json.loads(raw)
    assert isinstance(payload["weights"]["supply_demand"], str)
    assert payload["weights"]["supply_demand"] == "0.35"


def test_audit_rows_carry_the_tenant_columns(session, versions, tenant):
    make_version(session, code="w1", activate=True)
    session.commit()
    with tenant.engine.connect() as conn:
        row = conn.execute(
            sa.text(
                "select org_id, site_id, created_by, created_at from audit_log limit 1"
            )
        ).mappings().one()
    assert row["org_id"] == ORG and row["site_id"] == SITE
    assert row["created_by"] == "fixture"
    assert row["created_at"] is not None
