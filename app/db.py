"""Engine and session helpers.

The connection string always comes from the environment. Only the PostgreSQL
dialect is accepted, because the single active version guarantee is a partial
unique index and the replay guarantee leans on JSONB and NUMERIC semantics that
SQLite does not reproduce.
"""
from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import DATABASE_URL_VAR
from .models import Base


def normalise_url(url: str) -> str:
    """Force the psycopg 3 driver and refuse any non PostgreSQL scheme."""
    raw = url.strip()
    if raw.startswith("postgresql+psycopg://"):
        return raw
    if raw.startswith("postgresql://"):
        return raw.replace("postgresql://", "postgresql+psycopg://", 1)
    if raw.startswith("postgres://"):
        return raw.replace("postgres://", "postgresql+psycopg://", 1)
    raise ValueError(
        "this service requires a PostgreSQL URL (postgresql+psycopg), got scheme: "
        + raw.split("://", 1)[0]
    )


def url_from_env(environ: dict[str, str] | None = None) -> str:
    env = os.environ if environ is None else environ
    raw = env.get(DATABASE_URL_VAR)
    if raw is None or not raw.strip():
        raise RuntimeError("missing required environment variable: " + DATABASE_URL_VAR)
    return normalise_url(raw)


def make_engine(url: str, echo: bool = False) -> Engine:
    return create_engine(url, echo=echo, pool_pre_ping=True, future=True)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


@contextmanager
def session_scope(factory: sessionmaker[Session]) -> Iterator[Session]:
    """Commit on success, roll back on any exception."""
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def create_all(engine: Engine) -> None:
    """Create the schema directly; production uses Alembic, tests use this."""
    Base.metadata.create_all(engine)


def server_version(engine: Engine) -> str:
    with engine.connect() as conn:
        return conn.execute(text("select version()")).scalar_one()
