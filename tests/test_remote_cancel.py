# ruff: noqa: F811 -- pytest fixtures imported from test_broker_router
"""An abort reaches a task dispatched to a remote agent (cabal issue 508)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from cabal.core.auth.jwt import mint
from cabal.core.broker.bookkeeping import Bookkeeper
from cabal.core.broker.router import DispatchContext, DispatchError, DispatchRouter, NotSentError
from tests.test_broker_router import (  # noqa: F401 -- fixtures
    _sample_task,
    archivist_row,
    jwks_provider,
    master_key,
    sessionmaker,
    signing_key,
)


class _Agent:
    """An agent whose dispatch answers only when released, and whose cancel
    answers `cancel_reply`. `cancelled` is set when cabal drops the dispatch."""

    def __init__(self, cancel_reply: httpx.Response | Exception) -> None:
        self.cancel_reply = cancel_reply
        self.seen: list[httpx.Request] = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.url.path.endswith("/cancel"):
            if isinstance(self.cancel_reply, Exception):
                raise self.cancel_reply
            return self.cancel_reply
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled.set()
            raise
        return httpx.Response(200, json={"id": "t-001", "status": {"state": "completed"}})


async def _dispatch_then_abort(sessionmaker, signing_key, jwks_provider, cancel_reply, cancel_token=None):
    """Dispatch, abort it, and return (agent, router, the still-running dispatch, token)."""
    agent = _Agent(cancel_reply)
    client = httpx.AsyncClient(transport=httpx.MockTransport(agent.handle))
    router = DispatchRouter(
        sessionmaker=sessionmaker, bookkeeper=Bookkeeper(sessionmaker),
        jwks_provider=jwks_provider, http_client=client,
    )
    router.cancel_token = cancel_token
    token = mint(signing_key=signing_key, sub="operator:rich", aud="archivist")
    run = asyncio.create_task(
        router.dispatch(target_agent="archivist", target_generation=None, task=_sample_task(), caller_jwt=token)
    )
    await asyncio.wait_for(agent.started.wait(), 5)
    assert router.abort_coordinator.abort("t-001", reason="canceled by the caller (CancelTask)") >= 1
    return agent, run, token, client


@pytest.mark.asyncio
async def test_a_confirmed_cancel_ends_the_task_canceled(
    sessionmaker, signing_key, jwks_provider, archivist_row
) -> None:
    minted: list[DispatchContext] = []

    async def fresh(ctx: DispatchContext) -> str:
        minted.append(ctx)
        return "fresh-token"

    agent, run, _, client = await _dispatch_then_abort(
        sessionmaker, signing_key, jwks_provider,
        httpx.Response(200, json={"id": "t-001", "status": {"state": "canceled"}}), cancel_token=fresh,
    )
    response = await asyncio.wait_for(run, 5)
    await client.aclose()
    assert response.status.state == "canceled"
    assert response.metadata["cabal_reason_message"] == "canceled by the caller (CancelTask); archivist stopped it"
    assert agent.cancelled.is_set()  # the dispatch request was dropped
    cancel = agent.seen[-1]
    assert str(cancel.url) == "http://archivist:7400/a2a/tasks/t-001/cancel"
    # A fresh token, not the five-minute hop token, for the same caller.
    assert cancel.headers["authorization"] == "Bearer fresh-token"
    assert minted[0].caller_agent == "operator:rich" and minted[0].target.name == "archivist"


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(404, text="Not Found"),  # no cancel route: a cabal peer, daedalus before 0.11.0
        httpx.ConnectError("refused"),
        httpx.Response(200, json={"id": "t-001", "status": {"state": "working"}}),
    ],
    ids=["no-cancel-route", "unreachable", "still-working"],
)
@pytest.mark.asyncio
async def test_an_unconfirmed_cancel_leaves_the_task_running_until_the_agent_answers(
    sessionmaker, signing_key, jwks_provider, archivist_row, reply
) -> None:
    agent, run, token, client = await _dispatch_then_abort(sessionmaker, signing_key, jwks_provider, reply)
    await asyncio.sleep(0.3)
    # Not ended here: cabal can't say it stopped, so it goes on waiting, and the
    # task stays live (the review engine's took: false mark, issue 503).
    assert not run.done()
    assert not agent.cancelled.is_set()
    assert agent.seen[-1].headers["authorization"] == f"Bearer {token}"  # no minter: the hop token
    agent.release.set()
    response = await asyncio.wait_for(run, 5)
    await client.aclose()
    assert response.status.state == "completed"  # the agent's own answer


@pytest.mark.asyncio
async def test_cancelling_the_dispatch_itself_drops_the_request(
    sessionmaker, signing_key, jwks_provider, archivist_row
) -> None:
    """A drain shorter than the cancel cancels the dispatching coroutine: the
    POST goes with it rather than running on unwatched (Prudence, PR 521)."""
    agent = _Agent(httpx.Response(404, text="Not Found"))
    client = httpx.AsyncClient(transport=httpx.MockTransport(agent.handle))
    router = DispatchRouter(
        sessionmaker=sessionmaker, bookkeeper=Bookkeeper(sessionmaker),
        jwks_provider=jwks_provider, http_client=client,
    )
    token = mint(signing_key=signing_key, sub="operator:rich", aud="archivist")
    run = asyncio.create_task(
        router.dispatch(target_agent="archivist", target_generation=None, task=_sample_task(), caller_jwt=token)
    )
    # Cancelled while the guard still waits on the shielded POST, with no abort.
    await asyncio.wait_for(agent.started.wait(), 5)
    run.cancel()
    with pytest.raises(asyncio.CancelledError):
        await run
    await asyncio.wait_for(agent.cancelled.wait(), 5)
    await client.aclose()


# ---- a failed dispatch tells the agent to stop (issue 532) --------------------------------------


class _TimingOutAgent:
    """An agent that takes the task and then never answers in time: the dispatch
    POST raises `dispatch_error`; the cancel route answers `cancel_reply`."""

    def __init__(self, dispatch_error: Exception, cancel_reply: httpx.Response) -> None:
        self.dispatch_error = dispatch_error
        self.cancel_reply = cancel_reply
        self.seen: list[httpx.Request] = []

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(request)
        if request.url.path.endswith("/cancel"):
            return self.cancel_reply
        raise self.dispatch_error


async def _dispatch_failing(sessionmaker, signing_key, jwks_provider, dispatch_error, cancel_reply):
    agent = _TimingOutAgent(dispatch_error, cancel_reply)
    client = httpx.AsyncClient(transport=httpx.MockTransport(agent.handle))
    router = DispatchRouter(
        sessionmaker=sessionmaker, bookkeeper=Bookkeeper(sessionmaker),
        jwks_provider=jwks_provider, http_client=client,
    )
    token = mint(signing_key=signing_key, sub="operator:rich", aud="archivist")
    with pytest.raises(DispatchError) as raised:
        await router.dispatch(target_agent="archivist", target_generation=None, task=_sample_task(), caller_jwt=token)
    await client.aclose()
    agent.error = raised.value
    return agent, str(raised.value)


@pytest.mark.parametrize(
    "error",
    [httpx.ReadTimeout("timed out"), httpx.RemoteProtocolError("Server disconnected")],
    ids=["read-timeout", "disconnected"],
)
@pytest.mark.asyncio
async def test_a_dispatch_that_fails_after_sending_cancels_the_agents_task(
    sessionmaker, signing_key, jwks_provider, archivist_row, error
) -> None:
    agent, message = await _dispatch_failing(
        sessionmaker, signing_key, jwks_provider, error,
        httpx.Response(200, json={"id": "t-001", "status": {"state": "canceled"}}),
    )
    assert [r.url.path for r in agent.seen] == ["/a2a/tasks", "/a2a/tasks/t-001/cancel"]
    assert message.startswith("remote dispatch transport error: ")
    assert message.endswith("; archivist stopped it")
    assert not isinstance(agent.error, NotSentError)  # it may have reached the agent (issue 569)


@pytest.mark.asyncio
async def test_an_unconfirmed_cancel_after_a_failed_dispatch_is_reported(
    sessionmaker, signing_key, jwks_provider, archivist_row
) -> None:
    agent, message = await _dispatch_failing(
        sessionmaker, signing_key, jwks_provider, httpx.ReadTimeout("timed out"),
        httpx.Response(404, text="Not Found"),
    )
    assert agent.seen[-1].url.path == "/a2a/tasks/t-001/cancel"
    assert "archivist did not confirm it stopped: HTTP 404" in message


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("refused"), httpx.ConnectTimeout("connect timed out"), httpx.PoolTimeout("no connection free")],
    ids=["refused", "connect-timeout", "pool-timeout"],
)
@pytest.mark.asyncio
async def test_a_dispatch_that_never_connected_sends_no_cancel(
    sessionmaker, signing_key, jwks_provider, archivist_row, error
) -> None:
    agent, message = await _dispatch_failing(
        sessionmaker, signing_key, jwks_provider, error, httpx.Response(200, json={})
    )
    assert [r.url.path for r in agent.seen] == ["/a2a/tasks"]
    assert message.startswith("remote dispatch transport error: ")
    assert isinstance(agent.error, NotSentError)  # never sent: the review engine doesn't count it (issue 569)
