"""POST /auth/liminal-operator-token: the operator's way to liminal's operator-only
tools (cabal#453).

liminal refuses documents.refresh, code.refresh and patterns.record unless the
token's cabal_scope holds `operator` beside `dispatch`, and no cabal route minted
one. This route does, narrowly: only for an operator token, aimed at the gateway,
for fifteen minutes, and never renewable.
"""

from __future__ import annotations

import time

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from joserfc import jwt
from typer.testing import CliRunner

import cabal.cli.client as api
from cabal.cli.main import app as cli_app
from cabal.core.auth.jwt import mint
from cabal.core.auth.keys import load_active_signing_key
from cabal.core.db import open_session

OPERATOR = "operator:test-operator"  # conftest sets CABAL_OPERATOR_ID=test-operator
ROUTE = "/auth/liminal-operator-token"


async def _signed(app: FastAPI, **claims) -> str:
    async with open_session(app.state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=app.state.master_key)
    return mint(signing_key=stored, **claims)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _claims(app: FastAPI, token: str) -> dict:
    return jwt.decode(token, app.state.jwks_provider()).claims


@pytest.mark.asyncio
async def test_an_operator_token_exchanges_for_a_short_operator_gateway_token(
    app: FastAPI, client: AsyncClient
) -> None:
    op = await _signed(app, sub=OPERATOR, aud="cabal-core", scope=["operator"])
    r = await client.post(ROUTE, headers=_bearer(op))
    assert r.status_code == 200, r.text
    body = r.json()
    assert (body["aud"], body["persona"]) == ("liminal", "operator")
    claims = _claims(app, body["access_token"])
    assert claims["aud"] == "liminal"
    assert claims["sub"] == OPERATOR
    assert claims["cabal_persona"] == "operator"
    # Exactly what liminal's operator-only gate requires (routes.py _operator_refusal).
    assert set(claims["cabal_scope"]) == {"dispatch", "operator"}
    assert claims["exp"] - claims["iat"] == 15 * 60


@pytest.mark.asyncio
async def test_the_persona_can_be_named(app: FastAPI, client: AsyncClient) -> None:
    op = await _signed(app, sub=OPERATOR, aud="cabal-core", scope=["operator"])
    r = await client.post(ROUTE, json={"persona": "archivist"}, headers=_bearer(op))
    assert r.status_code == 200, r.text
    assert _claims(app, r.json()["access_token"])["cabal_persona"] == "archivist"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "claims",
    [
        {"sub": "persona:archivist", "aud": "cabal-core", "scope": ["dispatch"]},
        {"sub": "agent:room", "aud": "cabal-core", "scope": ["colleague"]},
        {"sub": "service:x", "aud": "cabal-core", "scope": ["operator"]},  # wrong subject
        {"sub": OPERATOR, "aud": "liminal", "scope": ["operator"]},  # wrong audience
        {"sub": OPERATOR, "aud": "cabal-core", "scope": ["dispatch"]},  # no operator scope
    ],
)
async def test_only_an_operator_token_for_cabal_core_is_exchanged(
    app: FastAPI, client: AsyncClient, claims: dict
) -> None:
    token = await _signed(app, **claims)
    r = await client.post(ROUTE, headers=_bearer(token))
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_it_needs_a_valid_unrevoked_bearer(app: FastAPI, client: AsyncClient) -> None:
    assert (await client.post(ROUTE)).status_code == 401
    lapsed = await _signed(app, sub=OPERATOR, aud="cabal-core", scope=["operator"],
                           ttl_seconds=60, now=int(time.time()) - 3600)
    assert (await client.post(ROUTE, headers=_bearer(lapsed))).status_code == 401

    old = await _signed(app, sub=OPERATOR, aud="cabal-core", scope=["operator"],
                        now=int(time.time()) - 120)
    revoked = await client.post("/admin/token/revoke", json={"sub": OPERATOR}, headers=_bearer(old))
    assert revoked.status_code == 200, revoked.text
    r = await client.post(ROUTE, headers=_bearer(old))
    assert r.status_code == 401 and "revoked" in r.text


@pytest.mark.asyncio
async def test_the_gateway_token_cannot_be_renewed_or_re_exchanged(
    app: FastAPI, client: AsyncClient
) -> None:
    """It is aimed at liminal, so neither /auth/renew nor this route accepts it:
    the operator's own token stays the only standing operator credential."""
    op = await _signed(app, sub=OPERATOR, aud="cabal-core", scope=["operator"])
    gateway = (await client.post(ROUTE, headers=_bearer(op))).json()["access_token"]
    assert (await client.post("/auth/renew", headers=_bearer(gateway))).status_code == 403
    assert (await client.post(ROUTE, headers=_bearer(gateway))).status_code == 403
    assert (await client.get("/admin/agents", headers=_bearer(gateway))).status_code == 403
    # The door the first review found open: operator scope on the gateway audience
    # read any persona's decrypted secrets.
    r = await client.get("/admin/secrets/archivist/github", headers=_bearer(gateway))
    assert r.status_code == 403, r.text


@pytest.mark.asyncio
async def test_a_gateway_secrets_fetch_token_still_reads_secrets(
    app: FastAPI, client: AsyncClient
) -> None:
    """The pairing fix must not break liminal's own credential fetch."""
    svc = await _signed(app, sub="service:liminal", aud="liminal", scope=["secrets-fetch"])
    r = await client.get("/admin/secrets/archivist/github", headers=_bearer(svc))
    assert r.status_code != 403, r.text


@pytest.mark.asyncio
async def test_the_token_is_aimed_at_the_configured_gateway_audience(
    app: FastAPI, client: AsyncClient
) -> None:
    from cabal.config.identity import IdentityConfig, LiminalConfig

    app.state.identity = IdentityConfig(liminal=LiminalConfig(jwt_aud="my-gateway"))
    op = await _signed(app, sub=OPERATOR, aud="cabal-core", scope=["operator"])
    r = await client.post(ROUTE, headers=_bearer(op))
    assert r.status_code == 200, r.text
    assert r.json()["aud"] == "my-gateway"
    assert _claims(app, r.json()["access_token"])["aud"] == "my-gateway"


def test_cbl_prints_the_token_on_stdout(monkeypatch) -> None:
    monkeypatch.setattr(api.TokenStore, "load", lambda self, **kw: "saved-operator-token")
    seen: dict = {}

    def fake(*, token: str, persona: str = "operator") -> dict:
        seen.update(token=token, persona=persona)
        return {"access_token": "gw-token", "aud": "liminal", "persona": persona,
                "expires_at": "2026-11-28T12:00:00+00:00"}

    monkeypatch.setattr(api, "liminal_operator_token", fake)
    result = CliRunner().invoke(cli_app, ["token", "liminal-operator", "--persona", "archivist"])
    assert result.exit_code == 0, result.output
    assert result.stdout.strip() == "gw-token"
    assert seen == {"token": "saved-operator-token", "persona": "archivist"}


def test_cbl_exits_1_with_nothing_on_stdout_without_a_saved_token(monkeypatch) -> None:
    """`$(cbl token liminal-operator)` callers rely on stdout holding only a token."""
    monkeypatch.setattr(api.TokenStore, "load", lambda self, **kw: None)
    result = CliRunner().invoke(cli_app, ["token", "liminal-operator"])
    assert result.exit_code == 1
    assert result.stdout == ""


async def _rpc(client: AsyncClient, token: str, method: str, params: dict) -> dict:
    r = await client.post(
        "/agents/echo",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers=_bearer(token),
    )
    return r.json()


@pytest.mark.asyncio
async def test_the_gateway_token_cannot_read_another_callers_task(
    app: FastAPI, client: AsyncClient
) -> None:
    """Prudence, #453 round 2: legacy tasks/get read operator status from the scope
    alone, so the gateway token read any caller's task result. The real operator
    token still can."""
    other = await _signed(app, sub="agent:someone-else", aud="echo", scope=["dispatch"])
    sent = await _rpc(client, other, "message/send",
                      {"message": {"role": "user", "parts": [{"kind": "text", "text": "mine"}]}})
    task_id = sent["result"]["id"]

    op = await _signed(app, sub=OPERATOR, aud="cabal-core", scope=["operator"])
    gateway = (await client.post(ROUTE, headers=_bearer(op))).json()["access_token"]
    refused = await _rpc(client, gateway, "tasks/get", {"id": task_id})
    assert refused.get("result") is None and refused["error"] is not None, refused

    allowed = await _rpc(client, op, "tasks/get", {"id": task_id})
    assert allowed.get("error") is None and allowed["result"]["id"] == task_id, allowed


def test_is_operator_token_needs_both_halves() -> None:
    from cabal.core.routes._dispatch_auth import is_operator_token

    assert is_operator_token({"aud": "cabal-core", "cabal_scope": ["operator"]})
    assert not is_operator_token({"aud": "liminal", "cabal_scope": ["dispatch", "operator"]})
    assert not is_operator_token({"aud": "cabal-core", "cabal_scope": ["colleague"]})
