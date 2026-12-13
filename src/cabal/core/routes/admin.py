"""Operator-only admin routes.

GET /admin/agents — list every row in the bulletin board (active, draining,
retired).

Auth: requires a token with `cabal_scope` containing 'operator'. The
returned listing intentionally includes safety_tier + last_heartbeat so
the operator can spot stuck handlers.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import structlog
from fastapi import APIRouter, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError

from cabal.core.a2a.card import sign_card
from cabal.core.a2a.types import AgentCapabilities, AgentCard, Skill, Task
from cabal.core.auth.jwt import JWTError, extract_bearer, verify
from cabal.core.auth.keys import load_active_signing_key
from cabal.core.auth.revocations import refusal
from cabal.core.broker.router import TaskAlreadyRunning
from cabal.core.bulletin import store as bulletin_store
from cabal.core.db import open_session
from cabal.core.models import Agent, Conversation, Event, Persona, TaskCheckpoint
from cabal.core.scheduler import count_scheduled, scheduled_rows

router = APIRouter(prefix="/admin", tags=["admin"])
log = structlog.get_logger(__name__)

# Audience constants — must match what bootstrap / mint-service produce.
# Operator tokens: aud="cabal-core" (minted in routes/auth.py bootstrap).
# Liminal service tokens: aud="liminal" (minted by `cbl token mint-service`).
_AUD_OPERATOR = "cabal-core"

#: FALLBACK ONLY (cabal#187). The gateway audience is deployment policy, not a
#: constant: an operator whose MCP gateway answers to some other audience sets
#: `[liminal] jwt_aud`. Read it through `_gateway_audience`, never directly —
#: this name exists for the window where no identity is loaded at all.
_AUD_LIMINAL = "liminal"


def _gateway_audience(request: Request) -> str:
    """The audience this deployment expects on a gateway service token.

    `app.state.identity` is None when cabal is built without a config file
    (app.py:489, and every test app), so the fallback is load-bearing rather
    than decorative. `IdentityConfig.liminal` always exists once identity does
    — it is a `default_factory` field — so only the outer None needs guarding.
    """
    identity = getattr(request.app.state, "identity", None)
    if identity is None:
        return _AUD_LIMINAL
    return identity.liminal.jwt_aud or _AUD_LIMINAL


def _require_scope(
    request: Request,
    raw_token: str,
    *,
    audiences: set[str],
    any_of: set[str],
) -> dict[str, Any]:
    """Shared guard: verify signature, restrict `aud` to `audiences`, and
    require at least one scope in `any_of` on the `cabal_scope` claim.

    Every scope-gated route (operator-only, secrets-fetch, colleague
    directory read) is a thin wrapper around this one check, so audience
    and scope enforcement lives in exactly one place.
    """
    try:
        claims = verify(
            raw_token,
            key_set=request.app.state.jwks_provider(),
            expected_audience=None,  # multiple audiences allowed; checked below
        )
    except JWTError as exc:
        raise HTTPException(401, detail=str(exc)) from exc
    if (why := refusal(getattr(request.app.state, "revocations", None), claims)) is not None:
        raise HTTPException(401, detail=why)

    if claims.get("aud") not in audiences:
        raise HTTPException(403, detail="invalid_audience")

    scope = set(claims.get("cabal_scope") or [])
    if not (any_of & scope):
        wanted = " or ".join(sorted(any_of))
        raise HTTPException(403, detail=f"requires {wanted} scope")
    return claims


def _require_operator_claims(request: Request, raw_token: str) -> dict[str, Any]:
    return _require_scope(request, raw_token, audiences={_AUD_OPERATOR}, any_of={"operator"})


@router.get("/agents")
async def list_agents(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_operator_claims(request, extract_bearer(authorization))
    async with open_session(request.app.state.sessionmaker) as session:
        rows = await bulletin_store.list_all(session)
    return {
        "agents": [
            {
                "name": r.name,
                "generation": r.generation,
                "persona": r.persona_name,
                "role": r.role,
                "status": r.status,
                "safety_tier": r.safety_tier,
                "endpoint": r.endpoint,
                "kind": r.kind,
                "work": r.work,
                "kid": r.agent_card_kid,
                "last_heartbeat": r.last_heartbeat.isoformat() if r.last_heartbeat else None,
                "drain_started_at": r.drain_started_at.isoformat() if r.drain_started_at else None,
            }
            for r in rows
        ]
    }


class SessionRegisterRequest(BaseModel):
    """cabal#142 — a live agent session announcing itself as present.

    `work` is free-form so the shape can settle in use; the CLI renders
    `repo`, `branch` and `task` when present and ignores the rest.
    """

    name: str
    work: dict[str, Any] | None = None


class SessionHeartbeatRequest(BaseModel):
    work: dict[str, Any] | None = None


@router.post("/sessions/register")
async def register_session(
    body: SessionRegisterRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Register a live session as presence-only (cabal#142).

    Idempotent by name: re-registering an already-active session heartbeats it
    instead of failing. A session that reconnects after a crash must not have to
    know whether its previous row survived.
    """
    _require_operator_claims(request, extract_bearer(authorization))
    async with open_session(request.app.state.sessionmaker) as session:
        existing = await bulletin_store.get_active(session, body.name)
        if existing is not None:
            await bulletin_store.heartbeat(
                session, body.name, existing.generation, work=body.work
            )
            row = await bulletin_store.get_active(session, body.name)
        else:
            row = await bulletin_store.register_session(
                session, name=body.name, work=body.work
            )
    assert row is not None
    return {"name": row.name, "generation": row.generation, "kind": row.kind}


@router.post("/sessions/{name}/heartbeat")
async def heartbeat_session(
    name: str,
    body: SessionHeartbeatRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_operator_claims(request, extract_bearer(authorization))
    async with open_session(request.app.state.sessionmaker) as session:
        row = await bulletin_store.get_active(session, name)
        if row is None:
            raise HTTPException(status_code=404, detail=f"no active session {name!r}")
        await bulletin_store.heartbeat(session, name, row.generation, work=body.work)
    return {"name": name, "ok": True}


@router.post("/sessions/{name}/end")
async def end_session(
    name: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """De-register on clean shutdown.

    Returns ok for an unknown name rather than 404: this is called from a Stop
    hook, and a hook that errors on an already-gone session turns ordinary
    teardown into a visible failure.
    """
    _require_operator_claims(request, extract_bearer(authorization))
    async with open_session(request.app.state.sessionmaker) as session:
        row = await bulletin_store.get_active(session, name)
        if row is not None:
            await bulletin_store.mark_retired(session, name, row.generation)
    return {"name": name, "ok": True}


class PrimusRotateRequest(BaseModel):
    persona: str
    hard: bool = False  # Phase L: hard kill is a stub; v1 always drains


@router.post("/primus/rotate")
async def primus_rotate(
    req: PrimusRotateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Rotate a primus generation: mark current active as draining, insert
    fresh active with generation+1 carrying a new signed AgentCard.

    Phase L v1: in-process LocalHandler for the agent name does NOT
    re-instantiate. The bulletin board reflects the rotation; subordinate
    return-routing keeps working (the schema supports two coexisting
    generations); but the Python handler the new-gen calls is the SAME
    object. Phase L v2 will orchestrate handler replacement.
    """
    claims = _require_operator_claims(request, extract_bearer(authorization))
    agent_name = req.persona if req.persona.endswith("-primus") else f"{req.persona}-primus"

    async with open_session(request.app.state.sessionmaker) as session:
        # 1. Find the current active row
        existing = await session.execute(
            select(Agent).where(Agent.name == agent_name, Agent.status == "active")
        )
        current = existing.scalar_one_or_none()
        if current is None:
            raise HTTPException(404, detail=f"no active row for primus {agent_name!r}")

        # 2. Mint a fresh signed AgentCard for the new generation
        stored = await load_active_signing_key(session, master_key=request.app.state.master_key)
        if stored is None:
            raise HTTPException(500, detail="no active signing key")
        new_generation = current.generation + 1
        card = AgentCard(
            name=agent_name,
            url=current.endpoint,
            version="0.1.0",
            skills=[Skill(id=agent_name, name=agent_name)],
            capabilities=AgentCapabilities(streaming=False),
            metadata={
                "cabal_persona": current.persona_name,
                "cabal_generation": new_generation,
                "cabal_safety_tier": current.safety_tier,
                "cabal_role": current.role,
            },
        )
        signed = sign_card(card, stored)

        # 3. Mark current draining + insert new active
        current.status = "draining"
        current.drain_started_at = datetime.now(UTC)
        await bulletin_store.register_agent(
            session,
            name=agent_name,
            persona_name=current.persona_name,
            role=current.role,
            endpoint=current.endpoint,
            capabilities=current.capabilities_json,
            safety_tier=current.safety_tier,
            agent_card_json={"jws": signed, "card": card.model_dump()},
            agent_card_kid=stored.kid,
            generation=new_generation,
        )

    return {
        "rotated": True,
        "agent": agent_name,
        "previous_generation": current.generation,
        "new_generation": new_generation,
        "operator": claims.get("sub"),
        "note": "in-process LocalHandler unchanged in Phase L v1",
    }


# ---- Persona lifecycle: graduate + absorb (cabal#45) ------------------


class PersonaGraduateRequest(BaseModel):
    endpoint: str
    audience: str
    agent_card_json: dict = {}
    agent_card_kid: str = ""


@router.post("/persona/{name}/graduate")
async def persona_graduate(
    name: str,
    req: PersonaGraduateRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Graduate a local persona to a federated sovereign peer (cabal#45).

    Retires the existing active row for `name` (if any), registers a
    `kind="federated"` row pointing at the sovereign service's endpoint, and
    unregisters the in-process local handler so subsequent dispatches route
    remotely.

    The caller supplies the sovereign service's stable service id as
    `audience` — this is what callers must mint into their dispatch token
    `aud`. `agent_card_json`/`agent_card_kid` are the sovereign service's
    own signed AgentCard; pass empty values if the service has not yet issued
    one (they can be updated via a future operation).
    """
    _require_operator_claims(request, extract_bearer(authorization))

    if not req.endpoint or not req.audience:
        raise HTTPException(400, detail="endpoint and audience must be non-empty")

    dispatch_router = request.app.state.dispatch_router
    sessionmaker = request.app.state.sessionmaker

    async with open_session(sessionmaker) as session:
        # Retire any existing active row for this name.
        existing = await bulletin_store.get_active(session, name)
        if existing is not None:
            await bulletin_store.mark_retired(session, name, existing.generation)
        # Derive from MAX(generation) across ALL statuses — not the active row —
        # so a prior graduate→absorb (which retires without a successor) can't
        # collide on the (name, generation) PK (cabal#45).
        next_gen = await bulletin_store.next_generation(session, name)

        # `agents.persona_name` FKs to `personas.name` (PRAGMA foreign_keys=ON),
        # so the persona row must exist before register_federated inserts. A
        # client (non-parent) cabal graduating a name it never owned locally has
        # no Persona row — upsert an empty one in this same transaction so the
        # federated insert doesn't FK-fail (federated-bulletin-and-router §3).
        persona_name = existing.persona_name if existing is not None else name
        if await session.get(Persona, persona_name) is None:
            session.add(Persona(name=persona_name, config_json={}))
            await session.flush()

        # Register the federated row.
        federated_row = await bulletin_store.register_federated(
            session,
            name=name,
            persona_name=persona_name,
            endpoint=req.endpoint,
            federation_audience=req.audience,
            agent_card_json=req.agent_card_json,
            agent_card_kid=req.agent_card_kid,
            generation=next_gen,
        )

    # Drop the local handler so dispatch routes remote (belt + suspenders;
    # the dispatch-time federated guard is the primary enforcement).
    dispatch_router.unregister_local(name)

    return {
        "graduated": True,
        "agent": name,
        "generation": federated_row.generation,
        "endpoint": req.endpoint,
        "audience": req.audience,
        "previous_generation_retired": existing.generation if existing is not None else None,
    }


@router.post("/persona/{name}/absorb")
async def persona_absorb(
    name: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Re-absorb a federated persona back into this cabal as a local member.

    Retires the active `kind="federated"` row for `name`. The local handler
    and `member` bulletin row are restored on the next identity reload
    (`cbl reload identity`), since only the persona factory knows the correct
    endpoint/card for the local instance.

    Raises 404 if `name` has no active federated row.
    Raises 409 if the active row is not federated (already local; no-op
    needed).
    """
    _require_operator_claims(request, extract_bearer(authorization))

    sessionmaker = request.app.state.sessionmaker
    async with open_session(sessionmaker) as session:
        row = await bulletin_store.get_active(session, name)
        if row is None:
            raise HTTPException(404, detail=f"no active row for agent {name!r}")
        if row.kind != "federated":
            raise HTTPException(
                409,
                detail=(
                    f"agent {name!r} is not federated (kind={row.kind!r}); "
                    "absorb is only meaningful for federated personas"
                ),
            )
        await bulletin_store.mark_retired(session, name, row.generation)

    return {
        "absorbed": True,
        "agent": name,
        "retired_generation": row.generation,
        "note": (
            "run `cbl reload identity` to restore the local handler "
            "and member bulletin row"
        ),
    }


# ---- Conversations browser (Phase U) ----------------------------------


@router.get("/conversations")
async def list_conversations(
    request: Request,
    authorization: str | None = Header(default=None),
    limit: int = 50,
    state: str | None = None,
    target: str | None = None,
    caller: str | None = None,
) -> dict[str, Any]:
    """Most-recent first, filterable. Snippets only (no full result_json).

    `target` and `caller` are the two halves of participant scoping: the
    conversations an agent answered vs. the ones it started (`caller` is
    matched verbatim against `caller_agent`, e.g. `agent:ward`). A consumer
    wanting one agent's whole history queries both, instead of paging the
    room-wide window and filtering client-side -- which silently
    under-fetches behind the default `limit`.
    """
    _require_operator_claims(request, extract_bearer(authorization))
    limit = max(1, min(limit, 200))
    async with open_session(request.app.state.sessionmaker) as session:
        stmt = select(Conversation).order_by(desc(Conversation.updated_at))
        if state is not None:
            stmt = stmt.where(Conversation.state == state)
        if target is not None:
            stmt = stmt.where(Conversation.target_agent == target)
        if caller is not None:
            stmt = stmt.where(Conversation.caller_agent == caller)
        stmt = stmt.limit(limit)
        rows = (await session.execute(stmt)).scalars().all()

    return {
        "conversations": [
            {
                "task_id": r.task_id,
                "target_agent": r.target_agent,
                "target_generation": r.target_generation,
                "caller_agent": r.caller_agent,
                "state": r.state,
                "cabal_escalated_from": r.cabal_escalated_from,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                "result_snippet": _snippet(r.result_json) if r.result_json else None,
            }
            for r in rows
        ]
    }


@router.get("/conversations/{task_id}")
async def get_conversation(
    request: Request,
    task_id: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_operator_claims(request, extract_bearer(authorization))
    async with open_session(request.app.state.sessionmaker) as session:
        conv = (
            await session.execute(select(Conversation).where(Conversation.task_id == task_id))
        ).scalar_one_or_none()
        if conv is None:
            raise HTTPException(404, detail=f"task {task_id!r} not found")
        events = (
            (
                await session.execute(
                    select(Event).where(Event.task_id == task_id).order_by(Event.id)
                )
            )
            .scalars()
            .all()
        )

    return {
        "conversation": {
            "task_id": conv.task_id,
            "target_agent": conv.target_agent,
            "target_generation": conv.target_generation,
            "caller_agent": conv.caller_agent,
            "state": conv.state,
            "cabal_escalated_from": conv.cabal_escalated_from,
            "created_at": conv.created_at.isoformat() if conv.created_at else None,
            "updated_at": conv.updated_at.isoformat() if conv.updated_at else None,
            "result": conv.result_json,
        },
        "events": [
            {
                "id": e.id,
                "event_type": e.event_type,
                "payload": e.payload_json,
                "created_at": e.created_at.isoformat() if e.created_at else None,
            }
            for e in events
        ],
    }


@router.post("/tasks/{task_id}/resume")
async def resume_task(
    request: Request,
    task_id: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """cabal#2 — replay a checkpointed Task on its persona, continuing
    from the latest saved step. Operator-only. Returns the resumed Task
    once it completes.

    Looks up:
      1. The Conversation row to identify the target agent.
      2. The task_checkpoints row to load the saved messages + step_index.
      3. The in-process LocalHandler (resume requires local persona).

    Drops the checkpoint on successful completion (handle_task does it).
    """
    _require_operator_claims(request, extract_bearer(authorization))

    sessionmaker = request.app.state.sessionmaker
    async with open_session(sessionmaker) as session:
        conv = (
            await session.execute(select(Conversation).where(Conversation.task_id == task_id))
        ).scalar_one_or_none()
        if conv is None:
            raise HTTPException(404, detail=f"task {task_id!r} not found")
        ckpt_row = (
            await session.execute(select(TaskCheckpoint).where(TaskCheckpoint.task_id == task_id))
        ).scalar_one_or_none()

    if ckpt_row is None:
        raise HTTPException(
            404,
            detail=(
                f"no checkpoint for task {task_id!r} — either the persona "
                "did not opt into checkpointing or the Task already completed"
            ),
        )
    if not ckpt_row.task_json:
        raise HTTPException(
            500,
            detail=f"checkpoint for {task_id!r} is missing task_json; cannot resume",
        )

    dispatch_router = request.app.state.dispatch_router
    handler = dispatch_router.get_local(conv.target_agent)
    if handler is None:
        raise HTTPException(
            503,
            detail=(
                f"agent {conv.target_agent!r} has no in-process handler; "
                "resume is only supported for local personas"
            ),
        )

    checkpoint_store = request.app.state.checkpoint_store
    checkpoint = await checkpoint_store.load(task_id)
    if checkpoint is None:
        # Race: checkpoint dropped between the select above and load.
        raise HTTPException(
            409,
            detail=f"checkpoint for {task_id!r} vanished before resume could load it",
        )

    try:
        task = Task.model_validate(ckpt_row.task_json)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, detail=f"checkpoint task_json failed to parse: {exc}") from exc

    try:
        response = await dispatch_router.resume_local(
            target_agent=conv.target_agent,
            task=task,
            resume_from=checkpoint,
        )
    except TaskAlreadyRunning as exc:
        raise HTTPException(409, detail=str(exc)) from exc

    return {
        "task_id": task_id,
        "state": response.status.state,
        "result": response.model_dump(by_alias=True, exclude_none=True),
    }


@router.post("/tasks/{task_id}/abort")
async def abort_task(
    request: Request,
    task_id: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """cabal#11 — operator cancellation. Aborts the in-flight task and every
    descendant (subordinate dispatches, nested LLM/tool calls) via the
    AbortGraph. Cooperative: running loops stop at their next safe boundary,
    leaving a resumable checkpoint. Returns the number of nodes signalled
    (0 if the task is not currently in-flight)."""
    _require_operator_claims(request, extract_bearer(authorization))
    coordinator = request.app.state.dispatch_router.abort_coordinator
    signalled = coordinator.abort(task_id, reason="operator")
    return {"task_id": task_id, "signalled": signalled}


# ---- Running tasks and the drain (cabal issue 405) ----------------------


async def _running_body(request: Request) -> dict[str, Any]:
    """The running list, with each task's row state, plus the drain state.

    The list comes from the router's in-process registry, not the rows: a row
    can stay `working` after its run ended. Those rows are counted as
    `orphan_rows` so they're visible, not listed as work."""
    running = request.app.state.dispatch_router.running
    tasks = running.list()
    async with open_session(request.app.state.sessionmaker) as session:
        open_rows = (
            await session.execute(
                select(Conversation.task_id, Conversation.state).where(
                    Conversation.state.in_(("submitted", "working"))
                )
            )
        ).all()
    states = {task_id: state for task_id, state in open_rows}
    live = {t.task_id for t in tasks}
    return {
        **running.drain_state(),
        "tasks": [
            {
                "task_id": t.task_id,
                "target_agent": t.target_agent,
                "caller_agent": t.caller_agent,
                "state": states.get(t.task_id, "working"),
                "started_at": t.started_at.isoformat(),
                "detached": t.detached,
                "streaming": t.streaming,
                "parent_task": t.parent_task,
            }
            for t in tasks
        ],
        "orphan_rows": sum(1 for task_id in states if task_id not in live),
        # Waiting for their start time (issue 406). Rows, so they survive a
        # restart: a drain doesn't wait for them.
        "scheduled": await count_scheduled(request.app.state.sessionmaker),
    }


@router.get("/tasks/running")
async def running_tasks(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """The dispatches running now, oldest first, and whether cabal is
    draining. An empty `tasks` list is the "safe to restart" signal."""
    _require_operator_claims(request, extract_bearer(authorization))
    return await _running_body(request)


@router.get("/tasks/scheduled")
async def list_scheduled_tasks(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Tasks waiting for their not-before time, soonest first (issue 406).
    `agents_down` names the agents a task waits on because they don't answer
    the Scheduler's probe, with when each was first found down (issue 531)."""
    _require_operator_claims(request, extract_bearer(authorization))
    rows = await scheduled_rows(request.app.state.sessionmaker)
    scheduler = getattr(request.app.state, "scheduler", None)

    def down(r: Any) -> list[dict[str, str]]:
        # cabal issue 531: the agents it waits on because they don't answer.
        pairs = scheduler.agents_down(r) if scheduler is not None else []
        return [{"agent": a, "down_since": since.isoformat()} for a, since in pairs]

    return {
        "tasks": [
            {
                "task_id": r.task_id,
                "target_agent": r.target_agent,
                "caller_agent": r.caller_agent,
                "not_before": (
                    r.not_before if r.not_before.tzinfo else r.not_before.replace(tzinfo=UTC)
                ).isoformat()
                if r.not_before
                else None,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                # cabal issue 423: a group task, which starts on the first idle member.
                "target_group": r.target_group,
                # cabal issue 535: starts only while no other task holds this key.
                "concurrency_key": r.concurrency_key,
                "agents_down": down(r),
            }
            for r in rows
        ]
    }


@router.get("/groups")
async def list_groups(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """`[groups]` from identity.toml (cabal issue 423): name -> members, in order."""
    _require_operator_claims(request, extract_bearer(authorization))
    identity = getattr(request.app.state, "identity", None)
    return {"groups": dict(identity.groups) if identity is not None else {}}


class DrainRequest(BaseModel):
    # None: no deadline. A passed deadline is only reported; nothing is aborted.
    deadline_s: float | None = None


@router.post("/drain")
async def start_drain(
    request: Request,
    req: DrainRequest | None = None,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Stop starting new work, and let running tasks finish (issue 405).

    New top-level dispatches are refused; one from an agent that is running a
    task still goes through. Calling it again moves the deadline. Poll
    `GET /admin/tasks/running` until `tasks` is empty, then stop cabal, or
    `POST /admin/drain/cancel` to take dispatches again."""
    _require_operator_claims(request, extract_bearer(authorization))
    deadline = req.deadline_s if req is not None else None
    if deadline is not None and deadline < 0:
        raise HTTPException(status_code=422, detail="deadline_s must be zero or more")
    request.app.state.dispatch_router.running.start_drain(deadline)
    return await _running_body(request)


@router.post("/drain/cancel")
async def cancel_drain(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Accept dispatches again. A no-op if cabal wasn't draining."""
    _require_operator_claims(request, extract_bearer(authorization))
    request.app.state.dispatch_router.running.cancel_drain()
    return await _running_body(request)


@router.get("/tasks/{task_id}/graph")
async def task_graph(
    request: Request,
    task_id: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """cabal#11 — live AbortGraph subtree for a task: the tree of in-flight
    invocations rooted at `task_id`. Empty `tree` means nothing is running
    under that id right now."""
    _require_operator_claims(request, extract_bearer(authorization))
    coordinator = request.app.state.dispatch_router.abort_coordinator
    return {"task_id": task_id, "tree": coordinator.dump(task_id)}


@router.get("/tasks/{task_id}/tree")
async def task_tree(
    request: Request,
    task_id: str,
    all_tasks: bool = Query(default=False, alias="all"),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Issue 533: a task tree as cabal persisted it. `task_id` may be any task
    in the tree; the answer is about its root (`conversations.parent_task_id`
    walked up, as the meter walks it): the root's `root_budget`, the metered
    spend charged to it (`meter_spend` rows with that `root_id`), and its open
    descendants (working, input-required, submitted, scheduled), walked to the
    same depth as `open_children`. With `?all=true` (ergon issue 109) the
    answer adds `descendants`: every task under the root in any state, with
    its `updated_at`. 404 for a task cabal has no row for."""
    from cabal.core.meter import persisted_root, root_spend
    from cabal.core.subscriptions import all_descendants, open_descendants

    _require_operator_claims(request, extract_bearer(authorization))
    async with open_session(request.app.state.sessionmaker) as session:
        row = await session.get(Conversation, task_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"no task {task_id!r}")
        found = await persisted_root(session, task_id)
        root_id = found.root_id if found is not None else task_id
        root = await session.get(Conversation, root_id)
        spend = await root_spend(session, root_id)
        open_rows = await open_descendants(session, root_id)
        every = await all_descendants(session, root_id) if all_tasks else None

    def entry(r: Conversation) -> dict[str, Any]:
        return {"task_id": r.task_id, "agent": r.target_agent, "state": r.state, "parent_task_id": r.parent_task_id}

    body: dict[str, Any] = {
        "task_id": task_id,
        "root_id": root_id,
        "root_state": root.state if root is not None else None,
        "root_budget": root.root_budget if root is not None else None,
        "spend": spend,
        "open": [entry(r) for r in open_rows],
    }
    if every is not None:
        body["descendants"] = [
            {**entry(r), "updated_at": r.updated_at.isoformat() if r.updated_at else None} for r in every
        ]
    return body


def _snippet(result_json: Any, max_chars: int = 120) -> str | None:
    """Pull a short text snippet from the persisted Task body."""
    try:
        msg = (result_json or {}).get("status", {}).get("message") or {}
        parts = msg.get("parts") or []
        for p in parts:
            if p.get("kind") == "text":
                text = p.get("text", "")
                return text if len(text) <= max_chars else text[: max_chars - 1] + "…"
    except Exception:  # noqa: BLE001
        pass
    return None


# ---- Live event tail (Phase U) ----------------------------------------


@router.get("/events/stream")
async def events_stream(
    request: Request,
    authorization: str | None = Header(default=None),
) -> StreamingResponse:
    """SSE stream of events as they're published by Bookkeeper.

    Connection stays open until the client drops. Events emitted before
    the connection opens are NOT replayed — use GET
    /admin/conversations/{id} for historical events.
    """
    _require_operator_claims(request, extract_bearer(authorization))
    event_bus = getattr(request.app.state, "event_bus", None)
    if event_bus is None:
        raise HTTPException(500, detail="event bus not configured")

    async def gen() -> AsyncIterator[bytes]:
        queue = event_bus.subscribe()
        try:
            # Send a hello frame so a slow client can confirm the connection.
            yield _sse(
                "hello", {"msg": "connected", "subscriber_count": event_bus.subscriber_count()}
            )
            while True:
                event = await queue.get()
                yield _sse(event["event_type"], event)
        except asyncio.CancelledError:
            return
        finally:
            event_bus.unsubscribe(queue)

    return StreamingResponse(gen(), media_type="text/event-stream")


def _sse(event_name: str, payload: dict[str, Any]) -> bytes:
    return f"event: {event_name}\ndata: {json.dumps(payload)}\n\n".encode()


# ---- identity hot reload (Phase Y) -----------------------------------


@router.post("/reload/identity")
async def reload_identity(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Re-read identity.toml and rebuild persona LocalHandlers in place.

    In-flight Tasks finish on the OLD handler (we don't touch them).
    Subsequent dispatches go to the freshly built handlers. Bulletin-board
    rows for newly declared personas are inserted; rows for removed
    personas stay (with their now-stale agent_card) — clean removal is a
    separate operation since the rows are still queryable from
    /admin/conversations etc.

    LiteLLMClient stays the SAME instance (preserves breaker + budget
    state). If [litellm] changed, the relevant fields are mutated in
    place.
    """
    from cabal.config.identity import load_identity
    from cabal.core.auth.keys import load_active_signing_key
    from cabal.core.identity_sync import sync_personas
    from cabal.core.persona_factory import register_personas_from_identity

    _require_operator_claims(request, extract_bearer(authorization))
    state = request.app.state
    identity_path = getattr(state, "identity_path", None)
    if identity_path is None or not identity_path.exists():
        raise HTTPException(404, detail=f"identity file not found: {identity_path}")

    try:
        identity = load_identity(identity_path)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, detail=f"identity parse failed: {exc}") from exc

    # 1. Sync bulletin board for any newly-declared personas.
    async with open_session(state.sessionmaker) as session:
        stored = await load_active_signing_key(session, master_key=state.master_key)
    if stored is None:
        raise HTTPException(500, detail="no active signing key")
    await sync_personas(state.sessionmaker, identity, stored)

    # 2. If the LiteLLM endpoint or key env changed, update the client in
    # place — don't toss the breaker/budget state.
    litellm_client = getattr(state, "litellm_client", None)
    if litellm_client is not None:
        import os as _os

        litellm_client.api_base = identity.litellm.api_base
        if identity.litellm.api_key_env:
            litellm_client.api_key = _os.environ.get(identity.litellm.api_key_env)

    if litellm_client is None:
        return {
            "reloaded": True,
            "registered": [],
            "warning": "no litellm client; persona handlers were not rebuilt",
        }

    # 3. Rebuild + re-register persona handlers. Re-use the existing MCP
    # http client and signing key — reload should NOT toss the breaker
    # the persona was talking through.
    state.identity = identity
    registered = register_personas_from_identity(
        dispatch_router=state.dispatch_router,
        identity=identity,
        litellm_client=litellm_client,
        memory_store=getattr(state, "memory_store", None) or _make_default_memory_store(),
        session_tracker=getattr(state, "session_tracker", None) or _make_default_session_tracker(),
        hook_registry=state.hook_registry,
        mcp_http_client=getattr(state, "mcp_http_client", None),
        signing_key=getattr(state, "mcp_signing_key", None),
    )
    return {"reloaded": True, "registered": registered}


def _make_default_memory_store():
    from cabal.core.memory.store import NoOpMemoryStore

    return NoOpMemoryStore()


def _make_default_session_tracker():
    from cabal.core.memory.session_tracker import NoOpSessionTracker

    return NoOpSessionTracker()


# ---- secrets endpoint for liminal (Phase GG) ------------------------


@router.get("/secrets/{persona}/{handler_name}")
async def get_secrets(
    persona: str,
    handler_name: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Return the credential set for `(persona, handler_name)`.

    Two sources, in order of precedence:
      1. DB-backed encrypted secrets, decrypted with the daemon's
         master_key. Persisted via `cbl secret set` — hot-updatable
         without daemon restart.
      2. Env vars `CABAL_SECRET_<persona>_<handler>_<KEY>` — override
         the DB so an operator can paste a one-off value into a shell
         without disturbing persisted state.

    Auth: operator-scope OR a token scoped specifically for
    `secrets-fetch`. The operator gate is fine for solo; team-scale
    deployments will mint a dedicated liminal-service token with
    `secrets-fetch` scope so the operator isn't typing operator JWTs
    on every liminal restart.
    """
    import os as _os
    import re

    from cabal.core.secrets import merge_with_env

    claims = _require_secrets_fetch(request, extract_bearer(authorization))
    persona_norm = _normalize(persona)
    handler_norm = _normalize(handler_name)
    if not persona_norm or not handler_norm:
        raise HTTPException(400, detail="persona and handler must be non-empty")

    # 1) Backend-stored (Fernet-encrypted in cabal's database by default).
    db_creds = await request.app.state.secrets_backend.get(
        persona=persona_norm, handler=handler_norm
    )

    # 2) Env vars override.
    prefix = f"CABAL_SECRET_{persona_norm}_{handler_norm}_"
    pat = re.compile(f"^{re.escape(prefix)}", re.IGNORECASE)
    env_pairs: list[tuple[str, str]] = []
    for env_key, value in _os.environ.items():
        m = pat.match(env_key)
        if m is None:
            continue
        local_key = env_key[m.end() :]
        if local_key:
            env_pairs.append((local_key, value))

    creds = merge_with_env(db_values=db_creds, env_values=env_pairs)

    return {
        "persona": persona_norm,
        "handler": handler_norm,
        "credentials": creds,
        "caller": claims.get("sub"),
        "sources": {"db": len(db_creds), "env": len(env_pairs)},
    }


# ---- secret write/list/unset (Phase KK) -----------------------------


class SecretSetRequest(BaseModel):
    key: str
    value: str
    purpose: str | None = None


@router.post("/secrets/{persona}/{handler_name}")
async def set_secret(
    persona: str,
    handler_name: str,
    req: SecretSetRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Store an encrypted secret. Operator-scope only.

    KEY must look like an env-var (upper-snake): handler authors document
    the keys they expect in their capability_card.credential_keys, so
    consistency matters."""
    import re

    _require_operator_claims(request, extract_bearer(authorization))
    persona_norm = _normalize(persona)
    handler_norm = _normalize(handler_name)
    if not req.key or not req.value:
        raise HTTPException(400, detail="key and value must be non-empty")
    if not re.match(r"^[A-Z][A-Z0-9_]*$", req.key):
        raise HTTPException(
            400,
            detail=("key must match ^[A-Z][A-Z0-9_]*$ (upper-snake to match env-var convention)"),
        )

    await request.app.state.secrets_backend.set(
        persona=persona_norm,
        handler=handler_norm,
        key=req.key,
        value=req.value,
        purpose=req.purpose,
    )

    return {
        "persona": persona_norm,
        "handler": handler_norm,
        "key": req.key,
        "stored": True,
    }


@router.delete("/secrets/{persona}/{handler_name}/{key}")
async def unset_secret(
    persona: str,
    handler_name: str,
    key: str,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_operator_claims(request, extract_bearer(authorization))
    persona_norm = _normalize(persona)
    handler_norm = _normalize(handler_name)
    if not key:
        raise HTTPException(400, detail="key must be non-empty")

    existed = await request.app.state.secrets_backend.unset(
        persona=persona_norm,
        handler=handler_norm,
        key=key,
    )
    return {
        "persona": persona_norm,
        "handler": handler_norm,
        "key": key,
        "deleted": existed,
    }


@router.get("/secrets")
async def list_secrets(
    request: Request,
    authorization: str | None = Header(default=None),
    persona: str | None = None,
    handler: str | None = None,
) -> dict[str, Any]:
    """List secret NAMES (persona, handler, key tuples) — never values.
    Operator scope required."""
    _require_operator_claims(request, extract_bearer(authorization))
    persona_norm = _normalize(persona) if persona is not None else None
    handler_norm = _normalize(handler) if handler is not None else None

    entries = await request.app.state.secrets_backend.list_entries(
        persona=persona_norm, handler=handler_norm
    )
    return {
        "entries": [{"persona": e.persona, "handler": e.handler, "key": e.key} for e in entries]
    }


def _normalize(s: str) -> str:
    """Strip and reject obvious injection (only word chars + hyphens)."""
    import re

    s = s.strip()
    if not re.match(r"^[A-Za-z0-9_-]+$", s):
        raise HTTPException(
            400,
            detail=(
                f"name {s!r} contains characters not in [A-Za-z0-9_-]; "
                "refuse to translate to env-var prefix"
            ),
        )
    return s


def _require_secrets_fetch(request: Request, raw_token: str) -> dict[str, Any]:
    """Like _require_operator_claims, but also accepts tokens whose scope
    contains 'secrets-fetch' (the dedicated liminal service scope).

    Accepted audiences:
      - "cabal-core" — operator token (full operator access)
      - the gateway audience (`[liminal] jwt_aud`, default "liminal") —
        gateway service token, secrets-fetch scope only
    A token minted for any other audience is rejected regardless of scope.
    """
    claims = _require_scope(
        request,
        raw_token,
        audiences={_AUD_OPERATOR, _gateway_audience(request)},
        any_of={"operator", "secrets-fetch"},
    )
    # THE PAIRING IS THE RULE, NOT EACH HALF (cabal#453 review, Critical). The two
    # sets above were checked independently, so a gateway-audience token holding
    # `operator` scope passed too. None existed until /auth/liminal-operator-token
    # minted one for liminal's operator-only tools: a token made to be handed to
    # another service, which then read every persona's secrets here. Operator scope
    # counts only on a cabal-core token; on the gateway audience it takes
    # secrets-fetch.
    if claims.get("aud") != _AUD_OPERATOR and "secrets-fetch" not in (
        claims.get("cabal_scope") or []
    ):
        raise HTTPException(403, detail="a gateway-audience token needs secrets-fetch scope")
    return claims


# ---- service token mint (Phase II) ------------------------------------


class MintServiceRequest(BaseModel):
    sub: str
    scope: list[str]
    aud: str
    ttl_days: int
    persona: str | None = None
    # liminal handlers the token may call, carried as
    # `cabal_tool_extras["liminal.allowed_handlers"]` exactly as a persona's
    # dispatch token carries them (persona_factory). None (the default) leaves
    # the claim out, which liminal reads as unrestricted; [] denies every
    # handler (#390).
    allowed_handlers: list[str] | None = None

    def ttl_seconds(self, max_days: int = 365) -> int:
        # Capped by [cabal] service_token_max_ttl_days (#403), 365 at most.
        return max(1, min(self.ttl_days, max_days, 365)) * 24 * 60 * 60


@router.post("/token/mint-service")
async def mint_service_token(
    req: MintServiceRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Operator-only: mint a long-lived JWT for a peer service.

    The canonical use case is `cbl token mint-service --scope secrets-fetch`
    which the operator copies into liminal's `LIMINAL_CABAL_TOKEN` env so
    liminal can fetch credentials from `GET /admin/secrets/{persona}/{handler}`.

    Service tokens carry no per-token record (no jti, no row). To take
    back every token a subject holds, call `POST /admin/token/revoke`;
    rotating the signing key still invalidates everything under the old
    `kid`. If `sub` was revoked within the current second, this waits
    (at most about a second) until a token minted now falls after the
    cutoff, so a revoke-then-mint leaves the new token valid and the old
    one refused. A subject revoked further into the future gets 409.
    """
    from datetime import datetime, timedelta

    _require_operator_claims(request, extract_bearer(authorization))

    if not req.sub or not req.scope or not req.aud:
        raise HTTPException(400, detail="sub, scope, and aud must all be non-empty")
    # Over HTTP, operator tokens come from bootstrap and /auth/renew only. One minted here
    # would last up to 365 days and pass /auth/renew forever (#403).
    if "operator" in req.scope or req.sub == "operator" or req.sub.startswith("operator:"):
        raise HTTPException(
            400,
            detail="mint-service doesn't mint operator tokens; use bootstrap or POST /auth/renew",
        )
    if req.allowed_handlers is not None and not all(
        isinstance(h, str) and h.strip() for h in req.allowed_handlers
    ):
        raise HTTPException(400, detail="allowed_handlers entries must be non-empty names")
    # Stored stripped: liminal matches names exactly, so " web" would match nothing.
    tool_extras = (
        {"liminal.allowed_handlers": list(dict.fromkeys(h.strip() for h in req.allowed_handlers))}
        if req.allowed_handlers is not None
        else None
    )

    async with open_session(request.app.state.sessionmaker) as session:
        from cabal.core.auth.keys import load_active_signing_key

        stored = await load_active_signing_key(session, master_key=request.app.state.master_key)
    if stored is None:
        raise HTTPException(500, detail="no active signing key")

    revocations = getattr(request.app.state, "revocations", None)
    if revocations is not None and not await revocations.wait_until_clear(req.sub):
        raise HTTPException(
            409,
            detail=(
                f"{req.sub!r} is revoked until {revocations.cutoff(req.sub)}; "
                "a token minted now would be refused"
            ),
        )

    from cabal.core.auth.jwt import mint as _mint

    identity = getattr(request.app.state, "identity", None)
    ttl = req.ttl_seconds(identity.cabal.service_token_max_ttl_days if identity is not None else 365)
    token = _mint(
        signing_key=stored,
        sub=req.sub,
        aud=req.aud,
        persona=req.persona,
        scope=req.scope,
        tool_extras=tool_extras,
        ttl_seconds=ttl,
    )
    expires_at = (datetime.now(UTC) + timedelta(seconds=ttl)).isoformat()
    return {
        "access_token": token,
        "sub": req.sub,
        "scope": req.scope,
        "aud": req.aud,
        "allowed_handlers": tool_extras["liminal.allowed_handlers"] if tool_extras else None,
        "expires_at": expires_at,
        "kid": stored.kid,
    }


class RevokeTokensRequest(BaseModel):
    """`sub`: the subject whose tokens are revoked. `not_before`: the cutoff as
    a unix time; tokens issued before it are refused. Default: the start of
    the next second, so every token issued up to now is refused."""

    sub: str
    not_before: int | None = None


@router.post("/token/revoke")
async def revoke_tokens(
    req: RevokeTokensRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Operator-only: refuse every token `sub` was issued before `not_before`
    (default: the start of the next second, so every token issued up to and
    including now is refused). The room calls this before it re-mints an
    agent's colleague pass, so the pass it replaces stops working, and when
    it destroys an agent, so its colleague pass stops working at every
    cabal-core site, the `/auth/liminal-token` exchange included.

    One limit: an `aud=liminal` token exchanged BEFORE the revoke is checked
    by the gateway, not here, and lives out its fifteen-minute TTL unless
    the gateway refuses it from `GET /auth/revocations`.

    `mint-service` waits out the revoked second before minting for `sub`,
    so a pass minted after this call passes. Service tokens carry no
    per-token record, so the cutoff is per subject and only ever moves
    forward."""
    _require_operator_claims(request, extract_bearer(authorization))
    if not req.sub.strip():
        raise HTTPException(400, detail="sub must be non-empty")
    revocations = getattr(request.app.state, "revocations", None)
    if revocations is None:
        raise HTTPException(500, detail="revocations are not loaded")
    async with open_session(request.app.state.sessionmaker) as session:
        cutoff = await revocations.revoke(session, req.sub.strip(), req.not_before)
    return {"sub": req.sub.strip(), "not_before": cutoff}


# ---- dispatch pairs: the switchboard checks who may call whom (Task C3) --


class DispatchPairsRequest(BaseModel):
    """`pairs` is a flat list of [caller, target] pairs, e.g.
    `[["agent:sizing-agent", "pricing-agent"], ...]`. Each pair must be
    exactly two strings -- anything else is a 422."""

    pairs: list[tuple[str, str]]


@router.get("/dispatch-pairs")
async def get_dispatch_pairs(
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Inspect the room-synced caller->target allow pairs. Operator scope.

    An empty list means the switchboard is currently open: every
    agent-to-agent dispatch is allowed until the room syncs a set here.
    """
    from cabal.core import dispatch_pairs

    _require_operator_claims(request, extract_bearer(authorization))
    async with open_session(request.app.state.sessionmaker) as session:
        pairs = await dispatch_pairs.list_all(session)
    return {"pairs": [[caller, target] for caller, target in pairs]}


@router.put("/dispatch-pairs")
async def put_dispatch_pairs(
    req: DispatchPairsRequest,
    request: Request,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Replace the whole caller->target allow set, atomically. Operator scope.

    kobo (the room) owns this policy end to end -- it decides which agent
    may dispatch to which, and pushes the full set here on every change.
    Cabal just stores the flat pairs and enforces them at dispatch
    re-mint time (`routes/tasks.py` and `routes/a2a_jsonrpc.py`). The replace is delete-all-then-
    insert inside a single transaction, so a reader never observes the
    table briefly empty (which would read as "open") between the two
    steps -- see `dispatch_pairs.replace_all`.

    An empty `pairs` list is a valid body, and per "empty means open"
    (CABAL-DECISIONS.md D-018) it reopens dispatch entirely -- with zero
    rows in the table, every caller may reach every target again, exactly
    like a fresh install. Once any non-empty set has been synced, an
    agent with no listed pair for a target is refused; syncing `[]`
    undoes that. This is a wide blast radius for one PUT body; callers
    should guard against sending it by accident.

    A duplicate (caller, target) pair in the body is not an error -- it's
    the same statement made twice, so it's de-duplicated (order-
    preserving) before insert; the response `count` reflects the
    de-duplicated total. Belt-and-braces: if a constraint violation still
    reaches the database anyway, it comes back as 422 with a readable
    body instead of an unhandled 500.

    Response is `{"count": N}` -- the caller already has its own copy of
    the list it sent; GET /admin/dispatch-pairs remains the surface for
    inspecting what is actually stored.
    """
    from cabal.core import dispatch_pairs

    _require_operator_claims(request, extract_bearer(authorization))
    if len(req.pairs) > dispatch_pairs.MAX_PAIRS:
        raise HTTPException(
            422,
            detail=(
                f"refusing {len(req.pairs)} pairs; cap is {dispatch_pairs.MAX_PAIRS}"
            ),
        )
    async with open_session(request.app.state.sessionmaker) as session:
        try:
            stored = await dispatch_pairs.replace_all(session, req.pairs)
        except IntegrityError as exc:
            raise HTTPException(
                422,
                detail=(
                    "could not store dispatch pairs: a (caller, target) pair "
                    "still collided on the primary key after de-duplication; "
                    "check the pairs list for a caller/target mismatch and retry"
                ),
            ) from exc
    # An empty table means OPEN (D-018), so an operator must be able to see
    # when a sync left it that way (#315).
    if stored:
        log.info("dispatch_pairs.replaced", count=len(stored))
    else:
        log.warning("dispatch_pairs.replaced_empty", count=0, effect="dispatch is open")
    return {"count": len(stored)}
