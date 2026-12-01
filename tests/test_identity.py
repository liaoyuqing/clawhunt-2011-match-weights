"""Signed identity: what a caller must prove before any write is accepted.

These cases pin the header format, the signature, the key id ring, the clock
window, the role catalogue and the two configuration failures that must stop
the process from starting. They also pin the fail closed path when the key
disappears at runtime, and the rotation window that lets an old key finish
gracefully before it is dropped.
"""
from __future__ import annotations

import time

import pytest

from app.config import (
    ConfigError,
    IDENTITY_CLOCK_TOLERANCE_VAR,
    IDENTITY_KEY_ID_VAR,
    IDENTITY_PREVIOUS_KEY_ID_VAR,
    IDENTITY_PREVIOUS_KEY_VAR,
    IDENTITY_SIGNING_KEY_VAR,
    ROLE_MATCH_ADMIN,
    ROLE_OPS_SUPERVISOR,
    Settings,
    settings_from_env,
    validate_identity_settings,
)
from app.factory import create_app
from app.errors import InvalidIdentityError
from app.identity import signature_for, verify_principal
from tests.conftest import (
    ORG,
    SITE,
    TEST_CLOCK_TOLERANCE,
    TEST_KEY_ID,
    TEST_PREVIOUS_KEY,
    TEST_PREVIOUS_KEY_ID,
    TEST_SIGNING_KEY,
    headers,
    principal_header,
    signed_settings,
)

BASE = "/api/match/weight-versions"
NEW_SIGNING_KEY = "test-signing-key-after-the-rotation"
NEW_KEY_ID = "k-2011-rotated"


def _now() -> int:
    # Computed per test: a long suite must not outlive the signed timestamp.
    return int(time.time())


def _post(client, header: dict[str, str]):
    return client.post(BASE, json={"code": "w1"}, headers=header)


def _client(tenant, monkeypatch, settings: Settings):
    from fastapi.testclient import TestClient

    monkeypatch.setenv(IDENTITY_SIGNING_KEY_VAR, settings.identity_signing_key or "")
    monkeypatch.setenv(IDENTITY_KEY_ID_VAR, settings.identity_key_id or "")
    monkeypatch.setenv(IDENTITY_CLOCK_TOLERANCE_VAR, str(settings.identity_clock_tolerance))
    if settings.identity_previous_key:
        monkeypatch.setenv(IDENTITY_PREVIOUS_KEY_VAR, settings.identity_previous_key)
        monkeypatch.setenv(IDENTITY_PREVIOUS_KEY_ID_VAR, settings.identity_previous_key_id or "")
    return TestClient(create_app(settings=settings, engine=tenant.engine))


def test_a_correctly_signed_caller_is_accepted(client):
    response = _post(client, headers(ROLE_MATCH_ADMIN, agent="op-1001"))
    assert response.status_code == 201, response.text
    assert response.json()["created_by"] == "op-1001"


def test_a_forged_signature_is_401(client):
    forged = "0" * 64
    response = _post(client, headers(ROLE_MATCH_ADMIN, signature=forged))
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_identity"


def test_rewriting_the_role_invalidates_the_signature(client):
    signed = principal_header(ROLE_MATCH_ADMIN, issued_at=_now())
    agent, _role, issued, key_id, signature = signed.split(".")
    tampered = ".".join((agent, ROLE_OPS_SUPERVISOR, issued, key_id, signature))
    response = _post(client, headers(principal=tampered))
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_identity"


def test_rewriting_the_timestamp_invalidates_the_signature(client):
    signed = principal_header(ROLE_MATCH_ADMIN, issued_at=_now())
    agent, role, issued, key_id, signature = signed.split(".")
    tampered = ".".join((agent, role, str(int(issued) + 10), key_id, signature))
    response = _post(client, headers(principal=tampered))
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_identity"


def test_a_header_without_a_key_id_is_401(client):
    moment = _now()
    token = signature_for(TEST_SIGNING_KEY, "op-1001", ROLE_MATCH_ADMIN, moment, TEST_KEY_ID)
    signed = "op-1001." + ROLE_MATCH_ADMIN + "." + str(moment) + "." + token
    response = _post(client, headers(principal=signed))
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_identity"


def test_an_unknown_key_id_is_401(client):
    moment = _now()
    token = signature_for(TEST_SIGNING_KEY, "op-1001", ROLE_MATCH_ADMIN, moment, "k-retired")
    signed = "op-1001." + ROLE_MATCH_ADMIN + "." + str(moment) + ".k-retired." + token
    response = _post(client, headers(principal=signed))
    assert response.status_code == 401
    assert response.json()["details"]["key_id"] == "k-retired"


def test_a_stale_signature_is_401(client):
    stale = _now() - (TEST_CLOCK_TOLERANCE + 5)
    response = _post(client, headers(ROLE_MATCH_ADMIN, issued_at=stale))
    assert response.status_code == 401
    body = response.json()
    assert body["error"] == "expired_identity"
    assert body["details"]["tolerance_seconds"] == TEST_CLOCK_TOLERANCE


def test_an_unknown_role_is_403(client):
    moment = _now()
    token = signature_for(TEST_SIGNING_KEY, "op-1001", "root", moment, TEST_KEY_ID)
    signed = "op-1001.root." + str(moment) + "." + TEST_KEY_ID + "." + token
    response = _post(client, headers(principal=signed))
    assert response.status_code == 403
    body = response.json()
    assert body["error"] == "unknown_role"
    assert sorted(body["details"]["allowed_roles"]) == [ROLE_MATCH_ADMIN, ROLE_OPS_SUPERVISOR]


@pytest.mark.parametrize("signature", ["0" * 64, "non-ascii-signature"])
def test_a_non_ascii_signature_is_rejected_not_raised(signature, monkeypatch):
    # HTTP headers are latin-1 at the wire, but the verifier is also called
    # directly (replay tooling), so it must never raise UnicodeError.
    monkeypatch.setenv(IDENTITY_SIGNING_KEY_VAR, TEST_SIGNING_KEY)
    monkeypatch.setenv(IDENTITY_KEY_ID_VAR, TEST_KEY_ID)
    forged = (
        "op-1001." + ROLE_MATCH_ADMIN + "." + str(_now()) + "." + TEST_KEY_ID + "." + signature
    )
    with pytest.raises(InvalidIdentityError):
        verify_principal(forged, settings=signed_settings())


def test_a_malformed_header_is_401(client):
    response = _post(client, headers(principal="op-1001." + ROLE_MATCH_ADMIN))
    assert response.status_code == 401
    assert response.json()["error"] == "invalid_identity"


def test_legacy_headers_are_refused_even_with_a_valid_signature(client):
    mixed = dict(headers(ROLE_MATCH_ADMIN))
    mixed["X-Actor-Id"] = "op-1001"
    response = _post(client, mixed)
    assert response.status_code == 403
    body = response.json()
    assert body["error"] == "legacy_identity_header"
    assert body["details"]["legacy_headers"] == ["X-Actor-Id"]


def test_the_previous_key_is_accepted_inside_the_rotation_window(tenant, monkeypatch):
    settings = Settings(
        identity_signing_key=NEW_SIGNING_KEY,
        identity_key_id=NEW_KEY_ID,
        identity_previous_key=TEST_SIGNING_KEY,
        identity_previous_key_id=TEST_KEY_ID,
        identity_clock_tolerance=TEST_CLOCK_TOLERANCE,
    )
    client = _client(tenant, monkeypatch, settings)
    signed = headers(ROLE_MATCH_ADMIN, key=TEST_SIGNING_KEY, key_id=TEST_KEY_ID)
    response = _post(client, signed)
    assert response.status_code == 201, response.text


def test_a_key_outside_the_ring_is_401(tenant, monkeypatch):
    settings = Settings(
        identity_signing_key=NEW_SIGNING_KEY,
        identity_key_id=NEW_KEY_ID,
        identity_previous_key=TEST_SIGNING_KEY,
        identity_previous_key_id=TEST_KEY_ID,
        identity_clock_tolerance=TEST_CLOCK_TOLERANCE,
    )
    client = _client(tenant, monkeypatch, settings)
    forged = headers(ROLE_MATCH_ADMIN, key="a-key-nobody-registered", key_id="k-oldest")
    response = _post(client, forged)
    assert response.status_code == 401
    assert response.json()["details"]["key_id"] == "k-oldest"


def test_an_old_key_signature_expires_with_its_timestamp(tenant, monkeypatch):
    settings = Settings(
        identity_signing_key=NEW_SIGNING_KEY,
        identity_key_id=NEW_KEY_ID,
        identity_previous_key=TEST_SIGNING_KEY,
        identity_previous_key_id=TEST_KEY_ID,
        identity_clock_tolerance=TEST_CLOCK_TOLERANCE,
    )
    client = _client(tenant, monkeypatch, settings)
    stale = _now() - (TEST_CLOCK_TOLERANCE + 5)
    signed = headers(ROLE_MATCH_ADMIN, key=TEST_SIGNING_KEY, key_id=TEST_KEY_ID, issued_at=stale)
    response = _post(client, signed)
    assert response.status_code == 401
    assert response.json()["error"] == "expired_identity"


def test_the_app_refuses_to_start_without_a_signing_key(tenant):
    with pytest.raises(ConfigError, match=IDENTITY_SIGNING_KEY_VAR):
        create_app(
            settings=Settings(identity_key_id=TEST_KEY_ID, identity_clock_tolerance=60),
            engine=tenant.engine,
        )


def test_the_app_refuses_to_start_without_a_key_id(tenant):
    with pytest.raises(ConfigError, match=IDENTITY_KEY_ID_VAR):
        create_app(
            settings=Settings(identity_signing_key=TEST_SIGNING_KEY, identity_clock_tolerance=60),
            engine=tenant.engine,
        )


def test_the_app_refuses_to_start_without_a_clock_tolerance(tenant):
    with pytest.raises(ConfigError, match=IDENTITY_CLOCK_TOLERANCE_VAR):
        create_app(
            settings=Settings(identity_signing_key=TEST_SIGNING_KEY, identity_key_id=TEST_KEY_ID),
            engine=tenant.engine,
        )


def test_the_app_refuses_a_previous_key_without_its_id(tenant):
    with pytest.raises(ConfigError, match=IDENTITY_PREVIOUS_KEY_ID_VAR):
        create_app(
            settings=Settings(
                identity_signing_key=TEST_SIGNING_KEY,
                identity_key_id=TEST_KEY_ID,
                identity_previous_key=TEST_PREVIOUS_KEY,
                identity_clock_tolerance=60,
            ),
            engine=tenant.engine,
        )


@pytest.mark.parametrize("tolerance", [0, -1, 301, 3600])
def test_the_app_refuses_an_out_of_range_tolerance(tenant, tolerance):
    with pytest.raises(ConfigError, match=IDENTITY_CLOCK_TOLERANCE_VAR):
        validate_identity_settings(
            Settings(
                identity_signing_key=TEST_SIGNING_KEY,
                identity_key_id=TEST_KEY_ID,
                identity_clock_tolerance=tolerance,
            )
        )


def test_the_env_loader_requires_the_identity_values():
    with pytest.raises(ConfigError, match=IDENTITY_SIGNING_KEY_VAR):
        settings_from_env({})
    with pytest.raises(ConfigError, match=IDENTITY_KEY_ID_VAR):
        settings_from_env({IDENTITY_SIGNING_KEY_VAR: TEST_SIGNING_KEY})
    with pytest.raises(ConfigError, match=IDENTITY_CLOCK_TOLERANCE_VAR):
        settings_from_env(
            {IDENTITY_SIGNING_KEY_VAR: TEST_SIGNING_KEY, IDENTITY_KEY_ID_VAR: TEST_KEY_ID}
        )
    with pytest.raises(ConfigError, match=IDENTITY_SIGNING_KEY_VAR):
        settings_from_env({IDENTITY_CLOCK_TOLERANCE_VAR: "60"})
    loaded = settings_from_env(
        {
            IDENTITY_SIGNING_KEY_VAR: TEST_SIGNING_KEY,
            IDENTITY_KEY_ID_VAR: TEST_KEY_ID,
            IDENTITY_CLOCK_TOLERANCE_VAR: "60",
        }
    )
    assert loaded.identity_signing_key == TEST_SIGNING_KEY
    assert loaded.identity_key_id == TEST_KEY_ID
    assert loaded.identity_clock_tolerance == 60


def test_removing_the_key_at_runtime_answers_503(client, monkeypatch):
    monkeypatch.delenv(IDENTITY_SIGNING_KEY_VAR)
    response = _post(client, headers(ROLE_MATCH_ADMIN))
    assert response.status_code == 503
    assert response.json()["error"] == "identity_unavailable"
    assert response.json()["details"]["signing_key_configured"] is False


def test_a_different_live_key_answers_503(client, monkeypatch):
    monkeypatch.setenv(IDENTITY_SIGNING_KEY_VAR, "a-rotated-key-nobody-signed-with")
    response = _post(client, headers(ROLE_MATCH_ADMIN))
    assert response.status_code == 503
    assert response.json()["error"] == "identity_unavailable"


def test_a_different_live_key_id_answers_503(client, monkeypatch):
    monkeypatch.setenv(IDENTITY_KEY_ID_VAR, "k-somewhere-else")
    response = _post(client, headers(ROLE_MATCH_ADMIN))
    assert response.status_code == 503
    assert response.json()["error"] == "identity_unavailable"
