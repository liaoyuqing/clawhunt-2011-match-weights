"""Weight version and match run services: the only place state changes.

Rules implemented here, one per acceptance criterion:

* activation retires the previous active row and activates the target inside one
  transaction, in that order, so a failure can never leave a tenant without an
  active version, and the partial unique index is what finally refuses a second
  active row;
* activation validates the weight sum against the tolerance and answers 422;
* a run freezes the weights, the penalties and the scored inputs, so replay
  re-derives the recorded score and order from the run row alone;
* switching the active version touches no run and no run item.
"""
from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import scoring
from .audit import AuditEvent, AuditPort, build_sink
from .config import Settings
from .errors import ConflictError, NotFoundError, ValidationFailure
from .models import MatchRun, MatchRunItem, MatchWeightVersion

CODE_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(timezone.utc).isoformat()


def _constraint_name(exc: IntegrityError) -> str | None:
    orig = getattr(exc, "orig", None)
    diag = getattr(orig, "diag", None)
    return getattr(diag, "constraint_name", None)


def _sqlstate(exc: IntegrityError) -> str | None:
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


def version_snapshot(row: MatchWeightVersion) -> dict[str, Any]:
    """JSON safe view of a version row, used in audit payloads."""
    return {
        "id": str(row.id),
        "code": row.code,
        "status": row.status,
        "weights": dict(row.weights),
        "penalties": dict(row.penalties),
        "activated_at": _iso(row.activated_at),
        "activated_by": row.activated_by,
        "note": row.note,
    }


@dataclass(frozen=True)
class ActivationResult:
    version: MatchWeightVersion
    changed: bool
    retired_version_id: str | None
    retired_code: str | None


class WeightVersionService:
    """Create, edit, activate, list and retire weight versions."""

    def __init__(
        self,
        session: Session,
        *,
        settings: Settings | None = None,
        audit: AuditPort | None = None,
    ) -> None:
        self.session = session
        self.settings = settings or Settings()
        self.audit = audit if audit is not None else build_sink(session, self.settings.audit_sink)

    # -- reads ---------------------------------------------------------------

    def get(
        self,
        version_id: uuid.UUID | str,
        *,
        org_id: str,
        site_id: str,
        for_update: bool = False,
        include_deleted: bool = False,
    ) -> MatchWeightVersion:
        try:
            key = version_id if isinstance(version_id, uuid.UUID) else uuid.UUID(str(version_id))
        except (TypeError, ValueError) as exc:
            raise NotFoundError("weight version not found", version_id=str(version_id)) from exc
        stmt = select(MatchWeightVersion).where(
            MatchWeightVersion.id == key,
            MatchWeightVersion.org_id == org_id,
            MatchWeightVersion.site_id == site_id,
        )
        if not include_deleted:
            stmt = stmt.where(MatchWeightVersion.deleted_at.is_(None))
        if for_update:
            stmt = stmt.with_for_update()
        # populate_existing: the coordinate row is re-read from the database, so a
        # stale identity map entry can not hide a status change made through
        # another session or by the bulk retire above.
        stmt = stmt.execution_options(populate_existing=True)
        row = self.session.execute(stmt).scalar_one_or_none()
        if row is None:
            raise NotFoundError("weight version not found", version_id=str(version_id))
        return row

    def active_version(self, *, org_id: str, site_id: str) -> MatchWeightVersion | None:
        return self.session.execute(
            select(MatchWeightVersion)
            .where(
                MatchWeightVersion.org_id == org_id,
                MatchWeightVersion.site_id == site_id,
                MatchWeightVersion.status == "active",
                MatchWeightVersion.deleted_at.is_(None),
            )
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()

    def list_versions(
        self,
        *,
        org_id: str,
        site_id: str,
        status: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> list[MatchWeightVersion]:
        if status is not None and status not in {"draft", "active", "retired"}:
            raise ValidationFailure(
                "status must be one of draft, active, retired", status=status
            )
        page = limit or self.settings.default_page_size
        page = max(1, min(int(page), self.settings.max_page_size))
        stmt = (
            select(MatchWeightVersion)
            .where(
                MatchWeightVersion.org_id == org_id,
                MatchWeightVersion.site_id == site_id,
                MatchWeightVersion.deleted_at.is_(None),
            )
            .order_by(MatchWeightVersion.created_at.asc(), MatchWeightVersion.code.asc())
            .limit(page)
            .offset(max(0, int(offset)))
        )
        if status is not None:
            stmt = stmt.where(MatchWeightVersion.status == status)
        return list(self.session.execute(stmt).scalars())

    # -- writes --------------------------------------------------------------

    def create_draft(
        self,
        *,
        org_id: str,
        site_id: str,
        actor: str,
        code: str,
        weights: Mapping[str, Any] | None = None,
        penalties: Mapping[str, Any] | None = None,
        note: str | None = None,
        request_id: str | None = None,
    ) -> MatchWeightVersion:
        clean_code = (code or "").strip()
        if not CODE_PATTERN.match(clean_code):
            raise ValidationFailure(
                "code must match ^[a-z0-9][a-z0-9_-]{0,31}$", code=code
            )
        try:
            normalised = scoring.normalise_weights(
                scoring.DEFAULT_WEIGHTS if weights is None else weights
            )
            clean_penalties = scoring.normalise_penalties(
                scoring.default_penalties() if penalties is None else penalties
            )
        except scoring.SnapshotError as exc:
            raise ValidationFailure(str(exc)) from exc
        row = MatchWeightVersion(
            org_id=org_id,
            site_id=site_id,
            created_by=actor,
            code=clean_code,
            weights=scoring.weights_to_json(normalised),
            penalties=clean_penalties,
            status="draft",
            note=note,
        )
        self.session.add(row)
        try:
            self.session.flush()
        except IntegrityError as exc:
            self.session.rollback()
            raise ConflictError(
                "a weight version with this code already exists",
                code=clean_code,
                constraint=_constraint_name(exc),
            ) from exc
        self.audit.record(
            AuditEvent(
                event="match.weight_version.created",
                actor_id=actor,
                org_id=org_id,
                site_id=site_id,
                target_type="match_weight_version",
                target_id=str(row.id),
                before=None,
                after=version_snapshot(row),
                request_id=request_id,
            )
        )
        return row

    def patch_draft(
        self,
        *,
        version_id: uuid.UUID | str,
        org_id: str,
        site_id: str,
        actor: str,
        weights: Mapping[str, Any] | None = None,
        penalties: Mapping[str, Any] | None = None,
        note: str | None = None,
        request_id: str | None = None,
    ) -> MatchWeightVersion:
        row = self.get(version_id, org_id=org_id, site_id=site_id, for_update=True)
        if row.status != "draft":
            raise ConflictError(
                "only a draft version can be edited",
                version_id=str(row.id),
                status=row.status,
            )
        if weights is None and penalties is None and note is None:
            raise ValidationFailure("patch carries no field to change")
        before = version_snapshot(row)
        if weights is not None:
            try:
                row.weights = scoring.weights_to_json(scoring.normalise_weights(weights))
            except scoring.SnapshotError as exc:
                raise ValidationFailure(str(exc)) from exc
        if penalties is not None:
            try:
                row.penalties = scoring.normalise_penalties(penalties)
            except scoring.SnapshotError as exc:
                raise ValidationFailure(str(exc)) from exc
        if note is not None:
            row.note = note
        self.session.flush()
        self.audit.record(
            AuditEvent(
                event="match.weight_version.updated",
                actor_id=actor,
                org_id=org_id,
                site_id=site_id,
                target_type="match_weight_version",
                target_id=str(row.id),
                before=before,
                after=version_snapshot(row),
                request_id=request_id,
            )
        )
        return row

    def activate(
        self,
        *,
        version_id: uuid.UUID | str,
        org_id: str,
        site_id: str,
        actor: str,
        request_id: str | None = None,
    ) -> ActivationResult:
        row = self.get(version_id, org_id=org_id, site_id=site_id, for_update=True)
        if row.status == "active":
            return ActivationResult(row, changed=False, retired_version_id=None, retired_code=None)
        if row.status == "retired":
            raise ConflictError(
                "a retired version can not be activated again; clone it into a new draft",
                version_id=str(row.id),
                status=row.status,
            )
        try:
            weights = scoring.normalise_weights(row.weights)
        except scoring.SnapshotError as exc:
            raise ValidationFailure(str(exc)) from exc
        total = scoring.weights_sum(weights)
        if not scoring.weights_within_tolerance(weights, self.settings.sum_tolerance):
            raise ValidationFailure(
                "weights must sum to 1 within the configured tolerance",
                weights_sum=format(total, "f"),
                tolerance=format(self.settings.sum_tolerance, "f"),
            )
        previous = self.active_version(org_id=org_id, site_id=site_id)
        previous_snapshot = None if previous is None else version_snapshot(previous)
        retired_id: str | None = None
        retired_code: str | None = None
        if previous is not None and previous.id != row.id:
            retired_id = str(previous.id)
            retired_code = previous.code
            # Order is deliberate: retire the current row first, then activate the
            # target, both inside this transaction. If anything fails below, the
            # whole transaction is rolled back and the previous row stays active.
            self.session.execute(
                update(MatchWeightVersion)
                .where(
                    MatchWeightVersion.org_id == org_id,
                    MatchWeightVersion.site_id == site_id,
                    MatchWeightVersion.status == "active",
                    MatchWeightVersion.id != row.id,
                )
                .values(status="retired", updated_at=utcnow())
                .execution_options(synchronize_session=False)
            )
        now = utcnow()
        row.status = "active"
        row.activated_at = now
        row.activated_by = actor
        try:
            self.session.flush()
        except IntegrityError as exc:
            self.session.rollback()
            raise ConflictError(
                "another weight version became active concurrently; retry the activation",
                constraint=_constraint_name(exc),
                sqlstate=_sqlstate(exc),
                active_version_id=None if previous is None else str(previous.id),
            ) from exc
        self.session.refresh(row)
        self.audit.record(
            AuditEvent(
                event="match.weight_version.activated",
                actor_id=actor,
                org_id=org_id,
                site_id=site_id,
                target_type="match_weight_version",
                target_id=str(row.id),
                before={"active": previous_snapshot},
                after={
                    "active": version_snapshot(row),
                    "retired": (
                        None if retired_id is None else {"id": retired_id, "code": retired_code}
                    ),
                },
                request_id=request_id,
            )
        )
        return ActivationResult(
            row, changed=True, retired_version_id=retired_id, retired_code=retired_code
        )

    def soft_delete(
        self,
        *,
        version_id: uuid.UUID | str,
        org_id: str,
        site_id: str,
        actor: str,
        request_id: str | None = None,
    ) -> MatchWeightVersion:
        row = self.get(version_id, org_id=org_id, site_id=site_id, for_update=True)
        if row.status != "draft":
            raise ConflictError(
                "only a draft version can be deleted; retire an active one first",
                version_id=str(row.id),
                status=row.status,
            )
        before = version_snapshot(row)
        row.deleted_at = utcnow()
        self.session.flush()
        self.audit.record(
            AuditEvent(
                event="match.weight_version.deleted",
                actor_id=actor,
                org_id=org_id,
                site_id=site_id,
                target_type="match_weight_version",
                target_id=str(row.id),
                before=before,
                after={"deleted_at": _iso(row.deleted_at), "status": row.status},
                request_id=request_id,
            )
        )
        return row


class MatchRunService:
    """Execute a scoring run and replay it later from the stored snapshot."""

    def __init__(
        self,
        session: Session,
        *,
        settings: Settings | None = None,
        audit: AuditPort | None = None,
        weights: WeightVersionService | None = None,
    ) -> None:
        self.session = session
        self.settings = settings or Settings()
        self.audit = audit if audit is not None else build_sink(session, self.settings.audit_sink)
        self.weights = weights or WeightVersionService(
            session, settings=self.settings, audit=self.audit
        )

    def create_run(
        self,
        *,
        org_id: str,
        site_id: str,
        actor: str,
        request: Mapping[str, Any] | None,
        candidates: Sequence[Mapping[str, Any]],
        request_key: str | None = None,
        weight_version_id: uuid.UUID | str | None = None,
    ) -> MatchRun:
        if weight_version_id is not None:
            version = self.weights.get(weight_version_id, org_id=org_id, site_id=site_id)
            if version.status != "active":
                raise ConflictError(
                    "runs may only be executed against the active weight version",
                    version_id=str(version.id),
                    status=version.status,
                )
        else:
            version = self.weights.active_version(org_id=org_id, site_id=site_id)
            if version is None:
                raise ConflictError("no active weight version for this tenant")
        try:
            snapshot = scoring.normalise_snapshot(request, candidates)
            items = scoring.score_snapshot(version.weights, version.penalties, snapshot)
        except scoring.SnapshotError as exc:
            raise ValidationFailure(str(exc)) from exc
        run = MatchRun(
            org_id=org_id,
            site_id=site_id,
            created_by=actor,
            weight_version_id=version.id,
            algo_version=scoring.ALGO_VERSION,
            weight_snapshot={
                "version_id": str(version.id),
                "version_code": version.code,
                "algo_version": scoring.ALGO_VERSION,
                "weights": dict(version.weights),
                "penalties": dict(version.penalties),
            },
            input_snapshot=snapshot,
            request_key=request_key,
            candidate_count=len(items),
        )
        self.session.add(run)
        self.session.flush()
        for item in items:
            self.session.add(
                MatchRunItem(
                    org_id=org_id,
                    site_id=site_id,
                    created_by=actor,
                    run_id=run.id,
                    candidate_id=item["candidate_id"],
                    position=item["position"],
                    score=item["score"],
                    score_text=item["score_text"],
                    factors=item["factors"],
                )
            )
        self.session.flush()
        self.session.refresh(run)
        self.audit.record(
            AuditEvent(
                event="match.run.created",
                actor_id=actor,
                org_id=org_id,
                site_id=site_id,
                target_type="match_run",
                target_id=str(run.id),
                before=None,
                after={
                    "request_key": request_key,
                    "weight_version_id": str(version.id),
                    "weight_code": version.code,
                    "candidate_count": len(items),
                    "result_digest": scoring.result_digest(items),
                },
            )
        )
        return run

    def get_run(self, run_id: uuid.UUID | str, *, org_id: str, site_id: str) -> MatchRun:
        try:
            key = run_id if isinstance(run_id, uuid.UUID) else uuid.UUID(str(run_id))
        except (TypeError, ValueError) as exc:
            raise NotFoundError("run not found", run_id=str(run_id)) from exc
        run = self.session.execute(
            select(MatchRun).where(
                MatchRun.id == key,
                MatchRun.org_id == org_id,
                MatchRun.site_id == site_id,
                MatchRun.deleted_at.is_(None),
            )
        ).scalar_one_or_none()
        if run is None:
            raise NotFoundError("run not found", run_id=str(run_id))
        return run

    def list_runs(
        self,
        *,
        org_id: str,
        site_id: str,
        limit: int = 20,
        offset: int = 0,
    ) -> list[MatchRun]:
        page = max(1, min(int(limit), self.settings.max_page_size))
        return list(
            self.session.execute(
                select(MatchRun)
                .where(
                    MatchRun.org_id == org_id,
                    MatchRun.site_id == site_id,
                    MatchRun.deleted_at.is_(None),
                )
                .order_by(MatchRun.created_at.asc())
                .limit(page)
                .offset(max(0, int(offset)))
            ).scalars()
        )

    def count_runs(self, *, org_id: str, site_id: str) -> int:
        return int(
            self.session.execute(
                select(func.count(MatchRun.id)).where(
                    MatchRun.org_id == org_id,
                    MatchRun.site_id == site_id,
                    MatchRun.deleted_at.is_(None),
                )
            ).scalar_one()
        )
