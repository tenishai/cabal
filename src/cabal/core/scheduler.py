"""Scheduled dispatches: start a task at its not-before time (cabal issue 406).

A2A v1 SendMessage with returnImmediately and `metadata.cabal_not_before` records
the task as a `conversations` row in state `scheduled` (router.schedule). This
loop starts due rows through the same detached path as any returnImmediately
dispatch, so a scheduled task is listed, drained and cancelled like the rest
once it runs.

- A row is CLAIMED with a conditional update (`scheduled` -> `submitted`), so a
  CancelTask racing the start, or a second tick, gets exactly one outcome.
- While cabal is draining (issue 405) due rows wait: they are new work. At the
  detached cap the rest wait for the next tick.
- The start re-checks the caller from the STORED claims (expiry and revocation
  always; scope, sub and pairs unless the stored `aud` already was the target's,
  as the live door would) and mints a fresh dispatch token
  (`scheduled_dispatch_token`).
  A row that fails a check is marked failed with the reason, once.
- A time missed while cabal was down starts on the first tick after; the task
  carries `cabal_started_late_s`. Rows survive restarts: the startup sweep only
  touches `submitted` and `working`.
- A wait's follow-up (cabal issue 483, `core/waits.py`) is a scheduled row at
  the wait's ceiling. A wait that fires on its tasks' outcomes moves the row's
  time to now and `poke`s the loop; one still pending when its row starts is
  claimed at the start (`waits.on_start`), whatever its tasks' state. Either
  way the follow-up's message says why it woke.

- A row with a `concurrency_key` (issue 535) is skipped while another task
  with that key is `submitted`, `working` or `input-required` (`held_keys`,
  read from the conversations table, not the running list: an
  `input-required` task has left the running list but still holds its key).
  Later rows can still start. Same-key rows start in the order they were first submitted (`created_at`),
  and a key claimed in a tick counts as held for the rest of it. An answered
  `input-required` task becomes `scheduled` again under the same row, so its
  `created_at` puts it ahead of every same-key task that queued while it held
  the key, and the answer wakes the loop. A task that ends wakes the loop
  (`key_released`) when the last scan left a keyed row waiting. A start
  through a door (not this loop) also defers to a due `scheduled` row with
  its key (`key_holder(queued=True)`), so a new task can't overtake an
  answered one whose agent is busy.

- Before a claimed row starts, its agent's remote endpoint gets one GET
  (issue 531, `DispatchRouter.reachable`), sent outside the claim's session
  and kept for the rest of the tick. Any HTTP answer is up; a failure to
  connect is down. `local://` and in-process agents aren't probed. A row
  whose agent is down goes back to `scheduled` with its target restored, and
  the agent is passed over for the rest of the tick, as a busy serial agent
  is (a group row tries its other members); a passed-over row keeps its
  concurrency-key place. Once a row is more than
  `cabal.schedule_agent_wait_seconds` past its `not_before` (0: no limit)
  and its agent is still down, it fails with a reason naming the agent. The
  time each agent was first found down is kept in memory (`agents_down`) for
  `GET /admin/tasks/scheduled`. An agent that dies between the probe and the
  POST still fails the task.

Declared background work, in the shape cabal issue 260 asks for:
    what: one asyncio loop, every `cabal.schedule_poll_seconds`, or at once
          when a fired wait pokes it
    started by: the app lifespan, after the detached-task registry
    reason: start work later without a caller or a sleeping worker
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import Any, NamedTuple

import structlog
from sqlalchemy import ColumnElement, and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.db import open_session
from cabal.core.models import Conversation, Event

log = structlog.get_logger(__name__)

SCHEDULED = "scheduled"
#: How many due rows one read takes. The Scheduler reads on until a row can start.
_DUE_PAGE = 200


def group_members(app_state: Any, group: str) -> list[str] | None:
    """`[groups]` in identity.toml (cabal issue 423): the group's members in
    order, or None for a group the config doesn't name."""
    identity = getattr(app_state, "identity", None)
    groups: dict[str, list[str]] = identity.groups if identity is not None else {}
    return groups.get(group)


def serial_agents(app_state: Any) -> set[str]:
    """`[cabal] serial_agents` (issue 507): agents that run one task at a time."""
    identity = getattr(app_state, "identity", None)
    return set(identity.cabal.serial_agents) if identity is not None else set()


def serial_busy(app_state: Any, agent: str) -> str | None:
    """The id of a task `agent` is running when it is a serial agent (issue 507),
    else None: what a blocking dispatch to it is refused over."""
    if agent not in serial_agents(app_state):
        return None
    running = [t.task_id for t in app_state.dispatch_router.running.list() if t.target_agent == agent]
    return running[0] if running else None


#: The states in which a task holds its `concurrency_key` (issue 535). The design
#: names `working` and `input-required`; `submitted` is the moment between a
#: start's row write and the persona call, and counts so two starts can't both
#: pass the check in that window.
KEY_HOLDING_STATES = ("submitted", "working", "input-required")


async def held_keys(session: AsyncSession) -> set[str]:
    """Every `concurrency_key` some task holds now (issue 535)."""
    rows = await session.execute(
        select(Conversation.concurrency_key)
        .where(
            Conversation.concurrency_key.is_not(None),
            Conversation.state.in_(KEY_HOLDING_STATES),
        )
        .distinct()
    )
    return {key for (key,) in rows if key}


async def _first_of_each_key(session: AsyncSession, now: datetime) -> dict[str, str]:
    """The first-submitted due row of each key, as key -> task id (issue 535): by
    created_at, which an answer (issue 145) leaves alone, so an answered task goes
    before the same-key tasks that queued behind it."""
    rows = await session.execute(
        select(Conversation.concurrency_key, Conversation.task_id)
        .where(
            Conversation.state == SCHEDULED,
            Conversation.not_before <= now,
            Conversation.concurrency_key.is_not(None),
        )
        .order_by(Conversation.created_at, Conversation.task_id)
    )
    first: dict[str, str] = {}
    for key, task_id in rows:
        first.setdefault(key, task_id)
    return first


async def _due_rows(session: AsyncSession, now: datetime) -> AsyncIterator[Conversation]:
    """Every due row, earliest first, read `_DUE_PAGE` at a time. All of them, because
    any number may wait for one agent, and a row for another agent can be behind them
    (issue 583)."""
    after: tuple[datetime | None, str] | None = None
    while True:
        query = select(Conversation).where(Conversation.state == SCHEDULED, Conversation.not_before <= now)
        if after is not None:
            start, task_id = after
            query = query.where(
                or_(
                    Conversation.not_before > start,
                    and_(Conversation.not_before == start, Conversation.task_id > task_id),
                )
            )
        rows = await session.execute(
            query.order_by(Conversation.not_before, Conversation.task_id).limit(_DUE_PAGE)
        )
        page = rows.scalars().all()
        for row in page:
            yield row
        if len(page) < _DUE_PAGE:
            return
        after = (page[-1].not_before, page[-1].task_id)


async def key_holder(
    sessionmaker: async_sessionmaker[AsyncSession],
    key: str,
    *,
    exclude: str | None = None,
    queued: bool = False,
) -> str | None:
    """The id of a task other than `exclude` that holds `key` (issue 535), or None.

    With `queued`, for a start through a door, a due `scheduled` row with the
    key counts too: it is ahead in the queue, an answered task whose agent is
    busy, say, whose checkout may be half-edited, so a new task waits behind
    it. A row booked for later (`not_before` in the future) doesn't. The
    Scheduler's own starts pass `queued=False`: its first-of-key order already
    decides between waiting rows, and a due row must not block its own start."""
    async with open_session(sessionmaker) as session:
        holds: ColumnElement[bool] = Conversation.state.in_(KEY_HOLDING_STATES)
        if queued:
            holds = or_(
                holds,
                and_(Conversation.state == SCHEDULED, Conversation.not_before <= datetime.now(UTC)),
            )
        query = select(Conversation.task_id).where(Conversation.concurrency_key == key, holds)
        if exclude is not None:
            query = query.where(Conversation.task_id != exclude)
        return (await session.execute(query.order_by(Conversation.created_at).limit(1))).scalar()


def task_visible(
    row: Conversation | None,
    agent_name: str,
    *,
    operator: bool,
    sub: str | None,
    members: Callable[[str], list[str] | None],
) -> bool:
    """Whether a caller may see `row` on `agent_name`'s persona: the rule
    GetTask applies (`routes/a2a_v1._visible`), and a wait on tasks
    (`waits.book`, cabal issue 483), so a wait sees exactly what GetTask
    shows the same caller.

    The task must be on the persona: its `target_agent`, or, for a group task
    (cabal issue 423), a group whose members (`members(group)`) include the
    persona, since which member runs it is settled only when it starts. Then
    the operator sees it, and anyone else only when `sub` is exactly the
    task's `caller_agent`."""
    if row is None:
        return False
    if row.target_agent != agent_name and not (
        row.target_group is not None and agent_name in (members(row.target_group) or [])
    ):
        return False
    return operator or (sub is not None and sub == row.caller_agent)


def parse_not_before(value: Any) -> datetime:
    """`cabal_not_before` as an aware UTC datetime. ISO 8601 with an offset;
    a naive time is refused, because the server's zone is not the caller's."""
    if not isinstance(value, str):
        raise ValueError("cabal_not_before must be an ISO 8601 string")
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"cabal_not_before {value!r} is not an ISO 8601 time") from exc
    if when.tzinfo is None:
        raise ValueError(f"cabal_not_before {value!r} has no UTC offset")
    return when.astimezone(UTC)


def _aware(when: datetime) -> datetime:
    """SQLite hands timestamps back naive; they were written as UTC."""
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def _ended(task: Task, state: str, text: str) -> dict[str, Any]:
    return task.model_copy(
        update={"status": TaskStatus(state=state, message=Message(role="agent", parts=[TextPart(text=text)]))}  # type: ignore[arg-type]
    ).model_dump(by_alias=True, exclude_none=True)


def announce_end(app_state: Any, task_id: str) -> None:
    """Announce that `task_id` may have settled (cabal issue 482), through
    the Bookkeeper's `on_end` hook. Call it after the end state is committed."""
    bookkeeper = getattr(app_state, "bookkeeper", None)
    if bookkeeper is not None:
        bookkeeper.ended(task_id)


async def _end_row(
    session: AsyncSession, row: Conversation, *, from_state: str, state: str, text: str, event: str
) -> bool:
    """Move `row` from `from_state` to an end state, only if it is still in
    `from_state`. True if this call did it. It writes in the caller's
    transaction, so the caller calls `announce_end` once that has committed."""
    stored = Task.model_validate(row.result_json) if row.result_json else Task(
        id=row.task_id, status=TaskStatus(state="submitted")
    )
    result = await session.execute(
        update(Conversation)
        .where(Conversation.task_id == row.task_id, Conversation.state == from_state)
        .values(state=state, updated_at=datetime.now(UTC), result_json=_ended(stored, state, text))
    )
    if result.rowcount != 1:
        return False
    session.add(Event(task_id=row.task_id, event_type=event, payload_json={"reason": text}))
    return True


async def cancel_scheduled(
    sessionmaker: async_sessionmaker, task_id: str, *, on_end: Callable[[str], None] | None = None
) -> bool:
    """CancelTask on a task that hasn't started. False if it started (or
    ended) in the meantime, so the caller falls back to the running path.
    `on_end` is called with the task id once the cancel has committed."""
    async with open_session(sessionmaker) as session:
        row = await session.get(Conversation, task_id)
        if row is None or row.state != SCHEDULED:
            return False
        done = await _end_row(
            session, row, from_state=SCHEDULED, state="canceled",
            text="canceled by the caller before it started", event="dispatch_schedule_canceled",
        )
    if done:
        log.info("schedule.canceled", task_id=task_id)
        if on_end is not None:
            on_end(task_id)
    return done


async def scheduled_rows(sessionmaker: async_sessionmaker, limit: int = 200) -> list[Conversation]:
    async with open_session(sessionmaker) as session:
        return list(
            (
                await session.execute(
                    select(Conversation)
                    .where(Conversation.state == SCHEDULED)
                    .order_by(Conversation.not_before, Conversation.task_id)
                    .limit(limit)
                )
            ).scalars()
        )


async def count_scheduled(sessionmaker: async_sessionmaker) -> int:
    from sqlalchemy import func

    async with open_session(sessionmaker) as session:
        return int(
            (
                await session.execute(
                    select(func.count()).select_from(Conversation).where(Conversation.state == SCHEDULED)
                )
            ).scalar_one()
        )


class _Claimed(NamedTuple):
    row: Conversation
    #: Why it must fail instead of starting, or None.
    problem: str | None
    #: The row's target before the claim, which rewrites a group row's (issue 531).
    target_agent: str
    target_generation: int | None


class Scheduler:
    def __init__(
        self,
        *,
        app_state: Any,
        interval_seconds: float = 15.0,
        agent_wait_seconds: int = 7 * 24 * 60 * 60,
        probe_timeout_seconds: float = 2.0,
    ) -> None:
        self._state = app_state
        self._interval = interval_seconds
        #: Issue 531: how long past `not_before` a row waits for a down agent
        #: (0: no limit), and the probe's timeout.
        self._agent_wait = agent_wait_seconds
        self._probe_timeout = probe_timeout_seconds
        #: When each agent was first found down; cleared when it answers.
        self._down_since: dict[str, datetime] = {}
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._wake = asyncio.Event()
        #: Whether the last scan skipped a row because its concurrency key was
        #: held (issue 535): only then does a task's end wake the loop. True
        #: until the first full scan, which may find such rows from before a restart.
        self._key_waiting = True

    def agents_down(self, row: Conversation) -> list[tuple[str, datetime]]:
        """The agents `row` waits on because they are down (issue 531), with
        when each was first found down: its target, or for a group row every
        member, once all of them are down. Empty when it isn't waiting on one."""
        agents = (group_members(self._state, row.target_group) or []) if row.target_group else [row.target_agent]
        if not agents or any(a not in self._down_since for a in agents):
            return []
        return [(a, self._down_since[a]) for a in agents]

    def _past_wait(self, row: Conversation, now: datetime) -> bool:
        """Whether `row` is more than `schedule_agent_wait_seconds` past its time."""
        if self._agent_wait <= 0 or row.not_before is None:
            return False
        return (now - _aware(row.not_before)).total_seconds() > self._agent_wait

    def wake(self) -> None:
        """Tick now rather than at the next poll: a task was queued for a serial
        agent, or a task ended and may have freed one (issue 507). The same
        event as `poke()`, under the name issue 507's callers use."""
        self._wake.set()

    def key_released(self, task_id: str) -> None:
        """A Bookkeeper `on_end` listener (issue 535): `task_id` may have ended
        and freed its concurrency key. Ticks now when a keyed row is waiting;
        otherwise does nothing, so unkeyed work ticks as before."""
        if self._key_waiting:
            log.debug("schedule.key_released", task_id=task_id)
            self.wake()

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="cabal-scheduler")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop.set()
        self._wake.set()
        await self._task
        self._task = None

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 -- one bad tick must not end the loop
                log.warning("schedule.tick_failed", error=repr(exc))
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._interval)
            except TimeoutError:
                pass
            self._wake.clear()

    def poke(self) -> None:
        """Tick now rather than at the next poll: a wait fired (cabal issue
        483) and its follow-up is due. A poke during a tick runs one more."""
        self._wake.set()

    async def _claim_next(
        self,
        now: datetime,
        busy: set[str],
        claimed_keys: set[str] | None = None,
        down: set[str] | None = None,
    ) -> _Claimed | None:
        """The oldest due row it can start, moved to `submitted` by this call,
        with why it must fail instead (or None); or None when there is none.

        A group row (cabal issue 423) starts on its group's first member that
        is registered and has nothing running (`busy`); the claim moves the
        row's target to that member. While every member is busy it is
        skipped, and later rows can still start. A row for a serial agent
        (issue 507) is skipped the same way while that agent is busy, and a
        row whose concurrency key (issue 535) is held, by a live task or by a
        key in `claimed_keys` (claimed earlier in this tick). Same-key rows
        start in the order they were first submitted (`created_at`, not
        `not_before`): an answered task keeps its place ahead of the tasks
        that queued behind it, and a newer row waits even while the oldest is
        passed over for a busy agent or group.

        An agent in `down` (issue 531: it didn't answer this tick's probe) is
        passed over like a busy serial agent, and a group skips it. A row past
        its wait bound whose agent, or every member, is down is claimed to fail."""
        from cabal.core.bulletin import store as bulletin_store

        serial = serial_agents(self._state)
        down = down or set()
        async with open_session(self._state.sessionmaker) as session:
            held: set[str] = set(claimed_keys or ())
            first_of_key = await _first_of_each_key(session, now)
            if first_of_key:
                # Set before the read, not only after the loop: a holder that
                # ends while this read awaits must still wake the next tick,
                # since `key_released` wakes only while this flag is set. An
                # end before this line is in the database the read sees.
                self._key_waiting = True
                held |= await held_keys(session)
            skipped_key = False
            async for row in _due_rows(session, now):
                values: dict[str, Any] = {"state": "submitted", "updated_at": datetime.now(UTC)}
                problem: str | None = None
                if row.concurrency_key is not None and row.concurrency_key in held:
                    log.debug("schedule.key_held", task_id=row.task_id, key=row.concurrency_key)
                    skipped_key = True
                    continue
                if row.concurrency_key is not None and first_of_key.get(row.concurrency_key, row.task_id) != row.task_id:
                    # An older row with this key goes first, even one passed
                    # over below for a busy agent or group.
                    log.debug("schedule.key_queued", task_id=row.task_id, key=row.concurrency_key)
                    skipped_key = True
                    continue
                if row.target_group is None and row.target_agent in serial and row.target_agent in busy:
                    log.debug("schedule.agent_busy", task_id=row.task_id, target=row.target_agent)
                    continue
                if row.target_group is None and row.target_agent in down:
                    if not self._past_wait(row, now):
                        log.debug("schedule.agent_down", task_id=row.task_id, target=row.target_agent)
                        continue
                    problem = (
                        f"agent {row.target_agent!r} did not answer within "
                        f"schedule_agent_wait_seconds ({self._agent_wait}s) of the start time"
                    )
                if row.target_group is not None:
                    members = group_members(self._state, row.target_group)
                    if not members:
                        problem = f"no group {row.target_group!r} in [groups]"
                    else:
                        # An answered question goes back to the member that asked
                        # first, if it is idle: it has the context (issue 423).
                        asked = ((row.result_json or {}).get("metadata") or {}).get("cabal_asked_by")
                        if asked in members:
                            members = [asked, *(m for m in members if m != asked)]
                        member = None
                        for name in members:
                            if name in busy or name in down:
                                continue
                            agent = await bulletin_store.get_active(session, name)
                            if agent is not None:
                                member = agent
                                break
                        if member is not None:
                            values |= {"target_agent": member.name, "target_generation": member.generation}
                        elif all(m in down for m in members) and self._past_wait(row, now):
                            problem = (
                                f"no member of group {row.target_group!r} ({', '.join(members)}) answered "
                                f"within schedule_agent_wait_seconds ({self._agent_wait}s) of the start time"
                            )
                        else:
                            log.debug("schedule.group_busy", task_id=row.task_id, group=row.target_group)
                            continue
                original = (row.target_agent, row.target_generation)
                claimed = await session.execute(
                    update(Conversation)
                    .where(Conversation.task_id == row.task_id, Conversation.state == SCHEDULED)
                    .values(**values)
                )
                if claimed.rowcount == 1:
                    # The ORM update syncs `row` (synchronize_session), so a group
                    # row now carries the member it starts on.
                    if skipped_key:
                        self._key_waiting = True
                    return _Claimed(row, problem, *original)
        self._key_waiting = skipped_key
        return None

    async def _fail(self, row: Conversation, why: str) -> None:
        async with open_session(self._state.sessionmaker) as session:
            done = await _end_row(
                session, row, from_state="submitted", state="failed",
                text=f"the scheduled task could not start: {why}", event="dispatch_schedule_failed",
            )
        log.warning("schedule.start_failed", task_id=row.task_id, reason=why)
        if done:
            announce_end(self._state, row.task_id)

    async def _unclaim(self, row: Conversation, target: tuple[str, int | None] | None = None) -> None:
        """Put a claimed row back to `scheduled`; with `target`, restore the
        target the claim rewrote (a group row's member, issue 531)."""
        values: dict[str, Any] = {"state": SCHEDULED, "updated_at": datetime.now(UTC)}
        if target is not None:
            values |= {"target_agent": target[0], "target_generation": target[1]}
        async with open_session(self._state.sessionmaker) as session:
            await session.execute(
                update(Conversation)
                .where(Conversation.task_id == row.task_id, Conversation.state == "submitted")
                .values(**values)
            )

    async def _probe(self, agent: str, probed: dict[str, bool | None], now: datetime) -> bool | None:
        """Whether `agent` answers (issue 531), once per tick (`probed`).
        The bulletin read closes before the GET goes out. None: not probed
        (local, or no active row, which the start reports as it always has)."""
        from cabal.core.bulletin import store as bulletin_store

        if agent in probed:
            return probed[agent]
        async with open_session(self._state.sessionmaker) as session:
            target = await bulletin_store.get_active(session, agent)
        up = None
        if target is not None:
            up = await self._state.dispatch_router.reachable(target, self._probe_timeout)
        probed[agent] = up
        if up is False:
            since = self._down_since.setdefault(agent, now)
            log.info("schedule.agent_unreachable", agent=agent, down_since=since.isoformat())
        elif up is True and self._down_since.pop(agent, None) is not None:
            log.info("schedule.agent_back", agent=agent)
        return up

    async def tick(self, now: datetime | None = None) -> int:
        """Start the due rows there is room for. Returns how many started."""
        from cabal.core import waits
        from cabal.core.broker.router import ConcurrencyKeyHeld, DispatchError, DrainingError
        from cabal.core.routes._dispatch_auth import DispatchRefusal, scheduled_dispatch_token

        router = self._state.dispatch_router
        detached = self._state.detached
        if router.running.draining:
            return 0
        started = 0
        # Keys claimed in this tick (issue 535): two due rows with one key
        # can't both start, whatever the database shows between the claims.
        claimed_keys: set[str] = set()
        # Issue 531: each agent is probed once per tick; one found down is
        # passed over for the rest of it.
        probed: dict[str, bool | None] = {}
        down: set[str] = set()
        while True:
            current = now or datetime.now(UTC)
            if not detached.try_reserve():
                break
            claimed = await self._claim_next(current, router.running.busy_agents(), claimed_keys, down)
            if claimed is None:
                detached.release()
                break
            row, problem = claimed.row, claimed.problem
            if problem is None and await self._probe(row.target_agent, probed, current) is False:
                # Back to `scheduled` with its target as booked; its key stays
                # unclaimed, and as first of its key it still holds newer rows back.
                detached.release()
                down.add(row.target_agent)
                await self._unclaim(row, (claimed.target_agent, claimed.target_generation))
                log.info("schedule.agent_down", task_id=row.task_id, target=row.target_agent)
                continue
            if row.concurrency_key is not None:
                claimed_keys.add(row.concurrency_key)
            if problem is not None:
                detached.release()
                await self._fail(row, problem)
                continue
            token = await scheduled_dispatch_token(self._state, row.target_agent, row.schedule_json or {})
            if isinstance(token, DispatchRefusal):
                detached.release()
                await self._fail(row, token.message)
                continue
            # A wait's follow-up (cabal issue 483) says why it woke, and a wait
            # still pending is claimed here: its ceiling.
            task = await waits.on_start(
                self._state.sessionmaker, Task.model_validate(row.result_json), now=current
            )
            assert row.not_before is not None
            late = (current - _aware(row.not_before)).total_seconds()
            task.metadata["cabal_started_late_s"] = round(max(0.0, late), 1)
            try:
                started_task, run = await router.start_detached(
                    target_agent=row.target_agent, target_generation=None, task=task,
                    caller_jwt=token, scheduled=True, caller_claims=row.schedule_json,
                )
            except DrainingError:
                # A drain began between the check above and this start.
                detached.release()
                await self._unclaim(row)
                break
            except ConcurrencyKeyHeld as exc:
                # A door started a task with this key between the claim and
                # this start (issue 535): the row waits again for the key.
                detached.release()
                await self._unclaim(row)
                self._key_waiting = True
                log.info("schedule.key_taken", task_id=row.task_id, key=exc.key, holder=exc.holder)
                continue
            except DispatchError as exc:
                detached.release()
                await self._fail(row, str(exc))
                continue
            except BaseException:
                detached.release()
                raise
            detached.spawn(started_task.id, run)
            started += 1
            log.info(
                "schedule.started", task_id=row.task_id, target=row.target_agent,
                group=row.target_group, late_s=round(late, 1),
            )
        return started
