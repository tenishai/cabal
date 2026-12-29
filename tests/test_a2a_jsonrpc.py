"""A2A JSON-RPC envelope tests (pre-1.0 method names; see #261)."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select

from cabal.core.a2a.jsonrpc import (
    ERROR_AGENT_NOT_FOUND,
    ERROR_INVALID_REQUEST,
    ERROR_METHOD_NOT_FOUND,
    ERROR_UNAUTHORIZED,
)
from cabal.core.models import BootstrapCode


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
async def test_well_known_agent_card_per_agent(app: FastAPI, client: AsyncClient) -> None:
    r = await client.get("/agents/echo/.well-known/agent-card")
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "echo"


@pytest.mark.asyncio
async def test_well_known_unknown_agent(app: FastAPI, client: AsyncClient) -> None:
    r = await client.get("/agents/nope/.well-known/agent-card")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_message_send_dispatches_to_echo(
    app: FastAPI, client: AsyncClient
) -> None:
    token = await _bootstrap_token(app, client)
    envelope = {
        "jsonrpc": "2.0",
        "id": "req-1",
        "method": "message/send",
        "params": {
            "message": {
                "role": "user",
                "parts": [{"kind": "text", "text": "hello rpc"}],
            }
        },
    }
    r = await client.post(
        "/agents/echo",
        json=envelope,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["jsonrpc"] == "2.0"
    assert body["id"] == "req-1"
    assert body.get("error") is None, body
    task = body["result"]
    assert task["status"]["state"] == "completed"
    assert task["status"]["message"]["parts"][0]["text"] == "echo: hello rpc"


@pytest.mark.asyncio
async def test_message_send_unknown_agent(
    app: FastAPI, client: AsyncClient
) -> None:
    token = await _bootstrap_token(app, client)
    envelope = {
        "jsonrpc": "2.0",
        "id": 42,
        "method": "message/send",
        "params": {
            "message": {"role": "user", "parts": [{"kind": "text", "text": "x"}]}
        },
    }
    r = await client.post(
        "/agents/ghostly",
        json=envelope,
        headers={"Authorization": f"Bearer {token}"},
    )
    body = r.json()
    assert body["error"]["code"] == ERROR_AGENT_NOT_FOUND


@pytest.mark.asyncio
async def test_tasks_get_returns_persisted_result(
    app: FastAPI, client: AsyncClient
) -> None:
    """A message/send write + tasks/get read roundtrip."""
    token = await _bootstrap_token(app, client)
    send_env = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "message/send",
        "params": {
            "message": {"role": "user", "parts": [{"kind": "text", "text": "store me"}]}
        },
    }
    r = await client.post(
        "/agents/echo",
        json=send_env,
        headers={"Authorization": f"Bearer {token}"},
    )
    task = r.json()["result"]
    task_id = task["id"]

    # Same agent path; tasks/get pulls the persisted result_json
    get_env = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tasks/get",
        "params": {"id": task_id},
    }
    r = await client.post(
        "/agents/echo",
        json=get_env,
        headers={"Authorization": f"Bearer {token}"},
    )
    body = r.json()
    assert body["result"]["id"] == task_id
    assert body["result"]["status"]["state"] == "completed"


@pytest.mark.asyncio
async def test_invalid_json_body_rejected(client: AsyncClient) -> None:
    r = await client.post(
        "/agents/echo",
        content="not json",
        headers={"Authorization": "Bearer abc.def.ghi", "Content-Type": "application/json"},
    )
    body = r.json()
    assert body["error"]["code"] == ERROR_INVALID_REQUEST


@pytest.mark.asyncio
async def test_unknown_method_returns_method_not_found(
    app: FastAPI, client: AsyncClient
) -> None:
    token = await _bootstrap_token(app, client)
    envelope = {"jsonrpc": "2.0", "id": 1, "method": "agents/banish", "params": {}}
    r = await client.post(
        "/agents/echo",
        json=envelope,
        headers={"Authorization": f"Bearer {token}"},
    )
    body = r.json()
    assert body["error"]["code"] == ERROR_METHOD_NOT_FOUND


@pytest.mark.asyncio
async def test_missing_auth_returns_unauthorized(client: AsyncClient) -> None:
    envelope = {"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {}}
    r = await client.post("/agents/echo", json=envelope)
    body = r.json()
    assert body["error"]["code"] == ERROR_UNAUTHORIZED


@pytest.mark.asyncio
async def test_tasks_get_unknown_id(app: FastAPI, client: AsyncClient) -> None:
    token = await _bootstrap_token(app, client)
    envelope = {
        "jsonrpc": "2.0",
        "id": 7,
        "method": "tasks/get",
        "params": {"id": "never-existed"},
    }
    r = await client.post(
        "/agents/echo",
        json=envelope,
        headers={"Authorization": f"Bearer {token}"},
    )
    body = r.json()
    assert body["error"]["code"] == ERROR_AGENT_NOT_FOUND
    assert "never-existed" in body["error"]["message"]


# ---- issue 519: tasks/get follows the v1 read rule ---------------------------


async def _peer_and_echo_task(app: FastAPI) -> None:
    """A federated peer, and a task alice sent to echo."""
    from cabal.core.bulletin import store as bulletin_store
    from cabal.core.models import Persona
    from tests.test_a2a_v1_tasks import _in_flight_row

    async with app.state.sessionmaker() as s:
        s.add(Persona(name="peer", config_json={}))
        await s.flush()
        await bulletin_store.register_federated(
            s, name="peer", persona_name="peer", endpoint="https://peer.example",
            federation_audience="peer@remote", agent_card_json={"name": "peer"},
            agent_card_kid="kid-peer",
        )
        await s.commit()
    await _in_flight_row(app, "t-echo", "echo", "agent:alice")


async def _get(client: AsyncClient, token: str, agent: str, task_id: str) -> dict:
    r = await client.post(
        f"/agents/{agent}",
        json={"jsonrpc": "2.0", "id": 1, "method": "tasks/get", "params": {"id": task_id}},
        headers={"Authorization": f"Bearer {token}"},
    )
    return r.json()


@pytest.mark.asyncio
async def test_a_token_forwarded_to_a_federated_peer_cannot_read_a_task_on_another_agent(
    app: FastAPI, client: AsyncClient
) -> None:
    """The dispatch token cabal mints for alice's hop to `peer` carries alice's
    sub and peer's audience, and goes to the peer. It must not read alice's
    task on echo, by either agent's path."""
    from tests.test_schedule import _token

    await _peer_and_echo_task(app)
    forwarded = await _token(app, "agent:alice", aud="peer@remote")

    on_echo = await _get(client, forwarded, "echo", "t-echo")
    assert on_echo.get("result") is None and on_echo["error"]["code"] == ERROR_UNAUTHORIZED, on_echo
    assert "cannot read tasks on 'echo'" in on_echo["error"]["message"]

    on_peer = await _get(client, forwarded, "peer", "t-echo")
    assert on_peer.get("result") is None and on_peer["error"]["code"] == ERROR_AGENT_NOT_FOUND, on_peer


@pytest.mark.asyncio
async def test_the_callers_own_token_for_the_agent_still_reads_its_task(
    app: FastAPI, client: AsyncClient
) -> None:
    from tests.test_schedule import _token

    await _peer_and_echo_task(app)
    own = await _token(app, "agent:alice", aud="echo")
    body = await _get(client, own, "echo", "t-echo")
    assert body.get("error") is None and body["result"]["id"] == "t-echo", body
    someone_else = await _token(app, "agent:bob", aud="echo")
    refused = await _get(client, someone_else, "echo", "t-echo")
    assert refused["error"]["code"] == ERROR_AGENT_NOT_FOUND
