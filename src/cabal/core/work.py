"""Plans and their issues (cabal issue 581): the only writer of the `work_*` tables.

A plan is proposed, then a person approves it, then its issues are claimed by
tasks until none is left. This module holds the rules; it doesn't decide who
may call what (the routes do) and it starts no task.

Every write to a plan or issue that exists goes the same way (`propose` adds new
rows, and takes the turn of each plan those rows need an issue from):

1. `_lock` updates the plan's row, so writers of one plan take turns: SQLite
   takes its write lock there, Postgres the row's. What is read after that
   can't change before the commit. (An issue in another plan can only matter
   once it is `done` or `dropped`, and neither state is ever left.) A write that
   needs the turn of several plans takes them oldest first (`_lock_oldest_first`),
   so two of them can't wait for each other.
2. `_move` changes the row only from the states the caller allows, and adds a
   `work_events` row with the same values, in the same transaction.

So the events alone are enough to rebuild the rows: `replay` does it.

The caller owns the transaction. Each function takes a session and raises
before it writes, or leaves the caller to roll back.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any

import structlog
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from cabal.core.models import (
    Conversation,
    MeterSpend,
    WorkEvent,
    WorkIssue,
    WorkIssueLink,
    WorkPlan,
)

log = structlog.get_logger(__name__)

PLAN_STATES = frozenset({"proposed", "approved", "done", "abandoned"})
ISSUE_STATES = frozenset({"open", "claimed", "in_review", "blocked", "done", "dropped"})
#: An issue in one of these never changes again.
ENDED = frozenset({"done", "dropped"})
DONE_KINDS = frozenset({"pr_merged", "check"})

#: Failed tries before an issue is blocked and a person is asked.
MAX_FAILED_TRIES = 3
#: Tasks in a row that never reached a working agent before the plan is paused.
OUTAGE_LIMIT = 3
#: Who unblocks an issue when no one else is named: the person who approves plans.
OPERATOR = "operator"

MAX_ISSUES = 200
MAX_TITLE = 200
MAX_TEXT = 40_000
MAX_LIST = 100

#: How a task that held a claim ended, for `release`.
COMPLETED = "completed"
FAILED = "failed"
#: Stopped by a person, or cut off by a cabal restart: not a try.
STOPPED = "stopped"
#: Never sent, or no model ever answered it: not a try, but counted toward a pause.
OUTAGE = "outage"
OUTCOMES = frozenset({COMPLETED, FAILED, STOPPED, OUTAGE})

_REPO = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA = re.compile(r"^[0-9a-f]{40}$")


class InvalidPlan(ValueError):
    """The plan as written can't be stored; the message says which part."""


class NotFound(LookupError):
    """No plan or issue has that id."""


class Refused(RuntimeError):
    """The rules don't allow this now. The message says why, and what is allowed."""


@dataclass(frozen=True)
class NewIssue:
    """One issue as a planner writes it. `key` names it inside the plan, and
    `needs` lists keys in the plan or ids of issues already stored."""

    key: str
    title: str
    brief: str
    acceptance: Sequence[Mapping[str, str]]
    done_kind: str
    done_check: str | None = None
    repo: str | None = None
    non_goals: Sequence[str] = ()
    files: Sequence[str] = ()
    needs: Sequence[str] = field(default_factory=tuple)


# ---- reading --------------------------------------------------------------------


async def get_plan(session: AsyncSession, plan_id: str) -> WorkPlan:
    plan = await session.get(WorkPlan, plan_id, populate_existing=True)
    if plan is None:
        raise NotFound(f"no plan {plan_id!r}")
    return plan


async def get_issue(session: AsyncSession, issue_id: str) -> WorkIssue:
    issue = await session.get(WorkIssue, issue_id, populate_existing=True)
    if issue is None:
        raise NotFound(f"no issue {issue_id!r}")
    return issue


async def plan_issues(session: AsyncSession, plan_id: str) -> list[WorkIssue]:
    result = await session.execute(
        select(WorkIssue)
        .where(WorkIssue.plan_id == plan_id)
        .order_by(WorkIssue.position)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def plan_links(session: AsyncSession, plan_id: str) -> list[WorkIssueLink]:
    result = await session.execute(
        select(WorkIssueLink)
        .join(WorkIssue, WorkIssue.id == WorkIssueLink.issue_id)
        .where(WorkIssue.plan_id == plan_id)
        .order_by(WorkIssueLink.issue_id, WorkIssueLink.needs_id)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def history(session: AsyncSession, plan_id: str, issue_id: str | None = None) -> list[WorkEvent]:
    query = select(WorkEvent).where(WorkEvent.plan_id == plan_id)
    if issue_id is not None:
        query = query.where(WorkEvent.issue_id == issue_id)
    return list((await session.execute(query.order_by(WorkEvent.id))).scalars())


async def waiting_on(session: AsyncSession, issue_id: str) -> list[WorkIssue]:
    """The prerequisites that keep `issue_id` from starting. Worked out on each
    read, so it can't go stale."""
    result = await session.execute(
        select(WorkIssue)
        .join(WorkIssueLink, WorkIssueLink.needs_id == WorkIssue.id)
        .where(WorkIssueLink.issue_id == issue_id, WorkIssueLink.waived.is_(False), WorkIssue.state != "done")
        .order_by(WorkIssue.position, WorkIssue.id)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars())


async def list_plans(session: AsyncSession, *, state: str | None = None, limit: int = 100) -> list[WorkPlan]:
    """Plans, newest first."""
    if state is not None and state not in PLAN_STATES:
        raise InvalidPlan(f"unknown plan state {state!r}; one of {', '.join(sorted(PLAN_STATES))}")
    query = select(WorkPlan).order_by(WorkPlan.created_at.desc(), WorkPlan.id).limit(limit)
    if state is not None:
        query = query.where(WorkPlan.state == state)
    return list((await session.execute(query)).scalars())


async def view(session: AsyncSession, plan: WorkPlan) -> dict[str, Any]:
    """A plan as JSON with its issues. Each issue also carries `needs`, what it is
    `waiting_on` now, whether it is `ready` to be claimed, who acts `next` and why,
    `failures` (why each try
    that counts against it failed) and `tokens` (what its own tasks have spent, as
    far as the meter saw)."""
    issues = await plan_issues(session, plan.id)
    links = await plan_links(session, plan.id)
    needed = select(WorkIssue.id, WorkIssue.state).where(WorkIssue.id.in_({link.needs_id for link in links}))
    states = {row.id: row.state for row in await session.execute(needed)}
    failures: dict[str, list[str]] = defaultdict(list)
    for item in await history(session, plan.id):
        if item.issue_id and item.event_type == "unblocked":
            failures[item.issue_id].clear()  # its tries started again from zero
        elif item.issue_id and item.detail.get("outcome") == FAILED:
            failures[item.issue_id].append(item.detail["reason"])
    spent = await session.execute(
        select(Conversation.work_issue_id, func.sum(MeterSpend.input_tokens + MeterSpend.output_tokens))
        .join(MeterSpend, MeterSpend.task_id == Conversation.task_id)
        .where(Conversation.work_issue_id.in_({i.id for i in issues}))
        .group_by(Conversation.work_issue_id)
    )
    tokens = {row[0]: int(row[1]) for row in spent}
    held = select(Conversation).where(Conversation.task_id.in_({i.task_id for i in issues if i.task_id}))
    tasks = {t.task_id: t for t in (await session.execute(held)).scalars()}
    position = {i.id: i.position for i in issues}
    body = to_dict(plan)
    body["issues"] = []
    for issue in issues:
        mine = [link for link in links if link.issue_id == issue.id]
        waiting = [link.needs_id for link in mine if not link.waived and states[link.needs_id] != "done"]
        body["issues"].append({
            **to_dict(issue),
            "needs": [link.needs_id for link in mine],
            "waiting_on": waiting,
            "next": _next(plan, issue, [position.get(w, w) for w in waiting], tasks.get(issue.task_id or "")),
            "failures": failures[issue.id],
            "tokens": tokens.get(issue.id, 0),
            "ready": plan.state == "approved" and plan.paused_reason is None and issue.state == "open" and not waiting,
        })
    return body


def _next(
    plan: WorkPlan, issue: WorkIssue, waiting: Sequence[int | str], task: Conversation | None
) -> dict[str, str] | None:
    """Who acts next on an issue, and why. `lead` is whoever runs the plan; `review`
    is whoever decides on the pull request; None once the issue has ended."""
    if issue.state in ENDED:
        return None
    if issue.state == "claimed":
        if task is not None and task.state == "input-required":
            return {"who": task.caller_agent or "lead", "why": f"task {task.task_id} waits for an answer"}
        return {"who": issue.owner or "", "why": f"working on it in task {issue.task_id}"}
    if issue.state == "blocked":
        return {"who": issue.blocked_on or OPERATOR, "why": issue.blocked_reason or ""}
    if issue.state == "in_review":
        if issue.done_kind == "check":
            return {"who": "lead", "why": "run its check"}
        if issue.pr is None:
            return {"who": "lead", "why": "record its pull request"}
        return {"who": "review", "why": f"{issue.repo}#{issue.pr} isn't merged yet"}
    if plan.state == "proposed":
        return {"who": OPERATOR, "why": "approve the plan"}
    if plan.paused_reason is not None:
        return {"who": OPERATOR, "why": "the plan is paused"}
    if waiting:
        return {"who": "nobody", "why": f"waits for {', '.join(str(w) for w in waiting)}"}
    return {"who": "lead", "why": "start it"}


async def waiting_for_a_person(session: AsyncSession) -> list[dict[str, Any]]:
    """What waits for a person who hasn't been told: a proposed plan, a paused one,
    a blocked issue. Read from the events, so what was told is part of the record."""
    plans = await session.execute(
        select(WorkPlan).where(WorkPlan.state.in_(("proposed", "approved"))).order_by(WorkPlan.created_at, WorkPlan.id)
    )
    found: list[dict[str, Any]] = []
    for plan in plans.scalars().all():
        asked: set[str | None] = set()  # an issue's id, or None for the plan itself
        for item in await history(session, plan.id):
            if item.event_type == "told":
                asked.discard(item.issue_id)
            elif item.changes.get("state") in ("proposed", "blocked") or item.changes.get("paused_reason"):
                asked.add(item.issue_id)
            elif "state" in item.changes or "paused_reason" in item.changes:
                asked.discard(item.issue_id)  # it no longer waits
        about = {"plan": {"id": plan.id, "title": plan.title}}
        if None in asked:
            why = plan.paused_reason or f"approve the plan: cbl work approve {plan.id}"
            found.append({**about, "issue": None, "who": OPERATOR, "why": why})
        found.extend(
            {**about, "issue": {"id": i.id, "title": i.title}, "who": i.blocked_on, "why": i.blocked_reason}
            for i in await plan_issues(session, plan.id) if i.id in asked
        )
    return found


async def told(session: AsyncSession, plan_id: str, issue_id: str | None, *, who: str, by: str) -> None:
    """Record that `who` was told what waits for them."""
    plan = await _lock(session, plan_id)
    row = plan if issue_id is None else await get_issue(session, issue_id)
    _event(session, row, "told", by, {}, {"who": who}, datetime.now(UTC))


# ---- rows as JSON ---------------------------------------------------------------


def _json(value: Any) -> Any:
    """SQLite hands back naive datetimes; cabal writes them in UTC."""
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat()
    return value


def to_dict(row: WorkPlan | WorkIssue | WorkIssueLink | WorkEvent) -> dict[str, Any]:
    return {c.name: _json(getattr(row, c.name)) for c in row.__table__.columns}


# ---- the two steps of every write -----------------------------------------------


async def _lock(session: AsyncSession, plan_id: str) -> WorkPlan:
    """Take the plan's turn (see the module's docstring), then read it."""
    held = await session.execute(update(WorkPlan).where(WorkPlan.id == plan_id).values(title=WorkPlan.title))
    if held.rowcount != 1:  # type: ignore[attr-defined]
        raise NotFound(f"no plan {plan_id!r}")
    return await get_plan(session, plan_id)


async def _lock_issue(session: AsyncSession, issue_id: str) -> tuple[WorkPlan, WorkIssue]:
    plan = await _lock(session, (await get_issue(session, issue_id)).plan_id)
    return plan, await get_issue(session, issue_id)


async def _lock_oldest_first(session: AsyncSession, plan_ids: Iterable[str]) -> None:
    rows = await session.execute(
        select(WorkPlan.id).where(WorkPlan.id.in_(set(plan_ids))).order_by(WorkPlan.created_at, WorkPlan.id)
    )
    for plan_id in rows.scalars().all():
        await _lock(session, plan_id)


async def _plans_waiting_on(session: AsyncSession, issue_ids: Iterable[str]) -> set[str]:
    """The plans with an issue that needs one of these. Dropping one can block an issue there."""
    rows = await session.execute(
        select(WorkIssue.plan_id)
        .join(WorkIssueLink, WorkIssueLink.issue_id == WorkIssue.id)
        .where(WorkIssueLink.needs_id.in_(set(issue_ids)), WorkIssueLink.waived.is_(False))
    )
    return set(rows.scalars())


def _event(
    session: AsyncSession,
    row: WorkPlan | WorkIssue,
    event_type: str,
    actor: str,
    changes: Mapping[str, Any],
    detail: Mapping[str, Any] | None,
    now: datetime,
) -> None:
    is_plan = isinstance(row, WorkPlan)
    session.add(
        WorkEvent(
            plan_id=row.id if is_plan else row.plan_id,  # type: ignore[union-attr]
            issue_id=None if is_plan else row.id,
            event_type=event_type,
            actor=actor,
            changes={k: _json(v) for k, v in changes.items()},
            detail=dict(detail or {}),
            created_at=now,
        )
    )


async def _move(
    session: AsyncSession,
    row: WorkPlan | WorkIssue,
    event_type: str,
    actor: str,
    *,
    allowed: Iterable[str],
    detail: Mapping[str, Any] | None = None,
    record: Mapping[str, Any] | None = None,
    **values: Any,
) -> None:
    """Write `values` to `row` if its state is in `allowed`, with the event that
    records them. `record` adds changes to the event that aren't columns of `row`."""
    table = type(row)
    now = datetime.now(UTC)
    values["updated_at"] = now
    moved = await session.execute(
        update(table)
        .where(table.id == row.id, table.state.in_(sorted(allowed)))
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if moved.rowcount != 1:  # type: ignore[attr-defined]
        raise Refused(f"{event_type} is not allowed from {row.state}; it needs {' or '.join(sorted(allowed))}")
    _event(session, row, event_type, actor, {**values, **(record or {})}, detail, now)
    await session.flush()
    await session.refresh(row)
    log.info(f"work.{event_type}", id=row.id, state=row.state, actor=actor)


# ---- proposing ------------------------------------------------------------------


def _text(value: Any, what: str, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidPlan(f"{what} is empty")
    if len(value) > limit:
        raise InvalidPlan(f"{what} is {len(value)} characters; the most is {limit}")
    return value.strip()


def _strings(values: Any, what: str) -> list[str]:
    if isinstance(values, str) or not isinstance(values, Sequence):
        raise InvalidPlan(f"{what} must be a list")
    if len(values) > MAX_LIST:
        raise InvalidPlan(f"{what} has {len(values)} entries; the most is {MAX_LIST}")
    return [_text(v, f"an entry of {what}") for v in values]


def _file(path: str, where: str) -> str:
    """A path inside the repository, written one way, so two spellings can't hide an overlap."""
    parsed = PurePosixPath(path)
    if parsed.is_absolute() or ".." in parsed.parts or not parsed.parts:
        raise InvalidPlan(f"{where}: {path!r} is not a path inside the repository")
    return str(parsed)


def _check_issue(new: NewIssue) -> dict[str, Any]:
    where = f"issue {new.key!r}"
    if isinstance(new.acceptance, str) or not isinstance(new.acceptance, Sequence) or not new.acceptance:
        raise InvalidPlan(f"{where} has no acceptance criteria")
    if len(new.acceptance) > MAX_LIST:
        raise InvalidPlan(f"{where} has {len(new.acceptance)} acceptance criteria; the most is {MAX_LIST}")
    acceptance = []
    for n, criterion in enumerate(new.acceptance, 1):
        if not isinstance(criterion, Mapping):
            raise InvalidPlan(f"{where}: criterion {n} needs `text` and `verify`")
        acceptance.append({
            "id": f"AC-{n}",
            "text": _text(criterion.get("text"), f"{where}: criterion {n}'s text"),
            "verify": _text(criterion.get("verify"), f"{where}: how criterion {n} is checked"),
        })
    if new.done_kind not in DONE_KINDS:
        raise InvalidPlan(f"{where}: done_kind must be {' or '.join(sorted(DONE_KINDS))}, not {new.done_kind!r}")
    # Kept exactly as written: this text, and no other, is what gets run.
    check = new.done_check
    if new.done_kind == "check":
        _text(check, f"{where}: done_check")
    elif check is not None:
        raise InvalidPlan(f"{where}: done_check only goes with done_kind check")
    if new.repo is not None and not (isinstance(new.repo, str) and _REPO.match(new.repo)):
        raise InvalidPlan(f"{where}: repo must be owner/name, not {new.repo!r}")
    if new.done_kind == "pr_merged" and new.repo is None:
        raise InvalidPlan(f"{where}: done_kind pr_merged needs the repo its pull request is in")
    files = sorted({_file(p, where) for p in _strings(new.files, f"{where}: files")})
    return {
        "title": _text(new.title, f"{where}: title", MAX_TITLE),
        "brief": _text(new.brief, f"{where}: brief"),
        "acceptance": acceptance,
        "non_goals": _strings(new.non_goals, f"{where}: non_goals"),
        "files": files,
        "done_kind": new.done_kind,
        "done_check": check,
        "repo": new.repo,
    }


def _ancestors(needs: Mapping[str, set[str]]) -> dict[str, set[str]]:
    """Every issue each one waits for, however far back. Raises on a cycle."""
    found: dict[str, set[str]] = {}
    left = dict(needs)
    while left:
        ready = [k for k, deps in left.items() if deps.isdisjoint(left)]
        if not ready:
            raise InvalidPlan(f"these issues wait for each other in a circle: {', '.join(sorted(left))}")
        for key in ready:
            deps = left.pop(key)
            found[key] = set(deps).union(*(found.get(d, set()) for d in deps))
    return found


def _check_files(rows: Mapping[str, dict[str, Any]], ancestors: Mapping[str, set[str]]) -> None:
    """Two issues that own one file must run one after the other."""
    owners: dict[tuple[str | None, str], list[str]] = defaultdict(list)
    for key, row in rows.items():
        for path in row["files"]:
            for other in owners[(row["repo"], path)]:
                if other not in ancestors[key] and key not in ancestors[other]:
                    raise InvalidPlan(
                        f"issues {other!r} and {key!r} both own {path}; make one need the other"
                    )
            owners[(row["repo"], path)].append(key)


def _digest(title: str, goal: str, issues: Iterable[Mapping[str, Any]], links: Iterable[tuple[str, str]]) -> str:
    text = ("id", "position", "title", "brief", "acceptance", "non_goals", "files", "done_kind", "done_check", "repo")
    body = {
        "title": title,
        "goal": goal,
        "issues": [{k: issue[k] for k in text} for issue in sorted(issues, key=lambda i: i["position"])],
        "links": sorted(list(link) for link in links),
    }
    canonical = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


async def propose(
    session: AsyncSession,
    *,
    title: str,
    goal: str,
    issues: Sequence[NewIssue],
    by: str,
    replaces: str | None = None,
) -> WorkPlan:
    """Store a plan as `proposed`. Nothing in it can start until `approve`.

    `replaces` names a plan still `proposed`, which is abandoned in the same
    transaction: that is how a proposal is revised."""
    title, goal = _text(title, "the plan's title", MAX_TITLE), _text(goal, "the plan's goal")
    if not issues:
        raise InvalidPlan("a plan needs at least one issue")
    if len(issues) > MAX_ISSUES:
        raise InvalidPlan(f"the plan has {len(issues)} issues; the most is {MAX_ISSUES}")
    rows: dict[str, dict[str, Any]] = {}
    needed: dict[str, set[str]] = {}
    for new in issues:
        key = _text(new.key, "an issue's key", MAX_TITLE)
        if key in rows:
            raise InvalidPlan(f"two issues have the key {key!r}")
        rows[key] = _check_issue(new)
        needed[key] = set(_strings(new.needs, f"issue {key!r}: needs"))
    # An issue this plan needs in another one can't be dropped until this commits.
    known = await session.execute(
        select(WorkIssue.plan_id).where(WorkIssue.id.in_(set().union(*needed.values()) - set(rows)))
    )
    turns = set(known.scalars())
    if replaces is not None:
        replaced = [i.id for i in await plan_issues(session, replaces)]
        turns |= {replaces} | await _plans_waiting_on(session, replaced)
    await _lock_oldest_first(session, turns)
    if replaces is not None:
        old = await get_plan(session, replaces)
        if old.state != "proposed":
            raise Refused(f"plan {replaces} is {old.state}; only a proposed plan can be replaced")
        await _abandon(session, old, by, f"replaced by a new proposal from {by}")

    needs = {key: named & set(rows) for key, named in needed.items()}
    outside = {key: named - set(rows) for key, named in needed.items()}
    for key in rows:
        for other in sorted(outside[key]):
            found = await session.get(WorkIssue, other, populate_existing=True)
            if found is None:
                raise InvalidPlan(f"issue {key!r} needs {other!r}, which is neither a key in this plan nor an issue")
            if found.state == "dropped":
                raise InvalidPlan(f"issue {key!r} needs {other!r}, which was dropped")
    _check_files(rows, _ancestors(needs))

    now = datetime.now(UTC)
    ids = {key: str(uuid.uuid4()) for key in rows}
    links = [(ids[k], ids[d]) for k in rows for d in needs[k]] + [(ids[k], d) for k in rows for d in outside[k]]
    full = [{"id": ids[key], "position": n, **row} for n, (key, row) in enumerate(rows.items(), 1)]
    plan_values = {
        "title": title, "goal": goal, "state": "proposed", "digest": _digest(title, goal, full, links),
        "proposed_by": by, "approved_by": None, "approved_at": None, "paused_reason": None, "outage_streak": 0,
        "created_at": now, "updated_at": now,
    }
    plan = WorkPlan(id=str(uuid.uuid4()), **plan_values)
    session.add(plan)
    await session.flush()
    _event(session, plan, "proposed", by, plan_values, {"replaces": replaces} if replaces else None, now)
    stored = []
    for values in full:
        values = {
            **values, "plan_id": plan.id, "state": "open", "owner": None, "task_id": None, "branch": None,
            "pr": None, "failed_tries": 0, "blocked_reason": None, "blocked_on": None,
            "created_at": now, "updated_at": now,
        }
        issue = WorkIssue(**values)
        session.add(issue)
        stored.append((issue, values))
    await session.flush()
    session.add_all(WorkIssueLink(issue_id=a, needs_id=b, waived=False) for a, b in links)
    for issue, values in stored:
        changes = {k: v for k, v in values.items() if k not in ("id", "plan_id")}
        waits_for = sorted(b for a, b in links if a == issue.id)
        _event(session, issue, "created", by, {**changes, "needs": waits_for}, None, now)
    await session.flush()
    log.info("work.proposed", id=plan.id, issues=len(full), actor=by)
    return plan


# ---- a person's decisions -------------------------------------------------------


async def approve(session: AsyncSession, plan_id: str, *, digest: str, by: str) -> WorkPlan:
    """Let the plan's issues start. `digest` is the one shown with the text the
    person read; it must match the text stored now."""
    plan = await _lock(session, plan_id)
    issues = [to_dict(i) for i in await plan_issues(session, plan_id)]
    links = [(link.issue_id, link.needs_id) for link in await plan_links(session, plan_id)]
    current = _digest(plan.title, plan.goal, issues, links)
    if current != digest:
        raise Refused("the plan's text is not the text that was read; read it again and approve that")
    await _move(
        session, plan, "approved", by, allowed={"proposed"}, detail={"digest": digest},
        state="approved", approved_by=by, approved_at=datetime.now(UTC),
    )
    return plan


async def _abandon(session: AsyncSession, plan: WorkPlan, by: str, reason: str) -> None:
    issues = await plan_issues(session, plan.id)
    if busy := [i for i in issues if i.state == "claimed"]:
        raise Refused(f"task {busy[0].task_id} is still working on {busy[0].title!r}; cancel it first")
    for issue in issues:
        if issue.state not in ENDED:
            await _drop(session, issue, by, reason, whole_plan=True)
    await _move(
        session, plan, "abandoned", by, allowed={"proposed", "approved"}, detail={"reason": reason},
        state="abandoned",
    )


async def abandon(session: AsyncSession, plan_id: str, *, by: str, reason: str) -> WorkPlan:
    """Give up on a plan: every issue not finished is dropped. Refused while a task is working on one."""
    plan = await _lock(session, plan_id)
    if plan.state not in ("proposed", "approved"):
        raise Refused(f"the plan is already {plan.state}")
    waiting = await _plans_waiting_on(session, [i.id for i in await plan_issues(session, plan_id)])
    await _lock_oldest_first(session, waiting)
    await _abandon(session, plan, by, reason)
    return plan


async def _drop(
    session: AsyncSession, issue: WorkIssue, by: str, reason: str, *, whole_plan: bool = False
) -> None:
    """The caller has the turn of this plan and of every plan that waits for the issue."""
    await _move(
        session, issue, "dropped", by, allowed={"open", "in_review", "blocked"}, detail={"reason": reason},
        state="dropped", blocked_reason=None, blocked_on=None,
    )
    # What waited for it is not free to start: a person says whether it still makes sense.
    result = await session.execute(
        select(WorkIssue)
        .join(WorkIssueLink, WorkIssueLink.issue_id == WorkIssue.id)
        .where(WorkIssueLink.needs_id == issue.id, WorkIssueLink.waived.is_(False))
        .order_by(WorkIssue.position)
    )
    for waiting in result.scalars().all():
        if whole_plan and waiting.plan_id == issue.plan_id:
            continue  # it is being dropped too
        waiting = await get_issue(session, waiting.id)
        if waiting.state == "open":
            await block(
                session, waiting.id, by=by,
                reason=f"it needs {issue.title!r}, which was dropped: {reason}",
            )


async def drop(session: AsyncSession, issue_id: str, *, by: str, reason: str) -> WorkIssue:
    """Decide not to do an issue. Issues that need it are blocked, not freed."""
    plan, issue = await _lock_issue(session, issue_id)
    if issue.state == "claimed":
        raise Refused(f"task {issue.task_id} is still working on it; cancel it first")
    # A plan can only need an issue that was there first, so any other plan here is newer than this one.
    await _lock_oldest_first(session, await _plans_waiting_on(session, [issue_id]))
    await _drop(session, issue, by, reason)
    await _settle_plan(session, plan, by)
    return issue


async def unblock(session: AsyncSession, issue_id: str, *, by: str, note: str) -> WorkIssue:
    """Let a blocked issue be tried again: its failed tries start from zero, and
    any dropped issue it needed no longer holds it."""
    _, issue = await _lock_issue(session, issue_id)
    dropped = [i.id for i in await waiting_on(session, issue_id) if i.state == "dropped"]
    if dropped and issue.state == "blocked":
        await session.execute(
            update(WorkIssueLink)
            .where(WorkIssueLink.issue_id == issue_id, WorkIssueLink.needs_id.in_(dropped))
            .values(waived=True)
        )
    await _move(
        session, issue, "unblocked", by, allowed={"blocked"}, detail={"note": note}, record={"waived": sorted(dropped)},
        state="open", failed_tries=0, blocked_reason=None, blocked_on=None,
    )
    return issue


async def resume(session: AsyncSession, plan_id: str, *, by: str) -> WorkPlan:
    """Let a paused plan's issues be claimed again."""
    plan = await _lock(session, plan_id)
    if plan.paused_reason is None:
        raise Refused("the plan is not paused")
    await _move(session, plan, "resumed", by, allowed={"approved"}, paused_reason=None, outage_streak=0)
    return plan


# ---- doing the work -------------------------------------------------------------


async def claim(session: AsyncSession, issue_id: str, *, task_id: str, owner: str, by: str) -> WorkIssue:
    """Give the issue to `task_id`. Call it in the transaction that writes the
    task's row, so neither can exist without the other. An issue `in_review` can
    be claimed again: that is a fix to work already done."""
    plan, issue = await _lock_issue(session, issue_id)
    if plan.state != "approved":
        raise Refused(f"the plan is {plan.state}; its issues start only once a person has approved it")
    if plan.paused_reason is not None:
        raise Refused(f"the plan is paused: {plan.paused_reason}")
    if issue.state == "claimed":
        raise Refused(f"task {issue.task_id} ({issue.owner}) already holds this issue")
    if issue.state == "blocked":
        raise Refused(f"the issue is blocked until {issue.blocked_on} unblocks it: {issue.blocked_reason}")
    if waiting := await waiting_on(session, issue_id):
        names = ", ".join(f"{i.title!r} ({i.state})" for i in waiting)
        raise Refused(f"the issue can't start until these are done: {names}")
    await _move(
        session, issue, "claimed", by, allowed={"open", "in_review"},
        state="claimed", owner=owner, task_id=task_id,
    )
    return issue


async def hand_over(session: AsyncSession, from_task: str | None, to_task: str) -> None:
    """Give the claim `from_task` holds, if any, to the task that continues it. Call
    it in the transaction that writes `to_task`'s row."""
    if from_task is None:
        return
    found = await session.execute(select(WorkIssue.id).where(WorkIssue.task_id == from_task))
    issue_id = found.scalar_one_or_none()
    if issue_id is None:
        return
    _, issue = await _lock_issue(session, issue_id)
    if issue.task_id != from_task:
        return
    await session.flush()
    await session.execute(
        update(Conversation).where(Conversation.task_id == to_task).values(work_issue_id=issue_id)
    )
    await _move(
        session, issue, "handed_over", "cabal", allowed={"claimed"}, detail={"from": from_task}, task_id=to_task
    )


async def release(session: AsyncSession, task_id: str, *, outcome: str, reason: str, by: str) -> WorkIssue | None:
    """End the claim `task_id` holds. None if it holds none, so calling this
    twice, or late, for the same task changes nothing."""
    if outcome not in OUTCOMES:
        raise ValueError(f"unknown outcome {outcome!r}")
    found = await session.execute(select(WorkIssue.id).where(WorkIssue.task_id == task_id))
    issue_id = found.scalar_one_or_none()
    if issue_id is None:
        return None
    plan, issue = await _lock_issue(session, issue_id)
    if issue.state != "claimed" or issue.task_id != task_id:
        return None  # it was released while this waited for its turn
    detail = {"task": task_id, "outcome": outcome, "reason": reason}
    values: dict[str, Any] = {"state": "in_review" if outcome == COMPLETED else "open", "task_id": None}
    if outcome == FAILED:
        values["failed_tries"] = tries = issue.failed_tries + 1
        if tries >= MAX_FAILED_TRIES:
            values |= {
                "state": "blocked", "blocked_on": OPERATOR,
                "blocked_reason": f"{tries} tries failed; the last one: {reason}",
            }
    await _move(session, issue, "released", by, allowed={"claimed"}, detail=detail, **values)

    if outcome == OUTAGE:
        streak = plan.outage_streak + 1
        if streak >= OUTAGE_LIMIT and plan.paused_reason is None:
            await _move(
                session, plan, "paused", by, allowed={"approved"}, detail=detail, outage_streak=streak,
                paused_reason=f"{streak} tasks in a row never reached a working agent; the last one: {reason}",
            )
        else:
            await _move(session, plan, "outage", by, allowed={"approved"}, detail=detail, outage_streak=streak)
    elif outcome in (COMPLETED, FAILED) and plan.outage_streak:
        await _move(session, plan, "outage_over", by, allowed={"approved"}, outage_streak=0)
    return issue


async def block(session: AsyncSession, issue_id: str, *, reason: str, by: str, on: str = OPERATOR) -> WorkIssue:
    """Stop an issue until `on` unblocks it."""
    _, issue = await _lock_issue(session, issue_id)
    if not reason.strip() or not on.strip():
        raise Refused("a blocked issue needs a reason and someone who can unblock it")
    await _move(
        session, issue, "blocked", by, allowed={"open", "in_review"},
        state="blocked", blocked_reason=reason, blocked_on=on,
    )
    return issue


async def record_pr(session: AsyncSession, issue_id: str, *, pr: int, branch: str | None, by: str) -> WorkIssue:
    """Note the pull request (in the issue's `repo`) and branch that hold its work."""
    _, issue = await _lock_issue(session, issue_id)
    if issue.repo is None:
        raise Refused("the issue names no repo, so it can't have a pull request")
    if isinstance(pr, bool) or not isinstance(pr, int) or pr < 1:
        raise Refused(f"pr must be a positive number, not {pr!r}")
    await _move(
        session, issue, "pr_recorded", by, allowed=ISSUE_STATES - ENDED,
        pr=pr, branch=branch if branch is not None else issue.branch,
    )
    return issue


async def close_merged(session: AsyncSession, issue_id: str, *, pr: int, merge_sha: str, by: str, base: str | None = None) -> WorkIssue:
    """The issue's pull request was merged into `base` as `merge_sha`: it is done, if
    that is what makes it done."""
    plan, issue = await _lock_issue(session, issue_id)
    if issue.done_kind != "pr_merged":
        raise Refused("this issue is done when its check passes, not when a pull request merges")
    if issue.pr != pr:
        raise Refused(f"the issue's pull request is {issue.pr}, not {pr}")
    if not _SHA.match(merge_sha):
        raise Refused("merge_sha must be the full 40-character commit id")
    await _close(session, plan, issue, by, {"pr": pr, "merge_sha": merge_sha, "base": base})
    return issue


async def record_check(
    session: AsyncSession, issue_id: str, *, command: str, exit_code: int, sha: str, output_sha256: str, by: str
) -> WorkIssue:
    """What the issue's check did at commit `sha`. Exit 0 makes the issue done;
    anything else is recorded and leaves it as it was."""
    plan, issue = await _lock_issue(session, issue_id)
    if issue.done_kind != "check":
        raise Refused("this issue is done when its pull request merges, not when a check passes")
    if command != issue.done_check:
        raise Refused("that is not the check the plan was approved with")
    if not _SHA.match(sha):
        raise Refused("sha must be the full 40-character commit id")
    detail = {"command": command, "exit_code": exit_code, "sha": sha, "output_sha256": output_sha256}
    if exit_code == 0:
        await _close(session, plan, issue, by, detail)
    else:
        await _move(session, issue, "check_failed", by, allowed={"open", "in_review", "blocked"}, detail=detail)
    return issue


async def _close(
    session: AsyncSession, plan: WorkPlan, issue: WorkIssue, by: str, evidence: Mapping[str, Any]
) -> None:
    if plan.state != "approved":
        raise Refused(f"the plan is {plan.state}")
    await _move(
        session, issue, "done", by, allowed={"open", "in_review", "blocked"}, detail=evidence,
        state="done", blocked_reason=None, blocked_on=None,
    )
    await _settle_plan(session, plan, by)


async def _settle_plan(session: AsyncSession, plan: WorkPlan, by: str) -> None:
    """End the plan once no issue is left: `done` if any was done, else `abandoned`."""
    states = {i.state for i in await plan_issues(session, plan.id)}
    if states <= ENDED:
        state = "done" if "done" in states else "abandoned"
        await _move(session, plan, state, by, allowed={"proposed", "approved"}, state=state)


# ---- rebuilding -----------------------------------------------------------------


@dataclass(frozen=True)
class Replayed:
    """The rows a plan's events say it has, as `to_dict` writes them."""

    plan: dict[str, Any]
    issues: dict[str, dict[str, Any]]
    links: list[dict[str, Any]]


def replay(events: Sequence[WorkEvent]) -> Replayed:
    """Rebuild one plan's rows from its events, oldest first."""
    if not events:
        raise NotFound("no events to rebuild from")
    plan: dict[str, Any] = {"id": events[0].plan_id}
    issues: dict[str, dict[str, Any]] = {}
    waived: dict[tuple[str, str], bool] = {}
    for item in events:
        changes = dict(item.changes)
        if item.issue_id is None:
            plan.update(changes)
            continue
        for other in changes.pop("needs", ()):
            waived[(item.issue_id, other)] = False
        for other in changes.pop("waived", ()):
            waived[(item.issue_id, other)] = True
        issues.setdefault(item.issue_id, {"id": item.issue_id, "plan_id": item.plan_id}).update(changes)
    links = [{"issue_id": a, "needs_id": b, "waived": w} for (a, b), w in sorted(waived.items())]
    return Replayed(plan=plan, issues=issues, links=links)
