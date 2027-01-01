"""session title for session management UI (T2.3)

Revision ID: 0003_session_title
Revises: 0002_business_db
Create Date: 2027-01-01 16:20:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_session_title"
down_revision: str | Sequence[str] | None = "0002_business_db"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "sessions",
        sa.Column("title", sa.String(length=120), nullable=False, server_default=""),
    )
    op.add_column(
        "sessions",
        sa.Column("search_text", sa.Text(), nullable=False, server_default=""),
    )
    # 回填历史会话的检索文本（标题/摘要之外，按轮次正文与 brief 小写匹配用）
    conn = op.get_bind()
    rows = conn.execute(sa.text("SELECT id, turns, brief FROM sessions")).fetchall()
    for sid, turns, brief in rows:
        if isinstance(turns, str):
            try:
                turns = json.loads(turns)
            except ValueError:
                turns = []
        parts: list[str] = []
        if isinstance(turns, list):
            for turn in turns:
                if isinstance(turn, dict) and isinstance(turn.get("content"), str):
                    parts.append(turn["content"])
        if isinstance(brief, str) and brief:
            parts.append(brief)
        conn.execute(
            sa.text("UPDATE sessions SET search_text = :text WHERE id = :sid"),
            {"text": "\n".join(parts)[:8000], "sid": sid},
        )


def downgrade() -> None:
    with op.batch_alter_table("sessions") as batch:
        batch.drop_column("search_text")
        batch.drop_column("title")
