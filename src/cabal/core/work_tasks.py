"""Ties plan issues to the tasks that do them (cabal issue 581).

Sending a task with `cabal_work_issue` in its metadata claims that issue. The
claim, the task's row and the event are one transaction (`Bookkeeper._write_staged`),
so a refused claim leaves no task and a stop at any point leaves no claim without
its task. A 705 continuation takes the claim over in the transaction that writes
its row (`hand_over`).

The claim ends here, when its task settles for good (`subscriptions.settle`):
`release_settled` reads how the task ended and tells `work.release`. A task that
waits for an answer (`input-required`) keeps its claim.

A release can be missed: cabal stopped between the task's end and the release, or
the write failed. `Keeper` looks at every claimed issue at startup and then on a
slow timer, and releases those whose task has already settled.

Declared background work, in the shape cabal issue 260 asks for:
    what: one asyncio task, a pass over the claimed issues every PASS_S
    started by: the app lifespan, after the interrupted-task sweep; stopped first
    reason: a claim nobody ends would hold its issue for ever
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import structlog
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cabal.core import work
from cabal.core.a2a.types import Task, TextPart
from cabal.core.db import open_session
from cabal.core.models import Conversation, Event, MeterSpend, WorkIssue
from cabal.core.subscriptions import TERMINAL_STATES, is_settled

log = structlog.get_logger(__name__)

PASS_S = 300.0
REASON_MAX = 1000
#: Who the record names for what cabal does by itself.
BY = "cabal"

Metered = Callable[[str], bool]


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


class Keeper:
    """Releases the claims whose task ended without anyone releasing them."""

    def __init__(
        self, sessionmaker: async_sessionmaker[AsyncSession], *, metered: Metered = _never, every_s: float = PASS_S
    ) -> None:
        self._sessionmaker = sessionmaker
        self._metered = metered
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
            try:
                await self.sweep()
            except Exception:
                log.exception("work.pass_failed")
