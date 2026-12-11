"""add conversations.root_budget (cabal issue 533)

An operator may give a root task a token budget for its whole tree
(`cabal_root_budget`). It is kept on the root's row, so the meter still
enforces it after the root task has ended and after a restart.

Revision ID: a5c3e9d17b42
Revises: b4d7e2a9c615
Create Date: 2026-12-11 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a5c3e9d17b42"
down_revision: str | None = "b4d7e2a9c615"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.add_column(sa.Column("root_budget", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.drop_column("root_budget")
