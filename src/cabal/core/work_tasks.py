"""Ties plan issues to the tasks that do them (cabal issue 581).

Sending a task with `cabal_work_issue` in its metadata claims that issue. The
claim, the task's row and the event are one transaction (`Bookkeeper._write_staged`),
so a refused claim leaves no task and a stop at any point leaves no claim without
its task. A 705 continuation takes the claim over in the transaction that writes
its row (`hand_over`).

The claim ends here, when its task settles for good (`subscriptions.settle`):
`release_settled` reads how the task ended and tells `work.release`. A task that
waits for an answer (`input-required`) keeps its claim.

`Keeper` also ends what no task ends. An issue that is done when its pull request
merges is looked up on GitHub, because the merge may be a person's, the review
engine's or another tool's (`check_merges`). And it tells a person, once, about each
thing that waits for them (`tell`).

A release can be missed: cabal stopped between the task's end and the release, or
the write failed. `Keeper` looks at every claimed issue at startup and then on its
timer, and releases those whose task has already settled.

Declared background work, in the shape cabal issue 260 asks for:
    what: one asyncio task; each pass reads the claimed issues, one GitHub pull
          request per issue that waits for a merge, and what waits for a person
    started by: the app lifespan, after the interrupted-task sweep; stopped right
          after the Scheduler, before the drain
    reason: a claim nobody ends would hold its issue for ever, and a merge tells
          cabal nothing
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Protocol

import structlog
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cabal.core import work
from cabal.core.a2a.types import Task, TextPart
from cabal.core.db import open_session
from cabal.core.models import Conversation, Event, MeterSpend, WorkIssue, WorkPlan
from cabal.core.review_engine import PullState, run_command
from cabal.core.subscriptions import TERMINAL_STATES, is_settled

log = structlog.get_logger(__name__)

REASON_MAX = 1000
#: Who the record names for what cabal does by itself.
BY = "cabal"

Metered = Callable[[str], bool]


class GitHub(Protocol):
    async def pull(self, repo: str, pr: int) -> PullState | None: ...


def _never(_agent: str) -> bool:
    return False


async def _no_model_answered(session: AsyncSession, row: Conversation) -> bool:
    """For a metered agent: true if no model answered any call the task could have
    made. Calls made while the agent ran several tasks aren't split between them, so
    those count as this task's."""
    answered = await session.execute(
        select(MeterSpend.id)
        .where(
            MeterSpend.agent == row.target_agent,
            or_(MeterSpend.output_tokens > 0, MeterSpend.unmeasured_calls > 0),
            or_(
                MeterSpend.task_id == row.task_id,
                (MeterSpend.kind != "task") & (MeterSpend.updated_at >= row.created_at),
            ),
        )
        .limit(1)
    )
    return answered.first() is None


async def outcome_of(session: AsyncSession, row: Conversation, metered: Metered = _never) -> tuple[str, str]:
    """How a settled task ended, for `work.release`: (outcome, reason)."""
    stored = Task.model_validate(row.result_json) if row.result_json else None
    metadata = stored.metadata if stored is not None else {}
    if row.state == "completed":
        return work.COMPLETED, "the task completed"
    if row.state == "canceled":
        return work.STOPPED, "the task was canceled"
    if metadata.get("cabal_interrupted"):
        return work.STOPPED, "cabal restarted while the task ran"
    events = await session.execute(
        select(Event.event_type, Event.payload_json)
        .where(Event.task_id == row.task_id, Event.event_type.in_(("dispatch_start", "dispatch_failure")))
        .order_by(Event.id)
    )
    seen = {e.event_type: e.payload_json or {} for e in events}
    failure = seen.get("dispatch_failure", {})
    message = stored.status.message if stored is not None else None
    said = "\n".join(p.text for p in message.parts if isinstance(p, TextPart)).strip() if message else ""
    reason = (said or str(failure.get("error") or "") or f"the task ended as {row.state}")[:REASON_MAX]
    if "dispatch_start" not in seen or failure.get("error_type") == "NotSentError":
        return work.OUTAGE, f"never sent: {reason}"
    if metered(row.target_agent) and await _no_model_answered(session, row):
        return work.OUTAGE, f"no model answered: {reason}"
    return work.FAILED, reason


async def release_settled(
    sessionmaker: async_sessionmaker[AsyncSession], task_id: str, metered: Metered = _never
) -> bool:
    """End the claim `task_id` holds, if it has ended for good and so has every task
    under it. Safe to call again."""
    async with open_session(sessionmaker) as session:
        row = await session.get(Conversation, task_id)
        if row is None:
            outcome, reason = work.STOPPED, "cabal has no record of the task"
        elif row.state not in TERMINAL_STATES or not await is_settled(session, row):
            return False
        else:
            outcome, reason = await outcome_of(session, row, metered)
        return await work.release(session, task_id, outcome=outcome, reason=reason, by=BY) is not None


def _not_this_work(issue: WorkIssue, approved_at: datetime | None, pull: PullState | None) -> str | None:
    """Why the pull request on an issue can't be its finished work, or None."""
    name = f"{issue.repo}#{issue.pr}"
    if pull is None:
        return f"GitHub shows cabal no pull request {name}: the number is wrong, or its token can't read the repo"
    if issue.branch and pull.branch != issue.branch:
        return f"{name} is from branch {pull.branch}, not {issue.branch}"
    if pull.merged_at is None:
        return f"{name} was closed without being merged" if pull.closed else None
    if approved_at is not None:
        approved_at = approved_at if approved_at.tzinfo else approved_at.replace(tzinfo=UTC)
        if pull.merged_at < approved_at:
            return f"{name} was merged before the plan was approved, so it isn't this issue's work"
    return None


class Keeper:
    """Does on a timer what no task's end does (the module's docstring)."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        metered: Metered = _never,
        github: GitHub | None = None,
        notify: list[str] | None = None,
        command: Callable[..., Awaitable[tuple[int, str, str]]] = run_command,
        every_s: float = 60.0,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._metered = metered
        self._github = github
        self._notify = notify or []
        self._command = command
        self._every_s = every_s
        self._task: asyncio.Task[None] | None = None

    async def release(self, task_id: str) -> None:
        """For `subscriptions.settle`, whose own work must not fail with this. A
        release that fails here is made by the next pass."""
        try:
            await release_settled(self._sessionmaker, task_id, self._metered)
        except Exception:
            log.exception("work.release_failed", task_id=task_id)

    async def sweep(self) -> int:
        """Release every claim whose task has settled. How many it released."""
        async with open_session(self._sessionmaker) as session:
            held = list((await session.execute(select(WorkIssue.task_id).where(WorkIssue.state == "claimed"))).scalars())
        released = 0
        for task_id in held:
            assert task_id is not None  # `claimed` always names its task
            try:
                released += await release_settled(self._sessionmaker, task_id, self._metered)
            except Exception:
                log.exception("work.release_failed", task_id=task_id)
        if released:
            log.warning("work.missed_releases", count=released)
        return released

    async def check_merges(self) -> int:
        """Close each issue whose pull request was merged. One whose pull request can't
        be its finished work is blocked with the reason. How many were closed."""
        if self._github is None:
            return 0
        async with open_session(self._sessionmaker) as session:
            rows = await session.execute(
                select(WorkIssue, WorkPlan.approved_at)
                .join(WorkPlan, WorkPlan.id == WorkIssue.plan_id)
                .where(
                    WorkPlan.state == "approved",
                    WorkIssue.done_kind == "pr_merged",
                    WorkIssue.pr.is_not(None),
                    WorkIssue.state.in_(("open", "in_review", "blocked")),
                )
                .order_by(WorkIssue.updated_at, WorkIssue.id)
            )
            waiting = [(issue, approved_at) for issue, approved_at in rows]
        closed = 0
        for issue, approved_at in waiting:
            assert issue.repo is not None and issue.pr is not None
            try:
                pull = await self._github.pull(issue.repo, issue.pr)
            except Exception as exc:  # noqa: BLE001 -- GitHub down, or no more calls this hour: the next pass asks again
                log.warning("work.pull_unreadable", issue_id=issue.id, repo=issue.repo, pr=issue.pr, error=repr(exc))
                continue
            wrong = _not_this_work(issue, approved_at, pull)
            try:
                async with open_session(self._sessionmaker) as session:
                    if wrong is not None:
                        # Only work handed in is judged. An open or blocked issue may
                        # still carry the pull request of a try that is over.
                        if issue.state == "in_review":
                            await work.block(session, issue.id, reason=wrong, by=BY)
                    elif pull is not None and pull.merged_at is not None:
                        await work.close_merged(
                            session, issue.id, pr=issue.pr, merge_sha=pull.merge_sha, base=pull.base, by=BY
                        )
                        closed += 1
            except work.Refused as exc:  # it moved since it was read
                log.info("work.merge_not_recorded", issue_id=issue.id, reason=str(exc))
        return closed

    async def tell(self) -> int:
        """Run `notify_command` for each thing that newly waits for a person. The
        record comes after the command, so a stop in between tells them twice, never
        not at all."""
        if not self._notify:
            return 0
        async with open_session(self._sessionmaker) as session:
            asks = await work.waiting_for_a_person(session)
        sent = 0
        for ask in asks:
            rc, _out, err = await self._command(self._notify, stdin=json.dumps(ask).encode(), limit_s=60.0)
            if rc != 0:
                log.warning("work.notify_failed", plan_id=ask["plan"]["id"], rc=rc, error=err.strip()[-300:])
                continue
            async with open_session(self._sessionmaker) as session:
                await work.told(
                    session, ask["plan"]["id"], (ask["issue"] or {}).get("id"), who=ask["who"], by=BY
                )
            sent += 1
        return sent

    async def start(self) -> None:
        await self.sweep()
        self._task = asyncio.create_task(self._run(), name="work-keeper")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._every_s)
            for step in (self.sweep, self.check_merges, self.tell):
                try:
                    await step()
                except Exception:
                    log.exception("work.pass_failed", step=step.__name__)
