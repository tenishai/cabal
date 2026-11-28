"""Authentication routes.

POST /auth/bootstrap — consume a bootstrap code, mint a JWT.
POST /auth/renew — swap a still-valid operator token for a fresh one (#395).
GET /auth/revocations — every subject's revocation cutoff, for the gateway.

The code is one-shot: it succeeds exactly once or returns 401 with a
specific error code so the client can distinguish unknown/expired/used.
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta

import structlog
from fastapi import APIRouter, Header, HTTPException, Request, status
from pydantic import BaseModel, Field

from cabal.core.auth.bootstrap_codes import BootstrapCodeError, consume
from cabal.core.auth.jwt import OPERATOR_SUB_PREFIX, JWTError, extract_bearer, mint, verify
from cabal.core.auth.keys import load_active_signing_key
from cabal.core.auth.revocations import refusal
from cabal.core.db import open_session
from cabal.core.routes.admin import _gateway_audience, _require_secrets_fetch

router = APIRouter(prefix="/auth", tags=["auth"])


log = structlog.get_logger(__name__)


class BootstrapRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=64)


class BootstrapResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    persona: str | None = None


@router.post("/bootstrap", response_model=BootstrapResponse)
async def bootstrap(req: BootstrapRequest, request: Request) -> BootstrapResponse:
    sessionmaker = request.app.state.sessionmaker
    master_key = request.app.state.master_key

    # Run the entire bootstrap inside the transaction so that ANY failure —
    # missing signing key, unconfigured operator_id, mint error — rolls back
    # the consume() below (open_session rolls back on exception). A one-shot
    # code exists for replay prevention, not misconfiguration punishment: a
    # server-side 500 must not burn it. Previously the operator_id check and
    # mint ran *after* the block committed, so a config mistake spent the
    # operator's code and cost a daemon restart. See cabal#78.
    async with open_session(sessionmaker) as session:
        try:
            persona_name = await consume(session, req.code)
        except BootstrapCodeError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
            ) from exc

        stored = await load_active_signing_key(session, master_key=master_key)
        if stored is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="no active signing key",
            )

        if persona_name is None:
            identity = getattr(request.app.state, "identity", None)
            operator_id = (
                (identity.cabal.operator_id if identity is not None else None)
                or os.environ.get("CABAL_OPERATOR_ID")
            )
            if not operator_id:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=(
                        "operator_id not configured; "
                        "set cabal.operator_id in identity.toml or CABAL_OPERATOR_ID env var"
                    ),
                )
            sub = f"{OPERATOR_SUB_PREFIX}{operator_id}"
            aud = "cabal-core"
            scope = ["operator"]
        else:
            sub = f"persona:{persona_name}"
            aud = persona_name
            scope = ["dispatch"]

        token = mint(
            signing_key=stored,
            sub=sub,
            aud=aud,
            persona=persona_name,
            scope=scope,
            ttl_seconds=_operator_ttl(request) if persona_name is None else 60 * 60,
        )

    return BootstrapResponse(access_token=token, persona=persona_name)


def _operator_ttl(request: Request) -> int:
    identity = getattr(request.app.state, "identity", None)
    return identity.cabal.operator_token_ttl_seconds if identity is not None else 60 * 60


# ---- operator token renewal (#395) -----------------------------------------


@router.post("/renew", response_model=BootstrapResponse)
async def renew(
    request: Request,
    authorization: str | None = Header(default=None),
) -> BootstrapResponse:
    """Swap a valid, unexpired operator token for a new one.

    Bootstrap codes are single-use and minted only at daemon start, so
    without this an operator's session ended an hour after login and the
    only way back was a restart, which fails every task in flight. The new
    token has the old one's subject, aud cabal-core and the operator scope,
    so nothing is gained that wasn't held. An expired or revoked token is
    refused: a lapsed session still needs a code.

    Gates in `liminal_token`'s order: bearer, `verify()` (signature,
    issuer, expiry) and revocation are 401; audience and scope are 403.
    """
    try:
        claims = verify(
            extract_bearer(authorization),
            key_set=request.app.state.jwks_provider(),
            expected_audience=None,  # checked by hand below: 403, not 401 (D-017)
        )
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
        ) from exc
    # The new token's iat would fall after a revocation cutoff, so a revoked
    # token must not be renewed.
    if (why := refusal(getattr(request.app.state, "revocations", None), claims)) is not None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=why)
    if claims.get("aud") != "cabal-core":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="invalid_audience")
    sub = str(claims.get("sub") or "")
    if "operator" not in (claims.get("cabal_scope") or []) or not sub.startswith(
        OPERATOR_SUB_PREFIX
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="only an operator token renews"
        )

    async with open_session(request.app.state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=request.app.state.master_key)
    if stored is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="no active signing key",
        )
    token = mint(
        signing_key=stored,
        sub=sub,
        aud="cabal-core",
        scope=["operator"],
        ttl_seconds=_operator_ttl(request),
    )
    return BootstrapResponse(access_token=token)


# ---- gateway token exchange (external-MCP arc, C1) ------------------------

_LIMINAL_TTL_SECONDS = 15 * 60


class LiminalTokenResponse(BaseModel):
    access_token: str
    token_type: str = "Bearer"
    aud: str
    persona: str
    expires_at: str


@router.post("/liminal-token", response_model=LiminalTokenResponse)
async def liminal_token(
    request: Request,
    authorization: str | None = Header(default=None),
) -> LiminalTokenResponse:
    """Exchange a colleague token for a short-lived gateway token.

    The colleague JWT is standing identity (year-scale, aud cabal-core);
    the MCP gateway deliberately demands its own audience so standing
    identity cannot open it directly. This route is the swap: prove you
    are an agent this switchboard minted, get a fifteen-minute
    aud="liminal" token whose persona is your agent name -- the key the
    gateway's policy store grants on. Nothing here grants anything: an
    exchanged token for an ungranted agent opens exactly zero tools, and
    a leaked one dies inside the quarter hour.

    Colleague-scope only, deliberately: operators already hold
    /admin/token/mint-service for service tokens, and a dispatch-scoped
    persona token is a call credential, not a standing identity to
    exchange.

    The gate is inlined rather than borrowed from the admin module. That
    was written while the shared scope helper was still in flight; it has
    since LANDED (`admin._require_scope`, cabal#124), so folding this route
    into it is now a live follow-up rather than a future one.

    One thing to carry across if you do: the gates run in this order. A
    missing bearer dies in `extract_bearer`, then `verify()` (signature,
    issuer, expiry), then revocation, then audience, then scope. The first
    three are 401, the last two 403. Audience is checked by hand after an
    audience-free `verify()`, the same way `_require_scope` does it, so a
    validly signed token aimed elsewhere gets 403 per CABAL-DECISIONS
    D-017 (#191). It used to ride inside `verify(expected_audience=...)`
    and inherit the signature failure's 401.
    """
    try:
        claims = verify(
            extract_bearer(authorization),
            key_set=request.app.state.jwks_provider(),
            expected_audience=None,  # checked by hand below: 403, not 401 (D-017)
        )
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
        ) from exc
    # A revoked pass must not buy a fresh gateway token: the new token's iat
    # would be after the cutoff, so nothing downstream could refuse it.
    if (why := refusal(getattr(request.app.state, "revocations", None), claims)) is not None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=why)
    if claims.get("aud") != "cabal-core":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="invalid_audience",
        )
    if "colleague" not in (claims.get("cabal_scope") or []):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="requires colleague scope",
        )
    sub = str(claims.get("sub") or "")
    if sub.startswith("agent:"):
        persona = sub.split(":", 1)[1]
    else:
        persona = str(claims.get("cabal_persona") or "")
    if not persona:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="token carries no agent identity to exchange",
        )

    async with open_session(request.app.state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=request.app.state.master_key)
    if stored is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="no active signing key",
        )

    token = mint(
        signing_key=stored,
        sub=sub,
        aud="liminal",  # must match admin.py's _AUD_LIMINAL / the gateway registry
        persona=persona,
        scope=["mcp"],
        ttl_seconds=_LIMINAL_TTL_SECONDS,
    )
    expires_at = (datetime.now(UTC) + timedelta(seconds=_LIMINAL_TTL_SECONDS)).isoformat()
    return LiminalTokenResponse(
        access_token=token,
        aud="liminal",
        persona=persona,
        expires_at=expires_at,
    )


class LiminalOperatorTokenRequest(BaseModel):
    #: The persona the gateway resolves this call's credentials under. Not "run as
    #: that persona": the token carries no `cabal_tool_extras`, so the persona's
    #: allowed_handlers and db-path overrides do not come with it (handlers use
    #: their defaults), and in a sovereign gateway the grant decides.
    persona: str = Field(default="operator", min_length=1, max_length=64)


@router.post("/liminal-operator-token", response_model=LiminalTokenResponse)
async def liminal_operator_token(
    request: Request,
    body: LiminalOperatorTokenRequest | None = None,
    authorization: str | None = Header(default=None),
) -> LiminalTokenResponse:
    """Exchange the operator's own token for a fifteen-minute gateway token that
    can reach liminal's operator-only tools (cabal#453).

    liminal refuses `documents.refresh`, `code.refresh` and `patterns.record`
    unless the token's `cabal_scope` holds `operator` beside `dispatch`, and no
    cabal route minted such a token: `cbl login` mints `operator` only (aud
    cabal-core), and mint-service refuses operator scope (#403). This is the
    narrow path the issue chose (option 1):

      - only an operator token gets one: aud cabal-core, `operator` scope and an
        `operator:` sub, the same gate as /auth/renew;
      - it is aimed at the gateway (`[liminal] jwt_aud`, default "liminal"), so no
        door here accepts it as an operator token: /admin wants aud cabal-core, and
        /admin/secrets honours operator scope only on cabal-core
        (`_require_secrets_fetch`), the hole this route's first review found;
      - it lives fifteen minutes and cannot be renewed: /auth/renew refuses any
        aud but cabal-core, so keeping operator reach means holding the
        operator's own token, which #403 kept the only standing operator credential.

    Gates in liminal_token's order: bearer, verify() and revocation are 401;
    audience and scope are 403.
    """
    try:
        claims = verify(
            extract_bearer(authorization),
            key_set=request.app.state.jwks_provider(),
            expected_audience=None,  # checked by hand below: 403, not 401 (D-017)
        )
    except JWTError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
        ) from exc
    if (why := refusal(getattr(request.app.state, "revocations", None), claims)) is not None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=why)
    if claims.get("aud") != "cabal-core":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="invalid_audience")
    sub = str(claims.get("sub") or "")
    if "operator" not in (claims.get("cabal_scope") or []) or not sub.startswith(
        OPERATOR_SUB_PREFIX
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="only an operator token is exchanged for an operator gateway token",
        )
    persona = (body or LiminalOperatorTokenRequest()).persona

    async with open_session(request.app.state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=request.app.state.master_key)
    if stored is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="no active signing key",
        )
    # The deployment's gateway audience (`[liminal] jwt_aud`, cabal#187), not the
    # literal: a renamed gateway would refuse a token aimed at "liminal".
    aud = _gateway_audience(request)
    token = mint(
        signing_key=stored,
        sub=sub,
        aud=aud,
        persona=persona,
        scope=["dispatch", "operator"],
        ttl_seconds=_LIMINAL_TTL_SECONDS,
    )
    log.info("auth.liminal_operator_token", sub=sub, persona=persona, aud=aud)
    expires_at = (datetime.now(UTC) + timedelta(seconds=_LIMINAL_TTL_SECONDS)).isoformat()
    return LiminalTokenResponse(access_token=token, aud=aud, persona=persona, expires_at=expires_at)


class RevocationsResponse(BaseModel):
    revocations: dict[str, int]
    generated_at: int


@router.get("/revocations", response_model=RevocationsResponse)
async def list_revocations(
    request: Request,
    authorization: str | None = Header(default=None),
) -> RevocationsResponse:
    """Every subject with a revocation cutoff, as `{sub: not_before}`.

    The gateway verifies cabal-minted tokens itself and never saw this
    list, so a revoked subject kept gateway access until its token expired
    (liminal#228). It polls here and refuses `iat < not_before` itself.

    Auth is the secrets-fetch gate (`_require_secrets_fetch`), the token
    the gateway already holds for `GET /admin/secrets/...`: operator or
    `secrets-fetch` scope, audience `cabal-core` or the gateway's. Read
    from the in-memory list, not the table, so a poll costs no query.
    """
    _require_secrets_fetch(request, extract_bearer(authorization))
    revocations = getattr(request.app.state, "revocations", None)
    if revocations is None:
        # An empty map would tell the gateway nothing is revoked.
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="revocations are not loaded",
        )
    return RevocationsResponse(
        revocations=revocations.snapshot(),
        generated_at=int(time.time()),
    )
