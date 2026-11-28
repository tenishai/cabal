"""In-process BrokerClient: boots a Cabal app in the same asyncio event loop.

Used by the TUI so it can stream responses without a running daemon.
The operator token is passed in, or loaded from TokenStore (the file written
by `cbl login`). With neither, the client mints its own operator token from
the booted signing key (cabal#90): the TUI never starts a daemon or prints a
bootstrap code, so `cbl login` cannot be run from here.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import structlog

from cabal.cli.client import TokenStore
from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.app import create_app
from cabal.core.auth.jwt import OPERATOR_SUB_PREFIX, JWTError, mint, verify
from cabal.core.auth.keys import StoredKey, load_active_signing_key
from cabal.core.auth.revocations import refusal
from cabal.core.broker.router import DispatchError, GuardrailBlocked
from cabal.core.db import open_session
from cabal.core.routes._dispatch_auth import dispatch_audience, is_operator_token
from cabal.tui.client.base import BrokerError

log = structlog.get_logger(__name__)

#: Lifetime of a self-minted operator token. One is minted per message, so
#: this only has to outlast a single dispatch; matching `cbl login`'s hour
#: keeps the two paths alike.
_SELF_MINTED_TTL_SECONDS = 60 * 60


class InProcessBrokerClient:
    """Implements BrokerClient by booting a FastAPI app in-process.

    Context manager: ``async with InProcessBrokerClient(...) as client:``.
    App is started in ``__aenter__`` and torn down in ``__aexit__``.
    """

    default_persona: str

    def __init__(
        self,
        default_persona: str = "archivist",
        config_path: str | None = None,
        db_url: str | None = None,
        acompletion_fn: Any | None = None,
        operator_token: str | None = None,
    ) -> None:
        self.default_persona = default_persona
        self._config_path = config_path

        # Resolve db_url: fall back to env, then convert sync sqlite:// →
        # sqlite+aiosqlite:// (same pattern as conftest.py fixtures).
        resolved_db = db_url or os.environ.get("CABAL_DB_URL")
        if (
            resolved_db is not None
            and resolved_db.startswith("sqlite://")
            and not resolved_db.startswith("sqlite+aiosqlite://")
        ):
            resolved_db = resolved_db.replace("sqlite://", "sqlite+aiosqlite://", 1)
        self._db_url = resolved_db

        self._acompletion_fn = acompletion_fn

        # Resolve operator token: caller > TokenStore > self-minted (cabal#90).
        # A token that IS present is always used, even one that will fail
        # verification: minting around it would also mint around a revoked
        # or wrong-cabal token, which should be reported instead.
        if operator_token is None:
            # renew=False: this client runs its own app; renewing would ask
            # whichever daemon CABAL_URL names.
            operator_token = TokenStore().load(renew=False)
        #: None means "mint one per message once booted" (`_self_minted_token`).
        self._operator_token: str | None = operator_token

        # Per-persona in-session conversation history (A2A Messages, user/agent
        # alternating) threaded into each Task so the persona sees prior turns.
        # Lives only for the life of this process — persistence is techne's job,
        # not this. A stable contextId per persona links the turns.
        self._history: dict[str, list[Message]] = {}
        self._context_ids: dict[str, str] = {}

        # Set during __aenter__
        self._app: Any | None = None
        self._lifespan_cm: Any | None = None
        self._router: Any | None = None
        self._signing_key: StoredKey | None = None

    async def __aenter__(self) -> InProcessBrokerClient:
        self._app = create_app(
            config_path=self._config_path,
            db_url=self._db_url,
            acompletion_fn=self._acompletion_fn,
            print_bootstrap_code=False,
        )
        self._lifespan_cm = self._app.router.lifespan_context(self._app)
        await self._lifespan_cm.__aenter__()
        self._router = self._app.state.dispatch_router

        # Pre-load the signing key for operator and dispatch token minting.
        try:
            async with open_session(self._app.state.sessionmaker) as session:
                self._signing_key = await load_active_signing_key(
                    session, master_key=self._app.state.master_key
                )
            if self._operator_token is None:
                # Fail at boot, not on the first message, when there is no
                # token and no operator_id to mint one for.
                self._self_minted_token()
        except BaseException:
            # A failed __aenter__ gets no __aexit__ -- from `async with`, or
            # from the TUI, which since cabal#36 exits only a broker it entered
            # -- so shut the started app down here rather than leak it. A clean
            # exit, not the exception: thrown into the lifespan it would be
            # logged as a shutdown failure.
            await self._lifespan_cm.__aexit__(None, None, None)
            raise

        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._lifespan_cm is not None:
            await self._lifespan_cm.__aexit__(*exc)

    async def send_message(self, persona: str, text: str) -> AsyncIterator[str]:  # type: ignore[override]
        """Dispatch ``text`` to ``persona``; yield response text deltas.

        Verifies the operator token. A token already aimed at the target
        persona's audience (``_dispatch_auth.dispatch_audience``) is used as
        it is; otherwise the token needs operator scope, where the network
        doors also accept colleague scope, and a narrow dispatch token is
        minted for that audience.

        Raises BrokerError on auth or dispatch failures before the first delta.
        """
        operator_token = (
            self._operator_token
            if self._operator_token is not None
            else self._self_minted_token()
        )
        # Step 1: verify operator token (expected_audience=None → no aud check).
        try:
            claims = verify(
                operator_token,
                key_set=self._app.state.jwks_provider(),
                expected_audience=None,
            )
        except JWTError as exc:
            raise BrokerError(f"operator token invalid: {exc}") from exc
        # The operator's own in-process client, but still a site that accepts
        # a token, so it honours subject revocations like the network doors.
        why = refusal(getattr(self._app.state, "revocations", None), claims)
        if why is not None:
            raise BrokerError(f"operator token invalid: {why}")

        # Step 2: resolve the dispatch token. Only operator scope may re-mint
        # here, but the audience is the doors' own (cabal#234): a federated persona's
        # token carries its sovereign peer's service id, not the bare name.
        async with open_session(self._app.state.sessionmaker) as session:
            audience = await dispatch_audience(session, persona)
        if audience is None:
            raise BrokerError(f"federated target {persona!r} has no federation_audience")
        if claims.get("aud") == audience:
            # Already a correctly-scoped dispatch token.
            dispatch_token = operator_token
        else:
            if not is_operator_token(claims):  # scope AND aud cabal-core (cabal#453)
                raise BrokerError(
                    f"token aud={claims.get('aud')!r} cannot dispatch to {persona!r}; "
                    "token must be an operator token for cabal-core or be pre-scoped to the target"
                )
            sub = claims.get("sub") or ""
            if not sub:
                # cabal#184: no sub means the token failed to identify its
                # bearer; never default it to the "operator" principal.
                raise BrokerError(
                    "operator token carries no sub; refusing to mint a dispatch token"
                )
            if self._signing_key is None:
                raise BrokerError("no active signing key available after boot")
            try:
                dispatch_token = mint(
                    signing_key=self._signing_key,
                    sub=sub,
                    aud=audience,
                    persona=claims.get("cabal_persona"),
                    scope=["dispatch"],
                    operator=True,  # only operator scope reaches here (cabal#164)
                )
            except Exception as exc:  # noqa: BLE001
                raise BrokerError(f"failed to mint dispatch token: {exc}") from exc

        # Step 3: build task, threading this session's prior turns as history
        # so the persona has in-session memory. contextId links the turns.
        user_msg = Message(role="user", parts=[TextPart(text=text)])
        history = self._history.setdefault(persona, [])
        context_id = self._context_ids.setdefault(persona, str(uuid.uuid4()))
        task = Task(
            id=str(uuid.uuid4()),
            contextId=context_id,
            history=list(history),
            status=TaskStatus(state="submitted", message=user_msg),
        )

        # Step 4: stream from the router, capturing the reply so the completed
        # turn can be appended to history for subsequent messages.
        reply_chunks: list[str] = []
        try:
            async for delta in self._router.dispatch_streaming(
                target_agent=persona,
                target_generation=None,
                task=task,
                caller_jwt=dispatch_token,
            ):
                reply_chunks.append(delta)
                yield delta
        except GuardrailBlocked as exc:
            # Ahead of the generic arm (cabal#157): a guard refusing the
            # caller is not the broker failing, and retrying will not help.
            raise BrokerError(
                f"refused by guardrail (retrying will not help): {exc}"
            ) from exc
        except DispatchError as exc:
            raise BrokerError(f"dispatch error: {exc}") from exc

        # Record the completed turn only if the agent actually replied. An empty
        # agent message would serialize as an empty assistant content block,
        # which some providers reject on the next turn (Prudence #101). Recording
        # the pair atomically also keeps history strictly user/agent-alternating.
        if reply_chunks:
            history.append(user_msg)
            history.append(
                Message(role="agent", parts=[TextPart(text="".join(reply_chunks))])
            )

    def _self_minted_token(self) -> str:
        """An operator token for a TUI with no token file (cabal#90).

        The same claims `POST /auth/bootstrap` gives the operator --
        ``sub=operator:<operator_id>``, ``aud=cabal-core``, ``scope=["operator"]``
        -- signed with the key this process already decrypted. Nothing is
        granted that the process did not already hold: whoever can boot this
        cabal in-process has its master key, and so can sign anything.

        Minted for each message (and once at boot, as a check that is then
        discarded) and never written to disk, so a long session never holds an
        expired token and `cbl` never picks one up.
        """
        if self._signing_key is None:
            raise BrokerError("no active signing key available after boot")
        identity = getattr(self._app.state, "identity", None)
        operator_id = (
            identity.cabal.operator_id if identity is not None else None
        ) or os.environ.get("CABAL_OPERATOR_ID")
        if not operator_id:
            raise BrokerError(
                "no operator token found, and none can be minted: operator_id is "
                "not configured. Set cabal.operator_id in identity.toml or the "
                "CABAL_OPERATOR_ID environment variable."
            )
        log.debug("tui.operator_token.self_minted", operator_id=operator_id)
        return mint(
            signing_key=self._signing_key,
            sub=f"{OPERATOR_SUB_PREFIX}{operator_id}",
            aud="cabal-core",
            scope=["operator"],
            ttl_seconds=_SELF_MINTED_TTL_SECONDS,
        )

    def _mint_operator_token(self) -> str:
        """Mint a short-lived operator token from the booted app's signing key.

        Intended for tests: call this after ``__aenter__`` to obtain a
        verifiable token, then assign it to ``self._operator_token`` before
        calling ``send_message``.

            >>> async with InProcessBrokerClient(..., operator_token="x") as c:
            ...     c._operator_token = c._mint_operator_token()
            ...     async for delta in c.send_message("archivist", "hi"): ...
        """
        if self._signing_key is None:
            raise BrokerError("_mint_operator_token called before __aenter__")
        return mint(
            signing_key=self._signing_key,
            sub=f"{OPERATOR_SUB_PREFIX}test",
            aud="cabal-core",
            scope=["operator"],
        )
