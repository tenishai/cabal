"""A waiting agent wakes on other tasks' outcomes (cabal issue 483, core/waits.py).

Every app here is the real one, started through its lifespan, so the settle
that reconciles a wait is the push Notifier's (`Bookkeeper.on_end`), the
sweep is its startup sweep, and the Scheduler that starts a follow-up is the
lifespan's, woken by `poke` when a wait fires. A wait is booked by calling
`waits.book` as the 705 reply path does, then `Bookkeeper.on_dispatch_success`
with the stored reply, as the router does next.

The tests under "through the router" drive the whole path instead: a SendMessage
to echo, whose 705 reply `DispatchRouter.dispatch` passes to
`broker/waiting.handle_waiting`, which books the wait.

The waiting agent is `echo`. The tasks it waits on are rows it dispatched
(`caller_agent` `agent:echo`); each is ended through
`Bookkeeper.on_dispatch_success`, the end-state write a real task's run makes.
Which tasks echo may wait on is checked against GetTask itself, asked by echo
on its own path, on an app with a second persona (tck) and `[groups]`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from cabal.config.identity import IdentityConfig
from cabal.core import subscriptions, waits
from cabal.core.a2a.codes import CODE_WAITING
from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.a2a.v1 import TaskPushNotificationConfigV1
from cabal.core.app import create_app
from cabal.core.auth.jwt import mint
from cabal.core.auth.keys import load_active_signing_key
from cabal.core.bulletin import store as bulletin_store
from cabal.core.db import open_session
from cabal.core.models import Conversation, Event, TaskSubscription, TaskWait
from cabal.core.routes.a2a_v1 import _visible

UNTIL = timedelta(hours=1)


class _Echo:
    """Stands in for echo: records each task. It completes it, or, given
    `waiting`, replies 705 with it."""

    name = "echo"

    def __init__(self, waiting: dict[str, Any] | None = None) -> None:
        self.waiting = waiting
        self.seen: list[Task] = []

    async def handle_task(self, task: Task) -> Task:
        self.seen.append(task)
        assert task.status.message is not None
        metadata = dict(task.metadata)
        state = "completed"
        if self.waiting is not None:
            metadata |= {"cabal_reason_code": CODE_WAITING, "cabal_waiting": self.waiting}
            state = "input-required"
        return Task(
            id=task.id,
            contextId=task.context_id,
            status=TaskStatus(state=state, message=Message(role="agent", parts=[TextPart(text="ok")])),  # type: ignore[arg-type]
            history=[*task.history, task.status.message],
            metadata=metadata,
        )


@asynccontextmanager
async def _app() -> AsyncIterator[FastAPI]:
    """An app on the test's database: the fixture's, or a restart of it."""
    db_url = os.environ["CABAL_DB_URL"].replace("sqlite://", "sqlite+aiosqlite://", 1)
    app = create_app(agent="all", config_path="identity.toml", db_url=db_url)
    async with app.router.lifespan_context(app):
        yield app


async def _claims(app: FastAPI) -> dict[str, Any]:
    """alice's claims as the router holds them for a run: from a real token."""
    async with open_session(app.state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=app.state.master_key)
    assert stored is not None
    token = mint(signing_key=stored, sub="agent:alice", aud="cabal-core", scope=["colleague"], ttl_seconds=86400)
    payload = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    return subscriptions.stored_claims(claims)


async def _echo(app: FastAPI) -> Any:
    async with open_session(app.state.sessionmaker) as session:
        row = await bulletin_store.get_active(session, "echo")
    assert row is not None
    return row


async def _task_row(
    app: FastAPI, *, caller: str = "agent:echo", state: str = "working", on: str = "echo", group: str | None = None
) -> str:
    """A task on `on` (echo unless named), as its dispatch's start wrote it."""
    async with open_session(app.state.sessionmaker) as session:
        target = await bulletin_store.get_active(session, on)
    assert target is not None
    task_id = str(uuid.uuid4())
    async with open_session(app.state.sessionmaker) as session:
        session.add(
            Conversation(
                task_id=task_id, target_agent=on, target_generation=target.generation,
                caller_agent=caller, state=state, target_group=group,
            )
        )
    return task_id


async def _end(app: FastAPI, task_id: str, state: str = "completed") -> None:
    """End `task_id` as its run would, and wait for the settle it announces."""
    reply = Task(
        id=task_id,
        status=TaskStatus(state=state, message=Message(role="agent", parts=[TextPart(text=state)])),  # type: ignore[arg-type]
    )
    await app.state.bookkeeper.on_dispatch_success(Task(id=task_id, status=TaskStatus(state="working")), reply)
    await app.state.notifier.idle()


async def _end_quietly(app: FastAPI, task_id: str, state: str = "completed") -> None:
    """End `task_id` with no settle: as when the process stops between the write and the settle."""
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(
            update(Conversation).where(Conversation.task_id == task_id).values(state=state)
        )


async def _book(
    app: FastAPI,
    ids: list[str],
    *,
    event: str = "completed",
    mode: str = "all",
    until: datetime | None = None,
    count: int = 0,
    waiting_id: str | None = None,
) -> tuple[str, str, str]:
    """Book a wait as the 705 reply path does: (waiting task, follow-up, wait)."""
    sm = app.state.sessionmaker
    until = until or datetime.now(UTC) + UNTIL
    waiting_id = waiting_id or await _task_row(app, caller="agent:alice")
    context = str(uuid.uuid4())
    task = Task(id=waiting_id, contextId=context, status=TaskStatus(state="working"), metadata={"cabal_wait_count": count})
    follow = Task(
        id=str(uuid.uuid4()),
        contextId=context,
        status=TaskStatus(state="submitted", message=Message(role="user", parts=[TextPart(text="go on")])),
        metadata={"cabal_continues": waiting_id, "cabal_wait_count": count + 1, "cabal_not_before": until.isoformat()},
    )
    waiting = {"condition": "the build", "until": until.isoformat(), "on_tasks": {"ids": ids, "event": event, "mode": mode}}
    on = waits.parse_on_tasks(waiting)
    assert on is not None
    reply = Task(
        id=waiting_id,
        contextId=context,
        status=TaskStatus(state="completed", message=Message(role="agent", parts=[TextPart(text="waiting")])),
        metadata={"cabal_reason_code": CODE_WAITING, "cabal_waiting": waiting, "cabal_continued_by": follow.id},
    )
    wait_id = await waits.book(
        sm, task=task, response=reply, continuation=follow, target=await _echo(app),
        caller_agent="agent:alice", until=until, claims=await _claims(app), on=on, condition="the build",
        members=app.state.dispatch_router.group_members,
    )
    await app.state.bookkeeper.on_dispatch_success(task, reply)  # what the router does next
    await app.state.notifier.idle()
    return waiting_id, follow.id, wait_id


async def _wait(app: FastAPI, wait_id: str) -> TaskWait:
    async with open_session(app.state.sessionmaker) as session:
        row = await session.get(TaskWait, wait_id)
    assert row is not None
    return row


async def _row(app: FastAPI, task_id: str) -> Conversation:
    async with open_session(app.state.sessionmaker) as session:
        row = await session.get(Conversation, task_id)
    assert row is not None
    return row


async def _count(app: FastAPI, model: Any, *where: Any) -> int:
    async with open_session(app.state.sessionmaker) as session:
        return int((await session.execute(select(func.count()).select_from(model).where(*where))).scalar_one())


async def _fired_events(app: FastAPI) -> list[Event]:
    async with open_session(app.state.sessionmaker) as session:
        return list((await session.execute(select(Event).where(Event.event_type == "task_wait_fired"))).scalars())


async def _until_ended(app: FastAPI, task_id: str) -> Conversation:
    for _ in range(500):
        row = await _row(app, task_id)
        if row.state not in ("submitted", "working", "scheduled"):
            return row
        await asyncio.sleep(0.01)
    pytest.fail(f"{task_id} never ended")


def _due_now(row: Conversation) -> bool:
    assert row.not_before is not None
    when = row.not_before if row.not_before.tzinfo else row.not_before.replace(tzinfo=UTC)
    return when <= datetime.now(UTC)


def _said(task: Task) -> str:
    assert task.status.message is not None
    return " ".join(p.text for p in task.status.message.parts if isinstance(p, TextPart))


# ---- the shape --------------------------------------------------------------------


AT = "2026-12-01T09:00:00+00:00"


@pytest.mark.parametrize(
    ("waiting", "why"),
    [
        ({"condition": "the build", "on_tasks": {"ids": ["t1"]}}, "needs `until`"),
        ({"until": AT, "on_tasks": ["t1"]}, "must be an object"),
        ({"until": AT, "on_tasks": {"ids": []}}, "non-empty list"),
        ({"until": AT, "on_tasks": {"ids": ["t1", 7]}}, "non-empty list"),
        ({"until": AT, "on_tasks": {"ids": [f"t{i}" for i in range(33)]}}, "at most 32"),
        ({"until": AT, "on_tasks": {"ids": ["t1"], "event": "merged"}}, "event must be"),
        ({"until": AT, "on_tasks": {"ids": ["t1"], "mode": "most"}}, "mode must be"),
    ],
)
def test_task_wait_with_no_until_or_a_malformed_on_tasks_is_refused(waiting: dict[str, Any], why: str) -> None:
    with pytest.raises(waits.Refused, match=why.replace("`", ".")):
        waits.parse_on_tasks(waiting)


def test_on_tasks_defaults_and_a_reply_without_it() -> None:
    assert waits.parse_on_tasks({"condition": "the build window", "until": AT}) is None
    parsed = waits.parse_on_tasks({"until": AT, "on_tasks": {"ids": ["a", "b", "a"]}})
    assert parsed == waits.OnTasks(ids=("a", "b"), event="settled", mode="all")


# ---- booking ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_wait_on_a_task_the_agent_cannot_see_is_refused(app: FastAPI) -> None:
    mine = await _task_row(app)
    theirs = await _task_row(app, caller="agent:alice")  # alice's, not echo's
    for ids in ([mine, theirs], [str(uuid.uuid4())]):
        waiting_id = await _task_row(app, caller="agent:alice")
        with pytest.raises(waits.Refused, match="that echo can see"):
            await _book(app, ids, waiting_id=waiting_id)
        # Nothing of the transaction is left: no wait, no follow-up, and the
        # waiting task still running (the 705 path then pauses it).
        assert (await _row(app, waiting_id)).state == "working"
    assert await _count(app, TaskWait) == 0
    assert await _count(app, Conversation, Conversation.state == "scheduled") == 0


# ---- seeing a task, as GetTask does --------------------------------------------------


@pytest_asyncio.fixture
async def papp(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[FastAPI]:
    """The app with a second local persona, tck, and `[groups]`: echo and tck
    are `pair`, tck alone is `solo` (as tests/test_group_dispatch.py builds it)."""
    from cabal.agents.tck import TCK_ENV

    monkeypatch.setenv(TCK_ENV, "1")
    async with _app() as app:
        app.state.identity = IdentityConfig(groups={"pair": ["echo", "tck"], "solo": ["tck"]})
        yield app


@pytest_asyncio.fixture
async def pclient(papp: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=papp), base_url="http://test") as c:
        yield c


async def _get_task_as_echo(app: FastAPI, client: AsyncClient, task_id: str) -> bool:
    """Whether GetTask on echo's path, with echo's own token, shows `task_id`."""
    async with open_session(app.state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=app.state.master_key)
    assert stored is not None
    token = mint(signing_key=stored, sub="agent:echo", aud="echo", scope=["dispatch"], ttl_seconds=3600)
    body = (
        await client.post(
            "/agents/echo/a2a",
            json={"jsonrpc": "2.0", "id": 1, "method": "GetTask", "params": {"id": task_id}},
            headers={"A2A-Version": "1.0", "Authorization": f"Bearer {token}"},
        )
    ).json()
    assert ("result" in body) != ("error" in body), body
    return "result" in body


#: (the awaited row's persona, its group, its caller_agent, whether echo may wait on it)
SEEING = [
    pytest.param("echo", None, "agent:echo", True, id="echo-sent-it-to-echo"),
    pytest.param("tck", None, "agent:echo", False, id="echo-sent-it-to-another-persona"),
    pytest.param("echo", None, "echo", False, id="bare-name-caller"),
    pytest.param("echo", None, "agent:alice", False, id="someone-elses"),
    pytest.param("tck", "pair", "agent:echo", True, id="group-task-on-another-member"),
    pytest.param("tck", "solo", "agent:echo", False, id="group-echo-is-not-in"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("on", "group", "caller", "seen"), SEEING)
async def test_task_wait_sees_what_get_task_shows(
    papp: FastAPI, pclient: AsyncClient, on: str, group: str | None, caller: str, seen: bool
) -> None:
    awaited = await _task_row(papp, on=on, group=group, caller=caller)
    # GetTask, asked by echo on its own path, is the reference.
    assert await _get_task_as_echo(papp, pclient, awaited) is seen
    row = await _row(papp, awaited)
    assert _visible(row, "echo", {"sub": "agent:echo"}, papp.state) is seen
    assert waits.visible_to(row, "echo", papp.state.dispatch_router.group_members) is seen
    if seen:
        await _book(papp, [awaited])
        assert await _count(papp, TaskWait) == 1
    else:
        waiting_id = await _task_row(papp, caller="agent:alice")
        with pytest.raises(waits.Refused, match="that echo can see"):
            await _book(papp, [awaited], waiting_id=waiting_id)
        assert await _count(papp, TaskWait) == 0
        assert (await _row(papp, waiting_id)).state == "working"


@pytest.mark.asyncio
async def test_task_wait_for_a_task_that_already_ended_is_rolled_back(app: FastAPI) -> None:
    mine = await _task_row(app)
    waiting_id = await _task_row(app, caller="agent:alice", state="canceled")
    with pytest.raises(waits.Refused, match="already ended"):
        await _book(app, [mine], waiting_id=waiting_id)
    assert (await _row(app, waiting_id)).state == "canceled"
    assert await _count(app, TaskWait) == 0
    assert await _count(app, Conversation, Conversation.state == "scheduled") == 0


# ---- firing -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_task_wait_all_waits_for_every_task_and_any_for_the_first(app: FastAPI) -> None:
    echo = _Echo()
    app.state.dispatch_router.register_local(echo)
    a, b, c, d = [await _task_row(app) for _ in range(4)]
    _, f_all, w_all = await _book(app, [a, b], mode="all")
    _, f_any, w_any = await _book(app, [c, d], mode="any")
    assert (await _wait(app, w_all)).state == "pending" and (await _wait(app, w_any)).state == "pending"

    await _end(app, a)
    await _end(app, c)
    assert (await _wait(app, w_all)).state == "pending"
    assert not _due_now(await _row(app, f_all))
    fired = await _wait(app, w_any)
    assert fired.state == "fired" and fired.woke_by == "event"
    assert fired.reason == f"task {c} settled as completed. The tasks waited on: {c} completed, {d} working."

    await _end(app, b)
    fired = await _wait(app, w_all)
    assert fired.state == "fired" and fired.woke_by == "event"
    assert fired.reason is not None and fired.reason.startswith(f"every task waited on was completed (the last was {b})")

    # Each fire poked the Scheduler: both follow-ups start without a tick from here.
    assert (await _until_ended(app, f_any)).state == "completed"
    assert (await _until_ended(app, f_all)).state == "completed"
    told = {t.id: _said(t) for t in echo.seen}
    assert f"You woke because task {c} settled as completed" in told[f_any]
    assert "You stopped to wait for: the build" in told[f_all]
    assert len(await _fired_events(app)) == 2


@pytest.mark.asyncio
async def test_task_wait_that_can_no_longer_match_fires_at_once(app: FastAPI) -> None:
    a, b = await _task_row(app), await _task_row(app)
    _, _, w = await _book(app, [a, b], event="completed", mode="all")
    await _end(app, a, "failed")
    fired = await _wait(app, w)
    assert fired.state == "fired"
    assert fired.reason is not None and fired.reason.startswith(f"task {a} ended failed, so not every task")


@pytest.mark.asyncio
async def test_task_wait_on_tasks_already_settled_fires_when_booked(app: FastAPI) -> None:
    a = await _task_row(app)
    await _end(app, a)
    _, f, w = await _book(app, [a])  # the waiting task's own settle looks at it
    assert (await _wait(app, w)).state == "fired"
    assert (await _until_ended(app, f)).state == "completed"


@pytest.mark.asyncio
async def test_task_wait_follows_an_awaited_task_that_continues_itself(app: FastAPI) -> None:
    """An awaited task that waits on a time itself (705 with `until`) reads
    `completed`, but its work goes on in its continuation."""
    a, cont = await _task_row(app), await _task_row(app)
    _, _, w = await _book(app, [a])
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(
            update(Conversation).where(Conversation.task_id == a).values(
                state="completed",
                result_json={"id": a, "status": {"state": "completed"}, "metadata": {"cabal_continued_by": cont}},
            )
        )
    await subscriptions.settle(app.state.sessionmaker, a)
    pending = await _wait(app, w)
    assert pending.state == "pending" and pending.task_ids == [cont]
    await _end(app, cont)
    assert (await _wait(app, w)).state == "fired"


@pytest.mark.asyncio
async def test_task_wait_closes_when_its_follow_up_is_canceled(app: FastAPI) -> None:
    from cabal.core.scheduler import announce_end, cancel_scheduled

    a = await _task_row(app)
    _, f, w = await _book(app, [a])
    assert await cancel_scheduled(app.state.sessionmaker, f, on_end=lambda t: announce_end(app.state, t))
    await app.state.notifier.idle()
    assert (await _wait(app, w)).state == "closed"
    await _end(app, a)
    assert (await _wait(app, w)).state == "closed" and await _fired_events(app) == []


@pytest.mark.asyncio
async def test_task_wait_ceiling_fires_first_whatever_the_tasks_state(app: FastAPI) -> None:
    echo = _Echo()
    app.state.dispatch_router.register_local(echo)
    a = await _task_row(app)
    until = datetime.now(UTC) + UNTIL
    _, f, w = await _book(app, [a], until=until)

    assert await app.state.scheduler.tick(now=until) == 1
    assert (await _until_ended(app, f)).state == "completed"
    fired = await _wait(app, w)
    assert fired.state == "fired" and fired.woke_by == "ceiling"
    assert fired.reason == f"the ceiling ({until.isoformat()}) was reached. The tasks waited on: {a} working."
    [woken] = echo.seen
    assert "You woke because the ceiling" in _said(woken)
    assert woken.metadata["cabal_woke_by"] == {"by": "ceiling", "reason": fired.reason, "wait": w}

    # The awaited task ending later fires nothing more.
    await _end(app, a)
    assert (await _wait(app, w)).woke_by == "ceiling"
    assert len(echo.seen) == 1 and len(await _fired_events(app)) == 1


@pytest.mark.asyncio
async def test_task_wait_pending_across_a_restart_fires_from_the_sweep(app: FastAPI) -> None:
    a = await _task_row(app)
    _, f, w = await _book(app, [a])
    await _end_quietly(app, a)  # the process stops before the settle
    assert (await _wait(app, w)).state == "pending"

    async with _app() as restarted:
        fired = await _wait(restarted, w)
        assert fired.state == "fired" and fired.woke_by == "event"
        assert fired.reason == f"every task waited on was completed. The tasks waited on: {a} completed."
        assert (await _until_ended(restarted, f)).state == "completed"  # started on the sweep's poke
        assert len(await _fired_events(restarted)) == 1


@pytest.mark.asyncio
async def test_task_wait_follow_up_fires_once_when_two_settles_race(app: FastAPI) -> None:
    echo = _Echo()
    app.state.dispatch_router.register_local(echo)
    a, b = await _task_row(app), await _task_row(app)
    _, f, w = await _book(app, [a, b], mode="any")
    await _end_quietly(app, a)
    await _end_quietly(app, b)

    woke_a: list[str] = []
    woke_b: list[str] = []
    await asyncio.gather(
        subscriptions.settle(app.state.sessionmaker, a, woke=woke_a),
        subscriptions.settle(app.state.sessionmaker, b, woke=woke_b),
        waits.sweep(app.state.sessionmaker),
    )
    assert woke_a + woke_b in ([w], [])  # the sweep may have won
    assert len(await _fired_events(app)) == 1
    assert (await _wait(app, w)).state == "fired"

    await app.state.scheduler.tick()
    assert (await _until_ended(app, f)).state == "completed"
    assert await app.state.scheduler.tick() == 0
    assert [t.id for t in echo.seen] == [f]


@pytest.mark.asyncio
async def test_task_wait_follow_up_counts_against_max_wait_continuations(app: FastAPI) -> None:
    cap = app.state.dispatch_router._max_wait_continuations
    a = await _task_row(app)
    _, f, _ = await _book(app, [a], count=cap - 1)
    assert (await _row(app, f)).result_json["metadata"]["cabal_wait_count"] == cap
    # The woken follow-up waits again: it is past the cap, so it pauses for the caller.
    echo = _Echo(waiting={"condition": "the build", "until": (datetime.now(UTC) + UNTIL).isoformat()})
    app.state.dispatch_router.register_local(echo)

    await _end(app, a)
    row = await _until_ended(app, f)
    assert row.state == "input-required"
    assert "cabal.max_wait_continuations" in row.result_json["metadata"]["cabal_reason_message"]
    assert "cabal_continued_by" not in row.result_json["metadata"]


# ---- told once --------------------------------------------------------------------


def _push(kind: str, target: str) -> subscriptions.Requested:
    return subscriptions.Requested(
        kind=kind, target=target, url=f"cabal:{kind}/{target}", config_id=None, token=None, context_id=None
    )


async def _subscribe(app: FastAPI, task_id: str, kind: str, target: str, sub: str) -> str:
    async with open_session(app.state.sessionmaker) as session:
        row = await subscriptions.subscribe(session, task_id=task_id, req=_push(kind, target), claims={"sub": sub})
        return row.id


async def _sub_state(app: FastAPI, sub_id: str) -> str | None:
    async with open_session(app.state.sessionmaker) as session:
        row = await session.get(TaskSubscription, sub_id)
    return row.state if row is not None else None


@pytest.mark.asyncio
async def test_task_wait_push_notice_suppressed_when_the_follow_up_tells_the_dispatcher(app: FastAPI) -> None:
    sm = app.state.sessionmaker
    a, other = await _task_row(app), await _task_row(app)
    waiting_id = await _task_row(app, caller="agent:alice")
    # alice is told when the waiting task settles; the 705 continuation moves that to the follow-up.
    await _subscribe(app, waiting_id, "command", "wake", "agent:alice")
    _, f, w = await _book(app, [a], mode="any", waiting_id=waiting_id)
    [moved] = [s for s in await _subs(app) if s.subscriber == "agent:alice"]
    assert moved.task_id == f

    to_echo = await _subscribe(app, a, "agent", "echo", "agent:echo")      # the follow-up runs on echo
    to_alice = await _subscribe(app, a, "command", "wake", "agent:alice")  # alice holds the follow-up's
    to_bob = await _subscribe(app, a, "command", "wake", "agent:bob")      # the follow-up tells bob nothing
    unawaited = await _subscribe(app, other, "agent", "echo", "agent:echo")

    await _end_quietly(app, a)
    await _end_quietly(app, other)
    assert await subscriptions.settle(sm, a) == 1
    assert await subscriptions.settle(sm, other) == 1

    assert (await _wait(app, w)).state == "fired"
    assert await _sub_state(app, to_echo) is None and await _sub_state(app, to_alice) is None
    assert await _sub_state(app, to_bob) == "due"
    assert await _sub_state(app, unawaited) == "due"
    async with open_session(sm) as session:
        suppressed = (
            await session.execute(select(Event).where(Event.event_type == "push_notice_suppressed"))
        ).scalars().all()
    assert sorted(e.payload_json["subscription"] for e in suppressed) == sorted([to_echo, to_alice])  # type: ignore[index]
    assert {e.payload_json["wait"] for e in suppressed} == {w}  # type: ignore[index]


async def _suppressed(app: FastAPI) -> list[str]:
    async with open_session(app.state.sessionmaker) as session:
        events = (
            await session.execute(select(Event).where(Event.event_type == "push_notice_suppressed"))
        ).scalars().all()
    return sorted(e.payload_json["subscription"] for e in events)  # type: ignore[index]


@pytest.mark.asyncio
async def test_task_wait_pending_does_not_suppress_a_pause_it_does_not_match(app: FastAPI) -> None:
    """event completed, mode all: an awaited task that pauses input-required
    leaves the wait pending, so its dispatcher must be told now, not at the
    ceiling (Prudence's trace on PR #506)."""
    sm = app.state.sessionmaker
    a = await _task_row(app)
    _, _, w = await _book(app, [a], event="completed", mode="all")
    to_echo = await _subscribe(app, a, "agent", "echo", "agent:echo")      # the follow-up runs on echo
    to_alice = await _subscribe(app, a, "command", "wake", "agent:alice")  # alice holds the follow-up's

    await _end_quietly(app, a, "input-required")
    assert await subscriptions.settle(sm, a) == 2

    wait = await _wait(app, w)
    assert wait.state == "pending"
    assert a in (wait.seen_json or {})  # still in view for the follow-up's listing
    assert await _sub_state(app, to_echo) == "due" and await _sub_state(app, to_alice) == "due"
    assert await _suppressed(app) == []


@pytest.mark.asyncio
async def test_task_wait_settled_all_tells_a_pause_while_another_task_runs(app: FastAPI) -> None:
    """event settled, mode all: a pause seen while another awaited task is
    still running is told as usual; the settle that fires the wait is
    suppressed, as the follow-up tells it."""
    sm = app.state.sessionmaker
    a, b = await _task_row(app), await _task_row(app)
    _, _, w = await _book(app, [a, b], event="settled", mode="all")
    a_echo = await _subscribe(app, a, "agent", "echo", "agent:echo")
    b_echo = await _subscribe(app, b, "agent", "echo", "agent:echo")

    await _end_quietly(app, a, "input-required")
    assert await subscriptions.settle(sm, a) == 1
    assert (await _wait(app, w)).state == "pending"
    assert await _sub_state(app, a_echo) == "due"

    await _end_quietly(app, b)
    assert await subscriptions.settle(sm, b) == 0
    assert (await _wait(app, w)).state == "fired"
    assert await _sub_state(app, b_echo) is None
    assert await _suppressed(app) == [b_echo]


@pytest.mark.asyncio
async def test_task_wait_settle_after_the_ceiling_is_told_as_usual(app: FastAPI) -> None:
    app.state.dispatch_router.register_local(_Echo())
    a = await _task_row(app)
    until = datetime.now(UTC) + UNTIL
    _, f, w = await _book(app, [a], until=until)
    assert await app.state.scheduler.tick(now=until) == 1
    await _until_ended(app, f)
    to_echo = await _subscribe(app, a, "agent", "echo", "agent:echo")

    await _end_quietly(app, a)
    assert await subscriptions.settle(app.state.sessionmaker, a) == 1
    assert await _sub_state(app, to_echo) == "due"  # the follow-up already ran without this outcome


async def _subs(app: FastAPI) -> list[TaskSubscription]:
    async with open_session(app.state.sessionmaker) as session:
        return list((await session.execute(select(TaskSubscription))).scalars())


# ---- the push target --------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_subscription_to_an_unknown_agent_is_refused(app: FastAPI) -> None:
    sm = app.state.sessionmaker
    commands = {"wake": ["wake", "{task_id}"]}

    def cfg(url: str) -> TaskPushNotificationConfigV1:
        return TaskPushNotificationConfigV1.model_validate({"url": url})

    with pytest.raises(subscriptions.Invalid, match="no agent 'ghost' is registered"):
        await subscriptions.requested_checked(cfg("cabal:agent/ghost"), commands=commands, sessionmaker=sm)
    with pytest.raises(subscriptions.Invalid, match="no command 'shout'"):
        await subscriptions.requested_checked(cfg("cabal:command/shout"), commands=commands, sessionmaker=sm)
    agent = await subscriptions.requested_checked(cfg("cabal:agent/echo"), commands=commands, sessionmaker=sm)
    command = await subscriptions.requested_checked(cfg("cabal:command/wake"), commands=commands, sessionmaker=sm)
    assert (agent.kind, agent.target) == ("agent", "echo")
    assert (command.kind, command.target) == ("command", "wake")


# ---- through the router -------------------------------------------------------------


class _WaitsOnce:
    """Stands in for echo: its first reply is 705 with `waiting`, every later one completes."""

    name = "echo"

    def __init__(self, waiting: dict[str, Any]) -> None:
        self.waiting = waiting
        self.seen: list[Task] = []

    async def handle_task(self, task: Task) -> Task:
        self.seen.append(task)
        assert task.status.message is not None
        metadata = dict(task.metadata)
        state = "completed"
        if len(self.seen) == 1:
            metadata |= {"cabal_reason_code": CODE_WAITING, "cabal_waiting": self.waiting}
            state = "input-required"
        return Task(
            id=task.id,
            contextId=task.context_id,
            status=TaskStatus(state=state, message=Message(role="agent", parts=[TextPart(text="ok")])),  # type: ignore[arg-type]
            history=[*task.history, task.status.message],
            metadata=metadata,
        )


async def _send_as_alice(app: FastAPI, client: AsyncClient) -> str:
    """A detached SendMessage to echo from alice; the task's id."""
    async with open_session(app.state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=app.state.master_key)
    assert stored is not None
    token = mint(signing_key=stored, sub="agent:alice", aud="cabal-core", scope=["colleague"], ttl_seconds=86400)
    params = {
        "message": {"messageId": "m-1", "role": "ROLE_USER", "parts": [{"text": "port it"}]},
        "configuration": {"returnImmediately": True},
    }
    body = (
        await client.post(
            "/agents/echo/a2a",
            json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": params},
            headers={"A2A-Version": "1.0", "Authorization": f"Bearer {token}"},
        )
    ).json()
    assert "result" in body, body
    return str(body["result"]["task"]["id"])


@pytest.mark.asyncio
async def test_on_tasks_reply_books_a_wait_and_wakes_on_the_outcome(app: FastAPI, client: AsyncClient) -> None:
    a = await _task_row(app)
    until = datetime.now(UTC) + UNTIL
    echo = _WaitsOnce({"condition": "the build", "until": until.isoformat(), "on_tasks": {"ids": [a], "event": "completed"}})
    app.state.dispatch_router.register_local(echo)

    waiting_id = await _send_as_alice(app, client)
    row = await _until_ended(app, waiting_id)
    assert row.state == "completed"
    follow_id = row.result_json["metadata"]["cabal_continued_by"]
    [wait] = await _waits(app)
    assert wait.state == "pending" and wait.task_ids == [a]
    follow = await _row(app, follow_id)
    assert follow.state == "scheduled" and not _due_now(follow)  # at the ceiling until the outcome

    await _end(app, a)
    fired = await _wait(app, wait.id)
    assert fired.state == "fired" and fired.woke_by == "event"
    assert (await _until_ended(app, follow_id)).state == "completed"  # woken by the poke, no tick
    assert [t.id for t in echo.seen] == [waiting_id, follow_id]
    told = _said(echo.seen[1])
    assert "You woke because every task waited on was completed" in told and f"{a} completed" in told


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("on_tasks", "until", "why"),
    [
        ({"ids": ["SEEN"]}, False, "needs `until`"),
        ({"ids": ["UNSEEN"]}, True, "that echo can see"),
        ({"ids": ["SEEN"], "mode": "most"}, True, "mode must be"),
    ],
)
async def test_on_tasks_reply_refused_pauses_the_task(
    app: FastAPI, client: AsyncClient, on_tasks: dict[str, Any], until: bool, why: str
) -> None:
    seen, unseen = await _task_row(app), await _task_row(app, caller="agent:alice")
    ids = [{"SEEN": seen, "UNSEEN": unseen}[i] for i in on_tasks["ids"]]
    waiting: dict[str, Any] = {"condition": "the build", "on_tasks": {**on_tasks, "ids": ids}}
    if until:
        waiting["until"] = (datetime.now(UTC) + UNTIL).isoformat()
    app.state.dispatch_router.register_local(_WaitsOnce(waiting))

    waiting_id = await _send_as_alice(app, client)
    row = await _until_ended(app, waiting_id)
    assert row.state == "input-required"
    meta = row.result_json["metadata"]
    assert meta["cabal_reason_code"] == CODE_WAITING and "cabal_continued_by" not in meta
    assert meta["cabal_reason_message"].startswith("cabal can't book this wait: ")
    assert why in meta["cabal_reason_message"]
    assert await _waits(app) == []
    assert await _count(app, Conversation, Conversation.state == "scheduled") == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("on", "group", "booked"),
    [
        pytest.param("tck", "pair", True, id="group-task-on-another-member"),
        pytest.param("tck", None, False, id="sent-to-another-persona"),
    ],
)
async def test_on_tasks_reply_sees_tasks_as_get_task_does(
    papp: FastAPI, pclient: AsyncClient, on: str, group: str | None, booked: bool
) -> None:
    """The 705 path reads `[groups]` through the router (`group_members`), live."""
    awaited = await _task_row(papp, on=on, group=group)
    until = (datetime.now(UTC) + UNTIL).isoformat()
    papp.state.dispatch_router.register_local(
        _WaitsOnce({"condition": "the build", "until": until, "on_tasks": {"ids": [awaited]}})
    )

    waiting_id = await _send_as_alice(papp, pclient)
    row = await _until_ended(papp, waiting_id)
    meta = row.result_json["metadata"]
    if booked:
        assert row.state == "completed" and "cabal_continued_by" in meta
        [wait] = await _waits(papp)
        assert wait.task_ids == [awaited]
    else:
        assert row.state == "input-required"
        assert "that echo can see" in meta["cabal_reason_message"]
        assert await _waits(papp) == []


async def _waits(app: FastAPI) -> list[TaskWait]:
    async with open_session(app.state.sessionmaker) as session:
        return list((await session.execute(select(TaskWait))).scalars())
