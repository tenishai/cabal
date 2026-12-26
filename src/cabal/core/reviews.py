"""Review runs: one review of one pull-request head (cabal issue 399).

A run is keyed by (repo, pr, sha), so a head has one run: asking again for the
same head returns the run already there. Its steps are the seats in order, e.g.
Constance's audit, Temperance's pre-pass, then Prudence. This module only records runs; the engine
that claims and drives them is a later step.

A run that ended `failed` gave no verdict on the code: the review set broke (a
seat cut off, wedged, or handed a brief it couldn't read). `retry_run` queues
that head again as the next round of the same run (issue 505). Every other
ended state (`approved`, `changes`, `stopped`, `merged`, ...) is final.

Every write moves `version`. A writer passes the version it read and the update
is refused if the row moved since (`StaleRun`), the same conditional update
`scheduler.py` uses to claim a scheduled task.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from cabal.config.identity import DEFAULT_SEATS
from cabal.core.models import ReviewRun, ReviewStep

log = structlog.get_logger(__name__)

RUN_STATES = frozenset(
    {"queued", "running", "approved", "changes", "stopped", "failed", "merging", "merged", "unmerged", "canceled"}
)
# A run in one of these can still be canceled; the rest have ended.
OPEN_STATES = frozenset({"queued", "running", "merging"})
# A run that ended in one of these can be queued again at its head (issue 505).
RETRYABLE_STATES = frozenset({"failed"})
# base_update: the merge gate queued it after a base update changed the PR's diff (issue 499).
# final: an operator override past the round cap (issue 555), usable on any later head;
# it runs the same seats as any other run (issue 566).
TRIGGERS = frozenset({"cli", "label", "base_update", "final"})
# Runs that were cut short or broke, so they are never rounds (issue 555).
NOT_A_ROUND = frozenset({"canceled", "failed"})
# Triggers the round cap doesn't refuse: the `final` override, and the merge gate's
# base update, which isn't the author's rework.
UNCAPPED = frozenset({"final", "base_update"})

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_SEAT = re.compile(r"^[A-Za-z0-9_.-]+$")


class InvalidRun(ValueError):
    """The request can't name a review run: a bad repo, pr, sha or seat list."""


class RoundCapped(InvalidRun):
    """The PR is past its round cap (issue 555); only a `final` run may be queued."""


class StaleRun(RuntimeError):
    """The run moved since the caller read it; re-read and decide again."""


def validate(repo: str, pr: int, sha: str, seats: list[str]) -> None:
    if not _REPO.match(repo):
        raise InvalidRun(f"repo must be owner/name, not {repo!r}")
    if pr < 1:
        raise InvalidRun(f"pr must be a positive number, not {pr}")
    # The full sha: a short one could name a different commit later, and the
    # run's whole point is pinning the exact head it reviewed.
    if not _SHA.match(sha):
        raise InvalidRun("sha must be the full 40-character lowercase commit id")
    if not seats:
        raise InvalidRun("seats must name at least one reviewer")
    if len(set(seats)) != len(seats):
        raise InvalidRun("a seat may appear only once in a run")
    for seat in seats:
        if not _SEAT.match(seat):
            raise InvalidRun(f"seat {seat!r} is not an agent name")


async def get_run(session: AsyncSession, run_id: str) -> ReviewRun | None:
    result = await session.execute(
        select(ReviewRun).where(ReviewRun.id == run_id).options(selectinload(ReviewRun.steps))
    )
    return result.scalar_one_or_none()


async def find_run(session: AsyncSession, repo: str, pr: int, sha: str) -> ReviewRun | None:
    result = await session.execute(
        select(ReviewRun)
        .where(ReviewRun.repo == repo, ReviewRun.pr == pr, ReviewRun.sha == sha)
        .options(selectinload(ReviewRun.steps))
    )
    return result.scalar_one_or_none()


def _utc(t: datetime) -> datetime:
    """SQLite hands back naive datetimes; cabal writes them in UTC."""
    return t if t.tzinfo is not None else t.replace(tzinfo=UTC)


def same_pr(run: ReviewRun, opened_at: datetime | None) -> bool:
    """Whether `run` belongs to the PR GitHub says was opened at `opened_at` (issue 570).

    A repository deleted and made again reuses PR numbers, so `repo#pr` can name two
    PRs. A run that recorded its PR's opening time must match it; an older run with
    none counts if it was made after the PR was opened. Unknown `opened_at` counts
    every run, as before."""
    if opened_at is None:
        return True
    if run.pr_opened_at is not None:
        return _utc(run.pr_opened_at) == _utc(opened_at)
    return run.created_at is None or _utc(run.created_at) >= _utc(opened_at)


async def earlier_runs(
    session: AsyncSession, repo: str, pr: int, sha: str, opened_at: datetime | None = None
) -> list[ReviewRun]:
    """The PR's runs at other heads, newest first, without those in `NOT_A_ROUND` (issue 555).
    The round cap also leaves out the ones `stopped_on_findings` (issue 577).
    With `opened_at`, only runs of the PR opened then (issue 570, `same_pr`)."""
    result = await session.execute(
        select(ReviewRun)
        .where(ReviewRun.repo == repo, ReviewRun.pr == pr, ReviewRun.sha != sha,
               ReviewRun.state.not_in(NOT_A_ROUND))
        .order_by(ReviewRun.created_at.desc(), ReviewRun.id.desc())
        .options(selectinload(ReviewRun.steps))
    )
    return [run for run in result.scalars() if same_pr(run, opened_at)]


def stopped_on_findings(run: ReviewRun) -> bool:
    """A pre-pass seat's findings ended this run before any verdict. A stop because the
    head moved isn't one: its step has no `wrong` count."""
    return run.state == "stopped" and any(s.state == "stopped" and "wrong" in (s.outcome or {}) for s in run.steps)


def round_of(earlier: list[ReviewRun]) -> int:
    """1 + the earlier heads. A head has one run (a retry reuses it), so runs count heads."""
    return 1 + len(earlier)


async def create_run(
    session: AsyncSession,
    *,
    repo: str,
    pr: int,
    sha: str,
    seats: list[str] | None = None,
    requested_by: str | None = None,
    trigger: str = "cli",
    retry_failed: bool = False,
    max_rounds: int = 0,
    pr_opened_at: datetime | None = None,
) -> tuple[ReviewRun, bool]:
    """Queue a review of `repo#pr` at `sha`. Returns (run, created): asking
    for a head that already has a run returns that run and False. A head that
    got a verdict is not reviewed again; a new head (the author's fix) is a new
    run. With `retry_failed`, a head whose run ended `failed` is queued again as
    that run's next round (`retry_run`) and `created` is True; another writer
    retrying it first leaves this call with the run and False. With `max_rounds`,
    a new head past that many rounds raises RoundCapped unless the trigger is
    `final` or `base_update` (issue 555). `pr_opened_at`, when GitHub's opening time
    of the PR is known, is stored with the run and keeps another PR that once had
    the same number out of the count (issue 570)."""
    seats = list(seats) if seats else list(DEFAULT_SEATS)
    validate(repo, pr, sha, seats)
    if trigger not in TRIGGERS:
        raise InvalidRun(f"trigger must be one of {sorted(TRIGGERS)}")
    existing = await find_run(session, repo, pr, sha)
    if existing is not None:
        if retry_failed and existing.state in RETRYABLE_STATES:
            try:
                return await retry_run(session, existing, requested_by=requested_by, trigger=trigger), True
            except StaleRun:
                # Someone else moved it between our read and the update: theirs stands.
                again = await _reread(session, existing.id)
                return (again if again is not None else existing), False
        return existing, False
    if max_rounds and trigger not in UNCAPPED:
        # A pre-pass stop gave no verdict, so it doesn't use up a round (issue 577).
        earlier = await earlier_runs(session, repo, pr, sha, pr_opened_at)
        round_ = round_of([r for r in earlier if not stopped_on_findings(r)])
        if round_ > max_rounds:
            raise RoundCapped(
                f"{repo}#{pr} would be round {round_}, past the cap of {max_rounds}: queue a final run "
                "(trigger final, `cbl review start --final`), which runs every seat; file every finding "
                "below Critical"
            )
    run = ReviewRun(
        id=str(uuid.uuid4()),
        repo=repo,
        pr=pr,
        sha=sha,
        round=1,
        seats=seats,
        state="queued",
        requested_by=requested_by,
        trigger=trigger,
        version=1,
        pr_opened_at=pr_opened_at,
        updated_at=datetime.now(UTC),
        steps=[ReviewStep(idx=i, seat=seat, state="pending") for i, seat in enumerate(seats)],
    )
    try:
        # A savepoint, so losing the race below undoes only this insert and
        # not whatever else the caller's transaction holds.
        async with session.begin_nested():
            session.add(run)
    except IntegrityError:
        # Another writer queued the same head between our read and insert.
        raced = await find_run(session, repo, pr, sha)
        if raced is None:
            raise
        return raced, False
    log.info("review.queued", run_id=run.id, repo=repo, pr=pr, sha=sha, seats=seats)
    return run, True


async def _reread(session: AsyncSession, run_id: str) -> ReviewRun | None:
    """The run as the database has it now, not as this session last saw it."""
    result = await session.execute(
        select(ReviewRun)
        .where(ReviewRun.id == run_id)
        .options(selectinload(ReviewRun.steps))
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def retry_run(
    session: AsyncSession,
    run: ReviewRun,
    *,
    requested_by: str | None = None,
    trigger: str = "cli",
) -> ReviewRun:
    """Queue a run that ended `failed` again at the same head (issue 505).

    The run keeps its id, sha and seats; (repo, pr, sha) is unique, so the
    retry is the same row at the next round, not a second row. It goes back to
    `queued` with its `round` one higher, and each step to `pending`. What each
    step did in the failed round is kept in its outcome under `earlier`, so
    `show` still has it.

    Raises InvalidRun for a run in any other state: a verdict (`approved`,
    `changes`) is final for its head, and an open run is still going. Raises
    StaleRun if another writer moved the run since it was read, so two retries
    of one head queue it once."""
    if trigger not in TRIGGERS:
        raise InvalidRun(f"trigger must be one of {sorted(TRIGGERS)}")
    if run.state not in RETRYABLE_STATES:
        if run.state in OPEN_STATES:
            raise InvalidRun(f"run {run.id} is still {run.state}; only a failed run is retried")
        raise InvalidRun(
            f"run {run.id} ended {run.state}, which is final for {run.sha[:12]}; "
            "only a failed run is retried. Push a new head to review again"
        )
    failed_round, failed_reason = run.round, run.reason
    now = datetime.now(UTC)
    moved = await session.execute(
        update(ReviewRun)
        .where(ReviewRun.id == run.id, ReviewRun.version == run.version, ReviewRun.state == run.state)
        .values(
            state="queued",
            reason=None,
            round=failed_round + 1,
            rule_state=None,  # the next round's end is a new event for `[[review.on]]` (issue 456)
            requested_by=requested_by,
            trigger=trigger,
            version=run.version + 1,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    if moved.rowcount != 1:  # type: ignore[attr-defined]
        raise StaleRun(f"review run {run.id} moved since version {run.version}")
    for step in run.steps:
        outcome = dict(step.outcome or {})
        earlier = list(outcome.pop("earlier", []))
        if step.state != "pending" or outcome:
            earlier.append({"round": failed_round, "state": step.state, "task_id": step.task_id, "outcome": outcome})
        await session.execute(
            update(ReviewStep)
            .where(ReviewStep.run_id == run.id, ReviewStep.idx == step.idx)
            .values(
                state="pending", sha=None, task_id=None, workspace=None, started_at=None, finished_at=None,
                outcome={"earlier": earlier} if earlier else None,
            )
            .execution_options(synchronize_session=False)
        )
    log.info(
        "review.retry_queued", run_id=run.id, repo=run.repo, pr=run.pr, sha=run.sha,
        round=failed_round + 1, failed_reason=failed_reason, requested_by=requested_by,
    )
    again = await _reread(session, run.id)
    assert again is not None
    return again


async def latest_run(
    session: AsyncSession, repo: str, pr: int, opened_at: datetime | None = None
) -> ReviewRun | None:
    """The newest run of `repo#pr`, at whatever head, or None. `created_at`
    has whole seconds, so two runs queued in one second are told apart by
    `updated_at`. With `opened_at`, only runs of the PR opened then (issue 570)."""
    result = await session.execute(
        select(ReviewRun)
        .where(ReviewRun.repo == repo, ReviewRun.pr == pr)
        .order_by(ReviewRun.created_at.desc(), ReviewRun.updated_at.desc(), ReviewRun.id.desc())
        .options(selectinload(ReviewRun.steps))
    )
    return next((run for run in result.scalars() if same_pr(run, opened_at)), None)


async def list_runs(
    session: AsyncSession, *, state: str | None = None, limit: int = 100
) -> list[ReviewRun]:
    """Runs, newest first, optionally only those in `state`."""
    if state is not None and state not in RUN_STATES:
        raise InvalidRun(f"state must be one of {sorted(RUN_STATES)}")
    query = select(ReviewRun).options(selectinload(ReviewRun.steps))
    if state is not None:
        query = query.where(ReviewRun.state == state)
    query = query.order_by(ReviewRun.created_at.desc(), ReviewRun.id).limit(limit)
    return list((await session.execute(query)).scalars())


async def set_state(
    session: AsyncSession,
    run_id: str,
    *,
    expected_version: int,
    state: str,
    reason: str | None = None,
) -> int:
    """Move a run to `state` if it is still at `expected_version`. Returns the
    new version; raises StaleRun if another writer moved it first."""
    if state not in RUN_STATES:
        raise InvalidRun(f"state must be one of {sorted(RUN_STATES)}")
    result = await session.execute(
        update(ReviewRun)
        .where(ReviewRun.id == run_id, ReviewRun.version == expected_version)
        .values(
            state=state,
            reason=reason,
            version=expected_version + 1,
            updated_at=datetime.now(UTC),
        )
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:  # type: ignore[attr-defined]
        raise StaleRun(f"review run {run_id} moved since version {expected_version}")
    log.info("review.state", run_id=run_id, state=state, reason=reason)
    return expected_version + 1


async def cancel_run(session: AsyncSession, run: ReviewRun, *, reason: str) -> list[str]:
    """Cancel a run that hasn't ended: a running step becomes `stopped` and the
    pending ones `skipped`. Returns the task ids of the steps that were running,
    for the caller to abort."""
    if run.state not in OPEN_STATES:
        raise InvalidRun(f"run {run.id} has already ended ({run.state})")
    await set_state(session, run.id, expected_version=run.version, state="canceled", reason=reason)
    running = [s.task_id for s in run.steps if s.state == "running" and s.task_id]
    now = datetime.now(UTC)
    await session.execute(
        update(ReviewStep)
        .where(ReviewStep.run_id == run.id, ReviewStep.state == "running")
        .values(state="stopped", finished_at=now)
    )
    await session.execute(
        update(ReviewStep)
        .where(ReviewStep.run_id == run.id, ReviewStep.state == "pending")
        .values(state="skipped")
    )
    return running


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return (value if value.tzinfo else value.replace(tzinfo=UTC)).isoformat()


def to_dict(run: ReviewRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "repo": run.repo,
        "pr": run.pr,
        "sha": run.sha,
        "round": run.round,
        "prev_verdict": run.prev_verdict,
        "seats": run.seats,
        "state": run.state,
        "reason": run.reason,
        "requested_by": run.requested_by,
        "trigger": run.trigger,
        "version": run.version,
        "rule_state": run.rule_state,
        "pr_opened_at": _iso(run.pr_opened_at),
        "created_at": _iso(run.created_at),
        "updated_at": _iso(run.updated_at),
        "steps": [
            {
                "idx": s.idx,
                "seat": s.seat,
                "sha": s.sha,
                "task_id": s.task_id,
                "workspace": s.workspace,
                "state": s.state,
                "outcome": s.outcome,
                "started_at": _iso(s.started_at),
                "finished_at": _iso(s.finished_at),
            }
            for s in run.steps
        ],
    }
