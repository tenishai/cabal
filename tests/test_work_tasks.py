"""An issue is claimed by the dispatch that does it, and let go when that task settles (cabal issue 581)."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import func, select, text

from cabal.core import work
from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.db import open_session
from cabal.core.models import Conversation, MeterSpend, WorkIssue
from cabal.core.work_tasks import Keeper, outcome_of
from tests.test_agent_wait import _remote
from tests.test_concurrency_key import _Gated, _task_id
from tests.test_concurrency_key import _v1 as _send
from tests.test_run_tree import (  # noqa: F401
    DOORS,
    _accepted,
    _colleague,
    _operator,
    _Recorder,
    _row,
    recorder,
)
from tests.test_schedule import _until_state


async def _plan(app: FastAPI, *keys: str, needs: dict[str, list[str]] | None = None) -> dict[str, str]:
    """An approved plan's issue ids by key, and the plan's id under `plan`."""
    issues = [
        work.NewIssue(
            key=k, title=f"Issue {k}", brief="b", acceptance=[{"text": "t", "verify": "v"}], done_kind="pr_merged",
            repo="o/r", needs=(needs or {}).get(k, []),
        )
        for k in keys
    ]
    async with open_session(app.state.sessionmaker) as s:
        plan = await work.propose(s, title="P", goal="g", issues=issues, by="primus")
        await work.approve(s, plan.id, digest=plan.digest, by="rich")
        return {"plan": plan.id, **dict(zip(keys, [i.id for i in await work.plan_issues(s, plan.id)], strict=True))}


async def _issue(app: FastAPI, issue_id: str) -> WorkIssue:
    async with open_session(app.state.sessionmaker) as s:
        return await work.get_issue(s, issue_id)


async def _until_issue(app: FastAPI, issue_id: str, state: str) -> WorkIssue:
    for _ in range(200):
        if (found := await _issue(app, issue_id)).state == state:
            return found
        await asyncio.sleep(0.02)
    raise AssertionError(f"the issue is {found.state}, not {state}")


async def _count(app: FastAPI) -> int:
    async with open_session(app.state.sessionmaker) as s:
        return (await s.execute(select(func.count()).select_from(Conversation))).scalar_one()


# ---- claiming -------------------------------------------------------------------


@pytest.mark.parametrize("door", list(DOORS))
async def test_a_dispatch_claims_its_issue_on_every_door(app, client, recorder, door) -> None:  # noqa: F811
    ids = await _plan(app, "a")
    _, resp = await DOORS[door](client, await _operator(app), {"cabal_work_issue": ids["a"]})
    assert _accepted(door, resp), resp
    await _until_issue(app, ids["a"], "in_review")
    async with open_session(app.state.sessionmaker) as s:
        events = [e for e in await work.history(s, ids["plan"], ids["a"]) if e.event_type in ("claimed", "released")]
        [row] = (await s.execute(select(Conversation).where(Conversation.work_issue_id == ids["a"]))).scalars()
    assert [e.event_type for e in events] == ["claimed", "released"]
    assert events[0].changes["task_id"] == row.task_id == events[1].detail["task"]
    assert events[0].actor == "operator:test-operator"


@pytest.mark.parametrize("door", list(DOORS))
async def test_a_claim_that_is_refused_sends_nothing(app, client, recorder, door) -> None:  # noqa: F811
    ids = await _plan(app, "a", "b", needs={"b": ["a"]})
    before = await _count(app)
    _, resp = await DOORS[door](client, await _operator(app), {"cabal_work_issue": ids["b"]})
    said = resp if door == "stream" else resp.text
    assert not _accepted(door, resp)
    assert "no task was sent" in said and "Issue a" in said
    if door == "rest":
        assert resp.status_code == 409
    assert recorder.seen == [] and await _count(app) == before
    assert app.state.dispatch_router.running.list() == []
    assert (await _issue(app, ids["b"])).state == "open"


async def test_an_unknown_issue_is_refused(app, client, recorder) -> None:  # noqa: F811
    body = await _send(client, await _operator(app), {"cabal_work_issue": "ghost"})
    assert "no issue 'ghost'" in body["error"]["message"] and recorder.seen == []
    body = await _send(client, await _operator(app), {"cabal_work_issue": 7})
    assert body["error"]["code"] == -32602


async def test_only_an_operator_can_claim(app, client, recorder) -> None:  # noqa: F811
    ids = await _plan(app, "a")
    task_id = _task_id(await _send(client, await _colleague(app), {"cabal_work_issue": ids["a"]}))
    row = await _until_state(app, task_id, "completed")
    assert row.work_issue_id is None and (await _issue(app, ids["a"])).state == "open"


async def test_two_dispatches_at_once_start_one_task(app: FastAPI, client: AsyncClient) -> None:
    ids = await _plan(app, "a")
    app.state.dispatch_router.register_local(gated := _Gated())
    token = await _operator(app)
    bodies = await asyncio.gather(*(_send(client, token, {"cabal_work_issue": ids["a"]}) for _ in range(4)))
    [won] = [b for b in bodies if "result" in b]
    for lost in (b for b in bodies if "error" in b):
        assert f"task {_task_id(won)} (echo) already holds" in lost["error"]["message"]
    gated.finish(_task_id(won))
    await _until_issue(app, ids["a"], "in_review")
    assert gated.started == [_task_id(won)]


async def test_a_scheduled_task_holds_its_issue_until_it_is_canceled(app, client, recorder) -> None:  # noqa: F811
    ids = await _plan(app, "a")
    later = (datetime.now(UTC) + timedelta(minutes=30)).isoformat()
    token = await _operator(app)
    task_id = _task_id(await _send(client, token, {"cabal_work_issue": ids["a"], "cabal_not_before": later}))
    held = await _issue(app, ids["a"])
    assert (held.state, held.task_id) == ("claimed", task_id)
    await client.post(
        "/agents/echo/a2a", json={"jsonrpc": "2.0", "id": 1, "method": "CancelTask", "params": {"id": task_id}},
        headers={"A2A-Version": "1.0", "Authorization": f"Bearer {token}"},
    )
    assert (await _until_issue(app, ids["a"], "open")).failed_tries == 0


async def test_a_scheduled_task_starts_under_the_claim_it_already_holds(app, client, recorder) -> None:  # noqa: F811
    await app.state.scheduler.stop()
    ids = await _plan(app, "a")
    when = datetime.now(UTC) + timedelta(minutes=5)
    task_id = _task_id(
        await _send(client, await _operator(app), {"cabal_work_issue": ids["a"], "cabal_not_before": when.isoformat()})
    )
    assert await app.state.scheduler.tick(now=when + timedelta(seconds=1)) == 1
    await _until_state(app, task_id, "completed")
    await _until_issue(app, ids["a"], "in_review")


# ---- continuing -----------------------------------------------------------------


class _Waits:
    """An `echo` that stops to wait on its first turn, and finishes on its next."""

    name = "echo"

    def __init__(self, on: str | None) -> None:
        self.on = on

    async def handle_task(self, task: Task) -> Task:
        done = "cabal_continues" in task.metadata
        waiting: dict[str, Any] = {
            "condition": "the build", "until": (datetime.now(UTC) + timedelta(minutes=20)).isoformat(),
        }
        if self.on is not None:
            waiting["on_tasks"] = {"ids": [self.on], "event": "settled", "mode": "all"}
        return Task(
            id=task.id, contextId=task.context_id,
            status=TaskStatus(
                state="completed" if done else "input-required",
                message=Message(role="agent", parts=[TextPart(text="ok")]),
            ),
            metadata={} if done else {"cabal_reason_code": 705, "cabal_waiting": waiting},
        )


@pytest.mark.parametrize("on_tasks", [False, True])
async def test_a_task_that_waits_keeps_its_issue(app: FastAPI, client: AsyncClient, on_tasks: bool) -> None:
    ids = await _plan(app, "a")
    token = await _operator(app)
    await app.state.scheduler.stop()
    waited: str | None = None
    if on_tasks:
        async with open_session(app.state.sessionmaker) as s:
            waited = str(uuid.uuid4())
            s.add(Conversation(
                task_id=waited, target_agent="echo", target_generation=1, state="working", caller_agent="agent:echo",
            ))
    app.state.dispatch_router.register_local(_Waits(waited))
    first = _task_id(await _send(client, token, {"cabal_work_issue": ids["a"]}))
    row = await _until_state(app, first, "completed")
    await app.state.notifier.idle()
    second = row.result_json["metadata"]["cabal_continued_by"]
    held = await _issue(app, ids["a"])
    assert (held.state, held.task_id) == ("claimed", second)
    assert (await _row(app, second)).work_issue_id == ids["a"]
    # The first task ending again, or late, takes nothing from the second.
    await app.state.work_keeper.release(first)
    assert await app.state.work_keeper.sweep() == 0
    assert (await _issue(app, ids["a"])).task_id == second

    await app.state.scheduler.tick(now=datetime.now(UTC) + timedelta(minutes=25))
    await _until_state(app, second, "completed")
    await _until_issue(app, ids["a"], "in_review")


# ---- how it ended ---------------------------------------------------------------


async def test_a_task_never_sent_is_not_a_try_and_three_pause_the_plan(app: FastAPI, client: AsyncClient) -> None:
    ids = await _plan(app, "a", "b")
    agents = await _remote(app, "echo")
    token = await _operator(app)
    for key in ("a", "b", "a"):
        await _send(client, token, {"cabal_work_issue": ids[key]})
        assert (await _until_issue(app, ids[key], "open")).failed_tries == 0
    async with open_session(app.state.sessionmaker) as s:
        assert "3 tasks in a row" in (await work.get_plan(s, ids["plan"])).paused_reason
    agents.up.add("echo")
    refused = await _send(client, token, {"cabal_work_issue": ids["b"]})
    assert "the plan is paused" in refused["error"]["message"]


async def _ended(app: FastAPI, issue_id: str, state: str, result: dict[str, Any] | None = None, *, start: bool = True) -> str:
    """A task that holds `issue_id` and ended without anyone releasing it."""
    task_id = str(uuid.uuid4())
    async with open_session(app.state.sessionmaker) as s:
        s.add(Conversation(
            task_id=task_id, target_agent="echo", target_generation=1, state=state, work_issue_id=issue_id,
            result_json=result, created_at=datetime.now(UTC),
        ))
        if start:
            await s.flush()
            await s.execute(
                text("INSERT INTO events (task_id, event_type, payload_json) VALUES (:t, 'dispatch_start', '{}')"),
                {"t": task_id},
            )
        await work.claim(s, issue_id, task_id=task_id, owner="echo", by="t")
    return task_id


def _result(state: str, said: str = "", **metadata: Any) -> dict[str, Any]:
    message = Message(role="agent", parts=[TextPart(text=said)]) if said else None
    return Task(id="x", status=TaskStatus(state=state, message=message), metadata=metadata).model_dump(
        by_alias=True, exclude_none=True
    )


@pytest.mark.parametrize(
    ("state", "result", "start", "outcome", "reason"),
    [
        ("completed", None, True, work.COMPLETED, "completed"),
        ("canceled", None, True, work.STOPPED, "canceled"),
        ("failed", _result("failed", "tests hang"), True, work.FAILED, "tests hang"),
        ("rejected", None, True, work.FAILED, "rejected"),
        ("failed", _result("failed", cabal_interrupted=True), True, work.STOPPED, "restarted"),
        ("failed", _result("failed", "token expired"), False, work.OUTAGE, "never sent: token expired"),
    ],
)
async def test_how_a_task_ended_decides_what_it_counts_as(app, state, result, start, outcome, reason) -> None:
    ids = await _plan(app, "a")
    task_id = await _ended(app, ids["a"], state, result, start=start)
    async with open_session(app.state.sessionmaker) as s:
        got = await outcome_of(s, await s.get(Conversation, task_id))
    assert got[0] == outcome and reason in got[1]


@pytest.mark.parametrize(
    ("spend", "outcome"),
    [
        (None, work.OUTAGE),  # the provider was unreachable: the meter keeps no row
        ({"calls": 3}, work.OUTAGE),  # it answered with errors only
        ({"calls": 1, "output_tokens": 5}, work.FAILED),
        ({"calls": 1, "unmeasured_calls": 1}, work.FAILED),
        ({"kind": "ambiguous", "task_id": "", "calls": 1, "output_tokens": 5}, work.FAILED),
    ],
)
async def test_a_metered_agent_no_model_answered_is_an_outage(app, spend, outcome) -> None:
    ids = await _plan(app, "a")
    task_id = await _ended(app, ids["a"], "failed", _result("failed", "api error"))
    async with open_session(app.state.sessionmaker) as s:
        if spend is not None:
            s.add(MeterSpend(**{"id": "m", "agent": "echo", "kind": "task", "task_id": task_id, **spend}))
            await s.flush()
        row = await s.get(Conversation, task_id)
        assert (await outcome_of(s, row, lambda agent: agent == "echo"))[0] == outcome
        assert (await outcome_of(s, row, lambda agent: False))[0] == work.FAILED  # not metered: can't tell


# ---- repairing ------------------------------------------------------------------


async def test_a_release_nobody_made_is_made_by_the_next_pass(app: FastAPI) -> None:
    ids = await _plan(app, "a", "b", "c")
    await _ended(app, ids["a"], "failed", _result("failed", "it broke"))
    running = await _ended(app, ids["b"], "working")
    asking = await _ended(app, ids["c"], "input-required")
    keeper = Keeper(app.state.sessionmaker)
    assert await keeper.sweep() == 1
    assert await keeper.sweep() == 0
    async with open_session(app.state.sessionmaker) as s:
        view = await work.view(s, await work.get_plan(s, ids["plan"]))
    assert [(i["state"], i["task_id"]) for i in view["issues"]] == [("open", None), ("claimed", running), ("claimed", asking)]
    assert view["issues"][0]["failures"] == ["it broke"]


async def test_a_task_with_a_child_still_running_keeps_its_issue(app: FastAPI) -> None:
    ids = await _plan(app, "a")
    parent = await _ended(app, ids["a"], "completed")
    async with open_session(app.state.sessionmaker) as s:
        s.add(Conversation(
            task_id="child", target_agent="echo", target_generation=1, state="working", parent_task_id=parent,
        ))
    assert await app.state.work_keeper.sweep() == 0
    async with open_session(app.state.sessionmaker) as s:
        (await s.get(Conversation, "child")).state = "completed"
    await app.state.notifier.settled("child")  # the child's end settles its parent
    assert (await _issue(app, ids["a"])).state == "in_review"


async def test_a_restart_lets_go_of_what_it_cut_off(app: FastAPI) -> None:
    ids = await _plan(app, "a")
    await _ended(app, ids["a"], "working")
    await app.state.bookkeeper.fail_interrupted()
    await app.state.work_keeper.sweep()
    row = await _issue(app, ids["a"])
    assert (row.state, row.failed_tries) == ("open", 0)


@pytest.mark.parametrize("breaks", ["work.claim", "flush"])
async def test_a_stop_while_the_row_is_written_leaves_neither(app, client, recorder, monkeypatch, breaks) -> None:  # noqa: F811
    ids = await _plan(app, "a")
    before = await _count(app)
    real = work.claim

    async def claim_then_stop(*args: Any, **kw: Any) -> None:
        if breaks == "flush":
            await real(*args, **kw)  # the claim is written, then the transaction dies
        raise RuntimeError("stopped here")

    monkeypatch.setattr(work, "claim", claim_then_stop)
    with pytest.raises(RuntimeError):
        await _send(client, await _operator(app), {"cabal_work_issue": ids["a"]})
    monkeypatch.undo()
    assert await _count(app) == before and recorder.seen == []
    assert (await _issue(app, ids["a"])).state == "open"
    task_id = _task_id(await _send(client, await _operator(app), {"cabal_work_issue": ids["a"]}))
    await _until_state(app, task_id, "completed")


async def test_an_issue_shows_what_its_tasks_spent(app: FastAPI) -> None:
    ids = await _plan(app, "a", "b")
    first = await _ended(app, ids["a"], "failed", _result("failed", "one"))
    await app.state.work_keeper.sweep()
    second = await _ended(app, ids["a"], "working")
    async with open_session(app.state.sessionmaker) as s:
        for n, task_id in enumerate((first, second)):
            s.add(MeterSpend(
                id=f"m{n}", agent="echo", kind="task", task_id=task_id, calls=1, input_tokens=100, output_tokens=10,
            ))
    async with open_session(app.state.sessionmaker) as s:
        view = await work.view(s, await work.get_plan(s, ids["plan"]))
    assert [i["tokens"] for i in view["issues"]] == [220, 0]


async def test_a_remote_agent_that_answers_does_the_issue(app: FastAPI, client: AsyncClient) -> None:
    ids = await _plan(app, "a")
    (await _remote(app, "echo")).up.add("echo")
    await _send(client, await _operator(app), {"cabal_work_issue": ids["a"]})
    await _until_issue(app, ids["a"], "in_review")

