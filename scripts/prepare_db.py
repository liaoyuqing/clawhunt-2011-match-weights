"""Prepare a PostgreSQL 16 database for the service and its tests.

Works with any reachable server: it only uses the connection strings you pass
through the environment, so a machine without docker can point it at an
existing PostgreSQL 16 instance. Steps: check the environment, create the
pgvector extension, run the alembic migration, print the table inventory.
"""

from __future__ import annotations

import os
import subprocess
import sys
from urllib.parse import urlsplit

import psycopg

APP_VAR = "MATCH_DATABASE_URL"
TEST_VAR = "MATCH_TEST_DATABASE_URL"
TABLES = ("match_weight_version", "match_run", "match_run_item", "audit_log")
HINT = (
    "postgresql+psycopg://user:password@host:port/dbname "
    "(the password must be percent encoded when it contains reserved characters)"
)


def config(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(
            "missing environment variable " + name + ": set it to a PostgreSQL 16 URL such as " + HINT
        )
    return value


def driver_url(url: str) -> str:
    for prefix in ("postgresql+psycopg://", "postgresql+psycopg2://"):
        if url.startswith(prefix):
            return "postgresql://" + url[len(prefix):]
    return url


def describe(url: str) -> str:
    return (urlsplit(driver_url(url)).path or "/").lstrip("/") or "?"


def prepare(url: str) -> None:
    target = driver_url(url)
    try:
        with psycopg.connect(target, connect_timeout=10) as conn:
            conn.autocommit = True
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
    except psycopg.Error as exc:
        raise SystemExit(
            "cannot connect to database " + describe(url) + ": " + str(exc).strip()
            + "; start the database (docker compose up -d) or fix the URL"
        ) from exc
    print("extension vector: ready on " + describe(url))


def migrate(app_url: str) -> None:
    env = dict(os.environ)
    env[APP_VAR] = app_url
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        env=env,
        cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        sys.stderr.write(result.stdout + result.stderr)
        raise SystemExit("alembic upgrade head failed with exit code " + str(result.returncode))
    print("alembic upgrade head: exit 0")


def inventory(url: str) -> None:
    with psycopg.connect(driver_url(url), connect_timeout=10) as conn:
        for table in TABLES:
            row = conn.execute("SELECT count(*) FROM " + table).fetchone()
            print(table + ": " + str(row[0]) + (" row" if row[0] == 1 else " rows"))


def main() -> None:
    app_url = config(APP_VAR)
    test_url = config(TEST_VAR)
    for url in (app_url, test_url):
        prepare(url)
    migrate(app_url)
    print("tables on " + describe(app_url))
    inventory(app_url)
    print("READY")


if __name__ == "__main__":
    main()
