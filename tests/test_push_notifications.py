"""Push notifications as stored subscriptions (cabal issue 482).

The app's lifespan doesn't start a Notifier on this branch (see the PR's
hand-off), so each test wires one the way the lifespan would: on
`app.state.notifier`, with its `settle_soon` on the detached registry's
`on_finished`. The loop isn't started; tests call `tick()` and `sweep()`
themselves so each step is deterministic.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import select

from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.app import create_app
from cabal.core.auth.jwt import mint
from cabal.core.auth.keys import load_active_signing_key
from cabal.core.db import open_session
from cabal.core.models import Conversation, Event, TaskSubscription
from cabal.core.running import RunningTask
from cabal.core.subscriptions import Notifier, notice_id, parent_for, settle

COMMAND = ["wake", "{task_id}", "{state}", "{subscriber}"]


class _Gated:
    """A local agent that holds each task until `release`, then ends it in `state`."""

    def __init__(self, app: FastAPI, name: str, state: str = "completed") -> None:
        self.name = name
        self.state = state
        self._abort = app.state.dispatch_router.abort_coordinator
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.seen: list[Task] = []

    async def handle_task(self, task: Task) -> Task:
        self.seen.append(task)
        self.started.set()
        await self._abort.guard(task.id, self.release.wait())
        assert task.status.message is not None
        return Task(
            id=task.id,
            contextId=task.context_id,
            status=TaskStatus(state=self.state, message=Message(role="agent", parts=[TextPart(text="done")])),  # type: ignore[arg-type]
            history=[*task.history, task.status.message],
            metadata=task.metadata,
        )


class _Recorder:
    """The subscriber: records every task it is given and completes it at once."""

    def __init__(self, name: str = "tck") -> None:
        self.name = name
        self.seen: list[Task] = []

    async def handle_task(self, task: Task) -> Task:
        self.seen.append(task)
        return Task(
            id=task.id, contextId=task.context_id,
            status=TaskStatus(state="completed", message=Message(role="agent", parts=[TextPart(text="ok")])),
            metadata=task.metadata,
        )


class _Commands:
    """Stands in for `review_engine.run_command`: records each argv, exits with `rc`."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []
        self.rc = 0

    async def __call__(self, argv: list[str], *, stdin: bytes | None = None, limit_s: float = 0) -> tuple[int, str, str]:
        self.calls.append(list(argv))
        return self.rc, "", "boom" if self.rc else ""


def _wire(app: FastAPI, commands: _Commands) -> Notifier:
    notifier = Notifier(
        app_state=app.state, interval_seconds=3600, commands={"wake": COMMAND}, run_command=commands
    )
    app.state.notifier = notifier
    app.state.detached.on_finished.append(notifier.settle_soon)
    return notifier


@asynccontextmanager
async def _app() -> AsyncIterator[FastAPI]:
    from cabal.agents.tck import TCK_ENV

    os.environ[TCK_ENV] = "1"  # a second local persona, `tck`, to be the subscriber
    db_url = os.environ["CABAL_DB_URL"].replace("sqlite://", "sqlite+aiosqlite://", 1)
    app = create_app(agent="all", config_path="identity.toml", db_url=db_url)
    async with app.router.lifespan_context(app):
        yield app


@pytest_asyncio.fixture
async def papp(monkeypatch) -> AsyncIterator[FastAPI]:
    from cabal.agents.tck import TCK_ENV

    monkeypatch.setenv(TCK_ENV, "1")
    async with _app() as app:
        yield app


@pytest_asyncio.fixture
async def pclient(papp: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=papp), base_url="http://test") as c:
        yield c


@pytest.fixture
def commands() -> _Commands:
    return _Commands()


@pytest.fixture
def notifier(papp: FastAPI, commands: _Commands) -> Notifier:
    return _wire(papp, commands)


async def _token(app: FastAPI, sub: str = "agent:alice") -> str:
    async with open_session(app.state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=app.state.master_key)
    assert stored is not None
    return mint(signing_key=stored, sub=sub, aud="cabal-core", scope=["colleague"], ttl_seconds=3600)


async def _rpc(client: AsyncClient, token: str, method: str, params: Any, *, via: str = "echo") -> Response:
    return await client.post(
        f"/agents/{via}/a2a",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={"A2A-Version": "1.0", "Authorization": f"Bearer {token}"},
    )


def _send_params(
    url: str | None, *, detach: bool = True, text: str = "work", push_token: str | None = None, **push: Any
) -> dict[str, Any]:
    configuration: dict[str, Any] = {"returnImmediately": detach}
    if url is not None:
        configuration["taskPushNotificationConfig"] = {"url": url, **push}
        if push_token is not None:
            configuration["taskPushNotificationConfig"]["token"] = push_token
    return {
        "message": {"messageId": f"m-{text}", "role": "ROLE_USER", "parts": [{"text": text}]},
        "configuration": configuration,
    }


async def _send(client: AsyncClient, token: str, url: str | None, *, via: str = "echo", **kw: Any) -> str:
    body = (await _rpc(client, token, "SendMessage", _send_params(url, **kw), via=via)).json()
    assert "result" in body, body
    return str(body["result"]["task"]["id"])


async def _subs(app: FastAPI, task_id: str | None = None) -> list[TaskSubscription]:
    async with open_session(app.state.sessionmaker) as session:
        query = select(TaskSubscription)
        if task_id is not None:
            query = query.where(TaskSubscription.task_id == task_id)
        return list((await session.execute(query)).scalars())


async def _row(app: FastAPI, task_id: str) -> Conversation | None:
    async with open_session(app.state.sessionmaker) as session:
        return await session.get(Conversation, task_id)


async def _quiet(app: FastAPI, notifier: Notifier) -> None:
    """Every detached run (notices included) has ended and every settle it started is done."""
    for _ in range(500):
        await notifier.idle()
        if len(app.state.detached) == 0 and not notifier._pending:
            return
        await asyncio.sleep(0.01)
    pytest.fail("detached runs never ended")


async def _events(app: FastAPI, event_type: str) -> list[Event]:
    async with open_session(app.state.sessionmaker) as session:
        return list((await session.execute(select(Event).where(Event.event_type == event_type))).scalars())


def _busy(app: FastAPI, agent: str) -> None:
    from datetime import UTC, datetime

    app.state.dispatch_router.running.add(
        RunningTask(task_id=f"busy-{agent}", target_agent=agent, caller_agent=None, started_at=datetime.now(UTC))
    )


# ---- accept vs refuse ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_notif_an_accepted_dispatch_stores_its_subscription(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier
) -> None:
    gated = _Gated(papp, "echo")
    papp.state.dispatch_router.register_local(gated)
    token = await _token(papp)
    task_id = await _send(pclient, token, "cabal:agent/tck", id="cfg-1", push_token="secret-ish", contextId="ctx-sub")

    [sub] = await _subs(papp, task_id)
    assert (sub.kind, sub.target, sub.subscriber, sub.state) == ("agent", "tck", "tck", "pending")
    assert sub.config_id == "cfg-1" and sub.context_id == "ctx-sub"
    assert sub.claims_json["sub"] == "agent:alice" and "token" not in sub.claims_json

    got = (await _rpc(pclient, token, "GetTaskPushNotificationConfig", {"taskId": task_id, "id": "cfg-1"})).json()
    assert got["result"] == {
        "id": "cfg-1", "taskId": task_id, "url": "cabal:agent/tck", "token": "secret-ish", "contextId": "ctx-sub",
    }
    listed = (await _rpc(pclient, token, "ListTaskPushNotificationConfigs", {"taskId": task_id})).json()
    assert [c["id"] for c in listed["result"]["configs"]] == ["cfg-1"]
    gated.release.set()
    await _quiet(papp, notifier)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url, via, code",
    [
        ("https://hooks.example/x", "echo", -32003),  # an outside webhook: not cabal's to call
        ("cabal:command/not-named", "echo", -32602),  # only a command the operator named
        ("cabal:agent/", "echo", -32003),
    ],
)
async def test_push_notif_a_refused_request_stores_no_subscription(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, url: str, via: str, code: int
) -> None:
    token = await _token(papp)
    body = (await _rpc(pclient, token, "SendMessage", _send_params(url), via=via)).json()
    assert body["error"]["code"] == code
    assert await _subs(papp) == []


@pytest.mark.asyncio
async def test_push_notif_a_refused_dispatch_stores_no_subscription(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier
) -> None:
    token = await _token(papp)
    unknown = await _rpc(pclient, token, "SendMessage", _send_params("cabal:agent/tck"), via="ghostly")
    assert unknown.status_code == 404
    bad = await pclient.post(
        "/agents/echo/a2a",
        json={"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": _send_params("cabal:agent/tck")},
        headers={"A2A-Version": "1.0", "Authorization": "Bearer not-a-token"},
    )
    assert bad.status_code == 401
    assert await _subs(papp) == []


@pytest.mark.asyncio
async def test_push_notif_without_a_notifier_is_not_supported(papp: FastAPI, pclient: AsyncClient) -> None:
    token = await _token(papp)
    body = (await _rpc(pclient, token, "SendMessage", _send_params("cabal:agent/tck"))).json()
    assert body["error"]["code"] == -32003
    assert await _subs(papp) == []


@pytest.mark.asyncio
async def test_push_notif_config_methods(papp: FastAPI, pclient: AsyncClient, notifier: Notifier) -> None:
    gated = _Gated(papp, "echo")
    papp.state.dispatch_router.register_local(gated)
    token = await _token(papp)
    task_id = await _send(pclient, token, "cabal:command/wake", id="w")

    created = (await _rpc(pclient, token, "CreateTaskPushNotificationConfig", {"taskId": task_id, "url": "cabal:agent/tck"})).json()
    assert created["error"]["code"] == -32004
    missing = (await _rpc(pclient, token, "GetTaskPushNotificationConfig", {"taskId": task_id, "id": "nope"})).json()
    assert missing["error"]["code"] == -32001
    other = await _token(papp, sub="agent:mallory")
    hidden = (await _rpc(pclient, other, "ListTaskPushNotificationConfigs", {"taskId": task_id})).json()
    assert hidden["error"]["code"] == -32001
    for _ in range(2):  # idempotent (PUSH-DEL-002)
        gone = (await _rpc(pclient, token, "DeleteTaskPushNotificationConfig", {"taskId": task_id, "id": "w"})).json()
        assert gone["result"] == {}
    assert await _subs(papp, task_id) == []
    gated.release.set()
    await _quiet(papp, notifier)


# ---- delivery -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_notif_settle_while_the_subscriber_is_busy_is_queued_not_injected(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier
) -> None:
    gated = _Gated(papp, "echo")
    recorder = _Recorder()
    papp.state.dispatch_router.register_local(gated)
    papp.state.dispatch_router.register_local(recorder)
    token = await _token(papp)
    task_id = await _send(pclient, token, "cabal:agent/tck", contextId="ctx-sub")
    _busy(papp, "tck")

    gated.release.set()
    await _quiet(papp, notifier)
    [sub] = await _subs(papp, task_id)
    assert sub.state == "due" and sub.settled_state == "completed"
    assert recorder.seen == []  # nothing reached the busy subscriber
    await notifier.tick()
    assert recorder.seen == []

    papp.state.dispatch_router.running.remove("busy-tck")
    assert await notifier.tick() == 1
    await _quiet(papp, notifier)
    [notice] = recorder.seen
    # A new task of its own in the subscriber's context, not a turn of the busy one.
    assert notice.id == notice_id(sub.id, sub.settle_key or "") and notice.id != "busy-tck"
    assert notice.context_id == "ctx-sub"
    data = next(p for p in notice.status.message.parts if getattr(p, "kind", "") == "data").data  # type: ignore[union-attr]
    assert data["taskId"] == task_id and data["state"] == "TASK_STATE_COMPLETED"
    assert await _subs(papp, task_id) == []  # removed once accepted


@pytest.mark.asyncio
async def test_push_notif_input_required_is_told_and_the_subscription_stays(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier
) -> None:
    gated = _Gated(papp, "echo", state="input-required")
    recorder = _Recorder()
    papp.state.dispatch_router.register_local(gated)
    papp.state.dispatch_router.register_local(recorder)
    token = await _token(papp)
    task_id = await _send(pclient, token, "cabal:agent/tck")
    gated.release.set()
    await _quiet(papp, notifier)

    assert len(recorder.seen) == 1
    [sub] = await _subs(papp, task_id)
    assert sub.state == "pending" and sub.delivered_key == sub.settle_key
    await notifier.tick()  # the same settle is not told twice
    await _quiet(papp, notifier)
    assert len(recorder.seen) == 1
    assert len(await _events(papp, "push_notice_delivered")) == 1  # not even queued again
    assert [s.state for s in await _subs(papp, task_id)] == ["pending"]

    # The answer, with a subscription of its own, replaces the earlier one.
    answer = {
        "message": {"messageId": "m-a", "taskId": task_id, "role": "ROLE_USER", "parts": [{"text": "go on"}]},
        "configuration": {"taskPushNotificationConfig": {"url": "cabal:agent/tck", "id": "second"}},
    }
    body = (await _rpc(pclient, token, "SendMessage", answer)).json()
    assert "result" in body, body
    [replaced] = await _subs(papp, task_id)
    assert replaced.config_id == "second" and replaced.state == "pending" and replaced.delivered_key is None


@pytest.mark.asyncio
async def test_push_notif_restart_between_settle_and_delivery_sends_once(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, commands: _Commands
) -> None:
    gated = _Gated(papp, "echo")
    papp.state.dispatch_router.register_local(gated)
    token = await _token(papp)
    task_id = await _send(pclient, token, "cabal:agent/tck")
    _busy(papp, "tck")  # so the first process settles it but can't deliver
    gated.release.set()
    await _quiet(papp, notifier)
    assert [s.state for s in await _subs(papp, task_id)] == ["due"]

    async with _app() as restarted:
        recorder = _Recorder()
        restarted.state.dispatch_router.register_local(recorder)
        again = _wire(restarted, commands)
        assert await again.sweep() == 1
        assert await again.tick() == 1
        await _quiet(restarted, again)
        assert await again.sweep() == 0
        await again.tick()
        await _quiet(restarted, again)
        assert [t.status.message.parts[1].data["taskId"] for t in recorder.seen] == [task_id]  # type: ignore[union-attr]
    assert await _subs(papp, task_id) == []


@pytest.mark.asyncio
async def test_push_notif_a_settle_missed_before_a_restart_is_found_by_the_sweep(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, commands: _Commands
) -> None:
    """A task the restart sweep failed (or any path that ended it without
    settling) still has its subscription pending: the startup sweep settles it."""
    gated = _Gated(papp, "echo")
    papp.state.dispatch_router.register_local(gated)
    token = await _token(papp)
    task_id = await _send(pclient, token, "cabal:command/wake")
    async with open_session(papp.state.sessionmaker) as session:
        row = await session.get(Conversation, task_id)
        assert row is not None
        row.state = "failed"  # ended by a writer that doesn't call settle
    async with _app() as restarted:
        again = _wire(restarted, commands)
        assert await again.sweep() == 1
        await again.tick()
    assert commands.calls == [["wake", task_id, "failed", "agent:alice"]]
    gated.release.set()
    await _quiet(papp, notifier)


@pytest.mark.asyncio
async def test_push_notif_a_duplicate_delivery_is_dropped_by_task_id(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier
) -> None:
    gated = _Gated(papp, "echo")
    recorder = _Recorder()
    papp.state.dispatch_router.register_local(gated)
    papp.state.dispatch_router.register_local(recorder)
    token = await _token(papp)
    task_id = await _send(pclient, token, "cabal:agent/tck")
    _busy(papp, "tck")
    gated.release.set()
    await _quiet(papp, notifier)
    [sub] = await _subs(papp, task_id)

    # The same settle noticed again changes nothing.
    assert await settle(papp.state.sessionmaker, task_id) == 0
    papp.state.dispatch_router.running.remove("busy-tck")
    assert await notifier.tick() == 1
    await _quiet(papp, notifier)
    assert len(recorder.seen) == 1

    # A process that sent the notice and stopped before recording it: the
    # subscription is due again for the same settle. The notice's task id is
    # already taken, so it isn't sent twice.
    async with open_session(papp.state.sessionmaker) as session:
        session.add(
            TaskSubscription(
                id=sub.id, config_id=sub.config_id, task_id=task_id, subscriber=sub.subscriber,
                kind=sub.kind, target=sub.target, url=sub.url, claims_json=sub.claims_json,
                state="due", settle_key=sub.settle_key, settled_state=sub.settled_state, attempts=0,
            )
        )
    assert await notifier.tick() == 1
    await _quiet(papp, notifier)
    assert len(recorder.seen) == 1
    assert await _subs(papp, task_id) == []
    delivered = await _events(papp, "push_notice_delivered")
    assert [e.payload_json["duplicate"] for e in delivered] == [False, True]  # type: ignore[index]


@pytest.mark.asyncio
async def test_push_notif_a_revoked_dispatcher_gets_no_notice(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, commands: _Commands
) -> None:
    gated = _Gated(papp, "echo")
    recorder = _Recorder()
    papp.state.dispatch_router.register_local(gated)
    papp.state.dispatch_router.register_local(recorder)
    token = await _token(papp)
    to_agent = await _send(pclient, token, "cabal:agent/tck", text="one")
    to_command = await _send(pclient, token, "cabal:command/wake", text="two")
    async with open_session(papp.state.sessionmaker) as session:
        await papp.state.revocations.revoke(session, "agent:alice", int(time.time()) + 1)

    gated.release.set()
    await _quiet(papp, notifier)
    await notifier.tick()
    await _quiet(papp, notifier)
    assert recorder.seen == [] and commands.calls == []
    assert await _subs(papp) == []
    refused = await _events(papp, "push_notice_refused")
    assert sorted(e.task_id for e in refused) == sorted([to_agent, to_command])  # type: ignore[type-var]


@pytest.mark.asyncio
async def test_push_notif_a_parent_with_an_open_child_is_not_settled(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, commands: _Commands
) -> None:
    parent_agent = _Gated(papp, "echo")
    child_agent = _Gated(papp, "tck")
    papp.state.dispatch_router.register_local(parent_agent)
    papp.state.dispatch_router.register_local(child_agent)
    token = await _token(papp)
    parent = await _send(pclient, token, "cabal:command/wake")
    await asyncio.wait_for(parent_agent.started.wait(), timeout=5)

    # echo, running the parent, dispatches a child from inside it.
    echo_token = await _token(papp, sub="agent:echo")
    child = await _send(pclient, echo_token, None, via="tck")
    child_row = await _row(papp, child)
    assert child_row is not None and child_row.parent_task_id == parent

    parent_agent.release.set()
    for _ in range(200):
        row = await _row(papp, parent)
        if row is not None and row.state == "completed":
            break
        await asyncio.sleep(0.01)
    await notifier.idle()
    await notifier.tick()
    assert commands.calls == []  # the parent's turn ended, but its child is open
    assert [s.state for s in await _subs(papp, parent)] == ["pending"]

    child_agent.release.set()
    await _quiet(papp, notifier)
    assert commands.calls == [["wake", parent, "completed", "agent:alice"]]


def test_push_notif_parent_is_the_callers_one_running_task() -> None:
    from datetime import UTC, datetime

    from cabal.core.running import RunningTasks

    running = RunningTasks()
    now = datetime.now(UTC)
    running.add(RunningTask(task_id="p1", target_agent="wright", caller_agent=None, started_at=now))
    assert parent_for(running, "agent:wright") == "p1"
    assert parent_for(running, "wright") == "p1"
    assert parent_for(running, "agent:other") is None
    assert parent_for(running, "agent:other", "p1") is None  # a declared parent must be the caller's
    running.add(RunningTask(task_id="p2", target_agent="wright", caller_agent=None, started_at=now))
    assert parent_for(running, "agent:wright") is None  # two running: can't tell which
    assert parent_for(running, "agent:wright", "p2") == "p2"


@pytest.mark.asyncio
async def test_push_notif_command_runs_once_per_settle_and_again_after_a_restart_if_it_failed(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, commands: _Commands
) -> None:
    gated = _Gated(papp, "echo")
    papp.state.dispatch_router.register_local(gated)
    token = await _token(papp)

    # Exits 1: recorded failed, and not run again in this process.
    failing = await _send(pclient, token, "cabal:command/wake", text="bad")
    commands.rc = 1
    gated.release.set()
    await _quiet(papp, notifier)
    assert commands.calls == [["wake", failing, "completed", "agent:alice"]]
    [sub] = await _subs(papp, failing)
    assert sub.state == "failed" and "exited 1" in (sub.last_error or "")
    for _ in range(3):
        await notifier.tick()
        await settle(papp.state.sessionmaker, failing)
    assert len(commands.calls) == 1

    # Exits 0: run once per settle, however often the settle is noticed.
    commands.rc = 0
    working = await _send(pclient, token, "cabal:command/wake", text="good")
    await _quiet(papp, notifier)
    for _ in range(3):
        await notifier.tick()
        await settle(papp.state.sessionmaker, working)
    assert commands.calls[1:] == [["wake", working, "completed", "agent:alice"]]
    assert await _subs(papp, working) == []

    # After a restart the failed one runs again, once; exiting 0 ends it.
    async with _app() as restarted:
        again = _wire(restarted, commands)
        assert await again.sweep() == 1
        await again.tick()
        await again.tick()
        assert await again.sweep() == 0
        await again.tick()
    assert commands.calls[2:] == [["wake", failing, "completed", "agent:alice"]]
    assert await _subs(papp) == []
