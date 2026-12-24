"""A seat that was never reached doesn't use up an attempt (cabal issue 569).

After a restart cabal starts before its agents listen, so a seat's first dispatch
can be refused before it leaves cabal, and a stop kills a prepare_command
mid-run. Neither counts; a real failure still does, and a dead agent still ends
the run once step_timeout_s has passed since the first refusal.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import update

from cabal.config.identity import ReviewConfig
from cabal.core.broker.router import DispatchError, NotSentError
from cabal.core.db import open_session
from cabal.core.models import Conversation, ReviewStep
from cabal.core.review_engine import NOT_REACHED_RETRY_S, ReviewEngine, run_command
from tests.test_review_engine import FakeGitHub, _engine, _prepare, _queue, _run, _until_task_ends

PASS = "x\n## Verdict\n3 verified, 0 risky, 0 wrong"


def _refuse(app: FastAPI, monkeypatch: pytest.MonkeyPatch, times: int, error: Exception) -> list[str]:
    """Make the seat's next `times` dispatches fail with `error` once they start
    (as the router does when the agent's port is closed); later ones reach it."""
    router = app.state.dispatch_router
    real = router._dispatch_local
    seen: list[str] = []

    async def flaky(handler: Any, task: Any) -> Any:
        seen.append(task.id)
        if len(seen) <= times:
            raise error
        return await real(handler, task)

    monkeypatch.setattr(router, "_dispatch_local", flaky)
    return seen


async def _tick(app: FastAPI, engine: ReviewEngine, run_id: str, now: datetime) -> dict[str, Any]:
    await engine.tick(now=now)
    body = await _run(app, run_id)
    for step in body["steps"]:
        if step["state"] == "running" and step["task_id"]:
            await _until_task_ends(app, step["task_id"])
    return body


async def test_a_seat_the_agent_wasnt_listening_for_is_tried_again_without_an_attempt(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _refuse(app, monkeypatch, 2, NotSentError("remote dispatch transport error: ConnectError('refused')"))
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare(PASS))
    run_id = await _queue(app)
    t0 = datetime.now(UTC)

    await _tick(app, engine, run_id, t0)  # dispatched; the agent isn't listening
    await _tick(app, engine, run_id, t0 + timedelta(seconds=1))  # seen as not reached
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "pending" and step["outcome"]["attempts"] == 0
    assert "ConnectError" in step["outcome"]["last_error"]

    await _tick(app, engine, run_id, t0 + timedelta(seconds=2))  # waits before the next try
    assert len(seen) == 1

    t = t0 + timedelta(seconds=2 + NOT_REACHED_RETRY_S)
    body: dict[str, Any] = {}
    for _ in range(6):  # refused once more, then the agent is up
        t += timedelta(seconds=NOT_REACHED_RETRY_S + 1)
        body = await _tick(app, engine, run_id, t)
        if body["state"] != "running":
            break
    assert body["state"] == "approved", body
    assert len(seen) == 3
    outcome = body["steps"][0]["outcome"]
    assert outcome["attempts"] == 1  # only the try that reached the agent counts
    assert "unreached_since" not in outcome and "retry_after" not in outcome


async def test_an_agent_that_never_comes_up_fails_the_run_after_step_timeout(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _refuse(app, monkeypatch, 1000, NotSentError("remote dispatch transport error: ConnectError('refused')"))
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare(PASS), step_timeout_s=60)
    run_id = await _queue(app)
    t0 = datetime.now(UTC)
    body: dict[str, Any] = {}
    for i in range(30):
        body = await _tick(app, engine, run_id, t0 + timedelta(seconds=i * (NOT_REACHED_RETRY_S + 1)))
        if body["state"] != "running":
            break
    assert body["state"] == "failed", body
    assert body["reason"].startswith("echo: not reached in ") and "ConnectError" in body["reason"]
    step = body["steps"][0]
    assert step["state"] == "failed" and step["outcome"]["attempts"] == 0
    # Counted from the first refusal: about 60 s of tries, not two rounds of them.
    assert 4 <= len(seen) <= 7


async def test_a_dispatch_that_failed_after_sending_still_counts(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A ReadTimeout may have reached the agent, so the router sends it a cancel and
    # raises a plain DispatchError naming the outcome (issue 532), as here.
    sent = "remote dispatch transport error: ReadTimeout('timed out'); echo stopped it"
    _refuse(app, monkeypatch, 1000, DispatchError(sent))
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare(PASS))
    run_id = await _queue(app)
    t0 = datetime.now(UTC)
    body: dict[str, Any] = {}
    for i in range(8):
        body = await _tick(app, engine, run_id, t0 + timedelta(seconds=i))
        if body["state"] != "running":
            break
    assert body["state"] == "failed", body
    assert body["steps"][0]["outcome"]["attempts"] == 2
    # The cause is in the reason, not just "task failed" (issue 569).
    assert body["reason"] == f"echo: task failed: {sent}"


def _commands(first: tuple[int, str, str]) -> tuple[Any, list[list[str]]]:
    """A run_command whose first call returns `first`; later calls run the command."""
    calls: list[list[str]] = []

    async def fake(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        calls.append(argv)
        if len(calls) == 1:
            return first
        return await run_command(argv, **kw)

    return fake, calls


async def _drive_from(app: FastAPI, engine: ReviewEngine, run_id: str) -> dict[str, Any]:
    t = datetime.now(UTC)
    body: dict[str, Any] = {}
    for _ in range(10):
        body = await _tick(app, engine, run_id, t)
        if body["state"] != "running":
            break
        t += timedelta(seconds=NOT_REACHED_RETRY_S + 1)
    return body


@pytest.mark.parametrize(
    "rc", [-15, -2, -1, 143, 130, 129],
    ids=["SIGTERM", "SIGINT", "SIGHUP", "shell-SIGTERM", "shell-SIGINT", "shell-SIGHUP"],
)
async def test_a_prepare_a_stop_killed_is_not_an_attempt(app: FastAPI, rc: int) -> None:
    commands, calls = _commands((rc, "", "Terminated"))
    config = ReviewConfig(enabled=True, prepare_command=_prepare(PASS), seat_kinds={"echo": "prepass"})
    engine = ReviewEngine(app_state=app.state, config=config, github=FakeGitHub(), commands=commands)
    body = await _drive_from(app, engine, await _queue(app))
    assert body["state"] == "approved", body
    assert body["steps"][0]["outcome"]["attempts"] == 1
    assert len(calls) == 2


async def test_a_prepare_that_ended_while_the_engine_stops_is_not_an_attempt(app: FastAPI) -> None:
    calls: list[list[str]] = []
    engine: ReviewEngine

    async def commands(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        calls.append(argv)
        if len(calls) == 1:
            engine._stop.set()  # cabal began to stop while prepare ran
            return 1, "", "killed"
        engine._stop.clear()
        return await run_command(argv, **kw)

    config = ReviewConfig(enabled=True, prepare_command=_prepare(PASS), seat_kinds={"echo": "prepass"})
    engine = ReviewEngine(app_state=app.state, config=config, github=FakeGitHub(), commands=commands)
    body = await _drive_from(app, engine, await _queue(app))
    assert body["state"] == "approved", body
    assert body["steps"][0]["outcome"]["attempts"] == 1


@pytest.mark.parametrize("rc", [3, -9], ids=["exit-3", "SIGKILL"])
async def test_a_prepare_that_fails_on_its_own_still_counts(app: FastAPI, rc: int) -> None:
    commands, calls = _commands((rc, "", "boom"))
    config = ReviewConfig(enabled=True, prepare_command=_prepare(PASS), seat_kinds={"echo": "prepass"})
    engine = ReviewEngine(app_state=app.state, config=config, github=FakeGitHub(), commands=commands)
    body = await _drive_from(app, engine, await _queue(app))
    assert body["state"] == "approved", body
    assert body["steps"][0]["outcome"]["attempts"] == 2  # the failed prepare counted
    assert len(calls) == 2


async def test_a_prepare_failing_every_time_still_fails_after_two_attempts(app: FastAPI) -> None:
    engine, _ = _engine(app, FakeGitHub(), prepare_command=[sys.executable, "-c", "import sys; sys.exit(3)"])
    body = await _drive_from(app, engine, await _queue(app))
    assert body["state"] == "failed" and body["reason"].startswith("echo: prepare exited 3")
    assert body["steps"][0]["outcome"]["attempts"] == 2


async def test_a_prepare_that_a_real_sigterm_ended_is_not_an_attempt(app: FastAPI, tmp_path: Any) -> None:
    # The real signal path, through run_command: the first prepare kills itself.
    flag = tmp_path / "killed-once"
    payload = json.dumps({"workspace": "/tmp/ws-1", "brief": PASS, "metadata": {}})
    script = (
        "import os, pathlib, signal\n"
        f"flag = pathlib.Path({str(flag)!r})\n"
        "if not flag.exists():\n"
        "    flag.touch(); os.kill(os.getpid(), signal.SIGTERM)\n"
        f"print({payload!r})\n"
    )
    engine, calls = _engine(app, FakeGitHub(), prepare_command=[sys.executable, "-c", script])
    body = await _drive_from(app, engine, await _queue(app))
    assert body["state"] == "approved", body
    assert body["steps"][0]["outcome"]["attempts"] == 1
    assert len(calls) == 2


async def _interrupt(app: FastAPI, task_id: str, previous: str) -> None:
    """What a restart does to a task it cut off while `previous`."""
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(Conversation).where(Conversation.task_id == task_id).values(state=previous))
    assert await app.state.bookkeeper.fail_interrupted() >= 1


@pytest.mark.parametrize("previous, attempts", [("submitted", 0), ("working", 1)])
async def test_a_task_a_restart_cut_off_counts_only_once_sent(app: FastAPI, previous: str, attempts: int) -> None:
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare(PASS))
    run_id = await _queue(app)
    t0 = datetime.now(UTC)
    body = await _tick(app, engine, run_id, t0)
    await _interrupt(app, body["steps"][0]["task_id"], previous)
    await engine.tick(now=t0 + timedelta(seconds=1))
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "pending"
    assert step["outcome"]["attempts"] == attempts
    assert "interrupted by a restart" in step["outcome"]["last_error"]


async def test_a_not_reached_clock_from_before_a_restart_starts_again(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refuse(app, monkeypatch, 1000, NotSentError("remote dispatch transport error: ConnectError('refused')"))
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare(PASS), step_timeout_s=60)
    run_id = await _queue(app)
    old = (datetime.now(UTC) - timedelta(hours=2)).isoformat()  # stamped by the cabal before this one
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(
            update(ReviewStep).where(ReviewStep.run_id == run_id).values(outcome={"unreached_since": old})
        )
    t0 = datetime.now(UTC)
    await _tick(app, engine, run_id, t0)
    body = await _tick(app, engine, run_id, t0 + timedelta(seconds=1))
    assert body["state"] == "running", body  # not "not reached in 7200s"
    step = body["steps"][0]
    assert step["state"] == "pending" and step["outcome"]["unreached_since"] != old
