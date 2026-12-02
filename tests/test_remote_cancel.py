# ruff: noqa: F811 -- pytest fixtures imported from test_broker_router
"""An abort reaches a task dispatched to a remote agent (cabal issue 508)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from cabal.core.auth.jwt import mint
from cabal.core.broker.bookkeeping import Bookkeeper
from cabal.core.broker.router import DispatchContext, DispatchRouter
from tests.test_broker_router import (  # noqa: F401 -- fixtures
    _sample_task,
    archivist_row,
    jwks_provider,
    master_key,
    sessionmaker,
    signing_key,
)


def _agent(cancel_reply: httpx.Response | Exception) -> tuple[httpx.MockTransport, list[httpx.Request], asyncio.Event]:
    """An agent whose dispatch never answers, and whose cancel answers `cancel_reply`."""
    seen: list[httpx.Request] = []
    started = asyncio.Event()

    async def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/cancel"):
            if isinstance(cancel_reply, Exception):
                raise cancel_reply
            return cancel_reply
        started.set()
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    return httpx.MockTransport(handle), seen, started


async def _dispatch_then_abort(sessionmaker, signing_key, jwks_provider, cancel_reply, cancel_token=None):
    transport, seen, started = _agent(cancel_reply)
    async with httpx.AsyncClient(transport=transport) as client:
        router = DispatchRouter(
            sessionmaker=sessionmaker, bookkeeper=Bookkeeper(sessionmaker),
            jwks_provider=jwks_provider, http_client=client,
        )
        router.cancel_token = cancel_token
        token = mint(signing_key=signing_key, sub="operator:rich", aud="archivist")
        run = asyncio.create_task(
            router.dispatch(target_agent="archivist", target_generation=None, task=_sample_task(), caller_jwt=token)
        )
        await asyncio.wait_for(started.wait(), 5)
        assert router.abort_coordinator.abort("t-001", reason="canceled by the caller (CancelTask)") >= 1
        response = await asyncio.wait_for(run, 5)
    return response, seen, token


@pytest.mark.asyncio
async def test_an_abort_tells_the_agent_to_cancel_and_ends_the_task_canceled(
    sessionmaker, signing_key, jwks_provider, archivist_row
) -> None:
    minted: list[DispatchContext] = []

    async def fresh(ctx: DispatchContext) -> str:
        minted.append(ctx)
        return "fresh-token"

    response, seen, _ = await _dispatch_then_abort(
        sessionmaker, signing_key, jwks_provider,
        httpx.Response(200, json={"id": "t-001", "status": {"state": "canceled"}}), cancel_token=fresh,
    )
    assert response.status.state == "canceled"
    assert response.metadata["cabal_reason_message"] == "canceled by the caller (CancelTask); archivist stopped it"
    cancel = seen[-1]
    assert str(cancel.url) == "http://archivist:7400/a2a/tasks/t-001/cancel"
    # A fresh token, not the five-minute hop token, for the same caller.
    assert cancel.headers["authorization"] == "Bearer fresh-token"
    assert minted[0].caller_agent == "operator:rich" and minted[0].target.name == "archivist"


@pytest.mark.asyncio
async def test_an_agent_without_the_cancel_route_is_named_in_the_reason(
    sessionmaker, signing_key, jwks_provider, archivist_row
) -> None:
    response, seen, token = await _dispatch_then_abort(
        sessionmaker, signing_key, jwks_provider, httpx.Response(404, text="Not Found"),
    )
    assert response.status.state == "canceled"
    assert "archivist did not confirm it stopped: HTTP 404 Not Found" in response.metadata["cabal_reason_message"]
    assert seen[-1].headers["authorization"] == f"Bearer {token}"  # no minter: the hop token


@pytest.mark.asyncio
async def test_an_unreachable_agent_is_named_in_the_reason(
    sessionmaker, signing_key, jwks_provider, archivist_row
) -> None:
    response, _, _ = await _dispatch_then_abort(
        sessionmaker, signing_key, jwks_provider, httpx.ConnectError("refused"),
    )
    assert response.status.state == "canceled"
    assert "archivist could not be told to stop" in response.metadata["cabal_reason_message"]
