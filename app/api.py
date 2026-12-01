"""HTTP interface.

Prefix: /api/match/weight-versions for administration, /api/match/runs for
execution and replay. Every handler delegates to a service; no handler writes
SQL itself.
"""
from __future__ import annotations

import uuid
from typing import Annotated, Any, Iterator

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from sqlalchemy.orm import Session

from . import config, scoring
from .auth import Principal, principal_from_headers, require
from .errors import NotFoundError, ValidationFailure
from .models import MatchRun, MatchWeightVersion
from .replay import replay_run
from .schemas import (
    ActivationOut,
    ReplayIn,
    ReplayOut,
    RunCreate,
    RunOut,
    WeightVersionCreate,
    WeightVersionOut,
    WeightVersionPatch,
)
from .service import ActivationResult, MatchRunService, WeightVersionService, utcnow

router = APIRouter(prefix="/api/match")


def db_session(request: Request) -> Iterator[Session]:
    """One session per request; commit on success, roll back on any error."""
    factory = request.app.state.session_factory
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def principal(
    x_actor_id: Annotated[str | None, Header(alias=config.S2_IAM_HEADER_ACTOR)] = None,
    x_permissions: Annotated[str | None, Header(alias=config.S2_IAM_HEADER_PERMISSIONS)] = None,
    x_org_id: Annotated[str | None, Header(alias="X-Org-Id")] = None,
    x_site_id: Annotated[str | None, Header(alias="X-Site-Id")] = None,
    x_request_id: Annotated[str | None, Header(alias="X-Request-Id")] = None,
) -> Principal:
    return principal_from_headers(
        actor_id=x_actor_id,
        permissions=x_permissions,
        org_id=x_org_id,
        site_id=x_site_id,
        request_id=x_request_id,
    )


def _settings(request: Request):
    return request.app.state.settings


def version_out(row: MatchWeightVersion) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "org_id": row.org_id,
        "site_id": row.site_id,
        "code": row.code,
        "weights": dict(row.weights),
        "penalties": dict(row.penalties),
        "status": row.status,
        "activated_at": None if row.activated_at is None else row.activated_at.isoformat(),
        "activated_by": row.activated_by,
        "note": row.note,
        "created_at": row.created_at.isoformat(),
        "created_by": row.created_by,
        "updated_at": row.updated_at.isoformat(),
        "deleted_at": None if row.deleted_at is None else row.deleted_at.isoformat(),
    }


def run_out(run: MatchRun) -> dict[str, Any]:
    return {
        "id": str(run.id),
        "weight_version_id": str(run.weight_version_id),
        "weight_code": str(run.weight_snapshot.get("version_code", "")),
        "algo_version": run.algo_version,
        "candidate_count": run.candidate_count,
        "request_key": run.request_key,
        "created_at": run.created_at.isoformat(),
        "created_by": run.created_by,
        "items": [
            {
                "candidate_id": item.candidate_id,
                "position": item.position,
                "score_text": item.score_text,
                "factors": dict(item.factors),
            }
            for item in sorted(run.items, key=lambda row: row.position)
        ],
    }


def _weights_service(request: Request, session: Session) -> WeightVersionService:
    return WeightVersionService(session, settings=_settings(request))


def _run_service(request: Request, session: Session) -> MatchRunService:
    return MatchRunService(session, settings=_settings(request))


@router.post(
    "/weight-versions",
    response_model=WeightVersionOut,
    status_code=status.HTTP_201_CREATED,
)
def create_weight_version(
    body: WeightVersionCreate,
    request: Request,
    session: Session = Depends(db_session),
    caller: Principal = Depends(principal),
) -> dict[str, Any]:
    require(caller, config.WEIGHT_WRITE_PERMISSION)
    row = _weights_service(request, session).create_draft(
        org_id=caller.org_id,
        site_id=caller.site_id,
        actor=caller.actor_id,
        code=body.code,
        weights=body.weights,
        penalties=body.penalties,
        note=body.note,
        request_id=caller.request_id,
    )
    return version_out(row)


@router.get("/weight-versions", response_model=list[WeightVersionOut])
def list_weight_versions(
    request: Request,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
    session: Session = Depends(db_session),
    caller: Principal = Depends(principal),
) -> list[dict[str, Any]]:
    require(caller, config.WEIGHT_READ_PERMISSION)
    rows = _weights_service(request, session).list_versions(
        org_id=caller.org_id,
        site_id=caller.site_id,
        status=status_filter,
        limit=limit,
        offset=offset,
    )
    return [version_out(row) for row in rows]


@router.get("/weight-versions/{version_id}", response_model=WeightVersionOut)
def get_weight_version(
    version_id: str,
    request: Request,
    session: Session = Depends(db_session),
    caller: Principal = Depends(principal),
) -> dict[str, Any]:
    require(caller, config.WEIGHT_READ_PERMISSION)
    row = _weights_service(request, session).get(
        version_id, org_id=caller.org_id, site_id=caller.site_id
    )
    return version_out(row)


@router.patch("/weight-versions/{version_id}", response_model=WeightVersionOut)
def patch_weight_version(
    version_id: str,
    body: WeightVersionPatch,
    request: Request,
    session: Session = Depends(db_session),
    caller: Principal = Depends(principal),
) -> dict[str, Any]:
    require(caller, config.WEIGHT_WRITE_PERMISSION)
    row = _weights_service(request, session).patch_draft(
        version_id=version_id,
        org_id=caller.org_id,
        site_id=caller.site_id,
        actor=caller.actor_id,
        weights=body.weights,
        penalties=body.penalties,
        note=body.note,
        request_id=caller.request_id,
    )
    return version_out(row)


@router.post("/weight-versions/{version_id}/activate", response_model=ActivationOut)
def activate_weight_version(
    version_id: str,
    request: Request,
    session: Session = Depends(db_session),
    caller: Principal = Depends(principal),
) -> dict[str, Any]:
    require(caller, config.WEIGHT_ACTIVATE_PERMISSION)
    result: ActivationResult = _weights_service(request, session).activate(
        version_id=version_id,
        org_id=caller.org_id,
        site_id=caller.site_id,
        actor=caller.actor_id,
        request_id=caller.request_id,
    )
    return {
        "changed": result.changed,
        "retired_version_id": result.retired_version_id,
        "retired_code": result.retired_code,
        "version": version_out(result.version),
    }


@router.delete("/weight-versions/{version_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_weight_version(
    version_id: str,
    request: Request,
    session: Session = Depends(db_session),
    caller: Principal = Depends(principal),
) -> Response:
    require(caller, config.WEIGHT_WRITE_PERMISSION)
    _weights_service(request, session).soft_delete(
        version_id=version_id,
        org_id=caller.org_id,
        site_id=caller.site_id,
        actor=caller.actor_id,
        request_id=caller.request_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/runs", response_model=RunOut, status_code=status.HTTP_201_CREATED)
def create_run(
    body: RunCreate,
    request: Request,
    session: Session = Depends(db_session),
    caller: Principal = Depends(principal),
) -> dict[str, Any]:
    require(caller, config.RUN_EXECUTE_PERMISSION)
    run = _run_service(request, session).create_run(
        org_id=caller.org_id,
        site_id=caller.site_id,
        actor=caller.actor_id,
        request=body.request,
        candidates=body.candidates,
        request_key=body.request_key,
        weight_version_id=body.weight_version_id,
    )
    return run_out(run)


@router.get("/runs", response_model=list[RunOut])
def list_runs(
    request: Request,
    limit: Annotated[int, Query(ge=1, le=200)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    session: Session = Depends(db_session),
    caller: Principal = Depends(principal),
) -> list[dict[str, Any]]:
    require(caller, config.RUN_READ_PERMISSION)
    runs = _run_service(request, session).list_runs(
        org_id=caller.org_id, site_id=caller.site_id, limit=limit, offset=offset
    )
    return [run_out(run) for run in runs]


@router.get("/runs/{run_id}", response_model=RunOut)
def get_run(
    run_id: str,
    request: Request,
    session: Session = Depends(db_session),
    caller: Principal = Depends(principal),
) -> dict[str, Any]:
    require(caller, config.RUN_READ_PERMISSION)
    run = _run_service(request, session).get_run(run_id, org_id=caller.org_id, site_id=caller.site_id)
    return run_out(run)


@router.post("/runs/{run_id}/replay", response_model=ReplayOut)
def replay(
    run_id: str,
    request: Request,
    payload: ReplayIn | None = None,
    session: Session = Depends(db_session),
    caller: Principal = Depends(principal),
) -> dict[str, Any]:
    require(caller, config.RUN_READ_PERMISSION)
    allow_missing = bool(payload and payload.allow_missing_features)
    result = replay_run(
        session, run_id, caller.org_id, caller.site_id,
        allow_missing_features=allow_missing,
    )
    return result.to_dict()
