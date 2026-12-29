"""Push notifications as stored subscriptions (cabal issue 482).

A dispatcher that sends with `returnImmediately` no longer has to poll
`GetTask`. A2A v1.0 SendMessage may carry `taskPushNotificationConfig`, and
cabal stores it as a `task_subscriptions` row against its own task store. When
the task settles, cabal tells the subscriber once.

- **Settled** means the task is `completed`, `failed`, `canceled`,
  `rejected` or `input-required` (705 `waiting` included), and every child
  task dispatched from inside it (`conversations.parent_task_id`) has ended.
  `settle()` is the one place a subscription becomes due. A child that ends
  settles its parent again, so a parent with an open child is told about once
  the child ends.
- **A notice joins the tree** (issue 533). Its task is recorded under the
  parent of the task it reports on (`conversations.parent_task_id`), when
  that task has one, so a run's wakes stay in the run's tree and the meter
  charges them to its root.
- **A 705 continuation** (`cabal_continued_by`, `broker/waiting.py`) is not a
  settle: the work goes on in the continuation task, so the subscription moves
  to that task.
- **Queued, never injected.** The notice for an agent subscriber is a new task
  in the subscriber's `contextId`, dispatched through the DispatchRouter like
  any other, and only while the subscriber has nothing running. A busy
  subscriber's notice waits until a task leaves the running list.
- **Acknowledged.** A notice counts as delivered when the subscriber's door
  has accepted it (its `conversations` row is written) or a command target
  exited 0. Only then is the subscription removed (or, after
  `input-required`, put back to wait for the next settle).
- **Once per settle.** The notice task's id is derived from the subscription
  and the settle (`notice_id`), so a second send of the same notice is
  dropped by task id, and `settle_key`/`delivered_key` stop one settle being
  queued twice. Every notice carries the task id and its state, so a
  subscriber that records a receipt before acting can drop a duplicate too.
- **Auth.** The row holds the dispatcher's claims, never a token. An agent
  notice is sent under a token minted from those claims by
  `scheduled_dispatch_token`, the same re-check a scheduled task gets (issue
  406): a revoked or expired dispatcher, or one no longer allowed to dispatch
  to the subscriber, gets no notice and the subscription is dropped. A command
  notice re-checks revocation the same way.
- **No poll.** Every write of an end state announces it through
  `Bookkeeper.on_end` (`on_dispatch_success`, `on_dispatch_failure`,
  `fail_interrupted`, the Scheduler's ends, CancelTask on a paused task), and
  the app hangs `settle_soon` there. A delivery pass also runs whenever a task
  leaves the running list (`deliver_soon` on `RunningTasks.on_remove`), since
  a busy subscriber may be free now, and whenever a detached run ends
  (`deliver_soon` on `DetachedTasks.on_finished`), since a slot is free.
- **Restart.** `Notifier.sweep()` runs at startup, after the interrupted-task
  sweep: it settles every pending subscription whose task has settled (a
  settle the last process never got to, or a run the drain cut off), and
  re-runs every notice that failed in the last process (a command that didn't
  exit 0). `start()` then delivers them.
- **Waits (cabal issue 483).** `settle()` also looks again at every pending
  wait the task bears on (`core/waits.py`), and the sweep at every pending
  wait, before the subscriptions. A wait that fires wakes the Scheduler. A
  settle that a wait took in before it fired is not told to a subscriber the
  wait's follow-up already tells (`_suppress_told`), so no one hears it
  twice. A settle a wait took in while it stays pending is told as usual:
  its follow-up may not start until the ceiling.
- **An agent target exists.** `requested_checked` refuses a
  `cabal:agent/<name>` with no active agent of that name (`check_target`), as
  `requested` refuses an unknown `cabal:command/<name>`.

Declared background work, in the shape cabal issue 260 asks for:
    what: one short asyncio task per settle and per delivery pass, the waits
          reconciled inside the settle; no loop and no timer
    started by: the app lifespan, after the Scheduler; stopped before the
          detached drain
    reason: tell a dispatcher its task settled without it polling
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cabal.core.a2a.types import DataPart, Message, Task, TaskStatus, TextPart
from cabal.core.a2a.v1 import STATE_TO_V1, TaskPushNotificationConfigV1, push_target
from cabal.core.db import open_session
from cabal.core.models import Conversation, Event, TaskSubscription

log = structlog.get_logger(__name__)

#: The states that end a turn with nothing running behind it.
TERMINAL_STATES = frozenset({"completed", "failed", "canceled", "rejected"})
#: The states a dispatcher is told about.
SETTLE_STATES = TERMINAL_STATES | {"input-required"}

PENDING, DUE, FAILED = "pending", "due", "failed"

#: How deep `settle` follows children and parents. Delegation depth is bounded
#: lower than this by default (`guardrails.delegation_depth_limit`, 8).
MAX_DEPTH = 16
#: How long one command notice may run, as the review engine's notify_command.
COMMAND_LIMIT_S = 60.0
#: The dispatcher's claims kept on the row: what the send re-checks and mints from.
_CLAIM_KEYS = ("sub", "cabal_persona", "cabal_scope", "cabal_operator", "aud", "iat", "exp")


# ---- the request ------------------------------------------------------------------


@dataclass(frozen=True)
class Requested:
    """A push config as cabal will store it."""

    kind: str
    target: str
    url: str
    config_id: str | None
    token: str | None
    context_id: str | None


class Unsupported(ValueError):
    """The url names a delivery cabal doesn't make (an outside webhook)."""


class Invalid(ValueError):
    """The url names a cabal target that doesn't exist."""


def requested(cfg: TaskPushNotificationConfigV1, *, commands: dict[str, list[str]]) -> Requested:
    """`cfg` as a delivery target, or Unsupported / Invalid."""
    target = push_target(cfg.url)
    if target is None:
        raise Unsupported(
            "cabal sends push notifications only to its own agents and named commands: "
            "set url to cabal:agent/<name> or cabal:command/<name>"
        )
    kind, name = target
    if kind == "command" and name not in commands:
        raise Invalid(f"no command {name!r} in [notify.commands]")
    return Requested(
        kind=kind, target=name, url=cfg.url, config_id=cfg.id or None,
        token=cfg.token or None, context_id=cfg.context_id or None,
    )


async def check_target(session: AsyncSession, req: Requested) -> None:
    """Raise Invalid when `req` names an agent with no active registration.
    The router resolves a dispatch target the same way
    (`bulletin_store.get_active`, `DispatchRouter._prepare`), so a notice to
    an agent this refuses could never be sent."""
    from cabal.core.bulletin import store as bulletin_store

    if req.kind == "agent" and await bulletin_store.get_active(session, req.target) is None:
        raise Invalid(f"no agent {req.target!r} is registered")


async def requested_checked(
    cfg: TaskPushNotificationConfigV1,
    *,
    commands: dict[str, list[str]],
    sessionmaker: async_sessionmaker[AsyncSession],
) -> Requested:
    """`requested`, and its agent target checked against the registered
    agents (`check_target`): what the door calls at subscribe time."""
    req = requested(cfg, commands=commands)
    async with open_session(sessionmaker) as session:
        await check_target(session, req)
    return req


def stored_claims(claims: dict[str, Any]) -> dict[str, Any]:
    return {k: claims[k] for k in _CLAIM_KEYS if k in claims}


def subscriber_of(req: Requested, claims: dict[str, Any]) -> str:
    """Who is told: the agent named, or for a command, the dispatcher."""
    if req.kind == "agent":
        return req.target
    return str(claims.get("sub") or "operator")


async def subscribe(
    session: AsyncSession, *, task_id: str, req: Requested, claims: dict[str, Any]
) -> TaskSubscription:
    """Store `req` for `task_id` in the caller's transaction. A subscription
    the same subscriber already holds on the task is replaced (an accepted
    follow-up, issue 482)."""
    subscriber = subscriber_of(req, claims)
    row_id = str(uuid.uuid4())
    config_id = req.config_id or row_id
    await session.execute(
        delete(TaskSubscription).where(
            TaskSubscription.task_id == task_id,
            (TaskSubscription.subscriber == subscriber) | (TaskSubscription.config_id == config_id),
        )
    )
    row = TaskSubscription(
        id=row_id,
        config_id=config_id,
        task_id=task_id,
        subscriber=subscriber,
        kind=req.kind,
        target=req.target,
        url=req.url,
        context_id=req.context_id,
        token=req.token,
        claims_json=stored_claims(claims),
        state=PENDING,
        attempts=0,
    )
    session.add(row)
    await session.flush()
    log.info("push.subscribed", task_id=task_id, subscription=row.id, kind=req.kind, target=req.target)
    return row


def config_of(row: TaskSubscription) -> TaskPushNotificationConfigV1:
    return TaskPushNotificationConfigV1(
        id=row.config_id, task_id=row.task_id, url=row.url, token=row.token, context_id=row.context_id
    )


# ---- parents ----------------------------------------------------------------------


def subject_agents(sub: str | None) -> set[str]:
    """The agent names a token subject can stand for (`agent:<name>` or the
    bare name), as `running._subject_agents` reads them."""
    if not sub:
        return set()
    names = {sub}
    if sub.startswith("agent:"):
        names.add(sub[len("agent:") :])
    return names


def parent_for(running: Any, sub: str | None, declared: Any = None) -> str | None:
    """The task a dispatch from `sub` is sent from inside of, or None.

    A declared `cabal_parent_task` counts only when it names a task running
    now on an agent the caller's verified subject stands for. Without one, the
    caller's one running task is the parent; an agent running several (or
    none) records no parent, since which one sent it can't be told."""
    if running is None:
        return None
    names = subject_agents(sub)
    if not names:
        return None
    if isinstance(declared, str) and declared:
        entry = running.get(declared)
        return declared if entry is not None and entry.target_agent in names else None
    mine = [t.task_id for t in running.list() if t.target_agent in names]
    return mine[0] if len(mine) == 1 else None


# ---- settle -----------------------------------------------------------------------


def settle_key(row: Conversation) -> str:
    """Names one settle of a task: its state and when it was recorded. An
    answered `input-required` task that pauses again settles under a new key."""
    when = row.updated_at.isoformat() if row.updated_at is not None else ""
    return f"{row.state}@{when}"


def notice_id(subscription_id: str, key: str) -> str:
    """The notice task's id: the same for every send of one settle's notice."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"cabal:notice:{subscription_id}:{key}"))


async def open_children(session: AsyncSession, task_id: str, depth: int = 0) -> bool:
    """Whether any task dispatched from inside `task_id`, at any depth, has
    not ended."""
    if depth >= MAX_DEPTH:
        return False
    children = (
        await session.execute(
            select(Conversation.task_id, Conversation.state).where(Conversation.parent_task_id == task_id)
        )
    ).all()
    for child_id, state in children:
        if state not in TERMINAL_STATES:
            return True
        if await open_children(session, child_id, depth + 1):
            return True
    return False


#: The states a task in a tree counts as open in (issue 533): running, paused
#: for an answer, or waiting to start.
OPEN_STATES = frozenset({"working", "input-required", "submitted", "scheduled"})


async def open_descendants(session: AsyncSession, task_id: str, depth: int = 0) -> list[Conversation]:
    """Every task under `task_id`, at any depth to MAX_DEPTH as `open_children`
    walks, whose state is in OPEN_STATES (issue 533). Ended tasks are walked
    through: an ended child may have an open child of its own."""
    if depth >= MAX_DEPTH:
        return []
    children = list(
        (await session.execute(select(Conversation).where(Conversation.parent_task_id == task_id))).scalars()
    )
    found: list[Conversation] = []
    for child in children:
        if child.state in OPEN_STATES:
            found.append(child)
        found.extend(await open_descendants(session, child.task_id, depth + 1))
    return found


async def all_descendants(session: AsyncSession, task_id: str, depth: int = 0) -> list[Conversation]:
    """Every task under `task_id`, in any state, at any depth to MAX_DEPTH as
    `open_descendants` walks (ergon issue 109): a run's settled tasks too."""
    if depth >= MAX_DEPTH:
        return []
    children = list(
        (await session.execute(select(Conversation).where(Conversation.parent_task_id == task_id))).scalars()
    )
    found: list[Conversation] = []
    for child in children:
        found.append(child)
        found.extend(await all_descendants(session, child.task_id, depth + 1))
    return found


async def is_settled(session: AsyncSession, row: Conversation) -> bool:
    return row.state in SETTLE_STATES and not await open_children(session, row.task_id)


async def settle(
    sessionmaker: async_sessionmaker[AsyncSession],
    task_id: str,
    *,
    depth: int = 0,
    woke: list[str] | None = None,
    release: Callable[[str], Awaitable[None]] | None = None,
) -> int:
    """The one place a task's subscriptions become due (cabal issue 482),
    and its waits are looked at again (cabal issue 483, `core/waits.py`).

    Call it after any write that may have ended a task's turn; calling it
    again for the same settle changes nothing. Returns how many subscriptions
    it made due, its parent's included. The ids of the waits it fired, its
    parent's included, are added to `woke`. `release` is called for each settled
    task that was sent to do a plan's issue (cabal issue 581, `work_tasks.py`)
    before anyone is told the task settled."""
    from cabal.core import waits

    fired = await waits.reconcile(sessionmaker, task_id)
    if woke is not None:
        woke.extend(fired)
    made_due = 0
    parent: str | None = None
    works = False
    async with open_session(sessionmaker) as session:
        row = await session.get(Conversation, task_id)
        if row is None:
            return 0
        parent = row.parent_task_id
        if await is_settled(session, row):
            works = row.work_issue_id is not None
            continued = ((row.result_json or {}).get("metadata") or {}).get("cabal_continued_by")
            if row.state == "completed" and isinstance(continued, str) and continued:
                moved = await _follow_continuation(session, row.task_id, continued)
                if moved:
                    return 0
            key = settle_key(row)
            await _suppress_told(session, row, key)
            result = await session.execute(
                update(TaskSubscription)
                .where(
                    TaskSubscription.task_id == task_id,
                    TaskSubscription.state == PENDING,
                    (TaskSubscription.delivered_key.is_(None)) | (TaskSubscription.delivered_key != key),
                )
                .values(
                    state=DUE, settle_key=key, settled_state=row.state, attempts=0,
                    last_error=None, updated_at=datetime.now(UTC),
                )
            )
            made_due = int(result.rowcount or 0)  # type: ignore[attr-defined]
            if made_due:
                log.info("push.settled", task_id=task_id, state=row.state, due=made_due)
    if works and release is not None:
        await release(task_id)
    if parent and depth < MAX_DEPTH:
        made_due += await settle(sessionmaker, parent, depth=depth + 1, woke=woke, release=release)
    return made_due


async def _suppress_told(session: AsyncSession, row: Conversation, key: str) -> None:
    """A fired wait's follow-up already tells these subscribers about this
    settle (cabal issue 483, `waits.told_by_follow_up`): their notice is
    recorded as suppressed, not sent. A wait still pending suppresses
    nothing. The
    row is treated as an accepted notice's is (`Notifier._accepted`): it goes
    once the task has ended, and waits for the next settle after
    `input-required`."""
    from cabal.core import waits

    told = await waits.told_by_follow_up(session, row, key)
    if not told:
        return
    subs = (
        await session.execute(
            select(TaskSubscription).where(
                TaskSubscription.task_id == row.task_id,
                TaskSubscription.state == PENDING,
                (TaskSubscription.delivered_key.is_(None)) | (TaskSubscription.delivered_key != key),
            )
        )
    ).scalars().all()
    for sub in subs:
        wait_id = told.get(sub.subscriber)
        if wait_id is None:
            continue
        if row.state in TERMINAL_STATES:
            await session.execute(delete(TaskSubscription).where(TaskSubscription.id == sub.id))
        else:
            await session.execute(
                update(TaskSubscription)
                .where(TaskSubscription.id == sub.id)
                .values(delivered_key=key, updated_at=datetime.now(UTC))
            )
        session.add(
            Event(
                task_id=row.task_id,
                event_type="push_notice_suppressed",
                payload_json={
                    "subscription": sub.id, "target": sub.target, "state": row.state, "wait": wait_id,
                },
            )
        )
        log.info("push.suppressed", subscription=sub.id, task_id=row.task_id, wait=wait_id)


async def _follow_continuation(session: AsyncSession, task_id: str, continuation: str) -> bool:
    """Move the task's pending subscriptions to the task that continues it
    (705 with `until`). False when the continuation has no row here."""
    if await session.get(Conversation, continuation) is None:
        return False
    await session.execute(
        update(TaskSubscription)
        .where(TaskSubscription.task_id == task_id, TaskSubscription.state == PENDING)
        .values(task_id=continuation, updated_at=datetime.now(UTC))
    )
    log.info("push.followed_continuation", task_id=task_id, continuation=continuation)
    return True


# ---- the notice -------------------------------------------------------------------


def _text(message: Message | None) -> str:
    if message is None:
        return ""
    return "\n".join(p.text for p in message.parts if isinstance(p, TextPart)).strip()


def notice_body(sub: TaskSubscription, row: Conversation | None) -> dict[str, Any]:
    """What a notice says: the task, its state and why. The same for every send."""
    stored = Task.model_validate(row.result_json) if row is not None and row.result_json else None
    metadata = stored.metadata if stored is not None else {}
    body: dict[str, Any] = {
        "notice": "task-settled",
        "taskId": sub.task_id,
        "state": STATE_TO_V1.get(sub.settled_state or "", sub.settled_state or ""),
        "agent": row.target_agent if row is not None else None,
        "subscriptionId": sub.config_id,
    }
    if stored is not None and stored.context_id:
        body["contextId"] = stored.context_id
    if sub.token:
        body["token"] = sub.token
    for key, wire in (
        ("cabal_reason_code", "reasonCode"),
        ("cabal_reason_message", "reasonMessage"),
        ("cabal_waiting", "waiting"),
    ):
        if key in metadata:
            body[wire] = metadata[key]
    said = _text(stored.status.message) if stored is not None else ""
    if said:
        body["message"] = said[:2000]
    return body


def notice_task(sub: TaskSubscription, row: Conversation | None) -> Task:
    """The notice as a task for an agent subscriber. Its parent (issue 533) is
    not on the task: `Notifier._deliver_agent` stages it for the row."""
    body = notice_body(sub, row)
    state = sub.settled_state or "?"
    text = f"Task {sub.task_id} on {body['agent'] or 'an agent'} settled: {state}."
    waiting = body.get("waiting")
    if isinstance(waiting, dict) and waiting.get("condition"):
        text += f" It waits for: {waiting['condition']}"
        if waiting.get("until"):
            text += f" (until {waiting['until']})"
        text += "."
    if body.get("message"):
        text += f"\n\n{body['message']}"
    return Task(
        id=notice_id(sub.id, sub.settle_key or ""),
        contextId=sub.context_id or str(uuid.uuid4()),
        status=TaskStatus(
            state="submitted",
            message=Message(role="user", parts=[TextPart(text=text), DataPart(data=body)]),
        ),
        metadata={"notice": "task-settled", "noticeTaskId": sub.task_id, "noticeState": body["state"]},
    )


def fill(argv: list[str], **values: Any) -> list[str]:
    """Replace each `{name}` in `argv`, as the review engine's `_fill` does:
    not str.format, so any other brace stays as it is."""
    out = []
    for arg in argv:
        for name, value in values.items():
            arg = arg.replace("{" + name + "}", str(value))
        out.append(arg)
    return out


# ---- the notifier -----------------------------------------------------------------


CommandRunner = Callable[..., Awaitable[tuple[int, str, str]]]


class Notifier:
    def __init__(
        self,
        *,
        app_state: Any,
        commands: dict[str, list[str]] | None = None,
        run_command: CommandRunner | None = None,
    ) -> None:
        if run_command is None:
            from cabal.core.review_engine import run_command as _run

            run_command = _run
        self._state = app_state
        self.commands: dict[str, list[str]] = dict(commands or {})
        self._run_command = run_command
        self._stopped = False
        self._deliver_queued = False
        self._lock = asyncio.Lock()
        self._pending: set[asyncio.Task[Any]] = set()

    @property
    def _sessionmaker(self) -> async_sessionmaker[AsyncSession]:
        sessionmaker: async_sessionmaker[AsyncSession] = self._state.sessionmaker
        return sessionmaker

    async def _release(self, task_id: str) -> None:
        keeper = getattr(self._state, "work_keeper", None)
        if keeper is not None:
            await keeper.release(task_id)

    # -- lifecycle

    async def start(self) -> None:
        """Take settles again, and deliver what the startup sweep made due."""
        self._stopped = False
        self.deliver_soon()

    async def stop(self) -> None:
        """Take no more settles, and wait for those under way. A settle
        announced after this is found by the next startup sweep."""
        self._stopped = True
        await self.idle()

    async def idle(self) -> None:
        """Wait for every settle and delivery pass started here to finish,
        including any one of them starts. The finished ones are dropped here,
        not left to their done-callbacks: awaiting jobs that are all done
        doesn't yield to the loop, so those callbacks wouldn't run and this
        would spin."""
        while self._pending:
            jobs = list(self._pending)
            await asyncio.gather(*jobs, return_exceptions=True)
            self._pending.difference_update(jobs)

    def _spawn(self, job: Awaitable[Any], name: str) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:  # pragma: no cover - always called on the loop
            return
        task = loop.create_task(job, name=name)  # type: ignore[arg-type]
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    def settle_soon(self, task_id: str) -> None:
        """`settle(task_id)` then a delivery pass, from sync code (a
        Bookkeeper `on_end` listener)."""
        if self._stopped:
            return
        self._spawn(self._settle_then_deliver(task_id), f"push-settle:{task_id}")

    def deliver_soon(self, *_: Any) -> None:
        """A delivery pass, from sync code (a `RunningTasks.on_remove`
        listener: a subscriber may have just come free; a
        `DetachedTasks.on_finished` listener: a slot is free). Passes asked
        for before one starts are run as one."""
        if self._stopped or self._deliver_queued:
            return
        self._deliver_queued = True
        self._spawn(self._deliver_pass(), "push-deliver")

    async def _deliver_pass(self) -> None:
        self._deliver_queued = False
        try:
            await self.deliver_due()
        except Exception as exc:  # noqa: BLE001 -- the next pass or the sweep tries again
            log.warning("push.deliver_pass_failed", error=repr(exc))

    async def _settle_then_deliver(self, task_id: str) -> None:
        """Also a delivery pass when nothing became due: the run that just
        ended may have been what kept a queued notice's subscriber busy."""
        try:
            woke: list[str] = []
            await settle(self._sessionmaker, task_id, woke=woke, release=self._release)
            self._wake_scheduler(woke)
            await self.deliver_due()
        except Exception as exc:  # noqa: BLE001 -- the next startup sweep settles it
            log.warning("push.settle_failed", task_id=task_id, error=repr(exc))

    async def settled(self, task_id: str) -> int:
        """Settle `task_id` and deliver what became due."""
        woke: list[str] = []
        due = await settle(self._sessionmaker, task_id, woke=woke, release=self._release)
        self._wake_scheduler(woke)
        if due:
            await self.deliver_due()
        return due

    def _wake_scheduler(self, woke: list[str]) -> None:
        """A wait fired (cabal issue 483): its follow-up is due now, so the
        Scheduler looks without waiting for its next poll."""
        scheduler = getattr(self._state, "scheduler", None)
        if woke and scheduler is not None:
            scheduler.poke()

    # -- passes

    async def sweep(self) -> int:
        """At startup: every notice that failed in the last process is due
        again, every pending wait is looked at again (cabal issue 483), and
        every pending subscription whose task settled while no one was looking
        is settled. Returns how many notices are due."""
        from cabal.core import waits

        async with open_session(self._sessionmaker) as session:
            await session.execute(
                update(TaskSubscription)
                .where(TaskSubscription.state == FAILED)
                .values(state=DUE, updated_at=datetime.now(UTC))
            )
        # Before the subscriptions: a wait a settle fires records it, so the
        # notices its follow-up already gives are suppressed.
        self._wake_scheduler(await waits.sweep(self._sessionmaker))
        await self._settle_pending()
        async with open_session(self._sessionmaker) as session:
            due = (
                await session.execute(select(TaskSubscription.id).where(TaskSubscription.state == DUE))
            ).all()
        if due:
            log.info("push.sweep", due=len(due))
        return len(due)

    async def _settle_pending(self) -> None:
        """Settle each task that has a pending subscription and has settled:
        for the startup sweep, which finds what the last process didn't."""
        async with open_session(self._sessionmaker) as session:
            task_ids = (
                await session.execute(
                    select(TaskSubscription.task_id)
                    .join(Conversation, Conversation.task_id == TaskSubscription.task_id)
                    .where(TaskSubscription.state == PENDING, Conversation.state.in_(SETTLE_STATES))
                    .distinct()
                )
            ).scalars().all()
        woke: list[str] = []
        for task_id in task_ids:
            await settle(self._sessionmaker, task_id, woke=woke, release=self._release)
        self._wake_scheduler(woke)

    async def deliver_due(self) -> int:
        """Send every due notice that can go now. Returns how many were accepted."""
        async with self._lock:
            async with open_session(self._sessionmaker) as session:
                due = list(
                    (
                        await session.execute(
                            select(TaskSubscription)
                            .where(TaskSubscription.state == DUE)
                            .order_by(TaskSubscription.updated_at, TaskSubscription.id)
                        )
                    ).scalars()
                )
                session.expunge_all()
            accepted = 0
            for sub in due:
                try:
                    if sub.kind == "command":
                        done = await self._deliver_command(sub)
                    else:
                        done = await self._deliver_agent(sub)
                except Exception as exc:  # noqa: BLE001 -- one notice must not stop the rest
                    log.warning("push.deliver_failed", subscription=sub.id, error=repr(exc))
                    await self._failed(sub, repr(exc))
                    continue
                accepted += int(done)
            return accepted

    # -- one notice

    async def _deliver_agent(self, sub: TaskSubscription) -> bool:
        from cabal.core.broker.bookkeeping import Staged
        from cabal.core.broker.router import DispatchError, DrainingError, TaskAlreadyRunning
        from cabal.core.routes._dispatch_auth import DispatchRefusal, scheduled_dispatch_token

        router = self._state.dispatch_router
        detached = self._state.detached
        if sub.target in router.running.busy_agents():
            # Never into a running turn: the notice waits until the subscriber is free.
            log.debug("push.subscriber_busy", subscription=sub.id, subscriber=sub.target)
            return False
        nid = notice_id(sub.id, sub.settle_key or "")
        async with open_session(self._sessionmaker) as session:
            if await session.get(Conversation, nid) is not None:
                # An earlier send got through and the process stopped before
                # recording it: the subscriber already has this notice.
                await self._accepted(session, sub, nid, duplicate=True)
                return True
            row = await session.get(Conversation, sub.task_id)
            task = notice_task(sub, row)
            # Issue 533: the notice joins the tree of the task it reports on,
            # under that task's parent, so a run's later wakes stay in the run.
            parent = row.parent_task_id if row is not None else None
        token = await scheduled_dispatch_token(self._state, sub.target, sub.claims_json or {})
        if isinstance(token, DispatchRefusal):
            await self._refused(sub, token.message)
            return False
        if not detached.try_reserve():
            return False  # the detached cap: the next run to end frees a slot
        bookkeeper = getattr(self._state, "bookkeeper", None) if parent is not None else None
        if bookkeeper is not None:
            bookkeeper.stage(task.id, Staged(parent_task_id=parent))
        try:
            started, run = await router.start_detached(
                target_agent=sub.target, target_generation=None, task=task, caller_jwt=token
            )
        except (TaskAlreadyRunning, IntegrityError):
            detached.release()
            async with open_session(self._sessionmaker) as session:
                await self._accepted(session, sub, nid, duplicate=True)
            return True
        except DrainingError:
            detached.release()
            return False
        except DispatchError as exc:
            detached.release()
            await self._failed(sub, str(exc))
            return False
        except BaseException:
            detached.release()
            raise
        finally:
            if bookkeeper is not None:
                bookkeeper.unstage(task.id)
        detached.spawn(started.id, run)
        async with open_session(self._sessionmaker) as session:
            await self._accepted(session, sub, nid)
        return True

    async def _deliver_command(self, sub: TaskSubscription) -> bool:
        from cabal.core.auth.revocations import refusal

        why = refusal(getattr(self._state, "revocations", None), sub.claims_json or {})
        if why is not None:
            await self._refused(sub, why)
            return False
        argv = self.commands.get(sub.target)
        if not argv:
            await self._failed(sub, f"no command {sub.target!r} in [notify.commands]")
            return False
        filled = fill(argv, task_id=sub.task_id, state=sub.settled_state or "", subscriber=sub.subscriber)
        try:
            rc, _out, err = await self._run_command(filled, limit_s=COMMAND_LIMIT_S)
        except OSError as exc:
            await self._failed(sub, f"could not run {sub.target!r}: {exc}")
            return False
        if rc != 0:
            await self._failed(sub, f"{sub.target!r} exited {rc}: {err.strip()[-300:]}")
            return False
        async with open_session(self._sessionmaker) as session:
            await self._accepted(session, sub, None)
        return True

    # -- outcomes

    async def _accepted(
        self, session: AsyncSession, sub: TaskSubscription, nid: str | None, *, duplicate: bool = False
    ) -> None:
        """Record the notice as delivered: the row goes once the task has
        ended, and waits for the next settle after `input-required`."""
        guard = (
            TaskSubscription.id == sub.id,
            TaskSubscription.settle_key == sub.settle_key,
            TaskSubscription.state.in_((DUE, FAILED)),
        )
        if sub.settled_state in TERMINAL_STATES:
            await session.execute(delete(TaskSubscription).where(*guard))
        else:
            await session.execute(
                update(TaskSubscription)
                .where(*guard)
                .values(
                    state=PENDING, delivered_key=sub.settle_key, attempts=sub.attempts + 1,
                    last_error=None, updated_at=datetime.now(UTC),
                )
            )
        session.add(
            Event(
                task_id=sub.task_id,
                event_type="push_notice_delivered",
                payload_json={
                    "subscription": sub.id, "kind": sub.kind, "target": sub.target,
                    "state": sub.settled_state, "notice_task": nid, "duplicate": duplicate,
                },
            )
        )
        log.info(
            "push.delivered", subscription=sub.id, task_id=sub.task_id, kind=sub.kind,
            target=sub.target, state=sub.settled_state, notice_task=nid, duplicate=duplicate,
        )

    async def _refused(self, sub: TaskSubscription, why: str) -> None:
        """The dispatcher may no longer be told (revoked, expired, no longer
        allowed): no notice, and the subscription is dropped."""
        async with open_session(self._sessionmaker) as session:
            await session.execute(delete(TaskSubscription).where(TaskSubscription.id == sub.id))
            session.add(
                Event(
                    task_id=sub.task_id,
                    event_type="push_notice_refused",
                    payload_json={"subscription": sub.id, "target": sub.target, "reason": why[:300]},
                )
            )
        log.warning("push.refused", subscription=sub.id, task_id=sub.task_id, reason=why)

    async def _failed(self, sub: TaskSubscription, why: str) -> None:
        """Not delivered, and trying again now wouldn't help: the startup
        sweep makes it due again."""
        async with open_session(self._sessionmaker) as session:
            await session.execute(
                update(TaskSubscription)
                .where(TaskSubscription.id == sub.id, TaskSubscription.state == DUE)
                .values(
                    state=FAILED, attempts=sub.attempts + 1, last_error=why[:1000],
                    updated_at=datetime.now(UTC),
                )
            )
        log.warning("push.failed", subscription=sub.id, task_id=sub.task_id, error=why)
