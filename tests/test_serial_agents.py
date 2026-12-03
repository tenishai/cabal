"""`[cabal] serial_agents`: an agent that runs one task at a time (cabal issue 507)."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from cabal.config.identity import CabalConfig, IdentityConfig
from cabal.core.running import RunningTask
from tests.test_schedule import _row, _token, _until_state


@pytest_asyncio.fixture
async def sapp(monkeypatch) -> FastAPI:
    """The test app with echo serial and tck not."""
    from cabal.agents.tck import TCK_ENV
    from cabal.core.app import create_app

    monkeypatch.setenv(TCK_ENV, "1")
    db_url = os.environ["CABAL_DB_URL"].replace("sqlite://", "sqlite+aiosqlite://", 1)
    app = create_app(agent="all", config_path="identity.toml", db_url=db_url)
    async with app.router.lifespan_context(app):
        app.state.identity = IdentityConfig(cabal=CabalConfig(serial_agents=["echo"]))
        yield app


@pytest_asyncio.fixture
async def sclient(sapp: FastAPI):
    async with AsyncClient(transport=ASGITransport(app=sapp), base_url="http://test") as c:
        yield c


async def _send(client: AsyncClient, token: str, *, to: str = "echo", detach: bool = True) -> Response:
    params: dict[str, Any] = {"message": {"messageId": "m-1", "role": "ROLE_USER", "parts": [{"text": "work"}]}}
    if detach:
        params["configuration"] = {"returnImmediately": True}
    return await client.post(
        f"/agents/{to}/a2a",
        json={"jsonrpc": "2.0", "id": 7, "method": "SendMessage", "params": params},
        headers={"A2A-Version": "1.0", "Authorization": f"Bearer {token}"},
    )


def _busy(app: FastAPI, agent: str) -> None:
    app.state.dispatch_router.running.add(
        RunningTask(task_id=f"busy-{agent}", target_agent=agent, caller_agent=None, started_at=datetime.now(UTC))
    )


def _idle(app: FastAPI, agent: str) -> None:
    app.state.dispatch_router.running.remove(f"busy-{agent}")


def test_serial_agents_defaults_to_empty() -> None:
    assert CabalConfig().serial_agents == []
    assert CabalConfig.model_validate({"serial_agents": ["wright-secundus"]}).serial_agents == ["wright-secundus"]


@pytest.mark.asyncio
async def test_an_idle_serial_agent_starts_its_task_without_waiting_for_a_poll(
    sapp: FastAPI, sclient: AsyncClient
) -> None:
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        body = (await _send(sclient, await _token(sapp))).json()
    task = body["result"]["task"]
    # It goes through the Scheduler, the one place that starts a serial agent's
    # task, and the Scheduler is woken rather than left to its 15-second poll:
    # _until_state gives up after about 4 seconds.
    assert any(e["event"] == "dispatch.scheduled" and e["task_id"] == task["id"] for e in logs)
    row = await _until_state(sapp, task["id"], "completed")
    assert "cabal_not_before" not in row.result_json["metadata"]


@pytest.mark.asyncio
async def test_a_task_for_a_busy_serial_agent_waits_until_it_is_idle(sapp: FastAPI, sclient: AsyncClient) -> None:
    _busy(sapp, "echo")
    task_id = (await _send(sclient, await _token(sapp))).json()["result"]["task"]["id"]
    assert await sapp.state.scheduler.tick() == 0
    assert (await _row(sapp, task_id)).state == "scheduled"
    _idle(sapp, "echo")
    # Leaving the running list also wakes the background Scheduler, so either its
    # tick or this one starts the task; claiming is atomic, so only one does.
    assert await sapp.state.scheduler.tick() in (0, 1)
    await _until_state(sapp, task_id, "completed")


@pytest.mark.asyncio
async def test_the_next_task_starts_when_the_running_one_ends(sapp: FastAPI, sclient: AsyncClient) -> None:
    _busy(sapp, "echo")
    task_id = (await _send(sclient, await _token(sapp))).json()["result"]["task"]["id"]
    assert await sapp.state.scheduler.tick() == 0
    _idle(sapp, "echo")  # leaving the running list wakes the Scheduler; no tick here
    await _until_state(sapp, task_id, "completed")


@pytest.mark.asyncio
async def test_a_blocking_dispatch_to_a_busy_serial_agent_is_refused(sapp: FastAPI, sclient: AsyncClient) -> None:
    token = await _token(sapp)
    _busy(sapp, "echo")
    body = (await _send(sclient, token, detach=False)).json()
    assert body["error"]["code"] == -32004
    assert "echo runs one task at a time and is running busy-echo" in body["error"]["message"]
    _idle(sapp, "echo")
    body = (await _send(sclient, token, detach=False)).json()
    assert body["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED", body


@pytest.mark.asyncio
async def test_a_blocking_cbl_dispatch_to_a_busy_serial_agent_is_refused(sapp: FastAPI, sclient: AsyncClient) -> None:
    """POST /a2a/tasks is what `cbl dispatch` without --detach sends (cli/client.py)."""
    token = await _token(sapp)
    task = {"id": "t-507", "status": {"state": "submitted", "message": {
        "role": "user", "parts": [{"kind": "text", "text": "work"}]}}}
    _busy(sapp, "echo")
    r = await sclient.post("/a2a/tasks", json={"target": "echo", "task": task},
                           headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 409, r.text
    assert "echo runs one task at a time and is running busy-echo" in r.json()["detail"]
    _idle(sapp, "echo")
    r = await sclient.post("/a2a/tasks", json={"target": "echo", "task": task},
                           headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text


@pytest.mark.asyncio
async def test_the_tasks_route_checks_the_token_before_saying_an_agent_is_busy(sclient: AsyncClient, sapp: FastAPI) -> None:
    _busy(sapp, "echo")
    task = {"id": "t-x", "status": {"state": "submitted", "message": {
        "role": "user", "parts": [{"kind": "text", "text": "work"}]}}}
    r = await sclient.post("/a2a/tasks", json={"target": "echo", "task": task})
    assert r.status_code == 401, r.text
    assert "busy-echo" not in r.text


@pytest.mark.asyncio
async def test_an_agent_not_listed_still_runs_tasks_side_by_side(sapp: FastAPI, sclient: AsyncClient) -> None:
    _busy(sapp, "tck")
    task_id = (await _send(sclient, await _token(sapp), to="tck")).json()["result"]["task"]["id"]
    assert (await _row(sapp, task_id)).state != "scheduled"
