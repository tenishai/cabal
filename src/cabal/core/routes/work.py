"""Plans and their issues over HTTP (cabal issue 581). The rules are in `core/work.py`.

POST /work/plans                 propose a plan                         operator, work-propose
GET  /work/plans                 plans, newest first (?state=, ?limit=) operator, work-propose
GET  /work/plans/{id}            one plan with its issues               operator, work-propose
GET  /work/plans/{id}/events     everything that happened to it         operator, work-propose
POST /work/plans/{id}/approve    let its issues start                   operator
POST /work/plans/{id}/abandon    give up on it                          operator
POST /work/plans/{id}/resume     end a pause                            operator
POST /work/issues/{id}/drop      decide not to do an issue              operator
POST /work/issues/{id}/unblock   let a blocked issue be tried again     operator
POST /work/issues/{id}/block     stop an issue until someone acts       operator
POST /work/issues/{id}/pr        note the pull request with its work    operator
POST /work/issues/{id}/check     record what its check did              operator

There is no route that claims an issue: sending its task does that. Nor one that
says a pull request was merged: cabal looks for itself.

404 for an unknown id, 422 for a plan that can't be stored as written, 409 for
something the rules don't allow now. Each says why.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from cabal.core import work as store
from cabal.core.auth.jwt import extract_bearer
from cabal.core.db import open_session
from cabal.core.routes.admin import _AUD_OPERATOR, _require_operator_claims, _require_scope

router = APIRouter(prefix="/work", tags=["work"])

#: Lets a planner that isn't the operator propose and read plans, and nothing else.
PROPOSE_SCOPE = "work-propose"


class _Body(BaseModel):
    # A misspelled field is refused, not dropped: a lost `needs` would start work early.
    model_config = ConfigDict(extra="forbid")


class Criterion(_Body):
    text: str
    verify: str


class IssueBody(_Body):
    key: str
    title: str
    brief: str
    acceptance: list[Criterion]
    done_kind: str
    done_check: str | None = None
    repo: str | None = None
    non_goals: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)
    needs: list[str] = Field(default_factory=list)


class ProposeRequest(_Body):
    title: str
    goal: str
    issues: list[IssueBody]
    replaces: str | None = None
    # The agent this caller is acting for, kept beside the caller's own name.
    agent: str | None = Field(default=None, min_length=1, max_length=200)


class ApproveRequest(_Body):
    digest: str


class ReasonRequest(_Body):
    reason: str = Field(min_length=1, max_length=2000)


class BlockRequest(ReasonRequest):
    on: str = Field(default=store.OPERATOR, min_length=1, max_length=200)
    agent: str | None = Field(default=None, min_length=1, max_length=200)


class NoteRequest(_Body):
    note: str = Field(min_length=1, max_length=2000)


class PrRequest(_Body):
    pr: int = Field(ge=1)
    branch: str | None = Field(default=None, min_length=1, max_length=255)
    agent: str | None = Field(default=None, min_length=1, max_length=200)


class CheckRequest(_Body):
    command: str
    exit_code: int
    sha: str
    output_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _planner(request: Request, authorization: str | None) -> dict[str, Any]:
    return _require_scope(
        request, extract_bearer(authorization), audiences={_AUD_OPERATOR}, any_of={"operator", PROPOSE_SCOPE}
    )


def _name(claims: dict[str, Any], agent: str | None = None) -> str:
    sub = str(claims.get("sub"))
    return f"{agent} (for {sub})" if agent else sub


@asynccontextmanager
async def _store(request: Request) -> AsyncIterator[AsyncSession]:
    """One transaction, with the store's refusals as HTTP errors."""
    try:
        async with open_session(request.app.state.sessionmaker) as session:
            yield session
    except store.NotFound as exc:
        raise HTTPException(404, detail=str(exc.args[0])) from exc
    except store.InvalidPlan as exc:
        raise HTTPException(422, detail=str(exc)) from exc
    except store.Refused as exc:
        raise HTTPException(409, detail=str(exc)) from exc


async def _plan_body(session: AsyncSession, plan_id: str) -> dict[str, Any]:
    return {"plan": await store.view(session, await store.get_plan(session, plan_id))}


@router.post("/plans")
async def propose_plan(
    request: Request, req: ProposeRequest, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    claims = _planner(request, authorization)
    by = _name(claims, req.agent)
    issues = [
        store.NewIssue(**{**i.model_dump(), "acceptance": [c.model_dump() for c in i.acceptance]}) for i in req.issues
    ]
    async with _store(request) as session:
        if req.replaces is not None and "operator" not in (claims.get("cabal_scope") or []):
            old = await store.get_plan(session, req.replaces)
            if old.proposed_by != by:
                raise HTTPException(403, detail=f"this plan was proposed by {old.proposed_by}, and you are {by}; "
                                    "only the operator can replace it for you")
        plan = await store.propose(
            session, title=req.title, goal=req.goal, issues=issues, by=by, replaces=req.replaces
        )
        return await _plan_body(session, plan.id)


@router.get("/plans")
async def list_plans(
    request: Request,
    state: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _planner(request, authorization)
    async with _store(request) as session:
        return {"plans": [store.to_dict(p) for p in await store.list_plans(session, state=state, limit=limit)]}


@router.get("/plans/{plan_id}")
async def show_plan(
    request: Request, plan_id: str, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    _planner(request, authorization)
    async with _store(request) as session:
        return await _plan_body(session, plan_id)


@router.get("/plans/{plan_id}/events")
async def plan_events(
    request: Request, plan_id: str, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    _planner(request, authorization)
    async with _store(request) as session:
        await store.get_plan(session, plan_id)
        return {"events": [store.to_dict(e) for e in await store.history(session, plan_id)]}


@router.post("/plans/{plan_id}/approve")
async def approve_plan(
    request: Request, plan_id: str, req: ApproveRequest, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    claims = _require_operator_claims(request, extract_bearer(authorization))
    async with _store(request) as session:
        await store.approve(session, plan_id, digest=req.digest, by=_name(claims))
        return await _plan_body(session, plan_id)


@router.post("/plans/{plan_id}/abandon")
async def abandon_plan(
    request: Request, plan_id: str, req: ReasonRequest, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    claims = _require_operator_claims(request, extract_bearer(authorization))
    async with _store(request) as session:
        await store.abandon(session, plan_id, by=_name(claims), reason=req.reason)
        return await _plan_body(session, plan_id)


@router.post("/plans/{plan_id}/resume")
async def resume_plan(
    request: Request, plan_id: str, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    claims = _require_operator_claims(request, extract_bearer(authorization))
    async with _store(request) as session:
        await store.resume(session, plan_id, by=_name(claims))
        return await _plan_body(session, plan_id)


@router.post("/issues/{issue_id}/drop")
async def drop_issue(
    request: Request, issue_id: str, req: ReasonRequest, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    claims = _require_operator_claims(request, extract_bearer(authorization))
    async with _store(request) as session:
        issue = await store.drop(session, issue_id, by=_name(claims), reason=req.reason)
        return await _plan_body(session, issue.plan_id)


@router.post("/issues/{issue_id}/unblock")
async def unblock_issue(
    request: Request, issue_id: str, req: NoteRequest, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    claims = _require_operator_claims(request, extract_bearer(authorization))
    async with _store(request) as session:
        issue = await store.unblock(session, issue_id, by=_name(claims), note=req.note)
        return await _plan_body(session, issue.plan_id)


@router.post("/issues/{issue_id}/block")
async def block_issue(
    request: Request, issue_id: str, req: BlockRequest, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    claims = _require_operator_claims(request, extract_bearer(authorization))
    async with _store(request) as session:
        issue = await store.block(session, issue_id, by=_name(claims, req.agent), reason=req.reason, on=req.on)
        return await _plan_body(session, issue.plan_id)


@router.post("/issues/{issue_id}/pr")
async def record_pr(
    request: Request, issue_id: str, req: PrRequest, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    claims = _require_operator_claims(request, extract_bearer(authorization))
    async with _store(request) as session:
        issue = await store.record_pr(
            session, issue_id, pr=req.pr, branch=req.branch, by=_name(claims, req.agent)
        )
        return await _plan_body(session, issue.plan_id)


@router.post("/issues/{issue_id}/check")
async def record_check(
    request: Request, issue_id: str, req: CheckRequest, authorization: str | None = Header(default=None)
) -> dict[str, Any]:
    claims = _require_operator_claims(request, extract_bearer(authorization))
    async with _store(request) as session:
        issue = await store.record_check(session, issue_id, by=_name(claims), **req.model_dump())
        return await _plan_body(session, issue.plan_id)
