"""HTTP interface: status codes, permissions, tenant scoping and replay."""
from __future__ import annotations

import uuid

import pytest

from app import scoring
from tests.conftest import (
    ALL_PERMISSIONS,
    ORG,
    SITE,
    candidates,
    headers,
    insert_version,
    weights_json,
)

WRITE = headers("match.weight.write", "match.weight.read")
ACTIVATE = headers("match.weight.activate", "match.weight.read")
RUNNER = headers("match.run.execute", "match.run.read")
EVERYTHING = headers(*ALL_PERMISSIONS)
BASE = "/api/match/weight-versions"


def create_version(client, code="w1", weights=None, headers_=WRITE):
    body = {"code": code}
    if weights is not None:
        body["weights"] = weights
    response = client.post(BASE, json=body, headers=headers_)
    assert response.status_code == 201, response.text
    return response.json()


def test_healthz_reports_the_algo_version(client):
    body = client.get("/healthz").json()
    assert body["status"] == "ok"
    assert body["algo_version"] == scoring.ALGO_VERSION


def test_create_returns_201_with_a_draft_and_the_baseline_weights(client):
    body = create_version(client)
    assert body["status"] == "draft"
    assert body["code"] == "w1"
    assert body["weights"] == dict(scoring.DEFAULT_WEIGHTS)
    assert body["activated_at"] is None
    assert body["deleted_at"] is None
    assert body["org_id"] == ORG and body["site_id"] == SITE


def test_create_without_the_write_permission_is_403(client):
    response = client.post(BASE, json={"code": "w1"}, headers=headers("match.weight.read"))
    assert response.status_code == 403
    assert response.json()["error"] == "forbidden"
    assert response.json()["details"]["required_permission"] == "match.weight.write"


def test_missing_actor_header_is_401(client):
    response = client.post(BASE, json={"code": "w1"}, headers={"X-Org-Id": ORG, "X-Site-Id": SITE})
    assert response.status_code == 401


def test_duplicate_code_is_409(client):
    create_version(client, code="w1")
    response = client.post(BASE, json={"code": "w1"}, headers=WRITE)
    assert response.status_code == 409
    assert response.json()["error"] == "conflict"


def test_invalid_code_shape_is_422(client):
    response = client.post(BASE, json={"code": "W 1"}, headers=WRITE)
    assert response.status_code == 422


def test_patch_updates_a_draft(client):
    created = create_version(client)
    response = client.patch(
        BASE + "/" + created["id"], json={"note": "tuned for winter intake"}, headers=WRITE
    )
    assert response.status_code == 200
    assert response.json()["note"] == "tuned for winter intake"


def test_patch_of_an_active_version_is_409(client):
    created = create_version(client)
    assert client.post(BASE + "/" + created["id"] + "/activate", headers=ACTIVATE).status_code == 200
    response = client.patch(BASE + "/" + created["id"], json={"note": "late edit"}, headers=WRITE)
    assert response.status_code == 409
    assert response.json()["details"]["status"] == "active"


def test_patch_of_an_unknown_version_is_404(client):
    response = client.patch(BASE + "/" + str(uuid.uuid4()), json={"note": "x"}, headers=WRITE)
    assert response.status_code == 404


def test_patch_with_no_field_is_422(client):
    created = create_version(client)
    response = client.patch(BASE + "/" + created["id"], json={}, headers=WRITE)
    assert response.status_code == 422


def test_activation_requires_the_supervisor_permission(client):
    created = create_version(client)
    response = client.post(BASE + "/" + created["id"] + "/activate", headers=WRITE)
    assert response.status_code == 403
    assert response.json()["details"]["required_permission"] == "match.weight.activate"


def test_activation_with_a_bad_sum_is_422(client):
    created = create_version(client, code="w2", weights=weights_json(historical="0.048"))
    response = client.post(BASE + "/" + created["id"] + "/activate", headers=ACTIVATE)
    assert response.status_code == 422
    body = response.json()
    assert body["error"] == "invalid_configuration"
    assert body["details"]["weights_sum"] == "0.998"


def test_activation_retires_the_previous_version(client):
    first = create_version(client, code="w1")
    assert client.post(BASE + "/" + first["id"] + "/activate", headers=ACTIVATE).status_code == 200
    second = create_version(client, code="w2", weights=weights_json(historical="0.06", activity="0.09"))
    body = client.post(BASE + "/" + second["id"] + "/activate", headers=ACTIVATE).json()
    assert body["changed"] is True
    assert body["retired_code"] == "w1"
    assert body["version"]["status"] == "active"
    listing = client.get(BASE, params={"status": "active"}, headers=WRITE).json()
    assert [row["code"] for row in listing] == ["w2"]
    retired = client.get(BASE, params={"status": "retired"}, headers=WRITE).json()
    assert [row["code"] for row in retired] == ["w1"]


def test_list_pagination(client):
    for index in range(5):
        create_version(client, code="w" + str(index + 1))
    first_page = client.get(BASE, params={"limit": 2, "offset": 0}, headers=WRITE).json()
    second_page = client.get(BASE, params={"limit": 2, "offset": 2}, headers=WRITE).json()
    assert len(first_page) == 2 and len(second_page) == 2
    assert {row["code"] for row in first_page}.isdisjoint({row["code"] for row in second_page})


def test_list_rejects_an_unknown_status(client):
    response = client.get(BASE, params={"status": "paused"}, headers=WRITE)
    assert response.status_code == 422


def test_versions_are_scoped_to_the_calling_tenant(client):
    created = create_version(client, code="w1")
    other = headers(*ALL_PERMISSIONS, org="org-other")
    assert client.get(BASE + "/" + created["id"], headers=other).status_code == 404
    assert client.get(BASE, headers=other).json() == []


def test_delete_draft_returns_204_and_then_404(client):
    created = create_version(client, code="w1")
    assert client.delete(BASE + "/" + created["id"], headers=WRITE).status_code == 204
    assert client.get(BASE + "/" + created["id"], headers=WRITE).status_code == 404


def test_delete_active_version_is_409(client):
    created = create_version(client, code="w1")
    client.post(BASE + "/" + created["id"] + "/activate", headers=ACTIVATE)
    response = client.delete(BASE + "/" + created["id"], headers=WRITE)
    assert response.status_code == 409


def test_run_and_replay_round_trip(client):
    created = create_version(client, code="w1")
    client.post(BASE + "/" + created["id"] + "/activate", headers=ACTIVATE)
    payload = {
        "request": {"demand_id": "req-01", "industry": "industry-1"},
        "candidates": candidates(5, 6),
        "request_key": "api-run-01",
    }
    run_response = client.post("/api/match/runs", json=payload, headers=RUNNER)
    assert run_response.status_code == 201, run_response.text
    run = run_response.json()
    assert run["candidate_count"] == 6
    assert [item["position"] for item in run["items"]] == list(range(1, 7))
    replay = client.post("/api/match/runs/" + run["id"] + "/replay", headers=RUNNER)
    assert replay.status_code == 200
    body = replay.json()
    assert body["identical"] is True
    assert body["compared"] == 6
    assert body["weight_code"] == "w1"


def test_run_without_an_active_version_is_409(client):
    response = client.post(
        "/api/match/runs",
        json={"request": {}, "candidates": candidates(1, 2)},
        headers=RUNNER,
    )
    assert response.status_code == 409


def test_run_with_a_bad_candidate_is_422(client):
    created = create_version(client, code="w1")
    client.post(BASE + "/" + created["id"] + "/activate", headers=ACTIVATE)
    broken = candidates(2, 1)
    broken[0]["features"]["semantic"] = "1.4"
    response = client.post(
        "/api/match/runs", json={"request": {}, "candidates": broken}, headers=RUNNER
    )
    assert response.status_code == 422


def test_run_requires_the_execute_permission(client):
    response = client.post(
        "/api/match/runs",
        json={"request": {}, "candidates": candidates(3, 2)},
        headers=headers("match.run.read"),
    )
    assert response.status_code == 403


def test_replay_of_an_unknown_run_is_404(client):
    response = client.post("/api/match/runs/" + str(uuid.uuid4()) + "/replay", headers=RUNNER)
    assert response.status_code == 404
