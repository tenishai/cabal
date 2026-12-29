"""An operator's dispatch joins a task tree, and the tree can be read (cabal issue 533).

`cabal_parent_task` and `cabal_root_budget` are dropped from every caller but the
operator (#401). From an operator-scope token, every door keeps them: the task is
recorded under the named task (`conversations.parent_task_id`), and a root keeps its
budget (`conversations.root_budget`). A parent cabal has no row for is refused, not
dropped. `GET /admin/tasks/{id}/tree` reads a root's budget, spend and open tasks.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient

from cabal.core.a2a.inbound import OPERATOR_DECLARED, inbound_metadata
from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.auth.jwt import mint
from cabal.core.auth.keys import load_active_signing_key
from cabal.core.bulletin import store as bulletin_store
from cabal.core.db import open_session
from cabal.core.models import Conversation, MeterSpend


class _Recorder:
    name = "echo"

    def __init__(self) -> None:
        self.seen: list[Task] = []

    async def handle_task(self, task: Task) -> Task:
        self.seen.append(task)
        return Task(
            id=task.id,
            contextId=task.context_id,
            status=TaskStatus(state="completed", message=Message(role="agent", parts=[TextPart(text="ok")])),
            metadata={},
        )

    async def astream_task(self, task: Task):
        self.seen.append(task)
        yield "ok"


async def _token(app: FastAPI, scope: str, sub: str) -> str:
    async with open_session(app.state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=app.state.master_key)
    assert stored is not None
    return mint(signing_key=stored, sub=sub, aud="cabal-core", scope=[scope], ttl_seconds=3600)


async def _operator(app: FastAPI) -> str:
    return await _token(app, "operator", "operator:test-operator")


async def _colleague(app: FastAPI) -> str:
    return await _token(app, "colleague", "agent:alice")


async def _row(app: FastAPI, task_id: str) -> Conversation | None:
    async with open_session(app.state.sessionmaker) as session:
        return await session.get(Conversation, task_id)


async def _add_row(app: FastAPI, task_id: str, state: str = "completed", **kw: Any) -> None:
    async with app.state.sessionmaker() as s:
        echo = await bulletin_store.get_active(s, "echo")
        assert echo is not None
        s.add(Conversation(task_id=task_id, target_agent="echo", target_generation=echo.generation,
                           state=state, **kw))
        await s.commit()


@pytest.fixture
def recorder(app: FastAPI) -> _Recorder:
    rec = _Recorder()
    app.state.dispatch_router.register_local(rec)
    return rec


# ---- the four doors -------------------------------------------------------------------


async def _rest(client: AsyncClient, token: str, metadata: dict[str, Any]) -> tuple[str, Any]:
    task_id = str(uuid.uuid4())
    task = {"id": task_id, "status": {"state": "submitted", "message": {
        "role": "user", "parts": [{"kind": "text", "text": "hi"}]}}, "metadata": metadata}
    r = await client.post("/a2a/tasks", json={"target": "echo", "task": task},
                          headers={"Authorization": f"Bearer {token}"})
    return task_id, r


async def _jsonrpc(client: AsyncClient, token: str, metadata: dict[str, Any]) -> tuple[str | None, Any]:
    envelope = {"jsonrpc": "2.0", "id": "r-1", "method": "message/send", "params": {
        "message": {"role": "user", "parts": [{"kind": "text", "text": "hi"}]}, "metadata": metadata}}
    r = await client.post("/agents/echo", json=envelope, headers={"Authorization": f"Bearer {token}"})
    result = r.json().get("result")
    return (result or {}).get("id"), r


async def _stream(client: AsyncClient, token: str, metadata: dict[str, Any]) -> tuple[None, str]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "message/stream", "params": {
        "message": {"role": "user", "parts": [{"kind": "text", "text": "hi"}]}, "metadata": metadata}}
    async with client.stream("POST", "/agents/echo/stream", json=body,
                             headers={"Authorization": f"Bearer {token}"}) as resp:
        text = "".join([chunk async for chunk in resp.aiter_text()])
    return None, text


async def _v1(client: AsyncClient, token: str, metadata: dict[str, Any]) -> tuple[str | None, Any]:
    params = {"message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [{"text": "hi"}]},
              "metadata": metadata}
    r = await client.post("/agents/echo/a2a",
                          json={"jsonrpc": "2.0", "id": 7, "method": "SendMessage", "params": params},
                          headers={"A2A-Version": "1.0", "Authorization": f"Bearer {token}"})
    result = r.json().get("result")
    return (result or {}).get("task", {}).get("id"), r


DOORS = {"rest": _rest, "jsonrpc": _jsonrpc, "stream": _stream, "v1": _v1}


def _accepted(door: str, resp: Any) -> bool:
    if door == "stream":
        return "status-update" in resp and "event: error" not in resp
    if door == "rest":
        return bool(resp.status_code == 200)
    return resp.status_code == 200 and resp.json().get("error") is None


def _refused_text(door: str, resp: Any) -> str:
    if door == "stream":
        assert "event: error" in resp, resp
        return str(resp)
    if door == "rest":
        assert resp.status_code == 400, resp.text
        return str(resp.json()["detail"])
    body = resp.json()
    assert body.get("error") is not None, body
    assert body["error"]["code"] == -32602
    return str(body["error"]["message"])


@pytest.mark.asyncio
@pytest.mark.parametrize("door", list(DOORS))
async def test_an_operator_dispatch_lands_under_the_named_task(
    app: FastAPI, client: AsyncClient, recorder: _Recorder, door: str
) -> None:
    await _add_row(app, "root-1", root_budget=500)
    _, resp = await DOORS[door](client, await _operator(app), {"cabal_parent_task": "root-1"})
    assert _accepted(door, resp), resp if door == "stream" else resp.text
    task = recorder.seen[-1]
    assert task.metadata["cabal_parent_task"] == "root-1"
    row = await _row(app, task.id)
    assert row is not None and row.parent_task_id == "root-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("door", list(DOORS))
async def test_an_operator_root_keeps_its_budget(
    app: FastAPI, client: AsyncClient, recorder: _Recorder, door: str
) -> None:
    _, resp = await DOORS[door](client, await _operator(app), {"cabal_root_budget": 1234})
    assert _accepted(door, resp)
    row = await _row(app, recorder.seen[-1].id)
    assert row is not None and row.root_budget == 1234 and row.parent_task_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("door", list(DOORS))
async def test_a_non_operator_parent_and_budget_are_still_dropped(
    app: FastAPI, client: AsyncClient, recorder: _Recorder, door: str
) -> None:
    await _add_row(app, "root-1")
    _, resp = await DOORS[door](
        client, await _colleague(app), {"cabal_parent_task": "root-1", "cabal_root_budget": 10}
    )
    assert _accepted(door, resp)
    task = recorder.seen[-1]
    assert "cabal_parent_task" not in task.metadata and "cabal_root_budget" not in task.metadata
    row = await _row(app, task.id)
    assert row is not None and row.parent_task_id is None and row.root_budget is None


@pytest.mark.asyncio
@pytest.mark.parametrize("door", list(DOORS))
async def test_an_operator_naming_an_unrecorded_task_is_refused(
    app: FastAPI, client: AsyncClient, recorder: _Recorder, door: str
) -> None:
    _, resp = await DOORS[door](client, await _operator(app), {"cabal_parent_task": "no-such-task"})
    assert "not a task cabal has recorded" in _refused_text(door, resp)
    assert recorder.seen == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "metadata, why",
    [
        ({"cabal_root_budget": 0}, "positive integer"),
        ({"cabal_root_budget": "lots"}, "positive integer"),
        ({"cabal_root_budget": True}, "positive integer"),
        ({"cabal_root_budget": 10, "cabal_parent_task": "root-1"}, "for a root task"),
        ({"cabal_parent_task": ""}, "a task id"),
    ],
)
async def test_bad_operator_keys_are_refused(
    app: FastAPI, client: AsyncClient, recorder: _Recorder, metadata: dict[str, Any], why: str
) -> None:
    await _add_row(app, "root-1")
    _, resp = await _rest(client, await _operator(app), metadata)
    assert why in _refused_text("rest", resp)
    assert recorder.seen == []


def test_operator_keys_survive_the_filter_only_for_the_operator() -> None:
    sent = {"cabal_parent_task": "p", "cabal_root_budget": 5, "cabal_token_budget": 9}
    assert OPERATOR_DECLARED == {"cabal_parent_task", "cabal_root_budget", "cabal_concurrency_key", "cabal_work_issue"}
    assert inbound_metadata(sent) == {}
    assert inbound_metadata(sent, operator=True) == {"cabal_parent_task": "p", "cabal_root_budget": 5}


# ---- the tree route -------------------------------------------------------------------


async def _spend(app: FastAPI, task_id: str, root_id: str, inp: int, out: int, cw: int, cr: int) -> None:
    async with app.state.sessionmaker() as s:
        s.add(MeterSpend(id=uuid.uuid4().hex, agent="wright1", kind="task", task_id=task_id, root_id=root_id,
                         calls=1, refused_calls=0, input_tokens=inp, output_tokens=out,
                         cache_write_tokens=cw, cache_read_tokens=cr))
        await s.commit()


@pytest.mark.asyncio
async def test_the_tree_route_reads_spend_and_open_descendants(app: FastAPI, client: AsyncClient) -> None:
    await _add_row(app, "root-1", state="completed", root_budget=1000)
    await _add_row(app, "wake-1", state="completed", parent_task_id="root-1")
    await _add_row(app, "leg-1", state="working", parent_task_id="wake-1")
    await _add_row(app, "leg-2", state="completed", parent_task_id="root-1")
    await _add_row(app, "later", state="scheduled", parent_task_id="root-1")
    await _add_row(app, "elsewhere", state="working")
    await _spend(app, "leg-1", "root-1", 10, 5, 100, 200)
    await _spend(app, "leg-2", "root-1", 1, 2, 3, 4)
    await _spend(app, "x", "other-root", 999, 999, 0, 0)

    r = await client.get("/admin/tasks/leg-1/tree", headers={"Authorization": f"Bearer {await _operator(app)}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["root_id"] == "root-1" and body["root_budget"] == 1000 and body["root_state"] == "completed"
    assert body["spend"] == {"input_tokens": 11, "output_tokens": 7, "cache_write_tokens": 103,
                             "cache_read_tokens": 204, "calls": 2, "refused_calls": 0,
                             "unmeasured_calls": 0}
    assert sorted((o["task_id"], o["state"], o["agent"]) for o in body["open"]) == [
        ("later", "scheduled", "echo"), ("leg-1", "working", "echo")]


@pytest.mark.asyncio
async def test_the_tree_route_is_operator_only(app: FastAPI, client: AsyncClient) -> None:
    await _add_row(app, "root-1")
    r = await client.get("/admin/tasks/root-1/tree", headers={"Authorization": f"Bearer {await _colleague(app)}"})
    assert r.status_code in (401, 403)
    r = await client.get("/admin/tasks/root-1/tree")
    assert r.status_code in (401, 403)


@pytest.mark.asyncio
async def test_the_tree_route_404s_an_unknown_task(app: FastAPI, client: AsyncClient) -> None:
    r = await client.get("/admin/tasks/nope/tree", headers={"Authorization": f"Bearer {await _operator(app)}"})
    assert r.status_code == 404


# ---- every descendant, settled ones too (ergon issue 109) ------------------------------


async def _settled_tree(app: FastAPI) -> None:
    await _add_row(app, "root-1", state="completed")
    await _add_row(app, "wake-1", state="completed", parent_task_id="root-1")
    await _add_row(app, "done-2", state="completed", parent_task_id="wake-1")
    await _add_row(app, "fail-2", state="failed", parent_task_id="wake-1")
    await _add_row(app, "cancel-2", state="canceled", parent_task_id="wake-1")
    await _add_row(app, "leg-1", state="working", parent_task_id="root-1")
    await _add_row(app, "elsewhere", state="failed")


@pytest.mark.asyncio
async def test_the_tree_route_with_all_lists_settled_descendants(app: FastAPI, client: AsyncClient) -> None:
    await _settled_tree(app)
    r = await client.get("/admin/tasks/fail-2/tree", params={"all": "true"},
                         headers={"Authorization": f"Bearer {await _operator(app)}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert sorted((d["task_id"], d["state"], d["parent_task_id"], d["agent"]) for d in body["descendants"]) == [
        ("cancel-2", "canceled", "wake-1", "echo"), ("done-2", "completed", "wake-1", "echo"),
        ("fail-2", "failed", "wake-1", "echo"), ("leg-1", "working", "root-1", "echo"),
        ("wake-1", "completed", "root-1", "echo")]
    assert all(d["updated_at"] for d in body["descendants"])
    assert [o["task_id"] for o in body["open"]] == ["leg-1"]


@pytest.mark.asyncio
async def test_the_tree_route_default_has_no_descendants(app: FastAPI, client: AsyncClient) -> None:
    await _settled_tree(app)
    r = await client.get("/admin/tasks/root-1/tree", headers={"Authorization": f"Bearer {await _operator(app)}"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert "descendants" not in body
    assert body["open"] == [{"task_id": "leg-1", "agent": "echo", "state": "working", "parent_task_id": "root-1"}]


@pytest.mark.asyncio
async def test_the_tree_route_with_all_is_operator_only(app: FastAPI, client: AsyncClient) -> None:
    await _settled_tree(app)
    r = await client.get("/admin/tasks/root-1/tree", params={"all": "true"},
                         headers={"Authorization": f"Bearer {await _colleague(app)}"})
    assert r.status_code in (401, 403)
    assert "descendants" not in r.text


_TREE = {
    "task_id": "root-1", "root_id": "root-1", "root_state": "completed", "root_budget": None,
    "spend": {"input_tokens": 0, "output_tokens": 0, "calls": 0},
    "open": [{"task_id": "leg-1", "agent": "echo", "state": "working", "parent_task_id": "root-1"}],
}
_TREE_ALL = {**_TREE, "descendants": [
    {"task_id": "leg-1", "agent": "echo", "state": "working", "parent_task_id": "root-1",
     "updated_at": "2026-12-12T10:00:00+00:00"},
    {"task_id": "fail-2", "agent": "echo", "state": "failed", "parent_task_id": "wake-1",
     "updated_at": "2026-12-12T10:05:00+00:00"},
]}


def test_cbl_tasks_tree_all_prints_settled_descendants(monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from cabal.cli.main import app as cbl

    sent: list[dict[str, Any]] = []

    def tree(**kw: Any) -> dict[str, Any]:
        sent.append(kw)
        return _TREE_ALL if kw.get("all_tasks") else _TREE

    monkeypatch.setattr("cabal.cli.main.api.TokenStore.load", lambda self: "tok")
    monkeypatch.setattr("cabal.cli.main.api.task_tree", tree)
    runner = CliRunner()

    out = runner.invoke(cbl, ["tasks", "--tree", "root-1", "--all"])
    assert out.exit_code == 0, out.output
    assert sent[-1]["all_tasks"] is True
    assert "fail-2" in out.output and "failed" in out.output and "wake-1" in out.output
    assert "2026-12-12T10:05:00" in out.output

    out = runner.invoke(cbl, ["tasks", "--tree", "root-1"])
    assert out.exit_code == 0, out.output
    assert not sent[-1].get("all_tasks")
    assert "leg-1" in out.output and "fail-2" not in out.output and "UPDATED" not in out.output
