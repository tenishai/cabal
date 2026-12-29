"""A scheduled row waits for its agent to answer (cabal issue 531).

Before a due row starts, the Scheduler sends its remote agent one GET. Any
HTTP answer is up; a failure to connect is down, and the row goes back to
`scheduled` until the agent answers or `schedule_agent_wait_seconds` past its
start time has gone by. Each test stops the Scheduler and ticks by hand.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import update
from typer.testing import CliRunner

from cabal.core import scheduler as scheduler_module
from cabal.core.db import open_session
from cabal.core.models import Agent
from tests.test_concurrency_key import KEY, _hold, _task_id, _v1
from tests.test_group_dispatch import _queue, gapp, gclient  # noqa: F401 -- fixtures
from tests.test_run_tree import _operator
from tests.test_schedule import _row, _schedule, _until_state
from tests.test_serial_agents import _busy, sapp, sclient  # noqa: F401 -- fixtures

WEEK = 7 * 24 * 60 * 60


class _Agents:
    """Remote agents behind a mock transport: a host in `up` answers (404 to
    the probe's GET, a completed task to a dispatch); any other host refuses."""

    def __init__(self) -> None:
        self.up: set[str] = set()
        self.seen: list[tuple[str, str]] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        self.seen.append((request.method, host))
        if host not in self.up:
            raise httpx.ConnectError("connection refused", request=request)
        if request.method == "GET":
            return httpx.Response(404, text="Not Found")
        task = json.loads(request.content)
        return httpx.Response(200, json={"id": task["id"], "status": {"state": "completed"}})


async def _remote(app: FastAPI, *names: str) -> _Agents:
    """Make the local personas `names` remote agents at http://<name>:7400."""
    agents = _Agents()
    router = app.state.dispatch_router
    async with open_session(app.state.sessionmaker) as session:
        for name in names:
            await session.execute(update(Agent).where(Agent.name == name).values(endpoint=f"http://{name}:7400"))
            router.unregister_local(name)
    router._http_client = httpx.AsyncClient(transport=httpx.MockTransport(agents.handle))
    return agents


def _probes(agents: _Agents, host: str) -> int:
    return agents.seen.count(("GET", host))


@pytest.mark.asyncio
async def test_a_down_agent_s_row_waits_and_starts_once_the_agent_answers(app: FastAPI, client: AsyncClient) -> None:
    scheduler = app.state.scheduler
    await scheduler.stop()
    agents = await _remote(app, "echo")
    task_id, when = await _schedule(app, client)
    due = when + timedelta(seconds=1)
    assert await scheduler.tick(now=due) == 0
    row = await _row(app, task_id)
    assert row.state == "scheduled" and row.target_agent == "echo"
    assert _probes(agents, "echo") == 1 and ("POST", "echo") not in agents.seen
    assert await scheduler.tick(now=due) == 0  # still down: still waiting, not failed
    assert (await _row(app, task_id)).state == "scheduled"

    agents.up.add("echo")
    assert await scheduler.tick(now=due) == 1
    await _until_state(app, task_id, "completed")
    assert ("POST", "echo") in agents.seen
    assert scheduler.agents_down(await _row(app, task_id)) == []


@pytest.mark.asyncio
async def test_a_row_past_the_wait_bound_fails_naming_the_agent(app: FastAPI, client: AsyncClient) -> None:
    scheduler = app.state.scheduler
    await scheduler.stop()
    assert scheduler._agent_wait == WEEK  # the default
    await _remote(app, "echo")
    task_id, when = await _schedule(app, client)
    assert await scheduler.tick(now=when + timedelta(seconds=WEEK - 60)) == 0
    assert (await _row(app, task_id)).state == "scheduled"
    assert await scheduler.tick(now=when + timedelta(seconds=WEEK + 1)) == 0
    row = await _row(app, task_id)
    assert row.state == "failed"
    reason = row.result_json["status"]["message"]["parts"][0]["text"]
    assert "'echo'" in reason and f"schedule_agent_wait_seconds ({WEEK}s)" in reason


@pytest.mark.asyncio
async def test_with_no_wait_bound_a_row_never_fails(app: FastAPI, client: AsyncClient) -> None:
    scheduler = app.state.scheduler
    await scheduler.stop()
    scheduler._agent_wait = 0
    await _remote(app, "echo")
    task_id, when = await _schedule(app, client)
    assert await scheduler.tick(now=when + timedelta(days=365)) == 0
    assert (await _row(app, task_id)).state == "scheduled"


@pytest.mark.asyncio
async def test_a_group_row_skips_a_down_member(gapp: FastAPI, gclient: AsyncClient) -> None:  # noqa: F811
    scheduler = gapp.state.scheduler
    await scheduler.stop()
    agents = await _remote(gapp, "echo", "tck")
    agents.up.add("tck")
    task_id = await _queue(gapp, gclient)
    assert await scheduler.tick() == 1
    row = await _until_state(gapp, task_id, "completed")
    assert row.target_agent == "tck"
    assert ("POST", "echo") not in agents.seen


@pytest.mark.asyncio
async def test_a_group_row_keeps_its_target_while_every_member_is_down(
    gapp: FastAPI, gclient: AsyncClient  # noqa: F811
) -> None:
    scheduler = gapp.state.scheduler
    await scheduler.stop()
    agents = await _remote(gapp, "echo", "tck")
    task_id = await _queue(gapp, gclient)
    booked = await _row(gapp, task_id)
    assert await scheduler.tick() == 0
    row = await _row(gapp, task_id)
    # The claim moved it to tck before tck's probe failed; the unclaim put it back.
    assert (row.state, row.target_agent, row.target_generation) == (
        "scheduled", "echo", booked.target_generation
    )
    assert _probes(agents, "echo") == 1 and _probes(agents, "tck") == 1
    assert [a for a, _ in scheduler.agents_down(row)] == ["echo", "tck"]
    # Past the bound, with every member down, it fails.
    assert await scheduler.tick(now=datetime.now(UTC) + timedelta(seconds=WEEK + 60)) == 0
    row = await _row(gapp, task_id)
    assert row.state == "failed"
    assert "no member of group 'pair' (echo, tck)" in row.result_json["status"]["message"]["parts"][0]["text"]


@pytest.mark.asyncio
async def test_a_down_first_of_key_row_still_holds_back_a_newer_same_key_row(
    gapp: FastAPI, gclient: AsyncClient  # noqa: F811
) -> None:
    """echo is down; the newer row for tck, an up local agent, waits behind it."""
    scheduler = gapp.state.scheduler
    await scheduler.stop()
    agents = await _remote(gapp, "echo")
    operator = await _operator(gapp)
    when = datetime.now(UTC) + timedelta(minutes=1)
    meta = {"cabal_concurrency_key": KEY, "cabal_not_before": when.isoformat()}
    older = _task_id(await _v1(gclient, operator, meta))
    newer = _task_id(await _v1(gclient, operator, meta, to="tck"))
    due = when + timedelta(seconds=1)
    assert await scheduler.tick(now=due) == 0
    assert (await _row(gapp, older)).state == "scheduled"
    assert (await _row(gapp, newer)).state == "scheduled"
    agents.up.add("echo")
    assert await scheduler.tick(now=due) == 1  # the older row; the newer waits for the key
    assert (await _row(gapp, older)).state != "scheduled"
    assert (await _row(gapp, newer)).state == "scheduled"


async def _book(app: FastAPI, client: AsyncClient, when: datetime, *, to: str = "echo", key: str | None = None) -> str:
    meta = {"cabal_not_before": when.isoformat()} | ({"cabal_concurrency_key": key} if key else {})
    return _task_id(await _v1(client, await _operator(app), meta, to=to))


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["down", "busy", "key held"])
async def test_pages_of_rows_that_cannot_start_do_not_hide_another_agent_s_row(
    why: str, sapp: FastAPI, sclient: AsyncClient, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """Issue 583. The five share a start time, so the pages split inside a tie."""
    monkeypatch.setattr(scheduler_module, "_DUE_PAGE", 2)
    scheduler = sapp.state.scheduler
    await scheduler.stop()
    if why == "down":
        await _remote(sapp, "echo")
    elif why == "busy":
        _busy(sapp, "echo")
    else:
        await _hold(sapp)
    when = datetime.now(UTC) + timedelta(minutes=1)
    stuck = [await _book(sapp, sclient, when, key=KEY if why == "key held" else None) for _ in range(5)]
    other = await _book(sapp, sclient, when + timedelta(seconds=1), to="tck")
    assert await scheduler.tick(now=when + timedelta(seconds=2)) == 1
    await _until_state(sapp, other, "completed")
    assert {(await _row(sapp, t)).state for t in stuck} == {"scheduled"}


@pytest.mark.asyncio
async def test_rows_past_the_wait_bound_fail_on_every_page(
    sapp: FastAPI, sclient: AsyncClient, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """echo is busy, which has no bound, and its rows fill the first page; tck is down."""
    monkeypatch.setattr(scheduler_module, "_DUE_PAGE", 2)
    scheduler = sapp.state.scheduler
    await scheduler.stop()
    scheduler._agent_wait = 60
    _busy(sapp, "echo")
    await _remote(sapp, "tck")
    when = datetime.now(UTC) + timedelta(minutes=1)
    busy = [await _book(sapp, sclient, when) for _ in range(3)]
    late = [await _book(sapp, sclient, when + timedelta(seconds=1), to="tck") for _ in range(3)]
    waiting = [await _book(sapp, sclient, when + timedelta(seconds=50), to="tck") for _ in range(3)]
    assert await scheduler.tick(now=when + timedelta(seconds=62)) == 0
    assert {(await _row(sapp, t)).state for t in late} == {"failed"}
    assert {(await _row(sapp, t)).state for t in busy + waiting} == {"scheduled"}


@pytest.mark.asyncio
async def test_the_first_submitted_of_a_key_goes_first_from_a_later_page(
    gapp: FastAPI, gclient: AsyncClient, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    """The row submitted first is due last, so it is on a page the read reaches after the newer one's."""
    monkeypatch.setattr(scheduler_module, "_DUE_PAGE", 2)
    scheduler = gapp.state.scheduler
    await scheduler.stop()
    agents = await _remote(gapp, "echo")
    when = datetime.now(UTC) + timedelta(minutes=1)
    first = await _book(gapp, gclient, when + timedelta(seconds=9), key=KEY)
    newer = await _book(gapp, gclient, when, to="tck", key=KEY)
    for _ in range(3):
        await _book(gapp, gclient, when + timedelta(seconds=1))
    due = when + timedelta(seconds=10)
    assert await scheduler.tick(now=due) == 0
    assert (await _row(gapp, newer)).state == "scheduled"
    agents.up.add("echo")
    assert await scheduler.tick(now=due) == 4  # the first of the key and the three without one
    await _until_state(gapp, first, "completed")
    assert await scheduler.tick(now=due) == 1
    await _until_state(gapp, newer, "completed")


@pytest.mark.asyncio
async def test_a_local_agent_is_not_probed(app: FastAPI, client: AsyncClient) -> None:
    scheduler = app.state.scheduler
    await scheduler.stop()
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    app.state.dispatch_router._http_client = httpx.AsyncClient(transport=httpx.MockTransport(record))
    task_id, when = await _schedule(app, client)
    assert await scheduler.tick(now=when + timedelta(seconds=1)) == 1
    await _until_state(app, task_id, "completed")
    assert seen == []


@pytest.mark.asyncio
async def test_the_scheduled_list_shows_the_wait(app: FastAPI, client: AsyncClient) -> None:
    scheduler = app.state.scheduler
    await scheduler.stop()
    agents = await _remote(app, "echo")
    operator = await _operator(app)
    auth = {"Authorization": f"Bearer {operator}"}
    task_id, when = await _schedule(app, client)
    (t,) = (await client.get("/admin/tasks/scheduled", headers=auth)).json()["tasks"]
    assert t["agents_down"] == []  # not probed yet
    due = when + timedelta(seconds=1)
    assert await scheduler.tick(now=due) == 0
    (t,) = (await client.get("/admin/tasks/scheduled", headers=auth)).json()["tasks"]
    assert t["task_id"] == task_id
    assert t["agents_down"] == [{"agent": "echo", "down_since": due.isoformat()}]
    # A later tick keeps the first time it was found down.
    assert await scheduler.tick(now=due + timedelta(minutes=5)) == 0
    (t,) = (await client.get("/admin/tasks/scheduled", headers=auth)).json()["tasks"]
    assert t["agents_down"][0]["down_since"] == due.isoformat()
    agents.up.add("echo")
    assert await scheduler.tick(now=due) == 1
    assert scheduler._down_since == {}


def test_cbl_tasks_scheduled_shows_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    from cabal.cli.main import app as cbl

    monkeypatch.setattr("cabal.cli.main.api.TokenStore.load", lambda self: "tok")
    monkeypatch.setattr(
        "cabal.cli.main.api.scheduled_tasks",
        lambda **_: {"tasks": [{
            "task_id": "t-1", "target_agent": "echo", "caller_agent": "operator",
            "not_before": "2026-12-11T01:00:00+00:00",
            "agents_down": [{"agent": "echo", "down_since": "2026-12-11T01:00:05+00:00"}],
        }]},
    )
    out = CliRunner().invoke(cbl, ["tasks", "--scheduled"])
    assert out.exit_code == 0
    assert "waiting on echo: down since 2026-12-11T01:00:05+00:00" in out.output
