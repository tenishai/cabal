"""Review runs over HTTP (cabal issue 399), operator only.

POST /reviews              queue a review of one PR head; returns the run at once
GET  /reviews              list runs, newest first (?state=, ?limit=)
GET  /reviews/{id}         one run and its steps
POST /reviews/{id}/cancel  cancel a run that hasn't ended
POST /reviews/retry        queue a PR's newest run again if it failed (issue 505)

Queuing the same (repo, pr, sha) twice returns the first run with
`created: false`; a head has one run, and only a failed run is queued again,
by POST /reviews/retry. Nothing here dispatches a seat:
the engine that claims queued runs is a later step of issue 399.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from cabal.core import reviews as store
from cabal.core.auth.jwt import extract_bearer
from cabal.core.db import open_session
from cabal.core.routes.admin import _require_operator_claims

router = APIRouter(prefix="/reviews", tags=["reviews"])


class ReviewRequest(BaseModel):
    repo: str
    pr: int
    sha: str
    seats: list[str] | None = None
    trigger: str = "cli"


class RetryRequest(BaseModel):
    repo: str
    pr: int


class CancelRequest(BaseModel):
    reason: str = Field(default="canceled by the operator", max_length=500)


def _default_seats(request: Request, repo: str) -> list[str] | None:
    """The repo's `seats`, else `[review] seats_default`; None for the built-in default."""
    cfg = getattr(request.app.state, "review_config", None)
    return cfg.seats_for(repo) if cfg is not None else None


def _body(request: Request, run: Any) -> dict[str, Any]:
    """The run as JSON, with `left_out`: the seats this repo runs by default that the
    run doesn't have (issue 563). Read from today's config, not stored with the run."""
    body = store.to_dict(run)
    default = _default_seats(request, run.repo) or list(store.DEFAULT_SEATS)
    body["left_out"] = [s for s in default if s not in (run.seats or [])]
    return body


def _max_rounds(request: Request, repo: str) -> int:
    """The repo's round cap (issue 555), or 0 when cabal has no review config."""
    cfg = getattr(request.app.state, "review_config", None)
    return cfg.max_rounds(repo) if cfg is not None else 0


@router.post("")
async def queue_review(
    request: Request,
    req: ReviewRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    claims = _require_operator_claims(request, extract_bearer(authorization))
    # A recreated repository reuses PR numbers; the PR's opening time on GitHub tells
    # this PR's runs from an older one's (issue 570). No review engine, no GitHub read.
    engine = getattr(request.app.state, "review_engine", None)
    opened_at = await engine.pr_opened_at(req.repo, req.pr) if engine is not None else None
    async with open_session(request.app.state.sessionmaker) as session:
        try:
            run, created = await store.create_run(
                session,
                repo=req.repo,
                pr=req.pr,
                sha=req.sha,
                seats=req.seats or _default_seats(request, req.repo),
                requested_by=claims.get("sub"),
                trigger=req.trigger,
                max_rounds=_max_rounds(request, req.repo),
                pr_opened_at=opened_at,
            )
        except store.RoundCapped as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except store.InvalidRun as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        body = _body(request, run)
    return {"created": created, "run": body}


@router.post("/retry")
async def retry_review(
    request: Request,
    req: RetryRequest,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    """Queue the newest run of `repo#pr` again at its next round (issue 505).

    404 if the PR has no run. 409 if that run is still open, ended with
    anything but `failed` (a verdict is final for its head), or moved
    between the read and the update."""
    claims = _require_operator_claims(request, extract_bearer(authorization))
    engine = getattr(request.app.state, "review_engine", None)
    opened_at = await engine.pr_opened_at(req.repo, req.pr) if engine is not None else None
    async with open_session(request.app.state.sessionmaker) as session:
        run = await store.latest_run(session, req.repo, req.pr, opened_at)
        if run is None:
            raise HTTPException(status_code=404, detail=f"no review run for {req.repo}#{req.pr}")
        try:
            retried = await store.retry_run(session, run, requested_by=claims.get("sub"), trigger="cli")
        except store.InvalidRun as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except store.StaleRun as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"run": _body(request, retried)}


@router.get("")
async def list_reviews(
    request: Request,
    state: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_operator_claims(request, extract_bearer(authorization))
    async with open_session(request.app.state.sessionmaker) as session:
        try:
            runs = await store.list_runs(session, state=state, limit=limit)
        except store.InvalidRun as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"runs": [_body(request, r) for r in runs]}


@router.get("/{run_id}")
async def show_review(
    request: Request,
    run_id: str,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_operator_claims(request, extract_bearer(authorization))
    async with open_session(request.app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"no review run {run_id}")
        return {"run": _body(request, run)}


@router.post("/{run_id}/cancel")
async def cancel_review(
    request: Request,
    run_id: str,
    req: CancelRequest | None = None,
    authorization: str | None = Header(default=None),
) -> dict[str, Any]:
    _require_operator_claims(request, extract_bearer(authorization))
    reason = req.reason if req is not None else CancelRequest().reason
    async with open_session(request.app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"no review run {run_id}")
        try:
            running = await store.cancel_run(session, run, reason=reason)
        except store.InvalidRun as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except store.StaleRun as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    # The seat that was running is told to stop, through the abort graph.
    coordinator = request.app.state.dispatch_router.abort_coordinator
    aborted = sum(int(coordinator.abort(task_id, reason="review run canceled")) for task_id in running)
    async with open_session(request.app.state.sessionmaker) as session:
        fresh = await store.get_run(session, run_id)
        assert fresh is not None
        return {"run": _body(request, fresh), "aborted": aborted}
