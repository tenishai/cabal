"""Broker bookkeeping: conversation rows + events table writes.

§6.12 invariant 3 — the in-process dispatch path goes THROUGH this module
just like the HTTP path does. That keeps the audit trail uniform across
modes: both write a conversation row at dispatch_start, both append events
on success/failure, both fire lifecycle hooks. The only thing the in-process
path skips is the network layer.

A task's `cabal_concurrency_key` (issue 535) is written to its row's
`concurrency_key` when the row is created, by `on_dispatch_start` and
`on_dispatch_scheduled`. A scheduled row keeps the key it was written with.
Both set `created_at` here, to the microsecond, rather than leave it to the
server default, which is whole seconds on SQLite: the Scheduler starts same-key
rows in `created_at` order, and two tasks are often submitted in one second.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cabal.core import work
from cabal.core.a2a.codes import CabalReason, make_status
from cabal.core.a2a.types import Task
from cabal.core.bulletin.store import AgentRow
from cabal.core.db import open_session
from cabal.core.models import Conversation, Event
from cabal.core.observability.event_bus import EventBus

log = structlog.get_logger(__name__)


def concurrency_key_of(task: Task) -> str | None:
    """The task's `cabal_concurrency_key` (issue 535), or None. Only an operator's
    dispatch keeps it past the door (`a2a/inbound.py`), which checked it is a
    non-empty string; anything else here is treated as no key."""
    key = task.metadata.get("cabal_concurrency_key")
    return key if isinstance(key, str) and key else None


@dataclass(frozen=True)
class Staged:
    """What a dispatch's `conversations` row is written with besides the task
    (cabal issue 482): the task it was dispatched from inside of, and the
    caller's push subscription. `push` is a `subscriptions.Requested`.
    `root_budget` is an operator's token budget for the task's tree (issue 533).
    `work_issue` is the plan issue the task claims (issue 581)."""

    parent_task_id: str | None = None
    root_budget: int | None = None
    push: Any = None
    claims: dict[str, Any] | None = None
    work_issue: str | None = None


class IssueNotClaimed(RuntimeError):
    """The task's `cabal_work_issue` can't be claimed now (issue 581). Nothing was
    written, the task's row included; the message says why."""


class Bookkeeper:
    """Writes conversation rows + events for every dispatch.

    Single instance per Cabal Core process; shared between the in-process
    and HTTP dispatch paths.
    """

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        event_bus: EventBus | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._event_bus = event_bus
        self._staged: dict[str, Staged] = {}
        #: Called with a task id after each write that may have ended the
        #: task's turn has committed: the push notifier settles the task here
        #: (cabal issue 482). A listener that raises is logged and skipped.
        self.on_end: list[Callable[[str], None]] = []
        #: Asked, as a task's end is written, for a reason to give it (issue
        #: 444): the token meter answers CODE_BUDGET_EXHAUSTED for a task whose
        #: model calls it refused. The first answer that isn't None is used.
        self.end_reason: list[Callable[[str], CabalReason | None]] = []

    def stage(self, task_id: str, staged: Staged) -> None:
        """Have the next `on_dispatch_start` or `on_dispatch_scheduled` for
        `task_id` write `staged` in the same transaction as the task's row.
        The caller unstages it once the dispatch call returns or raises."""
        self._staged[task_id] = staged

    def unstage(self, task_id: str) -> None:
        self._staged.pop(task_id, None)

    async def _write_staged(self, session: AsyncSession, task_id: str) -> None:
        staged = self._staged.pop(task_id, None)
        if staged is None:
            return
        # The row first: a pending row isn't found by get, and the
        # subscription's foreign key needs it.
        await session.flush()
        if staged.parent_task_id is not None or staged.root_budget is not None:
            row = await session.get(Conversation, task_id)
            assert row is not None  # added or updated in this session just before
            if staged.parent_task_id is not None:
                row.parent_task_id = staged.parent_task_id
            if staged.root_budget is not None:
                row.root_budget = staged.root_budget
        if staged.push is not None:
            from cabal.core import subscriptions

            await subscriptions.subscribe(
                session, task_id=task_id, req=staged.push, claims=staged.claims or {}
            )
        if staged.work_issue is not None:
            row = await session.get(Conversation, task_id)
            assert row is not None
            row.work_issue_id = staged.work_issue
            owner = f"group:{row.target_group}" if row.target_group else row.target_agent
            try:
                await work.claim(
                    session, staged.work_issue, task_id=task_id, owner=owner, by=row.caller_agent or "cabal"
                )
            except (work.NotFound, work.Refused) as exc:
                raise IssueNotClaimed(f"the issue wasn't claimed, so no task was sent: {exc.args[0]}") from exc

    def _end_reason(self, task_id: str) -> CabalReason | None:
        for ask in self.end_reason:
            try:
                reason = ask(task_id)
            except Exception:
                log.exception("bookkeeping.end_reason_failed", task_id=task_id)
                continue
            if reason is not None:
                return reason
        return None

    def ended(self, task_id: str) -> None:
        """Tell each `on_end` listener that `task_id` may have settled."""
        for listener in self.on_end:
            try:
                listener(task_id)
            except Exception:
                log.exception("bookkeeping.on_end_failed", task_id=task_id)

    def _publish(self, event_type: str, task_id: str | None, payload: dict) -> None:
        if self._event_bus is None:
            return
        self._event_bus.publish(
            {
                "event_type": event_type,
                "task_id": task_id,
                "payload": payload,
            }
        )

    async def on_dispatch_start(
        self,
        task: Task,
        target: AgentRow,
        caller_agent: str | None,
    ) -> None:
        async with open_session(self._sessionmaker) as session:
            existing = await session.get(Conversation, task.id)
            if (
                existing is not None
                and existing.schedule_json is not None
                and existing.state == "submitted"
            ):
                # A scheduled task the Scheduler just claimed (cabal issue
                # 406): its row exists, so this start updates it. Any other
                # existing row still collides, as before.
                existing.target_generation = target.generation
                # The row's caller stays: a group task's answer (issue 423) starts
                # under the answerer's claims, but the task is still its caller's.
                existing.caller_agent = existing.caller_agent or caller_agent
                existing.state = task.status.state
                existing.updated_at = datetime.now(UTC)
            else:
                session.add(
                    Conversation(
                        task_id=task.id,
                        target_agent=target.name,
                        target_generation=target.generation,
                        caller_agent=caller_agent,
                        state=task.status.state,
                        cabal_escalated_from=task.metadata.get("cabal_escalated_from"),
                        concurrency_key=concurrency_key_of(task),
                        created_at=datetime.now(UTC),
                    )
                )
            session.add(
                Event(
                    task_id=task.id,
                    event_type="dispatch_start",
                    payload_json={
                        "target": target.name,
                        "generation": target.generation,
                        "caller": caller_agent,
                        "trace_id": task.metadata.get("cabal_trace_id"),
                        "span_id": task.metadata.get("cabal_span_id"),
                    },
                )
            )
            await self._write_staged(session, task.id)
        log.info(
            "dispatch.start",
            task_id=task.id,
            target=target.name,
            generation=target.generation,
        )
        self._publish(
            "dispatch_start",
            task.id,
            {
                "target": target.name,
                "generation": target.generation,
                "caller": caller_agent,
                "trace_id": task.metadata.get("cabal_trace_id"),
                # The task's own metadata rides every published event so
                # consumers (a room's SSE stream) can scope frames without a
                # second lookup: kobo drops thread-marked frames from viewers
                # who are not the thread's initiator.
                "metadata": task.metadata,
            },
        )

    async def on_dispatch_scheduled(
        self,
        task: Task,
        target: AgentRow,
        caller_agent: str | None,
        *,
        not_before: datetime,
        claims: dict,
        target_group: str | None = None,
    ) -> None:
        """A dispatch that starts at `not_before` (cabal issue 406): its row,
        in state `scheduled`, with the submitted Task (for GetTask and the
        start) and the caller's claims. No token is stored."""
        async with open_session(self._sessionmaker) as session:
            session.add(
                Conversation(
                    task_id=task.id,
                    target_agent=target.name,
                    target_generation=target.generation,
                    caller_agent=caller_agent,
                    state="scheduled",
                    result_json=task.model_dump(by_alias=True, exclude_none=True),
                    not_before=not_before,
                    schedule_json=claims,
                    target_group=target_group,
                    concurrency_key=concurrency_key_of(task),
                    created_at=datetime.now(UTC),
                )
            )
            session.add(
                Event(
                    task_id=task.id,
                    event_type="dispatch_scheduled",
                    payload_json={
                        "target": target.name,
                        "caller": caller_agent,
                        "not_before": not_before.isoformat(),
                        "group": target_group,
                    },
                )
            )
            await self._write_staged(session, task.id)
            await work.hand_over(session, task.metadata.get("cabal_continues"), task.id)
        # A group task is addressed through a member, but runs on whichever member
        # is idle when it starts (schedule.started names that one), so log the group.
        log.info(
            "dispatch.scheduled", task_id=task.id,
            target=f"group:{target_group}" if target_group else target.name, group=target_group,
            not_before=not_before.isoformat(),
        )

    async def on_dispatch_working(self, task: Task) -> None:
        """The persona is about to be called: `submitted` becomes `working`,
        so GetTask can tell a started task from a queued one (#277). Only a
        `submitted` row moves, so this never overwrites an end state."""
        from sqlalchemy import update

        async with open_session(self._sessionmaker) as session:
            await session.execute(
                update(Conversation)
                .where(Conversation.task_id == task.id, Conversation.state == "submitted")
                .values(state="working", updated_at=datetime.now(UTC))
            )

    async def fail_interrupted(self) -> int:
        """Mark every task still `submitted` or `working` as failed, with the
        status message "interrupted by a restart". For startup, before
        serving: nothing in a fresh process is running, so such a row was cut
        off by a stop or a crash (#277). Assumes one cabal process per
        database. Returns the number of tasks marked."""
        from sqlalchemy import select, update

        from cabal.core.a2a.types import Message, TaskStatus, TextPart

        async with open_session(self._sessionmaker) as session:
            rows = (
                await session.execute(
                    select(Conversation).where(Conversation.state.in_(("submitted", "working")))
                )
            ).scalars().all()
            for row in rows:
                # Read before the update below, which also moves this loaded row to
                # `failed` (issue 569: the review engine reads it to tell a task
                # that was never sent from one that was).
                previous = row.state
                # A2A has no `interrupted` state, so the task is `failed`;
                # `cabal_interrupted` tells a caller cabal went down under the
                # work, not that the work failed (issue 405).
                stopped = Task(
                    id=row.task_id,
                    status=TaskStatus(
                        state="failed",
                        message=Message(
                            role="agent", parts=[TextPart(text="interrupted by a restart")]
                        ),
                    ),
                    metadata={"cabal_interrupted": True},
                )
                await session.execute(
                    update(Conversation)
                    .where(Conversation.task_id == row.task_id)
                    .values(
                        state="failed",
                        updated_at=datetime.now(UTC),
                        result_json=stopped.model_dump(by_alias=True, exclude_none=True),
                    )
                )
                session.add(
                    Event(
                        task_id=row.task_id,
                        event_type="dispatch_interrupted",
                        payload_json={"previous_state": previous},
                    )
                )
        if rows:
            log.warning("dispatch.interrupted_by_restart", count=len(rows))
        for row in rows:
            self.ended(row.task_id)
        return len(rows)

    async def on_dispatch_success(self, task: Task, response: Task) -> None:
        from sqlalchemy import update

        if response.status.state in ("completed", "failed"):
            reason = self._end_reason(task.id)
            if reason is not None:
                # Issue 444: in place, so the caller's answer says it too. The
                # agent's own last words stay in the history it returned.
                response.status = make_status(reason)
                response.metadata["cabal_reason_code"] = reason.code
                response.metadata["cabal_reason_message"] = reason.message
                log.info("dispatch.end_reason", task_id=task.id, code=reason.code)
        async with open_session(self._sessionmaker) as session:
            await session.execute(
                update(Conversation)
                .where(Conversation.task_id == task.id)
                .values(
                    state=response.status.state,
                    updated_at=datetime.now(UTC),
                    result_json=response.model_dump(by_alias=True, exclude_none=True),
                )
            )
            session.add(
                Event(
                    task_id=task.id,
                    event_type="dispatch_success",
                    payload_json={"state": response.status.state},
                )
            )
        log.info("dispatch.success", task_id=task.id, state=response.status.state)
        self.ended(task.id)
        self._publish(
            "dispatch_success",
            task.id,
            {"state": response.status.state, "metadata": task.metadata},
        )

    async def on_dispatch_failure(self, task: Task, error: Exception) -> None:
        from sqlalchemy import update

        values: dict[str, Any] = {"state": "failed", "updated_at": datetime.now(UTC)}
        reason = self._end_reason(task.id)
        if reason is not None:  # issue 444: the reason, beside the failure
            failed = Task(
                id=task.id,
                contextId=task.context_id,
                status=make_status(reason),
                metadata={"cabal_reason_code": reason.code, "cabal_reason_message": reason.message},
            )
            values["result_json"] = failed.model_dump(by_alias=True, exclude_none=True)
        async with open_session(self._sessionmaker) as session:
            await session.execute(
                update(Conversation).where(Conversation.task_id == task.id).values(**values)
            )
            session.add(
                Event(
                    task_id=task.id,
                    event_type="dispatch_failure",
                    payload_json={"error_type": type(error).__name__, "error": str(error)},
                )
            )
        log.warning(
            "dispatch.failure", task_id=task.id, error_type=type(error).__name__
        )
        self.ended(task.id)
        self._publish(
            "dispatch_failure",
            task.id,
            {"error_type": type(error).__name__, "error": str(error), "metadata": task.metadata},
        )
