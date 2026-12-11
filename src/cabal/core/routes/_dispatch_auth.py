"""Who may dispatch to an agent: one policy for the network doors (#267, #234).

The REST route (`routes/tasks.py`), the legacy JSON-RPC route
(`routes/a2a_jsonrpc.py`) and the A2A v1.0 route (`routes/a2a_v1.py`) all
dispatch to a persona on behalf of a bearer token. They must agree on who may
do that, so the decision lives here once and each route only translates a
refusal into its own wire form.

The TUI's in-process client (`tui/client/inprocess.py`) keeps its own policy,
where only operator scope may re-mint, but takes the token's audience from
`dispatch_audience` like the doors do.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import structlog
from fastapi import Request

from cabal.core import dispatch_pairs
from cabal.core.a2a.inbound import Tree, inbound_metadata, operator_tree
from cabal.core.auth.jwt import JWTError, mint, verify
from cabal.core.auth.keys import load_active_signing_key
from cabal.core.auth.revocations import refusal
from cabal.core.bulletin import store as bulletin_store
from cabal.core.db import open_session
from cabal.core.models import Event

log = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class DispatchRefusal:
    """Why a token may not dispatch.

    `kind` is what a route needs to choose its answer: `unauthenticated` (no
    valid, unrevoked token), `forbidden` (a valid token the policy refuses),
    or `internal` (a server-side fault). `legacy_forbidden` keeps the legacy
    route's historical split: it answers a scope refusal as unauthorized and
    only a dispatch-pairs refusal as forbidden.

    `check` names which check refused, for the operator's log and audit row
    (#315): token, revoked, audience, scope, sub, pair or signing_key.

    `remedy` is a machine-readable code for the fix, when there is one a
    person can act on, so a runtime can pass it on without parsing prose
    (#329). Only the pair check sets one today: `colleague_invite`. Every
    route sends it next to the message: REST and v1.0 through `body_fields`,
    legacy JSON-RPC (send and stream) as the error's `data`.
    """

    kind: Literal["unauthenticated", "forbidden", "internal"]
    message: str
    legacy_forbidden: bool = False
    check: str = ""
    remedy: str = ""

    def body_fields(self) -> dict[str, str]:
        """`{"detail": message}` plus `remedy` when set: the body the REST and
        A2A v1.0 routes send. `detail` stays a string: daedalus 0.5.0's
        `_refusal_detail` passes the body's `detail` through `str()` into the
        text the model sees."""
        fields = {"detail": self.message}
        if self.remedy:
            fields["remedy"] = self.remedy
        return fields


def verify_caller(request: Request, raw_token: str) -> dict[str, Any] | DispatchRefusal:
    """The token's claims, or a refusal if it is invalid or revoked."""
    try:
        claims = verify(raw_token, key_set=request.app.state.jwks_provider(), expected_audience=None)
    except JWTError as exc:
        return DispatchRefusal("unauthenticated", str(exc), check="token")
    if (why := refusal(getattr(request.app.state, "revocations", None), claims)) is not None:
        return DispatchRefusal("unauthenticated", why, check="revoked")
    return claims


#: The audience of operator and colleague tokens: bootstrap and /auth/renew
#: mint operator tokens for it, and the room (kobo) mints colleague passes for it.
_CORE_AUDIENCE = "cabal-core"

def is_operator_token(claims: dict[str, Any]) -> bool:
    """True for an operator token: `operator` scope ON a cabal-core token.

    The pair, never the scope alone (cabal#453 review). An aud=liminal token with
    operator scope exists now (/auth/liminal-operator-token, for liminal's
    operator-only tools) and must open nothing here; every check that reads
    "operator" out of cabal_scope on its own let it act as the operator."""
    return claims.get("aud") == _CORE_AUDIENCE and "operator" in (
        claims.get("cabal_scope") or []
    )


async def inbound_tree(
    request: Request, raw_token: str, metadata: dict[str, Any] | None
) -> tuple[dict[str, Any], Tree]:
    """A dispatch's metadata as cabal accepts it, and its place in the task tree
    (issue 533): `(inbound_metadata(...), inbound.Tree)`. Every network door calls
    this after `dispatch_token` has accepted the token.

    An operator-scope token (`is_operator_token`, scope and audience both) keeps
    `cabal_parent_task` and `cabal_root_budget` and has them checked; any other
    caller has every reserved key dropped (#401) and gets an empty tree. Raises
    `inbound.TreeRefused` for an operator's key that can't be honoured."""
    claims = verify_caller(request, raw_token)
    operator = not isinstance(claims, DispatchRefusal) and is_operator_token(claims)
    kept = inbound_metadata(metadata, operator=operator)
    tree = await operator_tree(request.app.state.sessionmaker, kept, operator=operator)
    return kept, tree


#: Scopes whose `cabal-core` token may read tasks on any persona's path (#296),
#: and may be re-minted into a dispatch token for any target (#472).
_CORE_READ_SCOPES = frozenset({"operator", "colleague"})


async def task_reader(request: Request, raw_token: str, target: str) -> dict[str, Any] | DispatchRefusal:
    """The caller's claims if it may read, answer or cancel tasks on
    `target`'s path, or why not (#296).

    A token aimed at the target's dispatch audience (an outside agent's
    per-persona token, `docs/outside-agents.md`), or an operator or colleague
    token aimed at `cabal-core`, the same rule a new SendMessage follows in
    `_mint_for` (#472). A per-persona token therefore reaches one persona for
    every method. Which tasks the caller then sees is still decided by `sub` (the
    route's `_visible` and `_owner_filter`). Colleague tokens need no
    dispatch pair to read, as before."""
    claims = verify_caller(request, raw_token)
    if isinstance(claims, DispatchRefusal):
        return claims
    aud = claims.get("aud")
    if aud == _CORE_AUDIENCE and _CORE_READ_SCOPES & set(claims.get("cabal_scope") or []):
        return claims
    async with open_session(request.app.state.sessionmaker) as session:
        audience = await dispatch_audience(session, target)
    if audience is not None and aud == audience:
        return claims
    log.warning(
        "tasks.read_refused",
        caller=_bounded(claims.get("sub") or None),
        target=_bounded(target),
        aud=_bounded(str(aud)),
    )
    return DispatchRefusal(
        "forbidden",
        f"token aud={aud!r} cannot read tasks on {target!r} (needs aud {audience or target!r}, "
        "or operator or colleague scope with aud 'cabal-core')",
        check="audience",
    )


async def dispatch_audience(session: Any, target: str) -> str | None:
    """The `aud` a dispatch token for `target` must carry.

    A `federated` target's token is forwarded to the sovereign peer, so its
    audience is that peer's service id, not the bare agent name (cabal#45).
    None means a federated target with no `federation_audience`, which is a
    registration fault.
    """
    row = await bulletin_store.get_active(session, target)
    if row is not None and row.kind == "federated":
        return row.federation_audience or None
    return target


async def dispatch_token(request: Request, raw_token: str, target: str) -> str | DispatchRefusal:
    """A token that may dispatch to `target`, or why there is none.

    A token already aimed at the target's audience is used as it is.
    Otherwise the caller needs operator or colleague scope on a token aimed at
    `cabal-core` (#472), a `sub`, and
    (unless operator) an allowed caller-to-target pair, and gets a fresh
    dispatch token minted for that audience.

    Every refusal is recorded here, once, for all three doors (#315): a
    warning log line, and for a caller whose token verified, a
    `dispatch_refused` row in the events table. Before this, the caller saw
    the reason in its error response (401, 403 or 500) and the server kept
    nothing.
    """
    claims = verify_caller(request, raw_token)
    if isinstance(claims, DispatchRefusal):
        # An unverified caller gets a log line, never a database row: anyone
        # who can reach the port can send a bad token.
        await _record_refusal(request, claims, caller=None, target=target, audit=False)
        return claims
    result = await _dispatch_token(request, raw_token, target, claims)
    if isinstance(result, DispatchRefusal):
        await _record_refusal(request, result, caller=claims.get("sub") or None, target=target)
    return result


async def scheduled_dispatch_token(
    state: Any, target: str, claims: dict[str, Any]
) -> str | DispatchRefusal:
    """A dispatch token for a scheduled task starting now (cabal issue 406).

    No token was kept, only the caller's claims. The revocation list is
    checked against THOSE claims: a "tokens issued before X" cutoff set after
    the task was scheduled must stop it, and a token minted now would pass.
    Then the same policy as a live request decides: scope, sub and pairs,
    unless the stored `aud` already was the target's (the live door accepts
    such a token as it is, and the `exp` check above bounds it). A fresh
    dispatch token is minted either way."""
    import time

    exp = claims.get("exp")
    if isinstance(exp, (int, float)) and time.time() >= exp:
        # Scheduling checks the start is before exp, but a start can run late
        # (cabal was down at the time).
        return DispatchRefusal(
            "unauthenticated", "the caller's token expired before the task started", check="token"
        )
    if (why := refusal(getattr(state, "revocations", None), claims)) is not None:
        return DispatchRefusal("unauthenticated", why, check="revoked")
    return await _mint_for(state, target, claims, None)


async def review_dispatch_token(state: Any, target: str, sub: str) -> tuple[str | DispatchRefusal, dict[str, Any]]:
    """A dispatch token for the review engine's own dispatch to a seat (cabal
    issue 399), and the claims it ran under. The engine acts for the operator
    who enabled `[review]`: operator-scoped claims with the configured sub, put
    through the same policy as any other caller."""
    claims: dict[str, Any] = {"sub": sub, "cabal_scope": ["operator"], "aud": "cabal-core"}
    return await _mint_for(state, target, claims, None), claims


#: Longest caller, target or reason recorded. `target` comes from the request
#: body and is otherwise unbounded; agent names are at most 64 characters.
_RECORD_MAX = 128


def _bounded(value: str | None) -> str | None:
    if value is None or len(value) <= _RECORD_MAX:
        return value
    return value[:_RECORD_MAX] + "...[truncated]"


async def _record_refusal(
    request: Request,
    refused: DispatchRefusal,
    *,
    caller: str | None,
    target: str,
    audit: bool = True,
) -> None:
    """Log one refusal and, when `audit`, write its events row. Never the
    token. caller, target and reason are capped at _RECORD_MAX; kind and
    check are fixed literals set in this module. An audit write that fails is
    logged and swallowed: the caller still gets its refusal."""
    fields = {
        "caller": _bounded(caller),
        "target": _bounded(target),
        "kind": refused.kind,
        "check": refused.check,
        "reason": _bounded(refused.message),
    }
    log.warning("dispatch.refused", **fields)
    if not audit:
        return
    try:
        async with open_session(request.app.state.sessionmaker) as session:
            session.add(Event(task_id=None, event_type="dispatch_refused", payload_json=fields))
    except Exception as exc:  # noqa: BLE001 -- the refusal must still go out
        log.warning("dispatch.refused_audit_failed", error=str(exc), **fields)


async def _dispatch_token(
    request: Request, raw_token: str, target: str, claims: dict[str, Any]
) -> str | DispatchRefusal:
    return await _mint_for(request.app.state, target, claims, raw_token)


async def _mint_for(
    state: Any, target: str, claims: dict[str, Any], raw_token: str | None
) -> str | DispatchRefusal:
    """The dispatch-token policy, for a live request (`raw_token` is the
    caller's bearer) or a scheduled start (`raw_token` is None: only the
    stored claims are left, so a token aimed at the target is minted afresh
    rather than reused)."""
    async with open_session(state.sessionmaker) as session:
        audience = await dispatch_audience(session, target)
        if audience is None:
            return DispatchRefusal(
                "internal",
                f"federated target {target!r} has no federation_audience",
                check="audience",
            )
        if claims.get("aud") == audience:
            if raw_token is not None:
                return raw_token
            stored = await load_active_signing_key(session, master_key=state.master_key)
            if stored is None:
                return DispatchRefusal("internal", "no active signing key", check="signing_key")
            return mint(
                signing_key=stored,
                sub=claims.get("sub") or "",
                aud=audience,
                persona=claims.get("cabal_persona"),
                scope=["dispatch"],
                # A scheduled start re-mints a stored token aimed at the target;
                # keep the operator marker it was minted with (cabal#164).
                operator=claims.get("cabal_operator") is True,
            )

        scope = claims.get("cabal_scope") or []
        if not (_CORE_READ_SCOPES & set(scope)):
            return DispatchRefusal(
                "forbidden",
                f"token aud={claims.get('aud')!r} cannot dispatch to {target!r} "
                "(requires operator or colleague scope)",
                check="scope",
            )
        # Scope is honoured only on a token minted for cabal itself (#472).
        # mint-service will mint a colleague-scoped token for any audience
        # (say liminal); that token is for liminal, not a pass to every persona.
        if claims.get("aud") != _CORE_AUDIENCE:
            return DispatchRefusal(
                "forbidden",
                f"token aud={claims.get('aud')!r} cannot dispatch to {target!r} "
                f"(operator or colleague scope counts only with aud {_CORE_AUDIENCE!r})",
                check="audience",
            )

        sub = claims.get("sub") or ""
        # A token with no sub failed to identify its bearer (cabal#184). Refuse
        # to re-mint it rather than default the principal to "operator".
        if not sub:
            return DispatchRefusal(
                "unauthenticated",
                "token carries no sub; refusing to re-mint a dispatch token",
                check="sub",
            )

        # Scope says who may ask for a re-mint; the pairs table says who may
        # call whom. An empty table is open (cabal#127).
        if "operator" not in scope and not await dispatch_pairs.is_allowed(
            session, caller=sub, target=target
        ):
            return DispatchRefusal(
                "forbidden",
                f"{sub} is not a colleague of {target} yet: {sub}'s owner can invite "
                f"{target} as a colleague, and {target}'s owner accepts.",
                legacy_forbidden=True,
                check="pair",
                remedy="colleague_invite",
            )
        stored = await load_active_signing_key(session, master_key=state.master_key)
    if stored is None:
        return DispatchRefusal("internal", "no active signing key", check="signing_key")
    return mint(
        signing_key=stored,
        sub=sub,
        aud=audience,
        persona=claims.get("cabal_persona"),
        scope=["dispatch"],
        # The scope is not carried (the token is for one target), but the fact
        # that an operator asked is, so the router can tell (cabal#164).
        operator="operator" in scope,
    )


async def cancel_token(state: Any, ctx: Any) -> str:
    """A token for telling a remote agent to cancel a task this cabal sent it
    (issue 508): the hop token's sub, persona, operator marker and audience,
    minted now, because the hop token lasts five minutes and a task may run
    for hours. daedalus lets only the sub that created a task cancel it.
    `ctx` is the router's DispatchContext for the dispatch."""
    target = ctx.target
    audience = target.federation_audience if target.kind == "federated" else target.name
    async with open_session(state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=state.master_key)
    if stored is None:
        raise RuntimeError("no active signing key")
    return mint(
        signing_key=stored,
        sub=ctx.caller_agent or "",
        aud=audience,
        persona=ctx.caller_persona,
        scope=["dispatch"],
        operator=ctx.caller_is_operator,
    )
