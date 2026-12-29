"""`cabal_concurrency_key`: at most one live task per key (cabal issue 535).

Only an operator-scope token may set the key; every other caller has it dropped.
A task holds its key while it is `submitted`, `working` or `input-required`. A
detached dispatch whose key is held waits as a `scheduled` row and starts once
the key is free; a blocking or streaming one is refused.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import update
from typer.testing import CliRunner

from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.db import open_session
from cabal.core.models import Conversation
from tests.test_run_tree import _add_row, _operator, _Recorder
from tests.test_schedule import _row, _token, _until_state
from tests.test_serial_agents import _busy, _idle, sapp, sclient  # noqa: F401 -- fixtures

KEY = "techne-next#241"


class _Gated:
    """An `echo` that holds each task until the test lets it finish."""

    name = "echo"

    def __init__(self) -> None:
        self.started: list[str] = []
        self._gates: dict[str, asyncio.Event] = {}

    def _gate(self, task_id: str) -> asyncio.Event:
        return self._gates.setdefault(task_id, asyncio.Event())

    def finish(self, task_id: str) -> None:
        self._gate(task_id).set()

    async def handle_task(self, task: Task) -> Task:
        self.started.append(task.id)
        await self._gate(task.id).wait()
        return Task(
            id=task.id,
            contextId=task.context_id,
            status=TaskStatus(state="completed", message=Message(role="agent", parts=[TextPart(text="ok")])),
            metadata={},
        )


async def _v1(
    client: AsyncClient, token: str, metadata: dict[str, Any] | None = None, *, detach: bool = True,
    to: str = "echo",
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [{"text": "work"}]},
        "metadata": metadata or {},
    }
    if detach:
        params["configuration"] = {"returnImmediately": True}
    r = await client.post(
        f"/agents/{to}/a2a",
        json={"jsonrpc": "2.0", "id": 7, "method": "SendMessage", "params": params},
        headers={"A2A-Version": "1.0", "Authorization": f"Bearer {token}"},
    )
    body: dict[str, Any] = r.json()
    return body


def _task_id(body: dict[str, Any]) -> str:
    assert "result" in body, body
    return str(body["result"]["task"]["id"])


async def _hold(app: FastAPI, task_id: str = "holder", state: str = "working", **kw: Any) -> None:
    await _add_row(app, task_id, state=state, concurrency_key=KEY, **kw)


async def _end(app: FastAPI, task_id: str, state: str = "completed") -> None:
    """End a task as the router does: write the state, then announce the end."""
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(Conversation).where(Conversation.task_id == task_id).values(state=state))
    app.state.bookkeeper.ended(task_id)


# ---- who may set it -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_non_operator_key_is_dropped_so_the_task_never_waits(app: FastAPI, client: AsyncClient) -> None:
    await _hold(app)
    task_id = _task_id(await _v1(client, await _token(app), {"cabal_concurrency_key": KEY}))
    row = await _until_state(app, task_id, "completed")
    assert row.concurrency_key is None
    assert "cabal_concurrency_key" not in (row.result_json or {}).get("metadata", {})


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["", "   ", 7, "x" * 201])
async def test_an_operator_key_that_is_not_a_short_string_is_refused(
    app: FastAPI, client: AsyncClient, bad: Any
) -> None:
    body = await _v1(client, await _operator(app), {"cabal_concurrency_key": bad})
    assert body["error"]["code"] == -32602
    assert "cabal_concurrency_key must be a non-empty string" in body["error"]["message"]


# ---- a held key waits -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_detached_task_with_a_held_key_waits_and_starts_when_the_holder_completes(
    app: FastAPI, client: AsyncClient
) -> None:
    await _hold(app)
    task_id = _task_id(await _v1(client, await _operator(app), {"cabal_concurrency_key": KEY}))
    row = await _row(app, task_id)
    assert row.state == "scheduled" and row.concurrency_key == KEY
    assert await app.state.scheduler.tick() == 0
    assert (await _row(app, task_id)).state == "scheduled"
    await _end(app, "holder")  # the end wakes the Scheduler; no tick here
    await _until_state(app, task_id, "completed")


@pytest.mark.asyncio
async def test_a_free_key_starts_at_once_and_is_written_on_the_row(app: FastAPI, client: AsyncClient) -> None:
    task_id = _task_id(await _v1(client, await _operator(app), {"cabal_concurrency_key": KEY}))
    row = await _until_state(app, task_id, "completed")
    assert row.concurrency_key == KEY


@pytest.mark.asyncio
async def test_an_input_required_holder_keeps_blocking_until_it_is_canceled(
    app: FastAPI, client: AsyncClient
) -> None:
    await _hold(app, state="input-required")
    operator = await _operator(app)
    task_id = _task_id(await _v1(client, operator, {"cabal_concurrency_key": KEY}))
    assert await app.state.scheduler.tick() == 0
    assert (await _row(app, task_id)).state == "scheduled"
    # CancelTask on the paused holder: the real path, which announces the end.
    r = await client.post(
        "/agents/echo/a2a",
        json={"jsonrpc": "2.0", "id": 8, "method": "CancelTask", "params": {"id": "holder"}},
        headers={"A2A-Version": "1.0", "Authorization": f"Bearer {operator}"},
    )
    assert r.json()["result"]["status"]["state"] == "TASK_STATE_CANCELED", r.text
    await _until_state(app, task_id, "completed")


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["failed", "canceled"])
async def test_a_holder_that_fails_or_is_canceled_releases_the_key(
    app: FastAPI, client: AsyncClient, state: str
) -> None:
    await _hold(app)
    task_id = _task_id(await _v1(client, await _operator(app), {"cabal_concurrency_key": KEY}))
    assert (await _row(app, task_id)).state == "scheduled"
    await _end(app, "holder", state)
    await _until_state(app, task_id, "completed")


@pytest.mark.asyncio
async def test_same_key_rows_start_one_at_a_time_oldest_first(app: FastAPI, client: AsyncClient) -> None:
    scheduler = app.state.scheduler
    await scheduler.stop()  # this test's ticks only, so each step is deterministic
    gated = _Gated()
    app.state.dispatch_router.register_local(gated)
    await _hold(app)
    operator = await _operator(app)
    first = _task_id(await _v1(client, operator, {"cabal_concurrency_key": KEY}))
    second = _task_id(await _v1(client, operator, {"cabal_concurrency_key": KEY}))
    assert await scheduler.tick() == 0
    # With both rows due and the key free, one tick starts exactly one: the oldest.
    await _end(app, "holder")
    assert await scheduler.tick() == 1
    await _until_state(app, first, "working")
    assert (await _row(app, second)).state == "scheduled"
    assert await scheduler.tick() == 0  # the first holds the key now
    scheduler._wake.clear()
    gated.finish(first)
    await _until_state(app, first, "completed")
    assert scheduler._wake.is_set()  # the first's end asked for a tick
    assert await scheduler.tick() == 1
    await _until_state(app, second, "working")
    assert gated.started == [first, second]
    gated.finish(second)
    await _until_state(app, second, "completed")


@pytest.mark.asyncio
async def test_a_newer_same_key_row_waits_behind_an_older_one_whose_agent_is_busy(
    sapp: FastAPI, sclient: AsyncClient,  # noqa: F811 -- the fixtures imported above
) -> None:
    """echo is a serial agent here: its row is passed over while echo is busy,
    and the newer row for tck, with the same key, waits behind it."""
    scheduler = sapp.state.scheduler
    await scheduler.stop()
    await _hold(sapp)
    operator = await _operator(sapp)
    older = _task_id(await _v1(sclient, operator, {"cabal_concurrency_key": KEY}))
    newer = _task_id(await _v1(sclient, operator, {"cabal_concurrency_key": KEY}, to="tck"))
    assert (await _row(sapp, newer)).state == "scheduled"
    await _end(sapp, "holder")
    _busy(sapp, "echo")
    assert await scheduler.tick() == 0
    assert (await _row(sapp, newer)).state == "scheduled"
    _idle(sapp, "echo")
    assert await scheduler.tick() == 1
    await _until_state(sapp, older, "completed")
    assert await scheduler.tick() == 1
    await _until_state(sapp, newer, "completed")


class _Asks(_Gated):
    """An `echo` whose first turn on each task stops with a question; later
    turns wait for the test, as `_Gated` does."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: set[str] = set()

    async def handle_task(self, task: Task) -> Task:
        if task.id not in self.asked:
            self.asked.add(task.id)
            return Task(
                id=task.id,
                contextId=task.context_id,
                status=TaskStatus(
                    state="input-required", message=Message(role="agent", parts=[TextPart(text="plan A or B?")])
                ),
                metadata={},
            )
        return await super().handle_task(task)


@pytest.mark.asyncio
async def test_an_answered_holder_starts_before_the_task_queued_behind_it(
    app: FastAPI, client: AsyncClient
) -> None:
    """The asking worker's checkout may be half-edited, so the answered task
    must go before a newer same-key task, which waits until it ends."""
    scheduler = app.state.scheduler
    await scheduler.stop()  # this test's ticks only
    asks = _Asks()
    app.state.dispatch_router.register_local(asks)
    operator = await _operator(app)
    holder = _task_id(await _v1(client, operator, {"cabal_concurrency_key": KEY}))
    await _until_state(app, holder, "input-required")
    waiter = _task_id(await _v1(client, operator, {"cabal_concurrency_key": KEY}))
    assert (await _row(app, waiter)).state == "scheduled"
    assert await scheduler.tick() == 0  # the question keeps the key
    asks.asked.add(waiter)  # the waiter's turn won't ask
    scheduler._wake.clear()
    r = await client.post(
        "/agents/echo/a2a",
        json={"jsonrpc": "2.0", "id": 9, "method": "SendMessage", "params": {"message": {
            "messageId": "a-1", "role": "ROLE_USER", "taskId": holder, "parts": [{"text": "plan B"}]}}},
        headers={"A2A-Version": "1.0", "Authorization": f"Bearer {operator}"},
    )
    assert "result" in r.json(), r.text
    assert (await _row(app, holder)).state == "scheduled"
    assert scheduler._wake.is_set()  # the answer asked for a tick
    # Both are due and the key is free; the holder was submitted first.
    assert await scheduler.tick() == 1
    await _until_state(app, holder, "working")
    assert (await _row(app, waiter)).state == "scheduled"
    assert await scheduler.tick() == 0
    asks.finish(holder)
    await _until_state(app, holder, "completed")
    assert await scheduler.tick() == 1
    await _until_state(app, waiter, "working")
    assert asks.started == [holder, waiter]
    asks.finish(waiter)
    await _until_state(app, waiter, "completed")


@pytest.mark.asyncio
async def test_a_submitted_holder_blocks_a_second_start(app: FastAPI, client: AsyncClient) -> None:
    """`submitted` is the gap between a start's row write and the persona call,
    and a claimed scheduled row sits in it until it starts: it holds the key."""
    await _hold(app, state="submitted")
    operator = await _operator(app)
    body = await _v1(client, operator, {"cabal_concurrency_key": KEY}, detach=False)
    assert body["error"]["code"] == -32004 and "is held by task holder" in body["error"]["message"], body
    task_id = _task_id(await _v1(client, operator, {"cabal_concurrency_key": KEY}))
    assert (await _row(app, task_id)).state == "scheduled"


@pytest.mark.asyncio
async def test_a_705_continuation_keeps_the_key(app: FastAPI, client: AsyncClient) -> None:
    from datetime import UTC, datetime, timedelta

    from tests.test_waiting import _until_ended, _Waiter

    until = datetime.now(UTC) + timedelta(minutes=10)  # inside the operator token's hour
    app.state.dispatch_router.register_local(_Waiter({"condition": "build window", "until": until.isoformat()}))
    first = _task_id(await _v1(client, await _operator(app), {"cabal_concurrency_key": KEY}))
    nxt = (await _until_ended(app, first)).result_json["metadata"]["cabal_continued_by"]
    row = await _row(app, nxt)
    assert row.state == "scheduled" and row.concurrency_key == KEY
    assert row.result_json["metadata"]["cabal_concurrency_key"] == KEY


@pytest.mark.asyncio
async def test_a_new_task_queues_behind_an_answered_holder_whose_agent_is_busy(
    sapp: FastAPI, sclient: AsyncClient,  # noqa: F811 -- the fixtures imported above
) -> None:
    """echo is a serial agent here. H asks a question, is answered, and can't
    start again because echo is busy. A new task N with H's key, for an idle
    agent, must not start ahead of H: H's checkout may be half-edited."""
    scheduler = sapp.state.scheduler
    await scheduler.stop()  # this test's ticks only
    asks = _Asks()
    sapp.state.dispatch_router.register_local(asks)
    operator = await _operator(sapp)
    holder = _task_id(await _v1(sclient, operator, {"cabal_concurrency_key": KEY}))
    assert await scheduler.tick() == 1  # a serial agent's task goes through the Scheduler
    await _until_state(sapp, holder, "input-required")
    r = await sclient.post(
        "/agents/echo/a2a",
        json={"jsonrpc": "2.0", "id": 9, "method": "SendMessage", "params": {"message": {
            "messageId": "a-1", "role": "ROLE_USER", "taskId": holder, "parts": [{"text": "plan B"}]}}},
        headers={"A2A-Version": "1.0", "Authorization": f"Bearer {operator}"},
    )
    assert "result" in r.json(), r.text
    _busy(sapp, "echo")
    newer = _task_id(await _v1(sclient, operator, {"cabal_concurrency_key": KEY}, to="tck"))
    assert (await _row(sapp, newer)).state == "scheduled"  # queued, not started
    # A blocking dispatch can't queue, so it is refused, as for a held key.
    body = await _v1(sclient, operator, {"cabal_concurrency_key": KEY}, detach=False, to="tck")
    assert body["error"]["code"] == -32004 and f"is held by task {holder}" in body["error"]["message"], body
    assert await scheduler.tick() == 0  # H waits for echo; N waits for H
    _idle(sapp, "echo")
    assert await scheduler.tick() == 1
    await _until_state(sapp, holder, "working")
    assert (await _row(sapp, newer)).state == "scheduled"
    asks.finish(holder)
    await _until_state(sapp, holder, "completed")
    assert await scheduler.tick() == 1
    await _until_state(sapp, newer, "completed")


@pytest.mark.asyncio
async def test_a_row_booked_for_later_does_not_hold_the_key(app: FastAPI, client: AsyncClient) -> None:
    from datetime import UTC, datetime, timedelta

    await _hold(app, state="scheduled", not_before=datetime.now(UTC) + timedelta(hours=1))
    operator = await _operator(app)
    task_id = _task_id(await _v1(client, operator, {"cabal_concurrency_key": KEY}))
    await _until_state(app, task_id, "completed")
    body = await _v1(client, operator, {"cabal_concurrency_key": KEY}, detach=False)
    assert body["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED", body


@pytest.mark.asyncio
async def test_a_scheduled_start_that_loses_the_key_waits_again(
    app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A door can take the key between the Scheduler's claim and its start: the
    router's own check refuses the start and the row goes back to `scheduled`."""
    from structlog.testing import capture_logs

    await app.state.scheduler.stop()  # this test's tick only
    await _hold(app)
    task_id = _task_id(await _v1(client, await _operator(app), {"cabal_concurrency_key": KEY}))

    async def nothing_held(_session: Any) -> set[str]:
        return set()

    monkeypatch.setattr("cabal.core.scheduler.held_keys", nothing_held)
    with capture_logs() as logs:
        assert await app.state.scheduler.tick() == 0
    assert any(e["event"] == "schedule.key_taken" and e["task_id"] == task_id for e in logs), logs
    row = await _row(app, task_id)
    assert row.state == "scheduled", row.state


@pytest.mark.asyncio
async def test_a_detached_door_that_loses_the_race_queues_the_task(
    app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The door's check found the key free, but the router's check under its lock
    did not: the task is scheduled, not refused."""
    await _hold(app)

    async def free(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr("cabal.core.routes.a2a_v1.key_holder", free)
    task_id = _task_id(await _v1(client, await _operator(app), {"cabal_concurrency_key": KEY}))
    row = await _row(app, task_id)
    assert row.state == "scheduled" and row.concurrency_key == KEY
    for _ in range(100):  # a background tick may hold a slot for a moment
        if app.state.detached._reserved == 0:
            break
        await asyncio.sleep(0.02)
    assert app.state.detached._reserved == 0  # the slot reserved for the start was given back
    assert task_id not in app.state.dispatch_router.running


# ---- a blocking dispatch can't wait ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_blocking_v1_dispatch_with_a_held_key_is_refused(app: FastAPI, client: AsyncClient) -> None:
    await _hold(app)
    body = await _v1(client, await _operator(app), {"cabal_concurrency_key": KEY}, detach=False)
    assert body["error"]["code"] == -32004, body
    assert f"concurrency key {KEY!r} is held by task holder" in body["error"]["message"]


@pytest.mark.asyncio
async def test_a_blocking_rest_dispatch_with_a_held_key_is_409(app: FastAPI, client: AsyncClient) -> None:
    await _hold(app)
    task = {"id": "t-535", "status": {"state": "submitted", "message": {
        "role": "user", "parts": [{"kind": "text", "text": "work"}]}}, "metadata": {"cabal_concurrency_key": KEY}}
    r = await client.post("/a2a/tasks", json={"target": "echo", "task": task},
                          headers={"Authorization": f"Bearer {await _operator(app)}"})
    assert r.status_code == 409, r.text
    assert "is held by task holder" in r.json()["detail"]
    async with open_session(app.state.sessionmaker) as session:
        assert await session.get(Conversation, "t-535") is None  # refused before anything is written


@pytest.mark.asyncio
async def test_jsonrpc_send_and_stream_with_a_held_key_are_refused(app: FastAPI, client: AsyncClient) -> None:
    app.state.dispatch_router.register_local(_Recorder())  # an echo that streams
    await _hold(app)
    token = await _operator(app)
    params = {"message": {"role": "user", "parts": [{"kind": "text", "text": "hi"}]},
              "metadata": {"cabal_concurrency_key": KEY}}
    r = await client.post("/agents/echo", json={"jsonrpc": "2.0", "id": "r-1", "method": "message/send",
                                                 "params": params}, headers={"Authorization": f"Bearer {token}"})
    assert r.json()["error"]["code"] == -32005, r.text
    async with client.stream("POST", "/agents/echo/stream",
                             json={"jsonrpc": "2.0", "id": 1, "method": "message/stream", "params": params},
                             headers={"Authorization": f"Bearer {token}"}) as resp:
        text = "".join([chunk async for chunk in resp.aiter_text()])
    assert "event: error" in text and "-32005" in text, text


@pytest.mark.asyncio
async def test_a_blocking_dispatch_with_a_free_key_runs(app: FastAPI, client: AsyncClient) -> None:
    await _hold(app, state="completed")  # an ended task holds nothing
    body = await _v1(client, await _operator(app), {"cabal_concurrency_key": KEY}, detach=False)
    assert body["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED", body


# ---- tasks without a key ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_unkeyed_tasks_are_unaffected(app: FastAPI, client: AsyncClient) -> None:
    await _hold(app)
    operator = await _operator(app)
    task_id = _task_id(await _v1(client, operator, {"cabal_concurrency_key": "other#1"}))
    await _until_state(app, task_id, "completed")
    task_id = _task_id(await _v1(client, operator))
    row = await _until_state(app, task_id, "completed")
    assert row.concurrency_key is None
    body = await _v1(client, operator, detach=False)
    assert body["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED", body


@pytest.mark.asyncio
async def test_an_end_wakes_the_scheduler_only_while_a_keyed_row_waits(app: FastAPI) -> None:
    scheduler = app.state.scheduler
    assert await scheduler.tick() == 0  # a full scan with nothing waiting on a key
    scheduler._wake.clear()
    scheduler.key_released("some-task")
    assert not scheduler._wake.is_set()


# ---- where the key shows ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_scheduled_list_shows_the_key(app: FastAPI, client: AsyncClient) -> None:
    await _hold(app)
    operator = await _operator(app)
    task_id = _task_id(await _v1(client, operator, {"cabal_concurrency_key": KEY}))
    r = await client.get("/admin/tasks/scheduled", headers={"Authorization": f"Bearer {operator}"})
    listed = {t["task_id"]: t for t in r.json()["tasks"]}
    assert listed[task_id]["concurrency_key"] == KEY


def test_cbl_tasks_scheduled_shows_the_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from cabal.cli.main import app as cbl

    monkeypatch.setattr("cabal.cli.main.api.TokenStore.load", lambda self: "tok")
    monkeypatch.setattr(
        "cabal.cli.main.api.scheduled_tasks",
        lambda **_: {"tasks": [{"task_id": "t-1", "target_agent": "echo", "concurrency_key": KEY,
                                "caller_agent": "operator", "not_before": "2026-12-11T01:00:00+00:00"}]},
    )
    out = CliRunner().invoke(cbl, ["tasks", "--scheduled"])
    assert out.exit_code == 0 and KEY in out.output and "KEY" in out.output


# ---- the migration ----------------------------------------------------------------------


def test_migration_adds_and_drops_concurrency_key(tmp_path, monkeypatch) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, inspect

    from cabal.core.app import _migrations_dir

    db = tmp_path / "m.db"
    monkeypatch.setenv("CABAL_DB_URL", f"sqlite:///{db}")
    cfg = Config()
    cfg.set_main_option("script_location", str(_migrations_dir()))

    def schema() -> tuple[set[str], set[str]]:
        insp = inspect(create_engine(f"sqlite:///{db}"))
        return ({c["name"] for c in insp.get_columns("conversations")},
                {i["name"] for i in insp.get_indexes("conversations")})

    command.upgrade(cfg, "head")
    columns, indexes = schema()
    assert "concurrency_key" in columns and "idx_conversations_concurrency_key" in indexes
    command.downgrade(cfg, "a5c3e9d17b42")
    columns, indexes = schema()
    assert "concurrency_key" not in columns and "idx_conversations_concurrency_key" not in indexes
    command.upgrade(cfg, "head")
    assert "concurrency_key" in schema()[0]


@pytest.mark.asyncio
async def test_a_key_released_while_a_tick_reads_held_keys_still_wakes_the_scheduler(
    app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holder ends after the tick has read it as holding the key, before the
    tick finishes: the row is passed over, so the end must ask for another tick
    rather than leave the row to the next poll."""
    import cabal.core.scheduler as scheduler_module

    scheduler = app.state.scheduler
    await scheduler.stop()
    await _hold(app)
    task_id = _task_id(await _v1(client, await _operator(app), {"cabal_concurrency_key": KEY}))
    real_held_keys = scheduler_module.held_keys

    async def held_then_end(session: Any) -> set[str]:
        held = await real_held_keys(session)
        await _end(app, "holder", "canceled")
        return held

    monkeypatch.setattr(scheduler_module, "held_keys", held_then_end)
    scheduler._key_waiting = False
    scheduler._wake.clear()
    assert await scheduler.tick() == 0
    assert scheduler._wake.is_set()
    monkeypatch.setattr(scheduler_module, "held_keys", real_held_keys)
    assert await scheduler.tick() == 1
    await _until_state(app, task_id, "completed")
