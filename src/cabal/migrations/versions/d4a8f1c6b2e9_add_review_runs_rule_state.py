"""add review_runs.rule_state (cabal issue 456)

`[[review.on]]` rules fire when a review run ends. The run records what its
rule did (the row, the task id it planned, attempts, a hold or a give-up) in
this nullable JSON column, so a rule fires at most once per run and a restart
between the run's end and the dispatch loses nothing. Existing rows get NULL:
no rule has fired for them.

Revision ID: d4a8f1c6b2e9
Revises: c7f2a9e4b318
Create Date: 2026-12-19 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d4a8f1c6b2e9"
down_revision: str | None = "c7f2a9e4b318"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("review_runs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("rule_state", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("review_runs", schema=None) as batch_op:
        batch_op.drop_column("rule_state")
