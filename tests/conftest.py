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
from app.config import TEST_DATABASE_URL_VAR, Settings
from app.db import normalise_url
from app.factory import create_app
from app.models import Base
from app.service import MatchRunService, WeightVersionService

ORG = "org-demo"
SITE = "site-demo"
NOW = datetime(2026, 12, 2, 9, 0, tzinfo=timezone.utc)

ALL_PERMISSIONS = (
    "match.weight.write",
    "match.weight.read",
    "match.weight.activate",
    "match.run.execute",
    "match.run.read",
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
def client(tenant: Tenant):
    from fastapi.testclient import TestClient

    return TestClient(create_app(settings=Settings(), engine=tenant.engine))


def fresh_replay(
    tenant: Tenant,
    run_id: Any,
    org: str = ORG,
    site: str = SITE,
    allow_missing_features: bool = False,
):
    """Replay through a brand new session, closed afterwards.

    Replay is a read only operation that must work from a separate connection, the
    way the operations console calls it; the session is always closed so a leaked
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


def headers(
    *permissions: str,
    actor: str = "op-1001",
    org: str = ORG,
    site: str = SITE,
    request_id: str | None = None,
) -> dict[str, str]:
    values = {
        "X-Actor-Id": actor,
        "X-Permissions": ",".join(permissions),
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
