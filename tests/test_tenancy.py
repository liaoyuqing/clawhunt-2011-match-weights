"""Write side tenant isolation.

Covers the case the earlier rounds left untested: a caller holding a perfectly
valid signature for tenant A must not be able to touch tenant B. The answer is
404 rather than 403 on purpose, so a foreign caller cannot probe which version
ids exist, and the target row must be byte for byte unchanged afterwards.
Replay is included in the same file because it is the write endpoint that must
not write.
"""
from __future__ import annotations

import sqlalchemy as sa

from app.config import ROLE_MATCH_ADMIN, ROLE_OPS_SUPERVISOR
from tests.conftest import ORG, SITE, candidates, headers, insert_version

BASE = "/api/match/weight-versions"
RUNS = "/api/match/runs"
ORG_A = "org-alpha"
ORG_B = "org-beta"

SNAPSHOT = sa.text(
    "select status, weights::text as weights, penalties::text as penalties, "
    "note, activated_at, updated_at from match_weight_version where id = :id"
)
COUNTS = sa.text(
    "select (select count(*) from match_run) as runs, "
    "(select count(*) from match_run_item) as items, "
    "(select count(*) from audit_log) as audit"
)


def snapshot(tenant, version_id) -> dict:
    with tenant.engine.connect() as conn:
        return dict(conn.execute(SNAPSHOT, {"id": version_id}).mappings().one())


def counts(tenant) -> dict:
    with tenant.engine.connect() as conn:
        return dict(conn.execute(COUNTS).mappings().one())


def create_foreign_version(client, code="b1"):
    response = client.post(
        BASE, json={"code": code}, headers=headers(ROLE_MATCH_ADMIN, org=ORG_B)
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_patch_of_a_foreign_version_is_404_and_leaves_it_untouched(client, tenant):
    version_id = insert_version(tenant.engine, code="b1", org=ORG_B)
    before = snapshot(tenant, version_id)
    response = client.patch(
        BASE + "/" + str(version_id),
        json={"note": "hijacked", "weights": {"supply_demand": "0.9"}},
        headers=headers(ROLE_MATCH_ADMIN, org=ORG_A),
    )
    assert response.status_code == 404
    assert response.json()["error"] == "not_found"
    assert snapshot(tenant, version_id) == before


def test_activation_of_a_foreign_version_is_404_and_leaves_it_untouched(client, tenant):
    version_id = insert_version(tenant.engine, code="b1", org=ORG_B)
    before = snapshot(tenant, version_id)
    response = client.post(
        BASE + "/" + str(version_id) + "/activate",
        headers=headers(ROLE_OPS_SUPERVISOR, org=ORG_A),
    )
    assert response.status_code == 404
    assert snapshot(tenant, version_id) == before
    assert snapshot(tenant, version_id)["status"] == "draft"
    assert snapshot(tenant, version_id)["activated_at"] is None


def test_delete_of_a_foreign_version_is_404_and_leaves_it_untouched(client, tenant):
    version_id = insert_version(tenant.engine, code="b1", org=ORG_B)
    before = snapshot(tenant, version_id)
    response = client.delete(
        BASE + "/" + str(version_id), headers=headers(ROLE_MATCH_ADMIN, org=ORG_A)
    )
    assert response.status_code == 404
    assert snapshot(tenant, version_id) == before


def test_replay_of_a_foreign_run_is_404_and_writes_nothing(client, tenant):
    version = create_foreign_version(client)
    activated = client.post(
        BASE + "/" + version["id"] + "/activate",
        headers=headers(ROLE_OPS_SUPERVISOR, org=ORG_B),
    )
    assert activated.status_code == 200, activated.text
    created = client.post(
        RUNS,
        json={"request": {"demand_id": "req-b"}, "candidates": candidates(3, 5)},
        headers=headers(ROLE_MATCH_ADMIN, org=ORG_B),
    )
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    before = counts(tenant)
    response = client.post(
        RUNS + "/" + run_id + "/replay",
        headers=headers(ROLE_MATCH_ADMIN, org=ORG_A),
    )
    assert response.status_code == 404
    assert counts(tenant) == before


def test_replay_writes_no_rows(client, tenant):
    version = client.post(BASE, json={"code": "w1"}, headers=headers(ROLE_MATCH_ADMIN))
    assert version.status_code == 201, version.text
    activated = client.post(
        BASE + "/" + version.json()["id"] + "/activate",
        headers=headers(ROLE_OPS_SUPERVISOR),
    )
    assert activated.status_code == 200, activated.text
    created = client.post(
        RUNS,
        json={"request": {"demand_id": "req-01"}, "candidates": candidates(7, 6)},
        headers=headers(ROLE_MATCH_ADMIN),
    )
    assert created.status_code == 201, created.text
    run_id = created.json()["id"]
    before = counts(tenant)
    replay = client.post(RUNS + "/" + run_id + "/replay", headers=headers(ROLE_MATCH_ADMIN))
    assert replay.status_code == 200, replay.text
    body = replay.json()
    assert body["identical"] is True
    assert body["compared"] == 6
    assert counts(tenant) == before


def test_a_foreign_tenant_cannot_read_a_version_or_a_run(client, tenant):
    version = create_foreign_version(client)
    activated = client.post(
        BASE + "/" + version["id"] + "/activate",
        headers=headers(ROLE_OPS_SUPERVISOR, org=ORG_B),
    )
    assert activated.status_code == 200
    created = client.post(
        RUNS,
        json={"request": {}, "candidates": candidates(4, 4)},
        headers=headers(ROLE_MATCH_ADMIN, org=ORG_B),
    )
    run_id = created.json()["id"]
    foreign = headers(ROLE_MATCH_ADMIN, org=ORG_A)
    assert client.get(BASE + "/" + version["id"], headers=foreign).status_code == 404
    assert client.get(RUNS + "/" + run_id, headers=foreign).status_code == 404
    assert client.get(RUNS, headers=foreign).json() == []
