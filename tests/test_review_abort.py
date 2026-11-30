"""Seat tasks the review engine let go of (cabal issue 503): each is aborted,
the abort is checked, and a task far past step_timeout_s is flagged."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
import structlog
from fastapi import FastAPI
from sqlalchemy import select, update

from cabal.core import reviews as store
from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.db import open_session
from cabal.core.models import Conversation, ReviewStep
from cabal.core.review_engine import ABORT_GRACE_S, ReviewEngine
from tests.test_review_engine import (
    OTHER,
    REPO,
    SHA,
    FakeGitHub,
    _drive,
    _engine,
    _prepare,
    _queue,
    _run,
    _until_task_ends,
)

TIMEOUT = 100.0
VERDICT = "x\n## Verdict\n3 verified, 0 risky, 0 wrong"


class Seat:
    """A seat that runs one task at a time, as a daedalus seat does. The first
    task it gets holds the seat until it is released, or, with `heeds_abort`,
    until it is aborted: an in-process seat that reads the abort graph. One
    that doesn't stands for a seat cabal reaches over HTTP (issue 508)."""

    name = "echo"

    def __init__(self, app: FastAPI, *, heeds_abort: bool) -> None:
        self._abort = app.state.dispatch_router.abort_coordinator
        self._heeds = heeds_abort
        self._lock = asyncio.Lock()
        self.release = asyncio.Event()
        self.seen: list[str] = []

    async def handle_task(self, task: Task) -> Task:
        async with self._lock:
            self.seen.append(task.id)
            if len(self.seen) == 1:
                wait = self.release.wait()
                await (self._abort.guard(task.id, wait) if self._heeds else wait)
            reply = Message(role="agent", parts=[TextPart(text=VERDICT)])
            return Task(id=task.id, status=TaskStatus(state="completed", message=reply), metadata=task.metadata)


@pytest.fixture
def seat_kind(app: FastAPI, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Any:
    def install(*, heeds_abort: bool) -> Seat:
        seat = Seat(app, heeds_abort=heeds_abort)
        monkeypatch.setitem(app.state.dispatch_router._local, "echo", seat)
        request.addfinalizer(seat.release.set)
        return seat

    return install


def _recording_aborts(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(
        app.state.dispatch_router.abort_coordinator, "abort",
        lambda task_id, reason: sent.append((task_id, reason)) or 1,
    )
    return sent


async def _pin_working(app: FastAPI, task_id: str) -> None:
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(Conversation).where(Conversation.task_id == task_id).values(state="working"))


async def _started(app: FastAPI, engine: ReviewEngine, run_id: str) -> str:
    await engine.tick()
    task_id = (await _run(app, run_id))["steps"][0]["task_id"]
    assert task_id
    return str(task_id)


async def _backdate(app: FastAPI, task_id: str, seconds: float) -> None:
    """Make a task, and the step that names it, `seconds` older: the engine
    reads its own clock, but a retry's rows carry the real one."""
    delta = timedelta(seconds=seconds)
    async with open_session(app.state.sessionmaker) as session:
        row = await session.get(Conversation, task_id)
        assert row is not None
        row.created_at = _aware(row.created_at) - delta
        for step in (await session.execute(select(ReviewStep).where(ReviewStep.task_id == task_id))).scalars():
            if step.started_at is not None:
                step.started_at = _aware(step.started_at) - delta


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=UTC)


# ---- part 1: a stopped or timed-out step aborts its task, and checks it took ------------


async def test_a_head_move_stop_aborts_the_running_prepass_task(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The incident: the prepass attempt timed out, its task kept running, and
    # the retry found the head moved. The stop must tell that task to stop too.
    sent = _recording_aborts(app, monkeypatch)
    gh = FakeGitHub()
    engine, _ = _engine(app, gh, prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    run_id = await _queue(app)
    task_id = await _started(app, engine, run_id)
    await _until_task_ends(app, task_id)
    await _pin_working(app, task_id)  # a seat that never ended it
    await _backdate(app, task_id, TIMEOUT + 50)
    await engine.tick()  # timed out: aborted, and the step goes back to pending
    gh.head = OTHER
    await engine.tick()  # the retry finds the head moved
    body = await _run(app, run_id)
    assert body["state"] == "stopped" and body["reason"].startswith("head moved")
    assert sent == [(task_id, "review step timed out"), (task_id, "review run stopped")]
    aborts = body["steps"][0]["outcome"]["aborts"]
    assert [(a["task_id"], a["reason"]) for a in aborts] == [(task_id, "review run stopped")]
    await engine.tick()
    assert sent[2:] == []  # told once per change, not every tick


async def test_a_step_timeout_aborts_a_prepass_task(app: FastAPI, seat_kind: Any) -> None:
    seat = seat_kind(heeds_abort=True)
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    run_id = await _queue(app)
    task_id = await _started(app, engine, run_id)
    await _backdate(app, task_id, TIMEOUT + 50)
    with structlog.testing.capture_logs() as logs:
        await engine.tick()
        await _until_task_ends(app, task_id)
        await engine.tick()  # the retry is dispatched, and the abort is checked
    async with app.state.sessionmaker() as s:
        row = await s.get(Conversation, task_id)
    assert row is not None and row.state == "canceled"  # the seat's task ended
    step = (await _run(app, run_id))["steps"][0]
    entry = next(a for a in step["outcome"]["aborts"] if a["task_id"] == task_id)
    assert entry["reason"] == "review step timed out" and entry["took"] is True
    assert any(e["event"] == "review.abort_took" and e["task_id"] == task_id for e in logs)
    assert step["task_id"] not in (None, task_id)
    await _until_task_ends(app, step["task_id"])
    assert seat.seen == [task_id, step["task_id"]]  # the retry got the seat


async def test_a_timeout_abort_that_took_keeps_its_reason_when_the_run_stops(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The task ends between two ticks, after its timeout abort: the run's stop
    # must not claim that abort as its own.
    sent = _recording_aborts(app, monkeypatch)
    gh = FakeGitHub()
    engine, _ = _engine(app, gh, prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    run_id = await _queue(app)
    task_id = await _started(app, engine, run_id)
    await _until_task_ends(app, task_id)
    await _pin_working(app, task_id)
    await _backdate(app, task_id, TIMEOUT + 50)
    await engine.tick()  # timed out and aborted; still working
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(Conversation).where(Conversation.task_id == task_id).values(state="canceled"))
    gh.head = OTHER
    await engine.tick()  # the retry finds the head moved
    body = await _run(app, run_id)
    assert body["state"] == "stopped"
    assert sent == [(task_id, "review step timed out")]
    assert [(a["task_id"], a["reason"], a.get("took")) for a in body["steps"][0]["outcome"]["aborts"]] == [
        (task_id, "review step timed out", True)
    ]


async def test_an_abort_that_does_not_take_is_logged_and_the_step_marked(app: FastAPI, seat_kind: Any) -> None:
    seat_kind(heeds_abort=False)
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    run_id = await _queue(app)
    task_id = await _started(app, engine, run_id)
    await _backdate(app, task_id, TIMEOUT + 50)
    with structlog.testing.capture_logs() as logs:
        await engine.tick()
        t1 = datetime.now(UTC)
        await engine.tick(now=t1 + timedelta(seconds=ABORT_GRACE_S / 2))
        early = [e for e in logs if e["event"] == "review.abort_not_taken"]
        await engine.tick(now=t1 + timedelta(seconds=ABORT_GRACE_S + 1))
        await engine.tick(now=t1 + timedelta(seconds=ABORT_GRACE_S + 2))
    assert early == []  # not before the grace is over
    failed = [e for e in logs if e["event"] == "review.abort_not_taken"]
    assert [e["task_id"] for e in failed] == [task_id]  # once
    assert failed[0]["reason"] == "review step timed out"
    step = (await _run(app, run_id))["steps"][0]
    entry = next(a for a in step["outcome"]["aborts"] if a["task_id"] == task_id)
    assert entry["took"] is False


async def test_a_late_end_after_an_abort_not_taken_flips_the_mark(app: FastAPI, seat_kind: Any) -> None:
    seat = seat_kind(heeds_abort=False)
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    run_id = await _queue(app)
    task_id = await _started(app, engine, run_id)
    await _backdate(app, task_id, TIMEOUT + 50)
    await engine.tick()
    t1 = datetime.now(UTC)
    await engine.tick(now=t1 + timedelta(seconds=ABORT_GRACE_S + 1))
    step = (await _run(app, run_id))["steps"][0]
    assert next(a for a in step["outcome"]["aborts"] if a["task_id"] == task_id)["took"] is False
    seat.release.set()  # the seat finally lets it go
    await _until_task_ends(app, task_id)
    await engine.tick(now=t1 + timedelta(seconds=ABORT_GRACE_S + 2))
    step = (await _run(app, run_id))["steps"][0]
    assert next(a for a in step["outcome"]["aborts"] if a["task_id"] == task_id)["took"] is True


async def test_a_later_run_on_the_seat_is_not_queued_behind_an_aborted_task(app: FastAPI, seat_kind: Any) -> None:
    seat = seat_kind(heeds_abort=True)
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    first = await _queue(app)
    held = await _started(app, engine, first)
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, first)
        assert run is not None
        # The store only, not the route: the engine's own check must stop the seat.
        assert await store.cancel_run(session, run, reason="by hand") == [held]
    async with open_session(app.state.sessionmaker) as session:
        second, _ = await store.create_run(session, repo=REPO, pr=140, sha=SHA, seats=["echo"])
        second_id = second.id
    body = await _drive(app, engine, second_id)
    assert body["state"] == "approved", body
    assert seat.seen[0] == held and len(seat.seen) == 2
    await engine.tick()
    stopped = (await _run(app, first))["steps"][0]
    assert stopped["outcome"]["aborts"] == [
        {"task_id": held, "reason": "review run canceled", "at": stopped["outcome"]["aborts"][0]["at"], "took": True}
    ]


async def test_a_let_go_scheduled_task_is_aborted(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    # Live means submitted, working or scheduled: a task the run let go of
    # while it still waited to start is aborted too, and counts as not taken.
    sent = _recording_aborts(app, monkeypatch)
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    run_id = await _queue(app)
    task_id = await _started(app, engine, run_id)
    await _until_task_ends(app, task_id)
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(Conversation).where(Conversation.task_id == task_id).values(state="scheduled"))
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        assert await store.cancel_run(session, run, reason="by hand") == [task_id]
    t0 = datetime.now(UTC)
    with structlog.testing.capture_logs() as logs:
        await engine.tick(now=t0)
        await engine.tick(now=t0 + timedelta(seconds=ABORT_GRACE_S + 1))
    assert sent == [(task_id, "review run canceled")]
    entry = (await _run(app, run_id))["steps"][0]["outcome"]["aborts"][0]
    assert (entry["task_id"], entry["reason"], entry["took"]) == (task_id, "review run canceled", False)
    assert [e["task_id"] for e in logs if e["event"] == "review.abort_not_taken"] == [task_id]


async def test_a_running_step_in_a_running_run_is_not_aborted(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _recording_aborts(app, monkeypatch)
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    run_id = await _queue(app)
    task_id = await _started(app, engine, run_id)
    await _until_task_ends(app, task_id)
    await _pin_working(app, task_id)
    await engine.tick()
    await engine.tick()
    # The step's task is live and its run is still running, so no tick aborts it.
    assert sent == []


# ---- part 2: a task far past step_timeout_s is flagged ------------------------------


async def test_an_overdue_task_is_flagged(app: FastAPI, seat_kind: Any) -> None:
    seat = seat_kind(heeds_abort=False)
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    run_id = await _queue(app)
    task_id = await _started(app, engine, run_id)
    await _backdate(app, task_id, TIMEOUT + 50)
    with structlog.testing.capture_logs() as logs:
        await engine.tick()  # timed out, not yet overdue
        before = [e for e in logs if e["event"] == "review.task_overdue"]
        await _backdate(app, task_id, TIMEOUT)  # now 2 * TIMEOUT + 50 old
        await engine.tick()  # the retry is dispatched, behind the wedged task
        await engine.tick()
    assert before == []
    flagged = [e for e in logs if e["event"] == "review.task_overdue"]
    assert [e["task_id"] for e in flagged] == [task_id]  # once, and not the retry
    assert flagged[0]["seat"] == "echo" and flagged[0]["run_id"] == run_id
    step = (await _run(app, run_id))["steps"][0]
    assert step["outcome"]["overdue"] == [task_id]
    seat.release.set()  # the aborted task ends late
    await _until_task_ends(app, task_id)
    await engine.tick()
    assert task_id not in engine._overdue


async def test_an_overdue_task_that_ends_without_an_abort_is_dropped(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A fresh engine never aborted the task, so only the overdue check itself
    # can see that it ended and forget it.
    _recording_aborts(app, monkeypatch)
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    run_id = await _queue(app)
    task_id = await _started(app, engine, run_id)
    await _until_task_ends(app, task_id)
    await _pin_working(app, task_id)
    await _backdate(app, task_id, 2 * TIMEOUT + 50)
    fresh, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    await fresh._check_overdue(datetime.now(UTC))
    assert fresh._overdue == {task_id} and not fresh._aborts
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(Conversation).where(Conversation.task_id == task_id).values(state="completed"))
    await fresh._check_seats(datetime.now(UTC))
    assert fresh._overdue == set()


async def test_an_overdue_task_is_found_by_its_row_after_an_engine_restart(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recording_aborts(app, monkeypatch)
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    run_id = await _queue(app)
    task_id = await _started(app, engine, run_id)
    await _until_task_ends(app, task_id)
    await _pin_working(app, task_id)
    await _backdate(app, task_id, TIMEOUT + 50)
    await engine.tick()  # timed out; its step forgets the task
    assert (await _run(app, run_id))["steps"][0]["task_id"] is None
    await _backdate(app, task_id, TIMEOUT)
    fresh, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=TIMEOUT)
    with structlog.testing.capture_logs() as logs:
        await fresh._check_seats(datetime.now(UTC))
    flagged = [e for e in logs if e["event"] == "review.task_overdue"]
    assert [e["task_id"] for e in flagged] == [task_id]
    assert flagged[0]["run_id"] is None  # no step names it any more: logged only


def test_review_list_marks_an_abort_not_taken_and_an_overdue_task(capsys: pytest.CaptureFixture[str]) -> None:
    from cabal.cli.main import _print_run

    _print_run({
        "id": "r1", "repo": REPO, "pr": 204, "sha": SHA, "round": 1, "state": "stopped", "reason": "head moved",
        "steps": [
            {"idx": 0, "seat": "temperance", "state": "stopped", "task_id": None, "outcome": {
                "aborts": [
                    {"task_id": "8c7e5336", "reason": "review run stopped", "at": "x", "took": False},
                    {"task_id": "aaaa", "reason": "review step timed out", "at": "x", "took": True},
                ],
                "overdue": ["8c7e5336"],
            }},
            {"idx": 1, "seat": "prudence", "state": "skipped", "task_id": None, "outcome": None},
        ],
    })
    out = capsys.readouterr().out
    assert "! task 8c7e5336 is overdue" in out
    assert "! task 8c7e5336 did not stop when aborted (review run stopped)" in out
    assert "aaaa did not stop" not in out
    assert out.count("!") == 2
