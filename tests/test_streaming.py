"""A2A message/stream + LiteLLMClient.astream + LLMPersona.astream_task."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select

from cabal.agents.llm_persona import LLMPersona
from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.hooks.registry import HookRegistry
from cabal.core.llm.litellm_client import LiteLLMClient, LLMUnavailableError
from cabal.core.models import BootstrapCode


def _chunks(*texts: str) -> AsyncIterator[object]:
    """Build an async-iterable streaming response from text chunks."""

    async def aiter() -> AsyncIterator[object]:
        for t in texts:
            yield {"choices": [{"delta": {"content": t}}]}

    return aiter()


def _streaming_stub(*chunks: str):
    """Returns an acompletion_fn that, when called with stream=True, returns
    an async iterator yielding the supplied text chunks."""

    async def fn(model: str, messages: list, **kwargs):
        assert kwargs.get("stream") is True
        return _chunks(*chunks)

    return fn


# ---- LiteLLMClient.astream -------------------------------------------------


@pytest.mark.asyncio
async def test_astream_yields_text_deltas() -> None:
    client = LiteLLMClient(
        acompletion_fn=_streaming_stub("Hello ", "world", "!"),
        hook_registry=HookRegistry(),
    )
    out: list[str] = []
    async for delta in client.astream(model="x", messages=[]):
        out.append(delta)
    assert out == ["Hello ", "world", "!"]


@pytest.mark.asyncio
async def test_astream_empty_chunks_are_skipped() -> None:
    """Chunks with no delta.content (heartbeats, role-only first chunk) skip."""

    async def fn(model: str, messages: list, **kwargs):
        async def aiter():
            yield {"choices": [{"delta": {"role": "assistant"}}]}  # role only
            yield {"choices": [{"delta": {"content": "real text"}}]}
            yield {"choices": [{"delta": {}}]}  # empty

        return aiter()

    client = LiteLLMClient(acompletion_fn=fn, hook_registry=HookRegistry())
    out: list[str] = []
    async for delta in client.astream(model="x", messages=[]):
        out.append(delta)
    assert out == ["real text"]


@pytest.mark.asyncio
async def test_astream_fires_pre_and_post_hooks() -> None:
    from cabal.core.hooks.registry import HookName

    reg = HookRegistry()
    pre_calls: list[dict] = []
    post_calls: list[dict] = []
    reg.register(HookName.LITELLM_PRE, lambda p: pre_calls.append(p))
    reg.register(HookName.LITELLM_POST, lambda p: post_calls.append(p))

    client = LiteLLMClient(
        acompletion_fn=_streaming_stub("a", "b"), hook_registry=reg
    )
    async for _ in client.astream(model="x", messages=[]):
        pass

    assert len(pre_calls) == 1
    assert pre_calls[0]["stream"] is True
    assert len(post_calls) == 1
    assert post_calls[0]["outcome"] == "success"
    assert post_calls[0]["full_text"] == "ab"


@pytest.mark.asyncio
async def test_astream_failure_classified_and_breaker_trips() -> None:
    """Network failure mid-stream → classified + breaker counts the failure."""
    from cabal.core.llm.circuit_breaker import CircuitBreaker

    async def fn(model: str, messages: list, **kwargs):
        async def aiter():
            yield {"choices": [{"delta": {"content": "partial"}}]}
            raise type("APIConnectionError", (Exception,), {})("net dropped")

        return aiter()

    breaker = CircuitBreaker(failure_threshold=1)
    client = LiteLLMClient(
        acompletion_fn=fn, hook_registry=HookRegistry(), breaker=breaker
    )
    collected: list[str] = []
    with pytest.raises(LLMUnavailableError):
        async for delta in client.astream(model="x", messages=[]):
            collected.append(delta)
    assert collected == ["partial"]
    assert breaker.state.value == "open"


@pytest.mark.asyncio
async def test_closing_half_open_stream_releases_probe() -> None:
    from cabal.core.llm.circuit_breaker import CircuitBreaker, CircuitState

    now = [0.0]
    mode = ["fail"]

    async def fn(**kwargs: object) -> AsyncIterator[object]:
        if mode[0] == "fail":
            raise type("APIConnectionError", (Exception,), {})("down")

        async def aiter() -> AsyncIterator[object]:
            yield {"choices": [{"delta": {"content": "partial"}}]}
            if mode[0] == "hang":
                await asyncio.Event().wait()
            else:
                yield {"choices": [{"delta": {"content": "done"}}]}

        return aiter()

    breaker = CircuitBreaker(failure_threshold=1, reset_seconds=1.0, clock=lambda: now[0])
    client = LiteLLMClient(acompletion_fn=fn, hook_registry=HookRegistry(), breaker=breaker)
    with pytest.raises(LLMUnavailableError):
        await client.acompletion(model="x", messages=[])

    now[0] = 2.0
    mode[0] = "hang"
    stream = client.astream(model="x", messages=[])
    assert isinstance(stream, AsyncGenerator)
    assert await anext(stream) == "partial"
    await stream.aclose()

    mode[0] = "success"
    assert [delta async for delta in client.astream(model="x", messages=[])] == [
        "partial",
        "done",
    ]
    assert breaker.state == CircuitState.CLOSED


@pytest.mark.asyncio
async def test_cancelling_half_open_stream_while_opening_releases_probe() -> None:
    from cabal.core.llm.circuit_breaker import CircuitBreaker, CircuitState

    now = 0.0
    mode = "fail"
    opening = asyncio.Event()

    async def fn(**kwargs: object) -> AsyncIterator[object]:
        if mode == "fail":
            raise type("APIConnectionError", (Exception,), {})("down")
        if mode == "hang":
            opening.set()
            await asyncio.Event().wait()
        return _chunks("ok")

    breaker = CircuitBreaker(failure_threshold=1, reset_seconds=1.0, clock=lambda: now)
    client = LiteLLMClient(acompletion_fn=fn, hook_registry=HookRegistry(), breaker=breaker)

    async def consume() -> list[str]:
        return [delta async for delta in client.astream(model="x", messages=[])]

    with pytest.raises(LLMUnavailableError):
        await consume()

    now = 2.0
    mode = "hang"
    probe = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(opening.wait(), timeout=5)
    finally:
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe

    state_after_cancel = breaker.state
    assert state_after_cancel == CircuitState.HALF_OPEN
    mode = "success"
    assert await consume() == ["ok"]
    assert breaker.state == CircuitState.CLOSED


# ---- LLMPersona.astream_task -----------------------------------------------


@pytest.mark.asyncio
async def test_persona_astream_yields_deltas_and_calls_session() -> None:
    from dataclasses import dataclass, field

    @dataclass
    class RecTracker:
        starts: list[dict] = field(default_factory=list)
        ends: list[dict] = field(default_factory=list)

        def start(self, *, external_id: str, agent_identity: str) -> str:
            self.starts.append(
                {"external_id": external_id, "agent_identity": agent_identity}
            )
            return external_id

        def end(self, *, session_id: str, summary: str) -> None:
            self.ends.append({"session_id": session_id, "summary": summary})

    tracker = RecTracker()
    client = LiteLLMClient(
        acompletion_fn=_streaming_stub("Hello ", "operator"),
        hook_registry=HookRegistry(),
    )
    persona = LLMPersona(
        name="archivist",
        model="x",
        llm_client=client,
        system_prompt="x",
        session_tracker=tracker,
    )
    task = Task(
        id="t-stream",
        status=TaskStatus(
            state="submitted",
            message=Message(role="user", parts=[TextPart(text="hi")]),
        ),
    )
    out: list[str] = []
    async for delta in persona.astream_task(task):
        out.append(delta)
    assert "".join(out) == "Hello operator"
    assert len(tracker.starts) == 1
    assert tracker.ends == [{"session_id": "t-stream", "summary": "Hello operator"}]


# ---- /agents/{name}/stream SSE endpoint ----------------------------------


async def _bootstrap_token(app: FastAPI, client: AsyncClient) -> str:
    async with app.state.sessionmaker() as s:
        row = (
            await s.execute(
                select(BootstrapCode).where(BootstrapCode.used_at.is_(None))
            )
        ).scalar_one()
    r = await client.post("/auth/bootstrap", json={"code": row.code})
    return r.json()["access_token"]


@pytest.mark.asyncio
async def test_stream_endpoint_emits_chunks_and_status_update(
    app: FastAPI, client: AsyncClient
) -> None:
    """The echo agent doesn't implement astream_task, so we register a fake
    streaming handler before the test runs."""

    class FakeStreamer:
        name = "echo-stream"

        async def astream_task(self, task: Task) -> AsyncIterator[str]:
            yield "first "
            yield "second"

    app.state.dispatch_router.register_local(FakeStreamer())

    # Seed bulletin row so dispatch resolution doesn't 404
    from cabal.core.bulletin import store as bulletin_store
    from cabal.core.db import open_session
    from cabal.core.models import Persona

    async with open_session(app.state.sessionmaker) as s:
        s.add(Persona(name="echo-stream", config_json={}))
        await s.flush()
        await bulletin_store.register_agent(
            s,
            name="echo-stream",
            persona_name="echo-stream",
            role="builtin",
            endpoint="local://echo-stream",
            capabilities={},
            safety_tier="strict",
            agent_card_json={"name": "echo-stream"},
            agent_card_kid=app.state.active_kid,
        )

    token = await _bootstrap_token(app, client)
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/stream",
        "params": {
            "message": {"role": "user", "parts": [{"kind": "text", "text": "hi"}]}
        },
    }
    async with client.stream(
        "POST",
        "/agents/echo-stream/stream",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        events: list[str] = []
        async for line in resp.aiter_lines():
            events.append(line)

    full = "\n".join(events)
    assert "event: chunk" in full
    assert '"delta": "first "' in full
    assert '"delta": "second"' in full
    assert "event: status-update" in full
    assert '"final": true' in full


@pytest.mark.asyncio
async def test_stream_endpoint_404_for_unknown_agent(
    app: FastAPI, client: AsyncClient
) -> None:
    token = await _bootstrap_token(app, client)
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/stream",
        "params": {
            "message": {"role": "user", "parts": [{"kind": "text", "text": "x"}]}
        },
    }
    async with client.stream(
        "POST",
        "/agents/ghost/stream",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        body_text = "".join([chunk async for chunk in resp.aiter_text()])
    assert "no in-process handler" in body_text or "agent_not_found" in body_text.lower() or "-32003" in body_text


@pytest.mark.asyncio
async def test_stream_endpoint_wrong_method_rejected(
    app: FastAPI, client: AsyncClient
) -> None:
    token = await _bootstrap_token(app, client)
    body = {"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": "x"}}
    async with client.stream(
        "POST",
        "/agents/echo/stream",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        body_text = "".join([chunk async for chunk in resp.aiter_text()])
    assert "message/stream" in body_text


# ---- Phase 2: invariant enforcement for streaming --------------------------


@pytest.mark.asyncio
async def test_stream_creates_conversation_row(
    app: FastAPI, client: AsyncClient
) -> None:
    """Streaming dispatch must write a Conversation row (invariant 3)."""
    from sqlalchemy import select as _select

    from cabal.core.models import Conversation

    class CountedStreamer:
        name = "counter-stream"

        async def astream_task(self, task: Task) -> AsyncIterator[str]:
            yield "ok"

    app.state.dispatch_router.register_local(CountedStreamer())

    from cabal.core.bulletin import store as bulletin_store
    from cabal.core.db import open_session
    from cabal.core.models import Persona

    async with open_session(app.state.sessionmaker) as s:
        s.add(Persona(name="counter-stream", config_json={}))
        await s.flush()
        await bulletin_store.register_agent(
            s,
            name="counter-stream",
            persona_name="counter-stream",
            role="builtin",
            endpoint="local://counter-stream",
            capabilities={},
            safety_tier="strict",
            agent_card_json={"name": "counter-stream"},
            agent_card_kid=app.state.active_kid,
        )

    token = await _bootstrap_token(app, client)
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/stream",
        "params": {
            "message": {"role": "user", "parts": [{"kind": "text", "text": "ping"}]}
        },
    }
    async with client.stream(
        "POST",
        "/agents/counter-stream/stream",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        assert resp.status_code == 200
        async for _ in resp.aiter_lines():
            pass  # drain the stream

    # Conversation row must exist after the stream completes.
    async with open_session(app.state.sessionmaker) as s:
        rows = (
            await s.execute(_select(Conversation).where(Conversation.target_agent == "counter-stream"))
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].state == "completed"


@pytest.mark.asyncio
async def test_stream_hooks_fire(app: FastAPI, client: AsyncClient) -> None:
    """SESSION_START and SESSION_END hooks must fire for streaming dispatches."""
    from cabal.core.hooks.registry import HookName

    fired: list[str] = []
    app.state.hook_registry.register(HookName.SESSION_START, lambda p: fired.append("start"))
    app.state.hook_registry.register(HookName.SESSION_END, lambda p: fired.append("end"))

    class HookStreamer:
        name = "hook-stream"

        async def astream_task(self, task: Task) -> AsyncIterator[str]:
            yield "hooky"

    app.state.dispatch_router.register_local(HookStreamer())

    from cabal.core.bulletin import store as bulletin_store
    from cabal.core.db import open_session
    from cabal.core.models import Persona

    async with open_session(app.state.sessionmaker) as s:
        s.add(Persona(name="hook-stream", config_json={}))
        await s.flush()
        await bulletin_store.register_agent(
            s,
            name="hook-stream",
            persona_name="hook-stream",
            role="builtin",
            endpoint="local://hook-stream",
            capabilities={},
            safety_tier="strict",
            agent_card_json={"name": "hook-stream"},
            agent_card_kid=app.state.active_kid,
        )

    token = await _bootstrap_token(app, client)
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/stream",
        "params": {
            "message": {"role": "user", "parts": [{"kind": "text", "text": "x"}]}
        },
    }
    async with client.stream(
        "POST",
        "/agents/hook-stream/stream",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        async for _ in resp.aiter_lines():
            pass

    assert "start" in fired
    assert "end" in fired


@pytest.mark.asyncio
async def test_stream_handler_exception_produces_error_event(
    app: FastAPI, client: AsyncClient,
) -> None:
    """A handler crash mid-stream must produce an error SSE event, not a 500."""

    class CrashStreamer:
        name = "crash-stream"

        async def astream_task(self, task: Task) -> AsyncIterator[str]:
            yield "partial "
            raise RuntimeError("deliberate crash")

    app.state.dispatch_router.register_local(CrashStreamer())

    from cabal.core.bulletin import store as bulletin_store
    from cabal.core.db import open_session
    from cabal.core.models import Persona

    async with open_session(app.state.sessionmaker) as s:
        s.add(Persona(name="crash-stream", config_json={}))
        await s.flush()
        await bulletin_store.register_agent(
            s,
            name="crash-stream",
            persona_name="crash-stream",
            role="builtin",
            endpoint="local://crash-stream",
            capabilities={},
            safety_tier="strict",
            agent_card_json={"name": "crash-stream"},
            agent_card_kid=app.state.active_kid,
        )

    token = await _bootstrap_token(app, client)
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/stream",
        "params": {
            "message": {"role": "user", "parts": [{"kind": "text", "text": "boom"}]}
        },
    }
    async with client.stream(
        "POST",
        "/agents/crash-stream/stream",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        assert resp.status_code == 200  # SSE responses always 200
        body_text = "".join([chunk async for chunk in resp.aiter_text()])

    # Must get an error event with partial text, not a server 500
    assert "event: error" in body_text
    assert "deliberate crash" in body_text or "stream failed" in body_text


@pytest.mark.asyncio
async def test_a_blocked_stream_reports_forbidden_on_the_wire(
    app: FastAPI, client: AsyncClient
) -> None:
    """#153 review r2, Important 1 — the wire code itself, not the exception type.

    `GuardrailBlocked` subclasses `DispatchError`, so the two `except` arms in
    `_stream_task_events` are ORDER-DEPENDENT and nothing but their order is
    load-bearing. Moving `except GuardrailBlocked` below `except DispatchError`
    is a routine tidy that ruff and a type checker both wave through, and it
    silently reverts the frame to -32603 -- "server fault", whose conventional
    response is to RETRY, which is the transport-layer amplification this whole
    PR exists to remove.

    The review demonstrated that: with the arm neutralised the frame carried
    -32603 and the full suite still passed, 783 of them. So this asserts the
    emitted code on a real SSE frame through the real route.

    DELIBERATELY STRONGER THAN test_stream_endpoint_404_for_unknown_agent,
    which an earlier version of this docstring cited as the model (r3 review).
    That test is a three-way `or` accepting message text in place of the code,
    so it stays green whatever code the frame carries -- exactly the soft
    assertion this one exists to avoid. Tightening it is out of scope here;
    do not copy it as "the established pattern".
    """

    class FakeStreamer:
        name = "guarded-stream"

        async def astream_task(self, task: Task) -> AsyncIterator[str]:
            yield "never reached"

    class _BlockingGuard:
        """BLOCKs every dispatch. The reason text is asserted on the frame."""

        async def check(self, target: Any, ctx: Any) -> Any:
            from cabal.core.guardrails import Verdict

            return Verdict.block(reason="over budget")

    app.state.dispatch_router.register_local(FakeStreamer())
    app.state.dispatch_router._input_guardrails.append(_BlockingGuard())

    from cabal.core.bulletin import store as bulletin_store
    from cabal.core.db import open_session
    from cabal.core.models import Persona

    async with open_session(app.state.sessionmaker) as s:
        s.add(Persona(name="guarded-stream", config_json={}))
        await s.flush()
        await bulletin_store.register_agent(
            s,
            name="guarded-stream",
            persona_name="guarded-stream",
            role="builtin",
            endpoint="local://guarded-stream",
            capabilities={},
            safety_tier="strict",
            agent_card_json={"name": "guarded-stream"},
            agent_card_kid=app.state.active_kid,
        )

    token = await _bootstrap_token(app, client)
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/stream",
        "params": {
            "message": {"role": "user", "parts": [{"kind": "text", "text": "hi"}]}
        },
    }
    async with client.stream(
        "POST",
        "/agents/guarded-stream/stream",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        body_text = "".join([chunk async for chunk in resp.aiter_text()])

    assert "event: error" in body_text
    # THE ASSERTION THAT DIES IF THE ARMS ARE REORDERED.
    assert '"code": -32002' in body_text, body_text
    assert "-32603" not in body_text, body_text
    assert "over budget" in body_text
