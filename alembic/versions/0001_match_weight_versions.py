"""match_weight_version, match_run, match_run_item and the audit log stub

Revision ID: 0001_match_weights
Revises:
Create Date: 2026-12-02 09:00:00
"""
from __future__ import annotations

from typing import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001_match_weights"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUS_CHECK = "status in ('draft', 'active', 'retired')"


def _platform_columns() -> list[sa.Column]:
    return [
        sa.Column("org_id", sa.String(64), nullable=False),
        sa.Column("site_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_by", sa.String(128), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "match_weight_version",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),
        *_platform_columns(),
        sa.Column("code", sa.String(32), nullable=False),
        sa.Column("weights", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("penalties", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("status", sa.String(16), server_default="draft", nullable=False),
        sa.Column("activated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("activated_by", sa.String(128), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.CheckConstraint(STATUS_CHECK, name="ck_match_weight_version_status"),
        sa.CheckConstraint("length(btrim(code)) > 0", name="ck_match_weight_version_code_not_blank"),
        sa.CheckConstraint(
            "jsonb_typeof(weights) = 'object'",
            name="ck_match_weight_version_weights_object",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(penalties) = 'object'",
            name="ck_match_weight_version_penalties_object",
        ),
        sa.UniqueConstraint("org_id", "site_id", "code", name="uq_match_weight_version_code"),
    )
    # AC1 at the storage layer: one active row per tenant, drafts unlimited.
    op.create_index(
        "uq_match_weight_version_one_active",
        "match_weight_version",
        ["org_id", "site_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "ix_match_weight_version_tenant",
        "match_weight_version",
        ["org_id", "site_id", "status"],
    )

    op.create_table(
        "match_run",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        *_platform_columns(),
        sa.Column(
            "weight_version_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("match_weight_version.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("algo_version", sa.String(48), nullable=False),
        sa.Column("weight_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("input_snapshot", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("request_key", sa.String(128), nullable=True),
        sa.Column("candidate_count", sa.Integer(), nullable=False),
        sa.CheckConstraint("candidate_count > 0", name="ck_match_run_candidate_count"),
    )
    op.create_index("ix_match_run_tenant_created", "match_run", ["org_id", "site_id", "created_at"])
    op.create_index("ix_match_run_weight_version", "match_run", ["weight_version_id"])

    op.create_table(
        "match_run_item",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        *_platform_columns(),
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("match_run.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("candidate_id", sa.String(64), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("score", sa.Numeric(12, 6), nullable=False),
        sa.Column("score_text", sa.String(16), nullable=False),
        sa.Column("factors", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint("position > 0", name="ck_match_run_item_position"),
        sa.UniqueConstraint("run_id", "candidate_id", name="uq_match_run_item_candidate"),
        sa.UniqueConstraint("run_id", "position", name="uq_match_run_item_position"),
    )
    op.create_index("ix_match_run_item_tenant", "match_run_item", ["org_id", "site_id"])

    op.create_table(
        "audit_log",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, nullable=False),
        sa.Column("seq", sa.BigInteger, sa.Identity(always=False), nullable=False, unique=True),
        *_platform_columns(),
        sa.Column("event", sa.String(64), nullable=False),
        sa.Column("actor_id", sa.String(128), nullable=False),
        sa.Column("target_type", sa.String(64), nullable=False),
        sa.Column("target_id", sa.String(64), nullable=False),
        sa.Column("before", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("after", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("request_id", sa.String(64), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_audit_log_target", "audit_log", ["target_type", "target_id"])
    op.create_index("ix_audit_log_tenant", "audit_log", ["org_id", "site_id", "occurred_at"])


def downgrade() -> None:
    op.drop_index("ix_audit_log_tenant", table_name="audit_log")
    op.drop_index("ix_audit_log_target", table_name="audit_log")
    op.drop_table("audit_log")
    op.drop_index("ix_match_run_item_tenant", table_name="match_run_item")
    op.drop_table("match_run_item")
    op.drop_index("ix_match_run_weight_version", table_name="match_run")
    op.drop_index("ix_match_run_tenant_created", table_name="match_run")
    op.drop_table("match_run")
    op.drop_index("ix_match_weight_version_tenant", table_name="match_weight_version")
    op.drop_index("uq_match_weight_version_one_active", table_name="match_weight_version")
    op.drop_table("match_weight_version")
