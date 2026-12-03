"""add task_subscriptions and conversations.parent_task_id (cabal issue 482)

A dispatcher's push notification request is stored as a `task_subscriptions`
row. `conversations.parent_task_id` records the task a child dispatch was sent
from, so a task counts as settled only once its children have ended.

Revision ID: e8a2c5d71f40
Revises: c6e1f4a8b2d9
Create Date: 2026-11-29 21:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e8a2c5d71f40"
down_revision: str | None = "c6e1f4a8b2d9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.add_column(sa.Column("parent_task_id", sa.String(), nullable=True))
        batch_op.create_index(
            "idx_conversations_parent",
            ["parent_task_id"],
            sqlite_where=sa.text("parent_task_id IS NOT NULL"),
            postgresql_where=sa.text("parent_task_id IS NOT NULL"),
        )
    op.create_table(
        "task_subscriptions",
        sa.Column("id", sa.String(), primary_key=True, nullable=False),
        sa.Column(
            "task_id",
            sa.String(),
            sa.ForeignKey("conversations.task_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("config_id", sa.String(), nullable=False),
        sa.Column("subscriber", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("target", sa.String(), nullable=False),
        sa.Column("url", sa.String(), nullable=False),
        sa.Column("context_id", sa.String(), nullable=True),
        sa.Column("token", sa.String(), nullable=True),
        sa.Column("claims_json", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("settle_key", sa.String(), nullable=True),
        sa.Column("settled_state", sa.String(), nullable=True),
        sa.Column("delivered_key", sa.String(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("task_id", "subscriber", name="uq_task_subscriptions_pair"),
        sa.UniqueConstraint("task_id", "config_id", name="uq_task_subscriptions_config"),
    )
    op.create_index("ix_task_subscriptions_state", "task_subscriptions", ["state"])


def downgrade() -> None:
    op.drop_index("ix_task_subscriptions_state", table_name="task_subscriptions")
    op.drop_table("task_subscriptions")
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.drop_index("idx_conversations_parent")
        batch_op.drop_column("parent_task_id")
