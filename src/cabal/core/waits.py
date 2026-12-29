"""Waits on other tasks' outcomes (cabal issue 483).

A 705 `waiting` reply (issue 406, `broker/waiting.py`) may name tasks to wait
on as well as a time:

    metadata.cabal_waiting = {
        "condition": "<what it waits for>",
        "until": "<ISO 8601>",
        "on_tasks": {"ids": [...], "event": "completed" | "failed" | "settled",
                     "mode": "all" | "any"},
    }

- **A ceiling, always.** `until` is required with `on_tasks` (`parse_on_tasks`
  refuses a wait without one). The outcome resumes the task early, and the
  ceiling guarantees it resumes.
- **One transaction.** `book` ends the waiting task (`completed`, with
  `cabal_continued_by`), writes its follow-up as a `scheduled` task at
  `until`, and writes the `task_waits` row, together. A waiting task that had
  already ended, or a wait on a task the agent can't see (the waiting task
  itself included), writes none of them, and
  `broker/waiting.handle_waiting`, which calls `book`, pauses the task
  (`input-required`) with the reason.
- **Seeing a task.** The waiting agent may wait on a task GetTask would show
  it: the rule is `scheduler.task_visible`, which `routes/a2a_v1._visible`
  calls too. The agent asks as a GetTask on its own persona with its own
  token: `sub` `agent:<name>` (`auth.jwt.AGENT_SUB_PREFIX`), not the
  operator. So the task must be on the agent's persona, or a group task of a
  group it is in (`[groups]`, read live through the router's
  `group_members`), and its `caller_agent` must be exactly `agent:<name>`. A
  task the agent sent to another persona is refused, as GetTask on the
  agent's persona hides it, and so is a row whose `caller_agent` is the bare
  name. Any other id, one that doesn't exist included, is refused the same
  way, so the refusal never tells the agent a task exists.
- **Events.** `completed` matches a task that settled `completed`; `failed`
  one that settled `failed`, `canceled` or `rejected`; `settled` any settle
  (`subscriptions.is_settled`, `input-required` included). `mode` `all` fires
  when every awaited task matches, `any` when one does. A wait that can no
  longer match fires at once rather than sitting until its ceiling: under
  `all`, when one awaited task has ended without matching; under `any`, when
  every one has. Both default (`settled`, `all`) when left out.
- **Reconciled from settle.** `subscriptions.settle()` calls `reconcile` for
  every task it settles, so a wait is looked at whenever a task it awaits
  settles, whenever its own waiting task settles (the awaited tasks may have
  settled before it was booked), and whenever its follow-up ends. The startup
  sweep (`Notifier.sweep`) runs `sweep` here. An awaited task that continues
  itself (705 with `until`) is followed to its continuation, as a push
  subscription is.
- **Fires once.** The fire is a conditional update of the wait row
  (`pending` -> `fired`), as the Scheduler claims a scheduled row. On an
  outcome it moves the follow-up's `not_before` to now and the Scheduler is
  woken (`Scheduler.poke`). At the ceiling the Scheduler starts the follow-up
  on its own and `on_start` claims the wait there, whatever the awaited tasks'
  state.
- **The follow-up** is the continuation `broker/waiting.py` builds: the same
  contextId, the same caller, and `cabal_wait_count` one higher, so it counts
  against `cabal.max_wait_continuations` like a timed continuation. When it
  starts (`on_start`) its message says why it woke: which task settled and
  how, or that the ceiling was reached, and where every awaited task stands.
- **Told once.** Each awaited task that settles while the wait is pending is
  recorded in `seen_json` with its settle key, and the follow-up's listing
  reports where it stands. A settle's push notice (issue 482) is suppressed
  only when the wait has fired, so that its follow-up is what tells: the
  settle that fired it, or one seen in the same pass. It is suppressed for a
  subscriber the follow-up tells: the agent the follow-up runs on, and every
  pending subscriber of the waiting task or the follow-up
  (`told_by_follow_up`, used by `subscriptions.settle`, which reconciles
  first). A settle seen while the wait stays pending is told as usual, as
  the follow-up may not start until the ceiling: an awaited task that pauses
  `input-required` under `event` `completed`, say. So is a settle after the
  wait fired (at its ceiling, or on another task under `any`): the follow-up
  didn't carry it.

Declared background work, in the shape cabal issue 260 asks for: none. Every
pass here runs inside a settle, the startup sweep or a Scheduler tick.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cabal.core import work
from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.auth.jwt import AGENT_SUB_PREFIX
from cabal.core.broker.bookkeeping import concurrency_key_of
from cabal.core.db import open_session
from cabal.core.models import Conversation, Event, TaskSubscription, TaskWait
from cabal.core.scheduler import task_visible
from cabal.core.subscriptions import MAX_DEPTH, TERMINAL_STATES, is_settled, settle_key

log = structlog.get_logger(__name__)

EVENTS = ("completed", "failed", "settled")
MODES = ("all", "any")
#: The states the `failed` event matches: ended without completing.
FAILED_STATES = frozenset({"failed", "canceled", "rejected"})
#: The most tasks one wait may name.
MAX_TASKS = 32
#: The states a task is in while its dispatch is under way.
RUNNING_STATES = ("submitted", "working")

PENDING, FIRED, CLOSED = "pending", "fired", "closed"


# ---- the request ------------------------------------------------------------------


@dataclass(frozen=True)
class OnTasks:
    """`cabal_waiting.on_tasks` as cabal will store it."""

    ids: tuple[str, ...]
    event: str
    mode: str


class Refused(ValueError):
    """cabal won't book this wait. The message says why, for the agent."""


def parse_on_tasks(waiting: dict[str, Any]) -> OnTasks | None:
    """`waiting.on_tasks` checked, or None when the reply names no tasks.
    Raises Refused for a wait without `until` or a malformed `on_tasks`."""
    raw = waiting.get("on_tasks")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise Refused("cabal_waiting.on_tasks must be an object: {ids, event, mode}")
    if waiting.get("until") is None:
        raise Refused("cabal_waiting.on_tasks needs `until`: a wait on tasks always has a ceiling")
    ids = raw.get("ids")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
        raise Refused("cabal_waiting.on_tasks.ids must be a non-empty list of task ids")
    unique = tuple(dict.fromkeys(ids))
    if len(unique) > MAX_TASKS:
        raise Refused(f"cabal_waiting.on_tasks names {len(unique)} tasks; at most {MAX_TASKS}")
    event = raw.get("event", "settled")
    if event not in EVENTS:
        raise Refused(f"cabal_waiting.on_tasks.event must be one of {list(EVENTS)}, not {event!r}")
    mode = raw.get("mode", "all")
    if mode not in MODES:
        raise Refused(f"cabal_waiting.on_tasks.mode must be one of {list(MODES)}, not {mode!r}")
    return OnTasks(ids=unique, event=event, mode=mode)


def visible_to(
    row: Conversation | None, agent: str, members: Callable[[str], list[str] | None]
) -> bool:
    """Whether `agent` may wait on `row`: whether GetTask on `agent`'s persona,
    asked with `agent`'s own token (`sub` `agent:<agent>`, not the operator),
    shows it (`scheduler.task_visible`). `members` is the `[groups]` lookup."""
    return task_visible(
        row, agent, operator=False, sub=f"{AGENT_SUB_PREFIX}{agent}", members=members
    )


# ---- booking ----------------------------------------------------------------------


async def book(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    task: Task,
    response: Task,
    continuation: Task,
    target: Any,
    caller_agent: str | None,
    until: datetime,
    claims: dict[str, Any],
    on: OnTasks,
    condition: str,
    members: Callable[[str], list[str] | None],
) -> str:
    """End `task` as `response`, schedule `continuation` at `until` and write
    the wait, in one transaction. Returns the wait's id.

    `response` is the waiting task as it is stored: `completed`, with
    `cabal_continued_by` naming `continuation`. `target` is the waiting agent's
    row (`AgentRow`), on which the continuation runs. `members` names a
    group's members (`[groups]`), for `visible_to`. Raises Refused, and
    writes nothing, when the agent can't see an awaited task, an awaited task
    is `task` itself, or `task` is no longer running (it ended in the
    meantime). An awaited task that has already settled is booked like any
    other: the next `reconcile` (the waiting task's own settle) fires it."""
    wait_id = str(uuid.uuid4())
    now = datetime.now(UTC)
    async with open_session(sessionmaker) as session:
        for awaited in on.ids:
            row = await session.get(Conversation, awaited)
            if awaited == task.id or not visible_to(row, target.name, members):
                raise Refused(f"there is no task {awaited!r} that {target.name} can see")
        ended = await session.execute(
            update(Conversation)
            .where(Conversation.task_id == task.id, Conversation.state.in_(RUNNING_STATES))
            .values(
                state=response.status.state,
                updated_at=now,
                result_json=response.model_dump(by_alias=True, exclude_none=True),
            )
        )
        if ended.rowcount != 1:  # type: ignore[attr-defined]
            raise Refused("the task had already ended")
        # The follow-up's row, as Bookkeeper.on_dispatch_scheduled writes one
        # (broker/bookkeeping.py), here so that it is in this transaction.
        session.add(
            Conversation(
                task_id=continuation.id,
                target_agent=target.name,
                target_generation=target.generation,
                caller_agent=caller_agent,
                state="scheduled",
                result_json=continuation.model_dump(by_alias=True, exclude_none=True),
                not_before=until,
                schedule_json=claims,
                concurrency_key=concurrency_key_of(continuation),
                created_at=now,  # sub-second, as the Bookkeeper writes it (issue 535)
            )
        )
        session.add(
            Event(
                task_id=continuation.id,
                event_type="dispatch_scheduled",
                payload_json={
                    "target": target.name, "caller": caller_agent,
                    "not_before": until.isoformat(), "group": None, "wait": wait_id,
                },
            )
        )
        await session.flush()  # the rows first: the wait's foreign keys need them
        await work.hand_over(session, task.id, continuation.id)  # cabal issue 581
        session.add(
            TaskWait(
                id=wait_id,
                waiting_task_id=task.id,
                follow_up_task_id=continuation.id,
                agent=target.name,
                task_ids=list(on.ids),
                event=on.event,
                mode=on.mode,
                until=until,
                condition=condition,
                state=PENDING,
                seen_json={},
                created_at=now,
            )
        )
        session.add(
            Event(
                task_id=task.id,
                event_type="task_wait_booked",
                payload_json={
                    "wait": wait_id, "follow_up": continuation.id, "on_tasks": list(on.ids),
                    "event": on.event, "mode": on.mode, "until": until.isoformat(),
                },
            )
        )
    log.info(
        "wait.booked", task_id=task.id, wait=wait_id, follow_up=continuation.id,
        on_tasks=list(on.ids), wait_event=on.event, mode=on.mode, until=until.isoformat(),
    )
    return wait_id


# ---- reconciling ------------------------------------------------------------------


def _matches(event: str, state: str) -> bool:
    if event == "completed":
        return state == "completed"
    if event == "failed":
        return state in FAILED_STATES
    return True  # settled: any settle


async def _resolve(session: AsyncSession, task_id: str) -> tuple[str, Conversation | None]:
    """`task_id`, or the task that continues it (705 with `until`), followed
    as far as it goes, with its row."""
    row = await session.get(Conversation, task_id)
    for _ in range(MAX_DEPTH):
        if row is None or row.state != "completed":
            break
        continued = ((row.result_json or {}).get("metadata") or {}).get("cabal_continued_by")
        if not isinstance(continued, str) or not continued:
            break
        nxt = await session.get(Conversation, continued)
        if nxt is None:
            break
        task_id, row = continued, nxt
    return task_id, row


@dataclass
class _Standing:
    """Where a wait's awaited tasks stand now."""

    ids: list[str]
    states: dict[str, str]
    seen: dict[str, str]
    matched: list[str]
    dead: list[str]

    def listing(self) -> str:
        return ", ".join(f"{tid} {self.states[tid]}" for tid in self.ids)


async def _standing(session: AsyncSession, wait: TaskWait) -> _Standing:
    ids: list[str] = []
    states: dict[str, str] = {}
    seen = dict(wait.seen_json or {})
    matched: list[str] = []
    dead: list[str] = []
    for awaited in wait.task_ids or []:
        tid, row = await _resolve(session, awaited)
        if tid in states:
            continue  # two awaited tasks continued into one
        ids.append(tid)
        if row is None:
            states[tid] = "gone"
            dead.append(tid)
            continue
        states[tid] = row.state
        if not await is_settled(session, row):
            continue
        seen[tid] = settle_key(row)
        if _matches(wait.event, row.state):
            matched.append(tid)
        elif row.state in TERMINAL_STATES:
            dead.append(tid)
    return _Standing(ids=ids, states=states, seen=seen, matched=matched, dead=dead)


def _why(wait: TaskWait, now: _Standing, cause: str | None) -> str | None:
    """Why the wait fires now on the awaited tasks' outcomes, or None."""
    if wait.mode == "any":
        if now.matched:
            first = cause if cause in now.matched else now.matched[0]
            return f"task {first} settled as {now.states[first]}"
        if len(now.dead) == len(now.ids):
            return f"every task waited on ended without being {wait.event}"
        return None
    if len(now.matched) == len(now.ids):
        last = f" (the last was {cause})" if cause in now.matched else ""
        return f"every task waited on was {wait.event}{last}"
    if now.dead:
        first = now.dead[0]
        return f"task {first} ended {now.states[first]}, so not every task waited on can be {wait.event}"
    return None


async def _reconcile_one(
    sessionmaker: async_sessionmaker[AsyncSession], wait_id: str, cause: str | None
) -> bool:
    """Look at one pending wait again, and fire it if its tasks' outcomes
    say so. True if this call fired it."""
    now = datetime.now(UTC)
    async with open_session(sessionmaker) as session:
        wait = await session.get(TaskWait, wait_id)
        if wait is None or wait.state != PENDING:
            return False
        follow = await session.get(Conversation, wait.follow_up_task_id)
        if follow is None or follow.state in TERMINAL_STATES:
            # The follow-up ended without starting (canceled, or refused at its
            # start): there is nothing left to wake.
            await session.execute(
                update(TaskWait)
                .where(TaskWait.id == wait.id, TaskWait.state == PENDING)
                .values(state=CLOSED, fired_at=now)
            )
            log.info("wait.closed", wait=wait.id, follow_up=wait.follow_up_task_id)
            return False
        if follow.state != "scheduled":
            return False  # the Scheduler is starting it: on_start claims the wait
        standing = await _standing(session, wait)
        why = _why(wait, standing, cause)
        values: dict[str, Any] = {"task_ids": standing.ids, "seen_json": standing.seen}
        reason = None
        if why is not None:
            reason = f"{why}. The tasks waited on: {standing.listing()}."
            values |= {"state": FIRED, "woke_by": "event", "reason": reason, "fired_at": now}
        claimed = await session.execute(
            update(TaskWait).where(TaskWait.id == wait.id, TaskWait.state == PENDING).values(**values)
        )
        if claimed.rowcount != 1 or reason is None:  # type: ignore[attr-defined]
            return False
        await session.execute(
            update(Conversation)
            .where(Conversation.task_id == wait.follow_up_task_id, Conversation.state == "scheduled")
            .values(not_before=now)
        )
        session.add(
            Event(
                task_id=wait.waiting_task_id,
                event_type="task_wait_fired",
                payload_json={
                    "wait": wait.id, "follow_up": wait.follow_up_task_id, "woke_by": "event",
                    "cause": cause, "reason": reason,
                },
            )
        )
    log.info("wait.fired", wait=wait_id, woke_by="event", cause=cause, reason=reason)
    return True


async def reconcile(sessionmaker: async_sessionmaker[AsyncSession], task_id: str) -> list[str]:
    """Look again at every pending wait `task_id` bears on: one that awaits
    it, or whose waiting task or follow-up it is. Called by
    `subscriptions.settle` for every task it settles. Returns the ids of the
    waits it fired."""
    async with open_session(sessionmaker) as session:
        pending = (await session.execute(select(TaskWait).where(TaskWait.state == PENDING))).scalars().all()
        mine = [
            w.id for w in pending
            if task_id in (w.task_ids or []) or task_id in (w.waiting_task_id, w.follow_up_task_id)
        ]
    fired = []
    for wait_id in mine:
        if await _reconcile_one(sessionmaker, wait_id, cause=task_id):
            fired.append(wait_id)
    return fired


async def sweep(sessionmaker: async_sessionmaker[AsyncSession]) -> list[str]:
    """At startup: look again at every pending wait, for the settles the last
    process didn't get to. Returns the ids of the waits it fired."""
    async with open_session(sessionmaker) as session:
        pending = (await session.execute(select(TaskWait.id).where(TaskWait.state == PENDING))).scalars().all()
    fired = [wait_id for wait_id in pending if await _reconcile_one(sessionmaker, wait_id, cause=None)]
    if fired:
        log.info("wait.sweep", fired=len(fired))
    return fired


# ---- the follow-up ----------------------------------------------------------------


async def on_start(sessionmaker: async_sessionmaker[AsyncSession], task: Task, *, now: datetime) -> Task:
    """The scheduled `task` as the Scheduler starts it. A wait's follow-up
    says why it woke; any other task is returned as it is. A wait still
    pending is claimed here, at its ceiling, whatever its tasks' state."""
    async with open_session(sessionmaker) as session:
        wait = (
            await session.execute(select(TaskWait).where(TaskWait.follow_up_task_id == task.id))
        ).scalar_one_or_none()
        if wait is None:
            return task
        if wait.state == PENDING:
            standing = await _standing(session, wait)
            until = wait.until if wait.until.tzinfo is not None else wait.until.replace(tzinfo=UTC)
            reason = f"the ceiling ({until.isoformat()}) was reached. The tasks waited on: {standing.listing()}."
            claimed = await session.execute(
                update(TaskWait)
                .where(TaskWait.id == wait.id, TaskWait.state == PENDING)
                .values(
                    state=FIRED, woke_by="ceiling", reason=reason, fired_at=datetime.now(UTC),
                    task_ids=standing.ids,
                )
            )
            if claimed.rowcount == 1:  # type: ignore[attr-defined]
                session.add(
                    Event(
                        task_id=wait.waiting_task_id,
                        event_type="task_wait_fired",
                        payload_json={
                            "wait": wait.id, "follow_up": task.id, "woke_by": "ceiling",
                            "cause": None, "reason": reason,
                        },
                    )
                )
                log.info("wait.fired", wait=wait.id, woke_by="ceiling", reason=reason)
        await session.refresh(wait)  # an outcome may have fired it first
        woke_by, reason, condition, wait_id = wait.woke_by, wait.reason, wait.condition, wait.id
    text = (
        f"It is now {now.isoformat()}. You stopped to wait for: {condition}. "
        f"You woke because {reason or 'the wait ended.'} If you can go on now, continue "
        "where you left off; if you can't, say so and stop."
    )
    status = TaskStatus(state="submitted", message=Message(role="user", parts=[TextPart(text=text)]))
    metadata = {**task.metadata, "cabal_woke_by": {"by": woke_by, "reason": reason, "wait": wait_id}}
    return task.model_copy(update={"status": status, "metadata": metadata})


# ---- told once --------------------------------------------------------------------


async def told_by_follow_up(session: AsyncSession, row: Conversation, key: str) -> dict[str, str]:
    """The subscribers a wait's follow-up already tells about this settle of
    `row` (`key`), each with the wait's id: for every fired wait that
    recorded the settle before it fired, the agent its follow-up runs on and
    every pending subscriber of its waiting task or its follow-up.

    Only a fired wait counts. A settle recorded while the wait stays pending
    (one that doesn't match its event, or under `all` with another task
    still out) is not yet told by anyone, as the follow-up may not start until
    the ceiling, so its notice goes as usual (cabal issue 483: suppress only
    "when a wait's follow-up already tells the dispatcher")."""
    waits = (
        await session.execute(
            select(TaskWait).where(
                TaskWait.state == FIRED,
                TaskWait.seen_json[row.task_id].as_string() == key,
            )
        )
    ).scalars().all()
    told: dict[str, str] = {}
    for wait in waits:
        names: set[str] = set()
        follow = await session.get(Conversation, wait.follow_up_task_id)
        if follow is not None:
            names |= {follow.target_agent, f"agent:{follow.target_agent}"}
        names |= set(
            (
                await session.execute(
                    select(TaskSubscription.subscriber).where(
                        TaskSubscription.task_id.in_((wait.waiting_task_id, wait.follow_up_task_id)),
                        TaskSubscription.state == "pending",
                    )
                )
            ).scalars()
        )
        for name in names:
            told.setdefault(name, wait.id)
    return told
