"""SQLAlchemy models for weight versions and reproducible match runs.

Every business table carries the seven platform columns (id, org_id, site_id,
created_at, created_by, updated_at, deleted_at). Weight and penalty numbers are
stored as JSONB *text*, never as binary floating point, so a replay reads back
exactly the numbers that were in force when the run happened.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

WEIGHT_VERSION_STATUSES: tuple[str, ...] = ("draft", "active", "retired")

#: Version rows that share (org_id, site_id, code) are impossible; the code is a
#: human handle such as w1 and the uuid stays the primary key.
UNIQUE_CODE_CONSTRAINT = "uq_match_weight_version_code"

#: AC1 at the storage layer: at most one row per tenant may be active. The
#: predicate keeps drafts and retired rows unconstrained.
ONE_ACTIVE_INDEX = "uq_match_weight_version_one_active"
ONE_ACTIVE_PREDICATE = "status = 'active'"

#: The two JSONB payloads are validated key by key in app/validation.py (422) and,
#: as a last line of defence for writers that bypass the service, must at least be
#: objects here: a list or a scalar can never carry the six weight keys.
WEIGHTS_OBJECT_CHECK = "ck_match_weight_version_weights_object"
PENALTIES_OBJECT_CHECK = "ck_match_weight_version_penalties_object"


class Base(DeclarativeBase):
    """Declarative base; Alembic diffs against Base.metadata."""


class PlatformColumns:
    """The seven columns required on every business table."""

    id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    org_id: Mapped[str] = mapped_column(String(64), nullable=False)
    site_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MatchWeightVersion(PlatformColumns, Base):
    """One versioned bundle of scoring weights plus penalty parameters."""

    __tablename__ = "match_weight_version"

    code: Mapped[str] = mapped_column(String(32), nullable=False)
    weights: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    penalties: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default="draft")
    activated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    activated_by: Mapped[str | None] = mapped_column(String(128), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)

    runs: Mapped[list["MatchRun"]] = relationship(back_populates="weight_version")

    __table_args__ = (
        UniqueConstraint("org_id", "site_id", "code", name=UNIQUE_CODE_CONSTRAINT),
        CheckConstraint(
            "status in ('draft', 'active', 'retired')",
            name="ck_match_weight_version_status",
        ),
        CheckConstraint("length(btrim(code)) > 0", name="ck_match_weight_version_code_not_blank"),
        CheckConstraint("jsonb_typeof(weights) = 'object'", name=WEIGHTS_OBJECT_CHECK),
        CheckConstraint("jsonb_typeof(penalties) = 'object'", name=PENALTIES_OBJECT_CHECK),
        Index(
            ONE_ACTIVE_INDEX,
            "org_id",
            "site_id",
            unique=True,
            postgresql_where=text(ONE_ACTIVE_PREDICATE),
        ),
        Index("ix_match_weight_version_tenant", "org_id", "site_id", "status"),
    )


class MatchRun(PlatformColumns, Base):
    """One scoring execution frozen together with its inputs and weights."""

    __tablename__ = "match_run"

    weight_version_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True),
        ForeignKey("match_weight_version.id", ondelete="RESTRICT"),
        nullable=False,
    )
    algo_version: Mapped[str] = mapped_column(String(48), nullable=False)
    weight_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    input_snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    request_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    candidate_count: Mapped[int] = mapped_column(Integer, nullable=False)

    weight_version: Mapped[MatchWeightVersion] = relationship(back_populates="runs")
    items: Mapped[list["MatchRunItem"]] = relationship(
        back_populates="run",
        cascade="all, delete-orphan",
        order_by="MatchRunItem.position",
    )

    __table_args__ = (
        Index("ix_match_run_tenant_created", "org_id", "site_id", "created_at"),
        Index("ix_match_run_weight_version", "weight_version_id"),
        CheckConstraint("candidate_count > 0", name="ck_match_run_candidate_count"),
    )


class MatchRunItem(PlatformColumns, Base):
    """One scored candidate inside a run: score kept as NUMERIC and as text."""

    __tablename__ = "match_run_item"

    run_id: Mapped[uuid.UUID] = mapped_column(
        PGUUID(as_uuid=True), ForeignKey("match_run.id", ondelete="CASCADE"), nullable=False
    )
    candidate_id: Mapped[str] = mapped_column(String(64), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    score: Mapped[Any] = mapped_column(Numeric(12, 6), nullable=False)
    score_text: Mapped[str] = mapped_column(String(16), nullable=False)
    factors: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)

    run: Mapped[MatchRun] = relationship(back_populates="items")

    __table_args__ = (
        UniqueConstraint("run_id", "candidate_id", name="uq_match_run_item_candidate"),
        UniqueConstraint("run_id", "position", name="uq_match_run_item_position"),
        CheckConstraint("position > 0", name="ck_match_run_item_position"),
        Index("ix_match_run_item_tenant", "org_id", "site_id"),
    )


class AuditLog(PlatformColumns, Base):
    """Local stand-in for the S2-AUDIT service.

    Same envelope as the audit ticket wants (event, actor, target, before,
    after, occurred_at, request id); swapping to the remote sink means writing a
    second AuditPort implementation, not touching the services.
    """

    __tablename__ = "audit_log"

    #: Monotonic append order. occurred_at is now() by default, so every row written
    #: in one transaction shares a timestamp; ordering and pagination must not rely on
    #: it. seq is assigned by the database and never reused.
    seq: Mapped[int] = mapped_column(BigInteger, Identity(always=False), unique=True, nullable=False)
    event: Mapped[str] = mapped_column(String(64), nullable=False)
    actor_id: Mapped[str] = mapped_column(String(128), nullable=False)
    target_type: Mapped[str] = mapped_column(String(64), nullable=False)
    target_id: Mapped[str] = mapped_column(String(64), nullable=False)
    before: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    after: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    __table_args__ = (
        Index("ix_audit_log_target", "target_type", "target_id"),
        Index("ix_audit_log_tenant", "org_id", "site_id", "occurred_at"),
    )
