"""The token meter for federated agents (cabal issue 394, part 2)."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from cabal.config.identity import MeterConfig
from cabal.core.app import create_app
from cabal.core.meter import (
    KIND_AMBIGUOUS,
    KIND_TASK,
    KIND_UNATTRIBUTED,
    UsageReader,
    key_sha256,
    usage_from_block,
)
from cabal.core.models import MeterSpend
from cabal.core.running import RunningTask

KEY = "k-wright1-0123456789"
KEY2 = "k-wright2-0123456789"


# ---- parsing ---------------------------------------------------------------------


def test_anthropic_usage_keeps_cache_apart() -> None:
    u = usage_from_block(
        {
            "input_tokens": 2,
            "output_tokens": 4,
            "cache_creation_input_tokens": 38792,
            "cache_read_input_tokens": 10,
        }
    )
    assert u is not None
    assert (u.input, u.output, u.cache_write, u.cache_read) == (2, 4, 38792, 10)
    assert u.charged == 6


def test_openai_usage_takes_cached_out_of_input() -> None:
    u = usage_from_block(
        {
            "prompt_tokens": 100,
            "completion_tokens": 7,
            "prompt_tokens_details": {"cached_tokens": 60},
        }
    )
    assert u is not None
    assert (u.input, u.output, u.cache_read) == (40, 7, 60)
    assert u.charged == 47


def test_no_usage_block() -> None:
    assert usage_from_block({"foo": 1}) is None
    assert usage_from_block(None) is None


def _sse(*events: dict) -> bytes:
    return b"".join(
        f"event: {e.get('type', 'x')}\ndata: {json.dumps(e)}\n\n".encode() for e in events
    )


ANTHROPIC_STREAM = _sse(
    {
        "type": "message_start",
        "message": {
            "usage": {
                "input_tokens": 3,
                "output_tokens": 1,
                "cache_creation_input_tokens": 500,
                "cache_read_input_tokens": 0,
            }
        },
    },
    {"type": "content_block_delta", "delta": {"text": "hi"}},
    {"type": "message_delta", "usage": {"output_tokens": 9}},
    {"type": "message_stop"},
)


def test_stream_usage_across_chunk_boundaries() -> None:
    reader = UsageReader("text/event-stream; charset=utf-8")
    for i in range(0, len(ANTHROPIC_STREAM), 7):
        reader.feed(ANTHROPIC_STREAM[i : i + 7])
    u = reader.finish()
    assert u is not None
    assert (u.input, u.output, u.cache_write) == (3, 9, 500)


def test_json_body_usage() -> None:
    reader = UsageReader("application/json")
    reader.feed(b'{"choices": [], "usage": {"prompt_tokens": 5, ')
    reader.feed(b'"completion_tokens": 2}}')
    u = reader.finish()
    assert u is not None and u.charged == 7


def test_stream_without_usage() -> None:
    reader = UsageReader("text/event-stream")
    reader.feed(b'data: {"x": 1}\n\ndata: [DONE]\n\n')
    assert reader.finish() is None


def test_root_budget_needs_task_budget() -> None:
    with pytest.raises(ValueError, match="root_budget needs"):
        MeterConfig(root_budget=10)


# ---- the route -------------------------------------------------------------------


class Upstream:
    """Stands in for api.anthropic.com or a model server."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.usage = {"input_tokens": 8, "output_tokens": 4, "cache_read_input_tokens": 100}
        self.stream = False
        #: When set, the response to send instead (issue 474).
        self.reply: httpx.Response | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.reply is not None:
            return self.reply
        if self.stream:
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"}, content=ANTHROPIC_STREAM
            )
        return httpx.Response(200, json={"type": "message", "usage": self.usage})


def _identity(
    path: Path, *, task_budget: int | None = None, root_budget: int | None = None,
    unmeasured_charge: int | None = None,
) -> None:
    lines = ["[meter]", "enabled = true"]
    if unmeasured_charge is not None:
        lines.append(f"unmeasured_charge = {unmeasured_charge}")
    if task_budget is not None:
        lines.append(f"task_budget = {task_budget}")
    if root_budget is not None:
        lines.append(f"root_budget = {root_budget}")
    for name, key in (("wright1", KEY), ("wright2", KEY2)):
        lines += [
            f"[meter.agents.{name}]",
            f'key_sha256 = "{key_sha256(key)}"',
            'upstream = "https://upstream.test/base"',
        ]
    path.write_text("\n".join(lines) + "\n")


async def _app(tmp_path: Path, **budgets: int) -> tuple[FastAPI, Upstream]:
    _identity(tmp_path / "identity.toml", **budgets)
    db_url = os.environ["CABAL_DB_URL"].replace("sqlite://", "sqlite+aiosqlite://", 1)
    app = create_app(agent="all", config_path="identity.toml", db_url=db_url)
    return app, Upstream()


@pytest_asyncio.fixture
async def metered(request, tmp_path: Path):
    budgets = getattr(request, "param", {})
    app, upstream = await _app(tmp_path, **budgets)
    async with app.router.lifespan_context(app):
        meter = app.state.meter
        await meter.client.aclose()
        meter.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield app, c, upstream


async def _settled(app: FastAPI) -> None:
    pending = list(app.state.meter._pending)
    if pending:
        await asyncio.gather(*pending)


async def _rows(app: FastAPI) -> list[MeterSpend]:
    async with app.state.sessionmaker() as s:
        return list((await s.execute(select(MeterSpend))).scalars())


def _call(c: AsyncClient, key: str = KEY):
    return c.post(
        f"/meter/{key}/v1/messages?beta=true",
        json={"model": "m", "messages": []},
        headers={"Authorization": "Bearer sk-ant-oat-secret", "anthropic-beta": "oauth-2025-04-20"},
    )


def _run(app: FastAPI, task_id: str, agent: str, caller: str | None = None) -> RunningTask:
    task = RunningTask(
        task_id=task_id, target_agent=agent, caller_agent=caller, started_at=datetime.now(UTC)
    )
    app.state.dispatch_router.running.add(task)
    return task


async def test_meter_off_is_404(client: AsyncClient) -> None:
    r = await _call(client)
    assert r.status_code == 404


async def test_unknown_key_is_404(metered) -> None:
    _, c, upstream = metered
    r = await _call(c, key="nope")
    assert r.status_code == 404
    assert upstream.requests == []


async def test_pass_through_untouched(metered) -> None:
    app, c, upstream = metered
    r = await _call(c)
    assert r.status_code == 200
    assert r.json()["usage"]["input_tokens"] == 8
    (sent,) = upstream.requests
    assert str(sent.url) == "https://upstream.test/base/v1/messages?beta=true"
    assert sent.headers["authorization"] == "Bearer sk-ant-oat-secret"
    assert sent.headers["anthropic-beta"] == "oauth-2025-04-20"
    assert sent.headers["accept-encoding"] == "identity"
    assert sent.headers["host"] == "upstream.test"
    await _settled(app)
    (row,) = await _rows(app)
    assert (row.agent, row.kind, row.task_id) == ("wright1", KIND_UNATTRIBUTED, "")
    assert (row.calls, row.input_tokens, row.output_tokens, row.cache_read_tokens) == (1, 8, 4, 100)


async def test_get_is_forwarded_not_counted(metered) -> None:
    app, c, upstream = metered
    r = await c.get(f"/meter/{KEY}/")
    assert r.status_code == 200
    assert len(upstream.requests) == 1
    await _settled(app)
    assert await _rows(app) == []


async def test_call_charged_to_running_task_and_root(metered) -> None:
    app, c, upstream = metered
    upstream.stream = True
    _run(app, "root-1", "primus")
    _run(app, "leg-1", "wright1", caller="agent:primus")
    r = await _call(c)
    assert r.status_code == 200
    assert b"message_delta" in r.content
    await _settled(app)
    (row,) = await _rows(app)
    assert (row.kind, row.task_id, row.root_id) == (KIND_TASK, "leg-1", "root-1")
    assert (row.input_tokens, row.output_tokens, row.cache_write_tokens) == (3, 9, 500)


async def test_task_end_closes_row(metered) -> None:
    app, c, _ = metered
    task = _run(app, "t-1", "wright1")
    await _call(c)
    await _settled(app)
    app.state.dispatch_router.running.remove("t-1", task)
    await _settled(app)
    (row,) = await _rows(app)
    assert row.closed_at is not None


async def test_two_tasks_is_ambiguous(metered) -> None:
    app, c, upstream = metered
    _run(app, "t-1", "wright1")
    _run(app, "t-2", "wright1")
    r = await _call(c)
    assert r.status_code == 200
    await _settled(app)
    (row,) = await _rows(app)
    assert (row.kind, row.task_id, row.calls) == (KIND_AMBIGUOUS, "", 1)


@pytest.mark.parametrize("metered", [{"task_budget": 10}], indirect=True)
async def test_spent_task_is_refused_with_400(metered) -> None:
    app, c, upstream = metered
    _run(app, "t-1", "wright1")
    assert (await _call(c)).status_code == 200  # 8 in + 4 out = 12, over 10
    await _settled(app)
    r = await _call(c)
    assert r.status_code == 400
    assert r.json()["error"]["type"] == "invalid_request_error"
    assert "token budget" in r.json()["error"]["message"]
    assert len(upstream.requests) == 1
    await _settled(app)
    (row,) = await _rows(app)
    assert (row.calls, row.refused_calls) == (1, 1)


@pytest.mark.parametrize("metered", [{"task_budget": 10}], indirect=True)
async def test_cache_is_not_charged(metered) -> None:
    app, c, upstream = metered
    upstream.usage = {"input_tokens": 1, "output_tokens": 1, "cache_creation_input_tokens": 90000}
    _run(app, "t-1", "wright1")
    for _ in range(3):
        assert (await _call(c)).status_code == 200
        await _settled(app)
    assert app.state.meter.budget.remaining("t-1") == 4


@pytest.mark.parametrize("metered", [{"task_budget": 10, "root_budget": 15}], indirect=True)
async def test_root_budget_caps_the_fan_out(metered) -> None:
    app, c, upstream = metered
    _run(app, "root-1", "primus")
    _run(app, "leg-1", "wright1", caller="agent:primus")
    _run(app, "leg-2", "wright2", caller="agent:primus")
    assert (await _call(c, KEY)).status_code == 200
    r = await _call(c, KEY2)
    assert r.status_code == 400
    assert "left for the fan-out" in r.json()["error"]["message"]
    assert len(upstream.requests) == 1


@pytest.mark.parametrize("metered", [{"task_budget": 10}], indirect=True)
async def test_task_end_drops_its_budget(metered) -> None:
    app, c, _ = metered
    task = _run(app, "t-1", "wright1")
    await _call(c)
    await _settled(app)
    meter = app.state.meter
    assert "t-1" in meter._open
    app.state.dispatch_router.running.remove("t-1", task)
    await _settled(app)
    assert "t-1" not in meter._open
    assert not meter.budget.has_budget("t-1")


async def test_upstream_down_is_502(metered) -> None:
    app, c, _ = metered

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    app.state.meter.client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    r = await _call(c)
    assert r.status_code == 502


@pytest.mark.parametrize("metered", [{"task_budget": 10, "root_budget": 100}], indirect=True)
@pytest.mark.parametrize("leg_first", [True, False])
async def test_a_metered_root_keeps_the_root_budget(metered, leg_first) -> None:
    """Prudence on PR 442: a root running on a metered agent must draw on root_budget,
    in either call order, not have it replaced by a task_budget."""
    app, c, upstream = metered
    upstream.usage = {"input_tokens": 1, "output_tokens": 1}
    _run(app, "root-1", "wright1")
    _run(app, "leg-1", "wright2", caller="agent:wright1")
    order = [KEY2, KEY] if leg_first else [KEY, KEY2]
    for key in order:
        assert (await _call(c, key)).status_code == 200
        await _settled(app)
    budget = app.state.meter.budget
    # 100 - 10 carved for the leg - 2 the root spent itself.
    assert budget.remaining("root-1") == 88
    assert budget.remaining("leg-1") == 8


@pytest.mark.parametrize("metered", [{"task_budget": 10, "root_budget": 3}], indirect=True)
async def test_a_spent_metered_root_quotes_the_root_budget(metered) -> None:
    """Prudence on PR 442: the refusal names the budget the root actually drew on."""
    app, c, _ = metered
    _run(app, "root-1", "wright1")
    assert (await _call(c)).status_code == 200
    await _settled(app)
    r = await _call(c)
    assert r.status_code == 400
    assert "(3 input + output tokens)" in r.json()["error"]["message"]


def test_access_log_hides_the_key() -> None:
    import logging

    from cabal.core.meter import MeterKeyFilter, redact_meter_key

    assert (
        redact_meter_key("/meter/abc-123/v1/messages?beta=true")
        == "/meter/<key>/v1/messages?beta=true"
    )
    assert redact_meter_key("/agents/x/a2a") == "/agents/x/a2a"
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("127.0.0.1:1", "POST", "/meter/SECRET-KEY/v1/messages", "1.1", 200),
        None,
    )
    assert MeterKeyFilter().filter(record)
    assert "SECRET-KEY" not in record.getMessage()
    assert "/meter/<key>/v1/messages" in record.getMessage()


async def test_meter_app_filters_the_access_log(metered) -> None:
    import logging

    from cabal.core.meter import MeterKeyFilter

    assert any(isinstance(f, MeterKeyFilter) for f in logging.getLogger("uvicorn.access").filters)


# ---- a persisted root budget (issue 533) ------------------------------------------


async def _conv(app: FastAPI, task_id: str, state: str = "working", **kw) -> None:
    from cabal.core.bulletin import store as bulletin_store
    from cabal.core.models import Conversation

    async with app.state.sessionmaker() as s:
        echo = await bulletin_store.get_active(s, "echo")
        assert echo is not None
        s.add(Conversation(task_id=task_id, target_agent="echo", target_generation=echo.generation,
                           state=state, **kw))
        await s.commit()


async def test_a_persisted_root_budget_holds_after_the_root_ended(metered) -> None:
    """Measure-only (no task_budget): the root's row carries the budget, the root task has
    ended and is not running, and its leg's calls are refused once the summed spend reaches it."""
    app, c, upstream = metered
    await _conv(app, "root-1", state="completed", root_budget=20)
    await _conv(app, "wake-2", state="completed", parent_task_id="root-1")
    await _conv(app, "leg-1", parent_task_id="wake-2")
    _run(app, "leg-1", "wright1")
    for _ in range(2):  # 12 each: 0 then 12 spent, both under 20
        assert (await _call(c)).status_code == 200
        await _settled(app)
    r = await _call(c)
    assert r.status_code == 400
    assert "root task 'root-1' has spent its token budget (24 of 20" in r.json()["error"]["message"]
    assert len(upstream.requests) == 2
    await _settled(app)
    (row,) = await _rows(app)
    assert (row.task_id, row.root_id, row.calls, row.refused_calls) == ("leg-1", "root-1", 2, 1)


async def test_a_persisted_root_budget_survives_a_restart(metered, tmp_path: Path) -> None:
    app, c, upstream = metered
    await _conv(app, "root-1", state="completed", root_budget=20)
    await _conv(app, "leg-1", parent_task_id="root-1")
    await _conv(app, "leg-2", parent_task_id="root-1")
    _run(app, "leg-1", "wright1")
    for _ in range(2):
        assert (await _call(c)).status_code == 200
        await _settled(app)

    # A new process on the same database: the budget and the spend come from the rows.
    db_url = os.environ["CABAL_DB_URL"].replace("sqlite://", "sqlite+aiosqlite://", 1)
    restarted = create_app(agent="all", config_path="identity.toml", db_url=db_url)
    async with restarted.router.lifespan_context(restarted):
        meter = restarted.state.meter
        await meter.client.aclose()
        meter.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        _run(restarted, "leg-2", "wright2")
        async with AsyncClient(transport=ASGITransport(app=restarted), base_url="http://test") as c2:
            r = await _call(c2, KEY2)
        assert r.status_code == 400
        assert "root task 'root-1'" in r.json()["error"]["message"]
        assert len(upstream.requests) == 2
        await _settled(restarted)


async def test_a_root_without_a_budget_is_charged_but_never_refused(metered) -> None:
    app, c, _ = metered
    await _conv(app, "root-1", state="completed")
    await _conv(app, "leg-1", parent_task_id="root-1")
    _run(app, "leg-1", "wright1")
    for _ in range(3):
        assert (await _call(c)).status_code == 200
        await _settled(app)
    (row,) = await _rows(app)
    assert (row.root_id, row.calls) == ("root-1", 3)


async def test_a_task_with_no_row_keeps_the_running_list_root(metered) -> None:
    """The fallback: no conversations rows, so the root is found up the running list."""
    app, c, _ = metered
    _run(app, "root-1", "primus")
    _run(app, "leg-1", "wright1", caller="agent:primus")
    assert (await _call(c)).status_code == 200
    await _settled(app)
    (row,) = await _rows(app)
    assert row.root_id == "root-1"


# ---- a refused task ends budget-exhausted (issue 444) -------------------------------


def _ended(task_id: str, state: str = "completed"):
    from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart

    return Task(
        id=task_id,
        status=TaskStatus(state=state, message=Message(role="agent", parts=[TextPart(text="API Error: 400")])),
        metadata={},
    )


async def _conv_row(app: FastAPI, task_id: str):
    from cabal.core.models import Conversation

    async with app.state.sessionmaker() as s:
        return await s.get(Conversation, task_id)


@pytest.mark.parametrize("metered", [{"task_budget": 10}], indirect=True)
async def test_a_task_whose_call_was_refused_ends_budget_exhausted(metered) -> None:
    from cabal.core.a2a.codes import CODE_BUDGET_EXHAUSTED

    app, c, _ = metered
    await _conv(app, "t-1")
    entry = _run(app, "t-1", "wright1")
    assert (await _call(c)).status_code == 200
    await _settled(app)
    assert (await _call(c)).status_code == 400
    response = _ended("t-1", "completed")  # what the agent reported
    await app.state.bookkeeper.on_dispatch_success(_ended("t-1", "working"), response)
    assert response.status.state == "failed"
    assert response.metadata["cabal_reason_code"] == CODE_BUDGET_EXHAUSTED
    row = await _conv_row(app, "t-1")
    assert row.state == "failed"
    assert row.result_json["metadata"]["cabal_reason_code"] == CODE_BUDGET_EXHAUSTED
    assert "token budget" in row.result_json["metadata"]["cabal_reason_message"]
    app.state.dispatch_router.running.remove("t-1", entry)
    assert app.state.meter.end_reason("t-1") is None  # forgotten once the task ends


async def test_a_root_budget_refusal_also_ends_budget_exhausted(metered) -> None:
    """A refused call from issue 533's root budget, the meter otherwise measure-only, and
    the agent's run raising instead of answering."""
    from cabal.core.a2a.codes import CODE_BUDGET_EXHAUSTED

    app, c, _ = metered
    await _conv(app, "root-1", state="completed", root_budget=5)
    await _conv(app, "leg-1", parent_task_id="root-1")
    _run(app, "leg-1", "wright1")
    assert (await _call(c)).status_code == 200
    await _settled(app)
    assert (await _call(c)).status_code == 400
    await app.state.bookkeeper.on_dispatch_failure(_ended("leg-1", "working"), RuntimeError("agent exited"))
    row = await _conv_row(app, "leg-1")
    assert row.state == "failed"
    assert row.result_json["metadata"]["cabal_reason_code"] == CODE_BUDGET_EXHAUSTED


async def test_a_task_never_refused_keeps_its_state(metered) -> None:
    app, c, _ = metered
    await _conv(app, "t-1")
    _run(app, "t-1", "wright1")
    assert (await _call(c)).status_code == 200
    await _settled(app)
    response = _ended("t-1", "completed")
    await app.state.bookkeeper.on_dispatch_success(_ended("t-1", "working"), response)
    row = await _conv_row(app, "t-1")
    assert row.state == "completed" and "cabal_reason_code" not in row.result_json.get("metadata", {})


# ---- calls whose usage can't be read (issue 474) ------------------------------------


def _no_usage() -> httpx.Response:
    return httpx.Response(200, json={"type": "message", "content": []})


@pytest.mark.parametrize("metered", [{"task_budget": 5000}], indirect=True)
async def test_an_unmeasured_call_is_counted_and_charged_against_the_task_budget(metered) -> None:
    app, c, upstream = metered
    upstream.reply = _no_usage()
    _run(app, "t-1", "wright1")
    for _ in range(2):  # 0 then 4096 spent: both under 5000
        assert (await _call(c)).status_code == 200
        await _settled(app)
    assert app.state.meter.budget.remaining("t-1") == 5000 - 2 * 4096
    assert (await _call(c)).status_code == 400
    await _settled(app)
    (row,) = await _rows(app)
    assert (row.calls, row.unmeasured_calls, row.refused_calls, row.input_tokens) == (2, 2, 1, 0)


@pytest.mark.parametrize("metered", [{"task_budget": 5000, "unmeasured_charge": 100}], indirect=True)
async def test_the_unmeasured_charge_is_configurable(metered) -> None:
    app, c, upstream = metered
    upstream.reply = _no_usage()
    _run(app, "t-1", "wright1")
    assert (await _call(c)).status_code == 200
    await _settled(app)
    assert app.state.meter.budget.remaining("t-1") == 4900


async def test_measure_only_counts_an_unmeasured_call_and_never_refuses(metered) -> None:
    app, c, upstream = metered
    upstream.reply = _no_usage()
    _run(app, "t-1", "wright1")
    for _ in range(3):
        assert (await _call(c)).status_code == 200
        await _settled(app)
    (row,) = await _rows(app)
    assert (row.calls, row.unmeasured_calls) == (3, 3)


async def test_an_unmeasured_call_counts_against_a_persisted_root_budget_across_a_restart(metered) -> None:
    app, c, upstream = metered
    upstream.reply = _no_usage()
    await _conv(app, "root-1", state="completed", root_budget=5000)
    await _conv(app, "leg-1", parent_task_id="root-1")
    await _conv(app, "leg-2", parent_task_id="root-1")
    _run(app, "leg-1", "wright1")
    assert (await _call(c)).status_code == 200  # 4096 charged
    await _settled(app)
    assert (await _call(c)).status_code == 200  # 4096 < 5000 when admitted
    await _settled(app)
    assert (await _call(c)).status_code == 400

    db_url = os.environ["CABAL_DB_URL"].replace("sqlite://", "sqlite+aiosqlite://", 1)
    restarted = create_app(agent="all", config_path="identity.toml", db_url=db_url)
    async with restarted.router.lifespan_context(restarted):
        meter = restarted.state.meter
        await meter.client.aclose()
        meter.client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))
        _run(restarted, "leg-2", "wright2")
        async with AsyncClient(transport=ASGITransport(app=restarted), base_url="http://test") as c2:
            r = await _call(c2, KEY2)
        assert r.status_code == 400  # 2 unmeasured calls x 4096 read back from the rows
        await _settled(restarted)


@pytest.mark.parametrize(
    "reply, path",
    [
        (httpx.Response(529, json={"type": "error", "error": {"type": "overloaded_error"}}), "v1/messages"),
        (
            httpx.Response(200, headers={"content-type": "text/event-stream"},
                           content=_sse({"type": "error", "error": {"type": "overloaded_error"}})),
            "v1/messages",
        ),
        (httpx.Response(200, json={"input_tokens": 1234}), "v1/messages/count_tokens"),
    ],
    ids=["non-2xx", "error-event", "count_tokens"],
)
@pytest.mark.parametrize("metered", [{"task_budget": 5000}], indirect=True)
async def test_a_failed_call_or_count_tokens_is_not_unmeasured(metered, reply, path) -> None:
    app, c, upstream = metered
    upstream.reply = reply
    _run(app, "t-1", "wright1")
    await c.post(f"/meter/{KEY}/{path}", json={"model": "m", "messages": []})
    await _settled(app)
    (row,) = await _rows(app)
    assert row.unmeasured_calls == 0
    assert app.state.meter.budget.remaining("t-1") == 5000


def test_claude_code_responses_always_yield_usage() -> None:
    """The Anthropic Messages shapes Claude Code gets, streamed and not: both are measured."""
    streamed = UsageReader("text/event-stream")
    streamed.feed(ANTHROPIC_STREAM)
    assert streamed.finish() is not None
    body = UsageReader("application/json")
    body.feed(json.dumps({"type": "message", "usage": {"input_tokens": 3, "output_tokens": 2}}).encode())
    assert body.finish() is not None
