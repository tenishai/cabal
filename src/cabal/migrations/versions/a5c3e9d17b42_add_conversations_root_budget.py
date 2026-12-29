"""add conversations.root_budget (cabal issue 533) and meter_spend.unmeasured_calls (issue 474)

An operator may give a root task a token budget for its whole tree
(`cabal_root_budget`). It is kept on the root's row, so the meter still
enforces it after the root task has ended and after a restart.
`meter_spend.unmeasured_calls` counts successful calls whose usage the
meter could not read; existing rows start at 0.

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
    with op.batch_alter_table("meter_spend", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("unmeasured_calls", sa.Integer(), nullable=False, server_default=sa.text("0"))
        )


def downgrade() -> None:
    with op.batch_alter_table("meter_spend", schema=None) as batch_op:
        batch_op.drop_column("unmeasured_calls")
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.drop_column("root_budget")
