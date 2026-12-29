"""add work_plans, work_issues, work_issue_links and work_events (cabal issue 581)

A plan and its issues outlive the run that made them. `work_events` is the
permanent record, so triggers refuse an update or a delete on it.

Revision ID: e2b7c4d9a631
Revises: a5c09e7d3f12
Create Date: 2026-12-29 02:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e2b7c4d9a631"
down_revision: str | None = "a5c09e7d3f12"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GUARD = {
    "sqlite": (
        "CREATE TRIGGER work_events_no_update BEFORE UPDATE ON work_events "
        "BEGIN SELECT RAISE(ABORT, 'work_events is append-only'); END",
        "CREATE TRIGGER work_events_no_delete BEFORE DELETE ON work_events "
        "BEGIN SELECT RAISE(ABORT, 'work_events is append-only'); END",
    ),
    "postgresql": (
        "CREATE FUNCTION work_events_append_only() RETURNS trigger LANGUAGE plpgsql AS "
        "$$ BEGIN RAISE EXCEPTION 'work_events is append-only'; END $$",
        "CREATE TRIGGER work_events_no_change BEFORE UPDATE OR DELETE OR TRUNCATE ON work_events "
        "FOR EACH STATEMENT EXECUTE FUNCTION work_events_append_only()",
    ),
}


def upgrade() -> None:
    op.create_table(
        "work_plans",
        sa.Column("id", sa.String(), primary_key=True, nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("goal", sa.Text(), nullable=False),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("digest", sa.String(), nullable=False),
        sa.Column("proposed_by", sa.String(), nullable=False),
        sa.Column("approved_by", sa.String(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("paused_reason", sa.Text(), nullable=True),
        sa.Column("outage_streak", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_work_plans_state", "work_plans", ["state"])
    op.create_table(
        "work_issues",
        sa.Column("id", sa.String(), primary_key=True, nullable=False),
        sa.Column("plan_id", sa.String(), sa.ForeignKey("work_plans.id"), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("brief", sa.Text(), nullable=False),
        sa.Column("acceptance", sa.JSON(), nullable=False),
        sa.Column("non_goals", sa.JSON(), nullable=False),
        sa.Column("files", sa.JSON(), nullable=False),
        sa.Column("done_kind", sa.String(), nullable=False),
        sa.Column("done_check", sa.Text(), nullable=True),
        sa.Column("repo", sa.String(), nullable=True),
        sa.Column("state", sa.String(), nullable=False),
        sa.Column("owner", sa.String(), nullable=True),
        sa.Column("task_id", sa.String(), nullable=True),
        sa.Column("branch", sa.String(), nullable=True),
        sa.Column("pr", sa.Integer(), nullable=True),
        sa.Column("failed_tries", sa.Integer(), nullable=False),
        sa.Column("blocked_reason", sa.Text(), nullable=True),
        sa.Column("blocked_on", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("plan_id", "position", name="uq_work_issues_position"),
    )
    op.create_index("ix_work_issues_state", "work_issues", ["state"])
    op.create_index("ix_work_issues_task", "work_issues", ["task_id"], unique=True)
    op.create_table(
        "work_issue_links",
        sa.Column("issue_id", sa.String(), sa.ForeignKey("work_issues.id"), primary_key=True, nullable=False),
        sa.Column("needs_id", sa.String(), sa.ForeignKey("work_issues.id"), primary_key=True, nullable=False),
        sa.Column("waived", sa.Boolean(), nullable=False),
    )
    op.create_index("ix_work_issue_links_needs", "work_issue_links", ["needs_id"])
    op.create_table(
        "work_events",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column("plan_id", sa.String(), sa.ForeignKey("work_plans.id"), nullable=False),
        sa.Column("issue_id", sa.String(), sa.ForeignKey("work_issues.id"), nullable=True),
        sa.Column("event_type", sa.String(), nullable=False),
        sa.Column("actor", sa.String(), nullable=False),
        sa.Column("changes", sa.JSON(), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_work_events_plan", "work_events", ["plan_id", "id"])
    for statement in _GUARD.get(op.get_bind().dialect.name, ()):
        op.execute(statement)


def downgrade() -> None:
    op.drop_table("work_events")  # its triggers go with it
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP FUNCTION work_events_append_only()")
    op.drop_table("work_issue_links")
    op.drop_table("work_issues")
    op.drop_table("work_plans")
