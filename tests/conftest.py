"""Test harness.

Every test gets its own PostgreSQL schema, created and dropped around the case, so
tests may insert, tamper and delete rows without ever seeing each other's data.

A real PostgreSQL server (16, with pgvector available for the wider platform) is
required on purpose: the single active version guarantee is a partial unique
index and the replay guarantee leans on JSONB and NUMERIC semantics that SQLite
does not reproduce. The URL arrives through MATCH_TEST_DATABASE_URL; when it is
missing the run stops with one readable line instead of a wall of connection
errors.
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Iterator

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session, sessionmaker

from app import scoring
from app.config import (
    IDENTITY_CLOCK_TOLERANCE_VAR,
    IDENTITY_KEY_ID_VAR,
    IDENTITY_PREVIOUS_KEY_ID_VAR,
    IDENTITY_PREVIOUS_KEY_VAR,
    IDENTITY_SIGNING_KEY_VAR,
    ROLE_MATCH_ADMIN,
    TEST_DATABASE_URL_VAR,
    Settings,
)
from app.db import normalise_url
from app.factory import create_app
from app.identity import signature_for
from app.models import Base
from app.service import MatchRunService, WeightVersionService

ORG = "org-demo"
SITE = "site-demo"
NOW = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)

TEST_SIGNING_KEY = "test-signing-key-for-the-2011-suite"
TEST_KEY_ID = "k-2011-current"
TEST_PREVIOUS_KEY = "test-previous-key-for-the-2011-suite"
TEST_PREVIOUS_KEY_ID = "k-2011-previous"
TEST_CLOCK_TOLERANCE = 60


def signed_settings() -> Settings:
    """Settings the HTTP tests start the app with: key present, window fixed."""
    return Settings(
        identity_signing_key=TEST_SIGNING_KEY,
        identity_key_id=TEST_KEY_ID,
        identity_clock_tolerance=TEST_CLOCK_TOLERANCE,
    )


def database_url() -> str:
    raw = os.environ.get(TEST_DATABASE_URL_VAR, "").strip()
    if not raw:
        pytest.exit(
            "set " + TEST_DATABASE_URL_VAR + " to a PostgreSQL 16 database URL before running pytest",
            returncode=2,
        )
    return normalise_url(raw)


class Tenant:
    """One isolated schema plus the session factories that point at it."""

    def __init__(self, engine: sa.Engine, schema: str) -> None:
        self.engine = engine
        self.schema = schema
        self.factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)

    def session(self) -> Session:
        return self.factory()

    def extra_engine(self) -> sa.Engine:
        """Second engine on the same schema; the concurrency case needs one."""
        return sa.create_engine(
            self.engine.url,
            future=True,
            connect_args={"options": "-csearch_path=" + self.schema},
        )


@pytest.fixture(scope="session")
def base_url() -> str:
    return database_url()


@pytest.fixture()
def tenant(base_url: str) -> Iterator[Tenant]:
    schema = "t_" + uuid.uuid4().hex[:12]
    admin = sa.create_engine(base_url, future=True)
    with admin.begin() as conn:
        conn.execute(sa.text('create schema "' + schema + '"'))
    engine = sa.create_engine(
        base_url, future=True, connect_args={"options": "-csearch_path=" + schema}
    )
    with engine.begin() as conn:
        Base.metadata.create_all(conn)
    slice_ = Tenant(engine, schema)
    try:
        yield slice_
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(sa.text('drop schema if exists "' + schema + '" cascade'))
        admin.dispose()


@pytest.fixture()
def session(tenant: Tenant) -> Iterator[Session]:
    current = tenant.session()
    try:
        yield current
        current.commit()
    finally:
        current.close()


@pytest.fixture()
def versions(tenant: Tenant, session: Session) -> WeightVersionService:
    return WeightVersionService(session, settings=Settings())


@pytest.fixture()
def runs(tenant: Tenant, session: Session, versions: WeightVersionService) -> MatchRunService:
    return MatchRunService(session, settings=Settings(), weights=versions)


@pytest.fixture()
def client(tenant: Tenant, monkeypatch: pytest.MonkeyPatch):
    from fastapi.testclient import TestClient

    # The key is re-read per request, exactly as in production: without this
    # the app would (correctly) answer 503 for every call.
    monkeypatch.setenv(IDENTITY_SIGNING_KEY_VAR, TEST_SIGNING_KEY)
    monkeypatch.setenv(IDENTITY_KEY_ID_VAR, TEST_KEY_ID)
    monkeypatch.delenv(IDENTITY_PREVIOUS_KEY_VAR, raising=False)
    monkeypatch.delenv(IDENTITY_PREVIOUS_KEY_ID_VAR, raising=False)
    monkeypatch.setenv(IDENTITY_CLOCK_TOLERANCE_VAR, str(TEST_CLOCK_TOLERANCE))
    return TestClient(create_app(settings=signed_settings(), engine=tenant.engine))


def fresh_replay(
    tenant: Tenant,
    run_id: Any,
    org: str = ORG,
    site: str = SITE,
    allow_missing_features: bool = False,
):
    """Replay through a brand new session, closed afterwards.

    Replay writes nothing, but it must work from a separate connection, the way
    the operations console calls it; the session is always closed so a leaked
    transaction can never block the schema teardown.
    """
    from app.replay import replay_run

    session = tenant.session()
    try:
        return replay_run(
            session, run_id, org, site,
            allow_missing_features=allow_missing_features,
        )
    finally:
        session.close()


def principal_header(
    role: str = ROLE_MATCH_ADMIN,
    *,
    agent: str = "op-1001",
    issued_at: int | None = None,
    key: str = TEST_SIGNING_KEY,
    key_id: str = TEST_KEY_ID,
    signature: str | None = None,
) -> str:
    """Build one X-Principal value; signature=None signs it correctly."""
    moment = int(datetime.now(tz=timezone.utc).timestamp()) if issued_at is None else issued_at
    token = (
        signature
        if signature is not None
        else signature_for(key, agent, role, moment, key_id)
    )
    return agent + "." + role + "." + str(moment) + "." + key_id + "." + token


def headers(
    role: str = ROLE_MATCH_ADMIN,
    *,
    agent: str = "op-1001",
    org: str = ORG,
    site: str = SITE,
    request_id: str | None = None,
    issued_at: int | None = None,
    key: str = TEST_SIGNING_KEY,
    key_id: str = TEST_KEY_ID,
    signature: str | None = None,
    principal: str | None = None,
) -> dict[str, str]:
    """A signed caller scoped to one tenant."""
    values = {
        "X-Principal": principal
        if principal is not None
        else principal_header(
            role,
            agent=agent,
            issued_at=issued_at,
            key=key,
            key_id=key_id,
            signature=signature,
        ),
        "X-Org-Id": org,
        "X-Site-Id": site,
    }
    if request_id:
        values["X-Request-Id"] = request_id
    return values


def weights_json(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = dict(scoring.DEFAULT_WEIGHTS)
    base.update(overrides)
    return base


def insert_version(
    engine: sa.Engine,
    *,
    code: str = "w1",
    status: str = "draft",
    weights: dict[str, Any] | None = None,
    penalties: dict[str, Any] | None = None,
    org: str = ORG,
    site: str = SITE,
) -> uuid.UUID:
    """Insert a version with raw SQL so model level rules are tested directly."""
    payload = json.dumps(scoring.DEFAULT_WEIGHTS if weights is None else weights)
    penalty_payload = json.dumps(
        scoring.default_penalties() if penalties is None else penalties
    )
    with engine.begin() as conn:
        return conn.execute(
            sa.text(
                "insert into match_weight_version "
                "(org_id, site_id, created_by, code, weights, penalties, status) "
                "values (:org, :site, 'fixture', :code, "
                "cast(:weights as jsonb), cast(:penalties as jsonb), :status) "
                "returning id"
            ),
            {
                "org": org,
                "site": site,
                "code": code,
                "weights": payload,
                "penalties": penalty_payload,
                "status": status,
            },
        ).scalar_one()


def candidates(seed: int, size: int = 8, prefix: str | None = None) -> list[dict[str, Any]]:
    """A deterministic fictional batch: features in 0..1 as decimal strings."""
    import random

    rng = random.Random(seed)
    label = prefix or "b" + str(seed % 100).zfill(2)
    batch: list[dict[str, Any]] = []
    for index in range(size):
        batch.append(
            {
                "candidate_id": label + "-c" + str(index).zfill(2),
                "supply_summary": {
                    "industry": "industry-" + str((seed + index) % 5),
                    "city": "city-" + str(index % 3),
                    "capacity": 10 + index,
                },
                "features": {key: format(rng.random(), ".4f") for key in scoring.WEIGHT_KEYS},
                "exposure_count": rng.randint(0, 6),
                "recent_reject_count": rng.randint(0, 2),
            }
        )
    return batch


def make_version(
    session: Session,
    code: str = "w1",
    weights: dict[str, Any] | None = None,
    penalties: dict[str, Any] | None = None,
    activate: bool = False,
    org: str = ORG,
    site: str = SITE,
    actor: str = "fixture",
):
    service = WeightVersionService(session)
    row = service.create_draft(
        org_id=org, site_id=site, actor=actor, code=code, weights=weights, penalties=penalties
    )
    if activate:
        service.activate(version_id=row.id, org_id=org, site_id=site, actor=actor)
        session.refresh(row)
    return row
