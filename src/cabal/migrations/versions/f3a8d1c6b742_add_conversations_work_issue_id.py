"""add conversations.work_issue_id (cabal issue 581)

The plan issue a task was sent to do. It stays after the claim ends, so an
issue's spend and its tries can be read from its tasks.

Revision ID: f3a8d1c6b742
Revises: e2b7c4d9a631
Create Date: 2026-12-29 03:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3a8d1c6b742"
down_revision: str | None = "e2b7c4d9a631"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.add_column(sa.Column("work_issue_id", sa.String(), nullable=True))
        batch_op.create_index(
            "idx_conversations_work_issue",
            ["work_issue_id"],
            sqlite_where=sa.text("work_issue_id IS NOT NULL"),
            postgresql_where=sa.text("work_issue_id IS NOT NULL"),
        )


def downgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.drop_index("idx_conversations_work_issue")
        batch_op.drop_column("work_issue_id")
