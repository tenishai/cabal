"""Push notifications as stored subscriptions (cabal issue 482).

Every app here is the real one, started through its lifespan, so the
Notifier is the one the lifespan builds: settled by the Bookkeeper's
`on_end`, given a delivery pass whenever a task leaves the running list or a
detached run ends, and swept at startup. There is no poll. An `identity.toml` in the test's directory
names the `wake` command, and `review_engine.run_command` is replaced by a
recorder so no process is started.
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


IDENTITY = """\
[cabal]
operator_id = "test-operator"

[notify.commands]
wake = ["wake", "{task_id}", "{state}", "{subscriber}"]
"""


@asynccontextmanager
async def _app() -> AsyncIterator[FastAPI]:
    from cabal.agents.tck import TCK_ENV

    os.environ[TCK_ENV] = "1"  # a second local persona, `tck`, to be the subscriber
    db_url = os.environ["CABAL_DB_URL"].replace("sqlite://", "sqlite+aiosqlite://", 1)
    app = create_app(agent="all", config_path="identity.toml", db_url=db_url)
    async with app.router.lifespan_context(app):
        yield app


@pytest.fixture
def commands(monkeypatch, tmp_path) -> _Commands:
    """The command runner every app in the test uses, and the config naming `wake`."""
    import cabal.core.review_engine as review_engine

    recorder = _Commands()
    monkeypatch.setattr(review_engine, "run_command", recorder)
    (tmp_path / "identity.toml").write_text(IDENTITY)
    return recorder


@pytest_asyncio.fixture
async def papp(monkeypatch, commands: _Commands) -> AsyncIterator[FastAPI]:
    from cabal.agents.tck import TCK_ENV

    monkeypatch.setenv(TCK_ENV, "1")
    async with _app() as app:
        yield app


@pytest_asyncio.fixture
async def pclient(papp: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=papp), base_url="http://test") as c:
        yield c


@pytest.fixture
def notifier(papp: FastAPI) -> Notifier:
    """The lifespan's own."""
    notifier: Notifier = papp.state.notifier
    assert notifier.commands == {"wake": COMMAND}
    return notifier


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


class _Failing:
    """A local agent whose persona call raises: the dispatch ends `failed`."""

    def __init__(self, name: str = "echo") -> None:
        self.name = name

    async def handle_task(self, task: Task) -> Task:
        raise RuntimeError("the persona fell over")


async def _until(check: Any, what: str) -> None:
    for _ in range(500):
        if await check():
            return
        await asyncio.sleep(0.01)
    pytest.fail(f"never: {what}")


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
    assert papp.state.bookkeeper._staged == {}

    got = (await _rpc(pclient, token, "GetTaskPushNotificationConfig", {"taskId": task_id, "id": "cfg-1"})).json()
    assert got["result"] == {
        "id": "cfg-1", "taskId": task_id, "url": "cabal:agent/tck", "token": "secret-ish", "contextId": "ctx-sub",
    }
    listed = (await _rpc(pclient, token, "ListTaskPushNotificationConfigs", {"taskId": task_id})).json()
    assert [c["id"] for c in listed["result"]["configs"]] == ["cfg-1"]
    gated.release.set()
    await _quiet(papp, notifier)


@pytest.mark.asyncio
async def test_push_notif_the_subscription_is_written_in_the_rows_transaction(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, monkeypatch
) -> None:
    """A subscription that can't be written takes the task's row with it."""
    from cabal.core import subscriptions

    async def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("the subscription write failed")

    monkeypatch.setattr(subscriptions, "subscribe", broken)
    token = await _token(papp)
    with pytest.raises(RuntimeError, match="subscription write failed"):
        await _rpc(pclient, token, "SendMessage", _send_params("cabal:agent/tck"))
    async with open_session(papp.state.sessionmaker) as session:
        assert (await session.execute(select(Conversation))).scalars().all() == []
    assert await _subs(papp) == []
    assert papp.state.bookkeeper._staged == {}
    assert len(papp.state.detached) == 0 and papp.state.detached.try_reserve()  # the slot came back


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url, via, code",
    [
        ("https://hooks.example/x", "echo", -32003),  # an outside webhook: not cabal's to call
        ("cabal:command/not-named", "echo", -32602),  # only a command the operator named
        ("cabal:agent/ghost", "echo", -32602),  # only an agent that is registered (issue 483)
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
    assert papp.state.bookkeeper._staged == {}  # nothing left staged for a later dispatch


@pytest.mark.asyncio
async def test_push_notif_without_a_notifier_is_not_supported(papp: FastAPI, pclient: AsyncClient) -> None:
    papp.state.notifier = None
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


@pytest.mark.asyncio
async def test_push_notif_create_subscribes_to_a_task_that_has_not_settled(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, commands: _Commands
) -> None:
    gated = _Gated(papp, "echo")
    papp.state.dispatch_router.register_local(gated)
    token = await _token(papp)
    task_id = await _send(pclient, token, None)

    # The kit's own form: snake_case task_id, the config's fields beside it.
    created = (
        await _rpc(pclient, token, "CreateTaskPushNotificationConfig", {"task_id": task_id, "id": "c1", "url": "cabal:command/wake"})
    ).json()
    assert created["result"] == {"id": "c1", "taskId": task_id, "url": "cabal:command/wake"}
    got = (await _rpc(pclient, token, "GetTaskPushNotificationConfig", {"taskId": task_id, "id": "c1"})).json()
    assert got["result"]["url"] == "cabal:command/wake"
    # Only for whoever may see the task, and only to cabal's own targets.
    other = await _token(papp, sub="agent:mallory")
    hidden = (await _rpc(pclient, other, "CreateTaskPushNotificationConfig", {"taskId": task_id, "url": "cabal:command/wake"})).json()
    assert hidden["error"]["code"] == -32001
    webhook = (await _rpc(pclient, token, "CreateTaskPushNotificationConfig", {"taskId": task_id, "url": "https://hooks.example/x"})).json()
    assert webhook["error"]["code"] == -32003
    no_task = (await _rpc(pclient, token, "CreateTaskPushNotificationConfig", {"url": "cabal:command/wake"})).json()
    assert no_task["error"]["code"] == -32602
    ghost = (await _rpc(pclient, token, "CreateTaskPushNotificationConfig", {"taskId": task_id, "url": "cabal:agent/ghost"})).json()
    assert ghost["error"]["code"] == -32602 and "no agent 'ghost' is registered" in ghost["error"]["message"]
    assert [s.config_id for s in await _subs(papp, task_id)] == ["c1"]

    gated.release.set()
    await _quiet(papp, notifier)
    assert commands.calls == [["wake", task_id, "completed", "agent:alice"]]

    # Settled: nothing left to tell, as for any change to an ended task.
    late = (await _rpc(pclient, token, "CreateTaskPushNotificationConfig", {"taskId": task_id, "url": "https://hooks.example/x"})).json()
    assert late["error"]["code"] == -32004
    assert await _subs(papp, task_id) == []


# ---- delivery -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_push_notif_the_app_delivers_a_notice_end_to_end(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier
) -> None:
    """Nothing driven by hand: the real echo and tck personas, the lifespan's notifier."""
    token = await _token(papp)
    task_id = await _send(pclient, token, "cabal:agent/tck", contextId="ctx-e2e")

    async def told() -> bool:
        return len(await _events(papp, "push_notice_delivered")) == 1

    await _until(told, "the notice was delivered")
    await _quiet(papp, notifier)
    [event] = await _events(papp, "push_notice_delivered")
    assert event.task_id == task_id and event.payload_json["state"] == "completed"  # type: ignore[index]
    notice = await _row(papp, event.payload_json["notice_task"])  # type: ignore[index]
    assert notice is not None and notice.target_agent == "tck" and notice.state == "completed"
    assert (notice.result_json or {}).get("contextId") == "ctx-e2e"
    assert await _subs(papp) == []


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
    assert await notifier.deliver_due() == 0
    assert recorder.seen == []

    # The subscriber's run leaves the running list: that alone delivers it.
    papp.state.dispatch_router.running.remove("busy-tck")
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
    await settle(papp.state.sessionmaker, task_id)  # the same settle is not told twice
    await notifier.deliver_due()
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
async def test_push_notif_a_failed_dispatch_settles(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, commands: _Commands
) -> None:
    """on_dispatch_failure announces the end, detached and sync alike."""
    papp.state.dispatch_router.register_local(_Failing())
    token = await _token(papp)
    detached = await _send(pclient, token, "cabal:command/wake", text="one")
    await _quiet(papp, notifier)
    assert commands.calls == [["wake", detached, "failed", "agent:alice"]]

    # The sync door lets the persona's exception through; the row is failed all the same.
    with pytest.raises(RuntimeError, match="fell over"):
        await _rpc(pclient, token, "SendMessage", _send_params("cabal:command/wake", detach=False, text="two"))
    await _quiet(papp, notifier)
    async with open_session(papp.state.sessionmaker) as session:
        rows = {r.task_id: r.state for r in (await session.execute(select(Conversation))).scalars()}
    [sync] = [t for t in rows if t != detached]
    assert rows == {detached: "failed", sync: "failed"}
    assert commands.calls[1:] == [["wake", sync, "failed", "agent:alice"]]


@pytest.mark.asyncio
async def test_push_notif_the_schedulers_ends_settle(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, commands: _Commands
) -> None:
    """A scheduled task canceled before it starts, and one that can't start."""
    from datetime import UTC, datetime, timedelta

    later = (datetime.now(UTC) + timedelta(minutes=10)).isoformat()
    token = await _token(papp)
    params = _send_params("cabal:command/wake", text="canceled")
    params["metadata"] = {"cabal_not_before": later}
    canceled = (await _rpc(pclient, token, "SendMessage", params)).json()["result"]["task"]["id"]
    params = _send_params("cabal:command/wake", text="unstartable")
    params["metadata"] = {"cabal_not_before": later}
    unstartable = (await _rpc(pclient, token, "SendMessage", params)).json()["result"]["task"]["id"]
    assert [s.state for s in await _subs(papp)] == ["pending", "pending"]

    body = (await _rpc(pclient, token, "CancelTask", {"id": canceled})).json()
    assert body["result"]["status"]["state"] == "TASK_STATE_CANCELED"
    await _quiet(papp, notifier)
    assert commands.calls == [["wake", canceled, "canceled", "agent:alice"]]

    async with open_session(papp.state.sessionmaker) as session:
        row = await session.get(Conversation, unstartable)
        assert row is not None
        row.target_group = "no-such-group"  # so the start fails its checks
    await papp.state.scheduler.tick(now=datetime.now(UTC) + timedelta(hours=1))
    await _quiet(papp, notifier)
    assert commands.calls[1:] == [["wake", unstartable, "failed", "agent:alice"]]


@pytest.mark.asyncio
async def test_push_notif_canceling_a_paused_task_settles_it(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, commands: _Commands
) -> None:
    gated = _Gated(papp, "echo", state="input-required")
    papp.state.dispatch_router.register_local(gated)
    token = await _token(papp)
    task_id = await _send(pclient, token, "cabal:command/wake")
    gated.release.set()
    await _quiet(papp, notifier)
    assert commands.calls == [["wake", task_id, "input-required", "agent:alice"]]

    body = (await _rpc(pclient, token, "CancelTask", {"id": task_id})).json()
    assert body["result"]["status"]["state"] == "TASK_STATE_CANCELED"
    await _quiet(papp, notifier)
    assert commands.calls[1:] == [["wake", task_id, "canceled", "agent:alice"]]
    assert await _subs(papp, task_id) == []


@pytest.mark.asyncio
async def test_push_notif_restart_between_settle_and_delivery_sends_once(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier
) -> None:
    gated = _Gated(papp, "echo")
    papp.state.dispatch_router.register_local(gated)
    token = await _token(papp)
    task_id = await _send(pclient, token, "cabal:agent/tck")
    _busy(papp, "tck")  # so the first process settles it but can't deliver
    gated.release.set()
    await _quiet(papp, notifier)
    [sub] = await _subs(papp, task_id)
    assert sub.state == "due"

    async with _app() as restarted:
        # Its lifespan swept and delivered, to its own tck persona.
        again: Notifier = restarted.state.notifier
        await _quiet(restarted, again)
        assert await again.sweep() == 0
        assert await again.deliver_due() == 0
        await _quiet(restarted, again)
        delivered = await _events(restarted, "push_notice_delivered")
        assert [(e.task_id, e.payload_json["duplicate"]) for e in delivered] == [(task_id, False)]  # type: ignore[index]
        notice = await _row(restarted, notice_id(sub.id, sub.settle_key or ""))
        assert notice is not None and notice.target_agent == "tck"
    assert await _subs(papp, task_id) == []


@pytest.mark.asyncio
async def test_push_notif_a_task_cut_off_by_a_restart_is_settled_by_the_sweep(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier, commands: _Commands
) -> None:
    """A task still working when its process stopped: the next startup marks
    it failed (fail_interrupted), and its sweep settles it."""
    gated = _Gated(papp, "echo")
    papp.state.dispatch_router.register_local(gated)
    token = await _token(papp)
    task_id = await _send(pclient, token, "cabal:command/wake")
    await asyncio.wait_for(gated.started.wait(), timeout=5)
    async with _app() as restarted:
        await _quiet(restarted, restarted.state.notifier)
        row = await _row(restarted, task_id)
        assert row is not None and row.state == "failed"
    assert commands.calls == [["wake", task_id, "failed", "agent:alice"]]
    assert await _subs(papp, task_id) == []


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
    assert await notifier.deliver_due() == 1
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
    await notifier.deliver_due()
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

    async def parent_done() -> bool:
        row = await _row(papp, parent)
        return row is not None and row.state == "completed"

    await _until(parent_done, "the parent's turn ended")
    await notifier.idle()
    await notifier.deliver_due()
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
        await notifier.deliver_due()
        await settle(papp.state.sessionmaker, failing)
    assert len(commands.calls) == 1

    # Exits 0: run once per settle, however often the settle is noticed.
    commands.rc = 0
    working = await _send(pclient, token, "cabal:command/wake", text="good")
    await _quiet(papp, notifier)
    for _ in range(3):
        await notifier.deliver_due()
        await settle(papp.state.sessionmaker, working)
    assert commands.calls[1:] == [["wake", working, "completed", "agent:alice"]]
    assert await _subs(papp, working) == []

    # After a restart the failed one runs again, once; exiting 0 ends it.
    async with _app() as restarted:
        again: Notifier = restarted.state.notifier
        await _quiet(restarted, again)
        assert await again.sweep() == 0
        await again.deliver_due()
    assert commands.calls[2:] == [["wake", failing, "completed", "agent:alice"]]
    assert await _subs(papp) == []


@pytest.mark.asyncio
async def test_push_notif_fail_interrupted_announces_each_task_it_ends(papp: FastAPI) -> None:
    """In the app the Notifier is attached after this sweep runs, so the
    startup sweep is what settles these tasks; the announcement is checked
    here, on a Bookkeeper of its own, after its write has committed."""
    from cabal.core.broker.bookkeeping import Bookkeeper

    async with open_session(papp.state.sessionmaker) as session:
        session.add(Conversation(task_id="cut-off", target_agent="echo", target_generation=1, state="working"))
    bookkeeper = Bookkeeper(papp.state.sessionmaker)
    seen: list[str] = []
    bookkeeper.on_end.append(seen.append)
    assert await bookkeeper.fail_interrupted() == 1
    row = await _row(papp, "cut-off")
    assert seen == ["cut-off"] and row is not None and row.state == "failed"


@pytest.mark.asyncio
async def test_push_notif_idle_returns_when_a_job_is_done_but_not_yet_discarded(papp: FastAPI) -> None:
    """A finished job whose done-callback hasn't run yet: idle (and so the
    app's shutdown) must not spin on it."""
    notifier: Notifier = papp.state.notifier
    finished: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    finished.set_result(None)
    notifier._pending.add(finished)  # type: ignore[arg-type]
    await notifier.idle()
    assert notifier._pending == set()


@pytest.mark.asyncio
async def test_push_notif_a_notice_joins_the_tree_of_the_task_it_reports_on(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier
) -> None:
    """Issue 533: the notice task is recorded under the reported task's parent, so a
    run's wakes stay in the run's tree."""
    async with open_session(papp.state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=papp.state.master_key)
    assert stored is not None
    operator = mint(signing_key=stored, sub="operator:test-operator", aud="cabal-core",
                    scope=["operator"], ttl_seconds=3600)
    root = await _send(pclient, operator, None, text="root")
    params = _send_params("cabal:agent/tck", text="worker", contextId="ctx-run")
    params["metadata"] = {"cabal_parent_task": root}
    body = (await _rpc(pclient, operator, "SendMessage", params)).json()
    assert "result" in body, body
    worker = body["result"]["task"]["id"]
    worker_row = await _row(papp, worker)
    assert worker_row is not None and worker_row.parent_task_id == root

    async def told() -> bool:
        return len(await _events(papp, "push_notice_delivered")) == 1

    await _until(told, "the notice was delivered")
    await _quiet(papp, notifier)
    [event] = await _events(papp, "push_notice_delivered")
    notice = await _row(papp, event.payload_json["notice_task"])  # type: ignore[index]
    assert notice is not None and notice.target_agent == "tck"
    assert notice.parent_task_id == root


@pytest.mark.asyncio
async def test_push_notif_a_notice_for_a_task_with_no_parent_has_none(
    papp: FastAPI, pclient: AsyncClient, notifier: Notifier
) -> None:
    token = await _token(papp)
    await _send(pclient, token, "cabal:agent/tck", contextId="ctx-top")

    async def told() -> bool:
        return len(await _events(papp, "push_notice_delivered")) == 1

    await _until(told, "the notice was delivered")
    await _quiet(papp, notifier)
    [event] = await _events(papp, "push_notice_delivered")
    notice = await _row(papp, event.payload_json["notice_task"])  # type: ignore[index]
    assert notice is not None and notice.parent_task_id is None
