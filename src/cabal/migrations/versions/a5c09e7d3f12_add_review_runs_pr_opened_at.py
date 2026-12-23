"""add review_runs.pr_opened_at (cabal issue 570)

A repository that is deleted and made again reuses its PR numbers, and review
runs were keyed by `repo#pr`, so a new PR inherited an old PR's rounds: the
round cap refused its first review and earlier-round notes came from a stranger.
Each run now records when GitHub says its PR was opened, and only runs of that
PR count. Existing rows get NULL and are judged by when they were made.

Revision ID: a5c09e7d3f12
Revises: d4a8f1c6b2e9
Create Date: 2026-12-23 20:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a5c09e7d3f12"
down_revision: str | None = "d4a8f1c6b2e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("review_runs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("pr_opened_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("review_runs", schema=None) as batch_op:
        batch_op.drop_column("pr_opened_at")
