"""business stores to relational db: session_drafts, drafts.owner/position, jobs idempotency/enqueue

Revision ID: 0002_business_db
Revises: 0001_initial
Create Date: 2026-12-29 20:30:00.000000
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_business_db"
down_revision: str | Sequence[str] | None = "0001_initial"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "session_drafts",
        sa.Column("session_id", sa.String(length=64), nullable=False),
        sa.Column("owner", sa.String(length=254), nullable=True),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("style", sa.String(length=40), nullable=False),
        sa.Column("platform", sa.String(length=20), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("session_id"),
    )
    op.create_index("ix_session_drafts_owner", "session_drafts", ["owner"], unique=False)

    op.add_column("drafts", sa.Column("position", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("drafts", sa.Column("owner", sa.String(length=254), nullable=True))
    op.create_index("ix_drafts_owner", "drafts", ["owner"], unique=False)

    op.add_column("jobs", sa.Column("idempotency_key", sa.String(length=128), nullable=True))
    op.add_column("jobs", sa.Column("idempotency_fingerprint", sa.String(length=64), nullable=True))
    op.add_column("jobs", sa.Column("enqueue_ms", sa.Float(), nullable=True))
    op.create_index("ix_jobs_idempotency_key", "jobs", ["idempotency_key"], unique=True)


def downgrade() -> None:
    op.drop_index("ix_jobs_idempotency_key", table_name="jobs")
    with op.batch_alter_table("jobs") as batch:
        batch.drop_column("enqueue_ms")
        batch.drop_column("idempotency_fingerprint")
        batch.drop_column("idempotency_key")

    op.drop_index("ix_drafts_owner", table_name="drafts")
    with op.batch_alter_table("drafts") as batch:
        batch.drop_column("owner")
        batch.drop_column("position")

    op.drop_index("ix_session_drafts_owner", table_name="session_drafts")
    op.drop_table("session_drafts")
