"""add task_waits (cabal issue 483)

A 705 reply may wait on other tasks' outcomes (`cabal_waiting.on_tasks`),
always under a ceiling. The wait is a `task_waits` row, written in the same
transaction as the waiting task's end and its follow-up.

Revision ID: b4d7e2a9c615
Revises: e8a2c5d71f40
Create Date: 2026-11-29 23:30:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b4d7e2a9c615"
down_revision: str | None = "e8a2c5d71f40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "task_waits",
        sa.Column("id", sa.String(), primary_key=True, nullable=False),
        sa.Column(
            "waiting_task_id",
            sa.String(),
            sa.ForeignKey("conversations.task_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "follow_up_task_id",
            sa.String(),
            sa.ForeignKey("conversations.task_id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("agent", sa.String(), nullable=False),
        sa.Column("task_ids", sa.JSON(), nullable=False),
        sa.Column("event", sa.String(), nullable=False),
        sa.Column("mode", sa.String(), nullable=False),
        sa.Column("until", sa.DateTime(timezone=True), nullable=False),
        sa.Column("condition", sa.Text(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("woke_by", sa.String(), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("seen_json", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("fired_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_task_waits_state", "task_waits", ["state"])


def downgrade() -> None:
    op.drop_index("ix_task_waits_state", table_name="task_waits")
    op.drop_table("task_waits")
