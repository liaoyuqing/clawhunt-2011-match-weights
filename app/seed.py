"""Seed the baseline version w1.

Idempotent: running it twice leaves exactly one w1 and one active row. The six
weights are the ones the requirement fixes and they sum to 1.00.
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import scoring
from .db import make_engine, make_session_factory, session_scope, url_from_env
from .models import MatchWeightVersion
from .service import WeightVersionService

SEED_CODE = "w1"
SEED_NOTE = "baseline weights from the requirement"


def seed(
    session: Session,
    *,
    org_id: str,
    site_id: str,
    actor: str = "seed",
) -> dict[str, Any]:
    service = WeightVersionService(session)
    existing = session.execute(
        select(MatchWeightVersion).where(
            MatchWeightVersion.org_id == org_id,
            MatchWeightVersion.site_id == site_id,
            MatchWeightVersion.code == SEED_CODE,
            MatchWeightVersion.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    created = False
    if existing is None:
        existing = service.create_draft(
            org_id=org_id,
            site_id=site_id,
            actor=actor,
            code=SEED_CODE,
            weights=scoring.DEFAULT_WEIGHTS,
            penalties=scoring.default_penalties(),
            note=SEED_NOTE,
        )
        created = True
    activated = False
    if existing.status == "draft" and service.active_version(org_id=org_id, site_id=site_id) is None:
        service.activate(
            version_id=existing.id,
            org_id=org_id,
            site_id=site_id,
            actor=actor,
        )
        activated = True
    return {
        "code": existing.code,
        "version_id": str(existing.id),
        "status": existing.status,
        "created": created,
        "activated": activated,
        "weights": dict(existing.weights),
        "weights_sum": format(scoring.weights_sum(scoring.normalise_weights(existing.weights)), "f"),
    }


def main() -> int:
    engine = make_engine(url_from_env())
    factory = make_session_factory(engine)
    with session_scope(factory) as session:
        result = seed(session, org_id="org-demo", site_id="site-demo")
    print("seed:", result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
