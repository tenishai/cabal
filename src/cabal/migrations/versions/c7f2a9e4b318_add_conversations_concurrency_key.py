"""add conversations.concurrency_key (cabal issue 535)

An operator may give a dispatch `cabal_concurrency_key`: at most one task
with a given key is live (`submitted`, `working` or `input-required`) at a
time, and a detached dispatch whose key is held waits as a `scheduled` row.
The key is kept on the task's row so the check reads the database, which
sees an `input-required` task and survives a restart. Existing rows get NULL:
no key, so they behave as before.

Revision ID: c7f2a9e4b318
Revises: a5c3e9d17b42
Create Date: 2026-12-11 18:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c7f2a9e4b318"
down_revision: str | None = "a5c3e9d17b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.add_column(sa.Column("concurrency_key", sa.String(), nullable=True))
        batch_op.create_index(
            "idx_conversations_concurrency_key",
            ["concurrency_key", "state"],
            sqlite_where=sa.text("concurrency_key IS NOT NULL"),
            postgresql_where=sa.text("concurrency_key IS NOT NULL"),
        )


def downgrade() -> None:
    with op.batch_alter_table("conversations", schema=None) as batch_op:
        batch_op.drop_index("idx_conversations_concurrency_key")
        batch_op.drop_column("concurrency_key")
