"""The review engine: takes queued review runs through their seats (cabal issue 399).

A run (core/reviews.py) is one review of one pull-request head. Each tick, the
engine:

1. moves every running run one step on: a pending seat is started, a running
   seat whose task has ended is collected, one past `step_timeout_s` is failed;
2. claims queued runs while fewer than `max_running` are running, with the
   `queued -> running` conditional update, and starts their first seat.

Starting a seat: read the PR head, and stop the run with "head moved" if it is
no longer the run's sha. Run `prepare_command` for the seat's checkout, brief and
metadata, then dispatch detached to the seat as `dispatch_sub` with operator
scope, through the same dispatch-token policy as any caller.

Collecting a seat depends on its kind (`seat_kinds`):
- "prepass": the seat's reply must carry `## Verdict` with an "N wrong" count.
  Any WRONG stops the run. No verdict is a failure, never a pass.
- "github_review": the outcome is the review `review_logins[seat]` posted on the
  PR with `commit_id` equal to the run's sha. APPROVED passes, CHANGES_REQUESTED
  ends the run as `changes`; no such review is a failure. The seat's reply and
  exit code are not read.

A seat that fails (dispatch error, no verdict, timeout) is retried once, then
fails the run. A github_review seat's reviews are read once more before it
times out and before its retry dispatches (issue 500): a review she already
posted at the sha is her outcome, as if her task had ended. A GitHub read the step needs that fails with a 4xx (not 429) is
such a failure; an outage (5xx, 429, network) is waited out for at most
`step_timeout_s`, then is one too. A timed-out seat's task is aborted before
the retry. When a run ends, `cleanup_command` and `notify_command` run.

The watch loop (step 4) runs in the same tick, every `watch_poll_seconds`: in each
repo under `[review.repos]`, an open, non-draft PR carrying `label` (default
`ready-for-review`) gets a run at its head, and the label is removed.

Declared background work, in the shape cabal issue 260 asks for:
    what: one asyncio loop, every `review.poll_seconds`
    started by: the app lifespan, after the Scheduler, only if `review.enabled`
    reason: review a PR head without a session launching it
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from urllib.parse import quote

import httpx
import structlog
from sqlalchemy import func, select, update

from cabal.config.identity import ReviewConfig, ReviewRepoConfig
from cabal.core.a2a.inbound import inbound_metadata
from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.db import open_session
from cabal.core.models import Conversation, ReviewRun, ReviewStep
from cabal.core.reviews import InvalidRun, create_run, get_run

log = structlog.get_logger(__name__)

#: A conversation in one of these hasn't ended.
_LIVE_TASK = frozenset({"submitted", "working", "scheduled"})
_VERDICT = re.compile(r"^##\s*Verdict\b", re.MULTILINE)
_COUNT = re.compile(r"(\d+)\s+(wrong|risky)\b", re.IGNORECASE)
MAX_ATTEMPTS = 2


# ---- GitHub -------------------------------------------------------------------


@dataclass(frozen=True)
class Review:
    login: str
    state: str
    commit_id: str
    review_id: int
    submitted_at: str


@dataclass(frozen=True)
class OpenPull:
    number: int
    sha: str
    draft: bool
    labels: frozenset[str]
    # The head branch lives in another repo, or its repo is gone (issue 431).
    fork: bool = False


@dataclass(frozen=True)
class TimelineEvent:
    """One entry of a PR's issue timeline, as far as the label check needs it."""

    event: str  # labeled, committed, head_ref_force_pushed, ...
    # GitHub's created_at. A `committed` event has none, so it carries the commit's
    # committer date, which whoever made the commit sets (see label_trail).
    at: str
    actor: str = ""
    label: str = ""
    sha: str = ""


@dataclass(frozen=True)
class BaseChanges:
    """What the base branch gained since the PR's merge-base."""

    ref: str
    ahead: int  # commits on the base that the head lacks
    files: frozenset[str]
    complete: bool  # False when GitHub cut the file list short


@dataclass(frozen=True)
class CheckRun:
    name: str
    status: str  # queued, in_progress, completed
    conclusion: str | None  # success, failure, skipped, ... once completed


class GitHub(Protocol):
    async def head_sha(self, repo: str, pr: int) -> str: ...
    async def reviews(self, repo: str, pr: int) -> list[Review]: ...
    async def open_pulls(self, repo: str) -> list[OpenPull]: ...
    async def remove_label(self, repo: str, pr: int, label: str) -> None: ...
    async def timeline(self, repo: str, pr: int) -> list[TimelineEvent]: ...
    async def role(self, repo: str, login: str) -> str: ...
    async def comment(self, repo: str, pr: int, body: str) -> None: ...
    async def ci(self, repo: str, sha: str) -> tuple[list[CheckRun], list[tuple[str, str]]]: ...
    async def merge(self, repo: str, pr: int, sha: str, method: str) -> str: ...
    async def merged_as(self, repo: str, pr: int, sha: str) -> str | None: ...
    async def pr_files(self, repo: str, pr: int) -> tuple[frozenset[str], bool]: ...
    async def mergeable(self, repo: str, pr: int) -> bool | None: ...
    async def base_changes(self, repo: str, pr: int, sha: str) -> BaseChanges: ...


class GitHubREST:
    """The two reads the engine needs, over GitHub's REST API."""

    def __init__(self, api: str, token: str | None, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(
            base_url=api.rstrip("/"), headers=headers, timeout=30.0, transport=transport
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def head_sha(self, repo: str, pr: int) -> str:
        resp = await self._client.get(f"/repos/{repo}/pulls/{pr}")
        resp.raise_for_status()
        return str(resp.json()["head"]["sha"])

    async def open_pulls(self, repo: str) -> list[OpenPull]:
        out: list[OpenPull] = []
        page = 1
        while True:
            resp = await self._client.get(
                f"/repos/{repo}/pulls", params={"state": "open", "per_page": 100, "page": page}
            )
            resp.raise_for_status()
            batch = resp.json()
            out += [
                OpenPull(
                    number=int(p["number"]),
                    sha=str(p["head"]["sha"]),
                    draft=bool(p.get("draft")),
                    labels=frozenset(str(lb.get("name", "")) for lb in p.get("labels") or []),
                    fork=_is_fork(p),
                )
                for p in batch
            ]
            if len(batch) < 100:
                return out
            page += 1

    async def remove_label(self, repo: str, pr: int, label: str) -> None:
        resp = await self._client.delete(f"/repos/{repo}/issues/{pr}/labels/{quote(label, safe='')}")
        if resp.status_code != 404:  # already gone is fine
            resp.raise_for_status()

    async def timeline(self, repo: str, pr: int) -> list[TimelineEvent]:
        out: list[TimelineEvent] = []
        page = 1
        while True:
            resp = await self._client.get(
                f"/repos/{repo}/issues/{pr}/timeline", params={"per_page": 100, "page": page}
            )
            resp.raise_for_status()
            batch = resp.json()
            for e in batch:
                event = str(e.get("event") or "")
                at = e.get("created_at") or ((e.get("committer") or {}).get("date") if event == "committed" else "")
                out.append(TimelineEvent(
                    event=event,
                    at=str(at or ""),
                    actor=str((e.get("actor") or {}).get("login") or ""),
                    label=str((e.get("label") or {}).get("name") or ""),
                    sha=str(e.get("sha") or ""),
                ))
            if len(batch) < 100:
                return out
            page += 1

    async def role(self, repo: str, login: str) -> str:
        """`login`'s role on `repo` (admin, maintain, write, triage, read), or "none"."""
        resp = await self._client.get(f"/repos/{repo}/collaborators/{quote(login, safe='')}/permission")
        if resp.status_code == 404:  # not a collaborator
            return "none"
        resp.raise_for_status()
        body = resp.json()
        role = str(body.get("role_name") or "")
        # A custom role's name means nothing here; its base permission does.
        return role if role in ROLE_RANK else str(body.get("permission") or "none")

    async def comment(self, repo: str, pr: int, body: str) -> None:
        resp = await self._client.post(f"/repos/{repo}/issues/{pr}/comments", json={"body": body})
        resp.raise_for_status()

    async def ci(self, repo: str, sha: str) -> tuple[list[CheckRun], list[tuple[str, str]]]:
        """The check runs at `sha`, and the commit statuses as (context, state)."""
        runs: list[CheckRun] = []
        page = 1
        while True:
            resp = await self._client.get(
                f"/repos/{repo}/commits/{sha}/check-runs", params={"per_page": 100, "page": page}
            )
            resp.raise_for_status()
            batch = resp.json().get("check_runs") or []
            runs += [
                CheckRun(name=str(c.get("name", "")), status=str(c.get("status", "")), conclusion=c.get("conclusion"))
                for c in batch
            ]
            if len(batch) < 100:
                break
            page += 1
        resp = await self._client.get(f"/repos/{repo}/commits/{sha}/status", params={"per_page": 100})
        resp.raise_for_status()
        statuses = [(str(x.get("context", "")), str(x.get("state", ""))) for x in resp.json().get("statuses") or []]
        return runs, statuses

    async def merge(self, repo: str, pr: int, sha: str, method: str) -> str:
        """Merge the PR only if its head is still `sha`. The merge commit's sha."""
        resp = await self._client.put(f"/repos/{repo}/pulls/{pr}/merge", json={"sha": sha, "merge_method": method})
        resp.raise_for_status()
        return str(resp.json().get("sha", ""))

    async def merged_as(self, repo: str, pr: int, sha: str) -> str | None:
        """The merge commit, if the PR is merged with `sha` as its head; else None."""
        resp = await self._client.get(f"/repos/{repo}/pulls/{pr}")
        resp.raise_for_status()
        body = resp.json()
        if body.get("merged") and (body.get("head") or {}).get("sha") == sha:
            return str(body.get("merge_commit_sha") or "")
        return None

    async def pr_files(self, repo: str, pr: int) -> tuple[frozenset[str], bool]:
        """The paths the PR changes, a rename's old path included, and whether
        that is all of them: GitHub lists at most PR_FILE_CAP files."""
        out: set[str] = set()
        listed = 0
        page = 1
        while True:
            resp = await self._client.get(f"/repos/{repo}/pulls/{pr}/files", params={"per_page": 100, "page": page})
            resp.raise_for_status()
            batch = resp.json()
            out |= _paths(batch)
            listed += len(batch)
            if len(batch) < 100 or listed >= PR_FILE_CAP:
                return frozenset(out), listed < PR_FILE_CAP
            page += 1

    async def mergeable(self, repo: str, pr: int) -> bool | None:
        """False if the PR conflicts with its base. None while GitHub is still
        working it out, which it does the first time anyone asks."""
        resp = await self._client.get(f"/repos/{repo}/pulls/{pr}")
        resp.raise_for_status()
        value = resp.json().get("mergeable")
        return None if value is None else bool(value)

    async def base_changes(self, repo: str, pr: int, sha: str) -> BaseChanges:
        """The base branch's commits and files since its merge-base with `sha`."""
        resp = await self._client.get(f"/repos/{repo}/pulls/{pr}")
        resp.raise_for_status()
        ref = str(resp.json()["base"]["ref"])
        resp = await self._client.get(f"/repos/{repo}/compare/{sha}...{quote(ref, safe='/')}")
        resp.raise_for_status()
        body = resp.json()
        files = body.get("files") or []
        return BaseChanges(
            ref=ref,
            ahead=int(body.get("ahead_by") or 0),
            files=frozenset(_paths(files)),
            complete=len(files) < COMPARE_FILE_CAP,
        )

    async def reviews(self, repo: str, pr: int) -> list[Review]:
        out: list[Review] = []
        page = 1
        while True:
            resp = await self._client.get(
                f"/repos/{repo}/pulls/{pr}/reviews", params={"per_page": 100, "page": page}
            )
            resp.raise_for_status()
            batch = resp.json()
            out += [
                Review(
                    login=(r.get("user") or {}).get("login", ""),
                    state=r.get("state", ""),
                    commit_id=r.get("commit_id") or "",
                    review_id=int(r["id"]),
                    submitted_at=r.get("submitted_at") or "",
                )
                for r in batch
            ]
            if len(batch) < 100:
                return out
            page += 1


# GitHub's compare endpoint lists at most this many files, and a PR's files
# endpoint at most PR_FILE_CAP.
COMPARE_FILE_CAP = 300
PR_FILE_CAP = 3000


def _paths(files: list[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for f in files:
        out.add(str(f.get("filename", "")))
        if f.get("previous_filename"):
            out.add(str(f["previous_filename"]))
    out.discard("")
    return out


def base_overlap(changes: BaseChanges, pr_files: frozenset[str], pr_complete: bool = True) -> str | None:
    """Why the base has moved under the PR, or None if it hasn't in a way that matters.

    The approval covers the PR's files as they stood at its merge-base. A base
    commit since then that touches one of them makes a tree nobody reviewed.
    Path overlap only: a base change to another file the PR depends on passes."""
    if changes.ahead == 0:
        return None
    if not changes.complete:
        return (
            f"{changes.ref} has {changes.ahead} commits since the merge-base and GitHub lists only "
            f"{COMPARE_FILE_CAP} of their files, so overlap with the PR can't be ruled out; update the branch"
        )
    hit = sorted(changes.files & pr_files)
    if not hit and not pr_complete:
        return (
            f"{changes.ref} has {changes.ahead} commits since the merge-base and GitHub lists only "
            f"{PR_FILE_CAP} of the PR's files, so overlap can't be ruled out; update the branch"
        )
    if not hit:
        return None
    shown = ", ".join(hit[:5]) + (f" and {len(hit) - 5} more" if len(hit) > 5 else "")
    return f"{changes.ref} moved since the merge-base ({changes.ahead} commits) and touches {shown}; update the branch"


def _is_fork(p: dict[str, Any]) -> bool:
    head = ((p.get("head") or {}).get("repo") or {}).get("full_name")
    base = ((p.get("base") or {}).get("repo") or {}).get("full_name")
    return head is None or head != base


ROLE_RANK = {"none": 0, "read": 1, "triage": 2, "write": 3, "maintain": 4, "admin": 5}


def _when(at: str) -> datetime | None:
    try:
        return datetime.fromisoformat(at)
    except ValueError:
        return None


def label_trail(events: list[TimelineEvent], label: str, sha: str) -> tuple[str | None, str | None]:
    """(who put `label` on last, why the head `sha` can't be reviewed under it or None).

    The label vouches for the head it was put on. A head committed after the label,
    or a force-push after it, is refused rather than reviewed under the labeller's
    name (issue 431). The commit side reads the committer date, which the committer
    sets: it catches the usual case, a fix made after the label, but not a backdated
    commit, nor a commit made before the label and pushed after it. Either needs push
    access to the branch, which for a fork PR is the fork's author; so forks are
    refused unless the repo opts in."""
    labeled = [e for e in events if e.event == "labeled" and e.label == label]
    if not labeled:
        return None, f"no `labeled` event for {label} in the PR's timeline"
    last = labeled[-1]
    actor = last.actor or None
    at = _when(last.at)
    if actor is None or at is None:
        return actor, "the label's event has no actor or time"
    head = [e for e in events if e.event == "committed" and e.sha == sha]
    if not head:
        return actor, f"the head {sha[:12]} isn't in the PR's timeline"
    committed = _when(head[-1].at)
    if committed is None or committed > at:
        return actor, f"the head {sha[:12]} was committed after the label; relabel to review it"
    for e in events:
        pushed = _when(e.at) if e.event == "head_ref_force_pushed" else None
        if pushed is not None and pushed > at:
            return actor, "the branch was force-pushed after the label; relabel to review its head"
    return actor, None


# ---- outcome parsing ------------------------------------------------------------


def parse_prepass(text: str) -> dict[str, int] | None:
    """The counts from a pre-pass reply's `## Verdict` section, or None if it has
    none. A verdict with no "N wrong" count reads as malformed (None): a missing
    count must never pass as zero."""
    match = _VERDICT.search(text)
    if match is None:
        return None
    section = text[match.end():]
    nxt = re.search(r"^##\s", section, re.MULTILINE)
    if nxt is not None:
        section = section[: nxt.start()]
    counts = {kind.lower(): int(n) for n, kind in _COUNT.findall(section)}
    if "wrong" not in counts:
        return None
    return {"wrong": counts["wrong"], "risky": counts.get("risky", 0)}


_CI_OK = frozenset({"success", "neutral", "skipped"})


def ci_state(runs: Sequence[CheckRun], statuses: Sequence[tuple[str, str]]) -> tuple[str, str]:
    """("success" | "pending" | "failure", the names behind it). Nothing reported
    yet is pending, never success: CI may not have registered the sha."""
    if not runs and not statuses:
        return "pending", "no checks yet"
    failed = [r.name for r in runs if r.status == "completed" and r.conclusion not in _CI_OK]
    failed += [ctx for ctx, state in statuses if state in ("failure", "error")]
    if failed:
        return "failure", ", ".join(failed)
    waiting = [r.name for r in runs if r.status != "completed"]
    waiting += [ctx for ctx, state in statuses if state == "pending"]
    if waiting:
        return "pending", ", ".join(waiting)
    return "success", ""


def review_at(reviews: Sequence[Review], login: str, sha: str) -> Review | None:
    """The latest verdict `login` left at `sha` (APPROVED or CHANGES_REQUESTED)."""
    mine = [
        r for r in reviews
        if r.login == login and r.commit_id == sha and r.state in ("APPROVED", "CHANGES_REQUESTED")
    ]
    return max(mine, key=lambda r: (r.submitted_at, r.review_id)) if mine else None


def approval_blocked(reviews: Sequence[Review], approvers: Sequence[str], sha: str) -> str | None:
    """Why the run's approval no longer stands at `sha`, or None if it does: an
    approver has no verdict left there (a dismissed review drops out), or anyone's
    latest verdict there, an approver's included, is CHANGES_REQUESTED."""
    if not approvers:
        return "no approving review in the run"
    for login in approvers:
        if review_at(reviews, login, sha) is None:  # dismissed, so it dropped out
            return f"{login or '?'}'s approval at {sha[:12]} no longer stands"
    against = sorted(
        {r.login for r in reviews if (found := review_at(reviews, r.login, sha)) and found.state == "CHANGES_REQUESTED"}
    )
    if against:
        return f"changes requested at {sha[:12]} by {', '.join(against)}"
    return None


def prior_rounds(reviews: Sequence[Review], login: str, sha: str) -> tuple[int, dict[str, Any] | None]:
    """(round, previous verdict) for a review at `sha`: 1 + the heads `login`
    gave a verdict on before, and the latest of those."""
    earlier = [
        r for r in reviews
        if r.login == login and r.commit_id != sha and r.state in ("APPROVED", "CHANGES_REQUESTED")
    ]
    if not earlier:
        return 1, None
    last = max(earlier, key=lambda r: (r.submitted_at, r.review_id))
    heads = {r.commit_id for r in earlier}
    return 1 + len(heads), {"state": last.state, "sha": last.commit_id, "review_id": last.review_id}


def _reply_text(row: Conversation) -> str:
    result = row.result_json or {}
    message = (result.get("status") or {}).get("message") or {}
    parts = message.get("parts") or []
    return "\n".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))


def _aware(when: datetime | None) -> datetime | None:
    if when is None:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


# ---- commands -------------------------------------------------------------------


async def run_command(argv: list[str], *, stdin: bytes | None = None, limit_s: float = 900.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), timeout=limit_s)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", f"timed out after {limit_s:.0f}s"
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


def _fill(argv: list[str], **values: Any) -> list[str]:
    """Replace each `{name}` in `argv` with its value. Not str.format: any other
    brace in an argument (a JSON snippet, a python -c body) stays as it is."""
    out = []
    for arg in argv:
        for name, value in values.items():
            arg = arg.replace("{" + name + "}", str(value))
        out.append(arg)
    return out


# ---- the engine -------------------------------------------------------------------


class StepError(Exception):
    """A seat couldn't be started or read; retried once, then fails the run."""


class ReviewEngine:
    def __init__(
        self,
        *,
        app_state: Any,
        config: ReviewConfig,
        github: GitHub,
        commands: Any = run_command,
    ) -> None:
        self._state = app_state
        self._cfg = config
        self._gh = github
        self._run_command = commands
        self._task: asyncio.Task[None] | None = None
        self._stop = asyncio.Event()
        self._last_watch: datetime | None = None

    # -- lifecycle

    async def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(self._run(), name="cabal-review-engine")

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop.set()
        await self._task
        self._task = None

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # noqa: BLE001 -- one bad tick must not end the loop
                log.warning("review.tick_failed", error=repr(exc))
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._cfg.poll_seconds)
            except TimeoutError:
                pass

    # -- one tick

    async def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        if self._cfg.repos and (
            self._last_watch is None
            or (now - self._last_watch).total_seconds() >= self._cfg.watch_poll_seconds
        ):
            self._last_watch = now
            await self.watch()
        for run_id in await self._run_ids("running"):
            await self._advance(run_id, now)
        for run_id in await self._run_ids("merging"):
            await self._gate(run_id, now)
        while await self._count("running") < self._cfg.max_running:
            claimed = await self._claim_next()
            if claimed is None:
                break
            await self._advance(claimed, now)

    # -- the watch loop (step 4)

    async def watch(self) -> int:
        """Queue a run for each open, non-draft PR carrying the label in a watched
        repo, at its head, then take the label off. Returns how many runs it
        created. A head that already has a run gets none (a head is reviewed once),
        and its label still comes off: the label asks for a review of the head it
        was put on, and that one exists."""
        label = self._cfg.label
        created = 0
        for repo, repo_cfg in self._cfg.repos.items():
            try:
                pulls = await self._gh.open_pulls(repo)
            except Exception as exc:  # noqa: BLE001 -- one repo failing must not stop the rest
                log.warning("review.watch_unreadable", repo=repo, error=repr(exc))
                continue
            for pull in pulls:
                if label not in pull.labels or pull.draft:
                    continue
                try:
                    actor, refusal = await self._vet(repo, repo_cfg, pull)
                except Exception as exc:  # noqa: BLE001 -- the label stays; the next poll tries again
                    log.warning("review.watch_vet_unreadable", repo=repo, pr=pull.number, error=repr(exc))
                    continue
                if refusal is not None:
                    await self._refuse_label(repo, pull, refusal)
                    continue
                seats = list(repo_cfg.seats or self._cfg.seats_default)
                try:
                    async with open_session(self._state.sessionmaker) as session:
                        run, new = await create_run(
                            session, repo=repo, pr=pull.number, sha=pull.sha, seats=seats,
                            requested_by=f"label:{actor}", trigger="label",
                        )
                        run_id, state = run.id, run.state
                except InvalidRun as exc:
                    log.warning("review.watch_refused", repo=repo, pr=pull.number, error=str(exc))
                    continue
                created += int(new)
                log.info(
                    "review.watch_queued" if new else "review.watch_known",
                    repo=repo, pr=pull.number, sha=pull.sha, run_id=run_id, state=state,
                )
                try:
                    await self._gh.remove_label(repo, pull.number, label)
                except Exception as exc:  # noqa: BLE001 -- the run exists; a stuck label only repeats "known"
                    log.warning("review.label_not_removed", repo=repo, pr=pull.number, error=repr(exc))
        return created

    async def _vet(self, repo: str, repo_cfg: ReviewRepoConfig, pull: OpenPull) -> tuple[str | None, str | None]:
        """(who labelled the PR, why it must not be reviewed or None), issue 431."""
        if pull.fork and not repo_cfg.allow_forks:
            return None, "the PR comes from a fork, and this repo doesn't allow fork PRs (allow_forks)"
        actor, refusal = label_trail(await self._gh.timeline(repo, pull.number), self._cfg.label, pull.sha)
        if refusal is not None or actor is None:
            return actor, refusal or "no labeller found"
        # A label can start whatever the run can reach: with the merge gate on, a merge.
        need = self._cfg.label_min_role
        if repo_cfg.merge and ROLE_RANK[need] < ROLE_RANK["write"]:
            need = "write"
        role = await self._gh.role(repo, actor)
        if ROLE_RANK.get(role, 0) < ROLE_RANK[need]:
            why = f"{actor} has {role} access, and a label here needs {need}"
            if ROLE_RANK.get(role, 0) < ROLE_RANK["triage"]:
                # Putting a label on takes triage, so this reading is suspect: a
                # token with only read on the repo sees every role as none.
                why += " (adding a label takes triage, so the watcher's token may be unable to read roles: its account needs write on the repo)"
            return actor, why
        # A PR that conflicts with its base can't merge; don't spend a review on it.
        if await self._gh.mergeable(repo, pull.number) is False:
            return actor, "the PR conflicts with its base branch; resolve the conflict, then label it again"
        return actor, None

    async def _refuse_label(self, repo: str, pull: OpenPull, reason: str) -> None:
        """Take the label off and say why on the PR, so whoever put it on doesn't
        wait for a review that isn't coming. A label that won't come off is left
        for the next poll, without a comment, so a refusal is said once."""
        label = self._cfg.label
        log.warning("review.watch_refused", repo=repo, pr=pull.number, sha=pull.sha, reason=reason)
        try:
            await self._gh.remove_label(repo, pull.number, label)
        except Exception as exc:  # noqa: BLE001
            log.warning("review.label_not_removed", repo=repo, pr=pull.number, error=repr(exc))
            return
        body = f"cabal didn't queue a review of {pull.sha[:12]}: {reason}. It removed the `{label}` label."
        try:
            await self._gh.comment(repo, pull.number, body)
        except Exception as exc:  # noqa: BLE001 -- the log line above still has it
            log.warning("review.refusal_not_posted", repo=repo, pr=pull.number, error=repr(exc))

    async def _run_ids(self, state: str) -> list[str]:
        async with open_session(self._state.sessionmaker) as session:
            rows = await session.execute(
                select(ReviewRun.id).where(ReviewRun.state == state).order_by(ReviewRun.created_at)
            )
            return list(rows.scalars())

    async def _count(self, state: str) -> int:
        async with open_session(self._state.sessionmaker) as session:
            return int(
                (
                    await session.execute(
                        select(func.count()).select_from(ReviewRun).where(ReviewRun.state == state)
                    )
                ).scalar_one()
            )

    async def _claim_next(self) -> str | None:
        """The oldest queued run, moved to `running` by this call, or None."""
        async with open_session(self._state.sessionmaker) as session:
            candidates = (
                await session.execute(
                    select(ReviewRun.id, ReviewRun.version)
                    .where(ReviewRun.state == "queued")
                    .order_by(ReviewRun.created_at, ReviewRun.id)
                    .limit(8)
                )
            ).all()
            for run_id, version in candidates:
                claimed = await session.execute(
                    update(ReviewRun)
                    .where(ReviewRun.id == run_id, ReviewRun.version == version, ReviewRun.state == "queued")
                    .values(state="running", version=version + 1, updated_at=datetime.now(UTC))
                )
                if claimed.rowcount == 1:  # type: ignore[attr-defined]
                    log.info("review.claimed", run_id=run_id)
                    return str(run_id)
        return None

    async def _advance(self, run_id: str, now: datetime) -> None:
        async with open_session(self._state.sessionmaker) as session:
            run = await get_run(session, run_id)
            if run is None or run.state != "running":
                return
            step = next((s for s in run.steps if s.state in ("pending", "running")), None)
            snapshot = _Snapshot.of(run, step)
        if snapshot.step is None:
            await self._finish(snapshot, "approved", None)
            return
        if snapshot.step.state == "pending":
            await self._start_step(snapshot, now)
        else:
            await self._check_step(snapshot, now)

    # -- starting a seat

    async def _start_step(self, snap: _Snapshot, now: datetime) -> None:
        step = snap.step
        assert step is not None
        if self._state.dispatch_router.running.draining:
            return  # new work waits out a drain (issue 405), like a scheduled task
        try:
            head = await self._gh.head_sha(snap.repo, snap.pr)
        except Exception as exc:  # noqa: BLE001 -- sorted by _github_unreadable
            await self._github_unreadable(snap, exc, now, "head")
            return
        if head != snap.sha:
            await self._end_step(snap, "stopped", {"head": head})
            await self._finish(snap, "stopped", f"head moved to {head[:12]}")
            return
        if step.attempts > 0:
            # A retry: an earlier attempt that ran slow may have posted her review
            # since it was given up on (issue 500). Take it rather than start a
            # second full review of the same sha.
            late = await self._posted_review(snap)
            if late is not None:
                await self._collect_review(snap, late, read_after="retry")
                return
        notes = ""
        if self._kind(step.seat) == "github_review":
            notes = await self._round_notes(snap, step.seat)
        prepass = await self._prepass_text(snap) if self._kind(step.seat) == "github_review" else ""
        try:
            prepared = await self._prepare(snap, step.seat, notes, prepass)
            task_id = await self._dispatch(step.seat, prepared["brief"], prepared.get("metadata") or {})
        except StepError as exc:
            await self._step_failed(snap, str(exc), workspace=None)
            return
        workspace = prepared.get("workspace")
        # Only a step still pending becomes running. A cancel, or any end of the
        # run, that landed while prepare_command ran has already marked it
        # skipped (cancel_run and _finish both do), and must not be overwritten.
        async with open_session(self._state.sessionmaker) as session:
            started = await session.execute(
                update(ReviewStep)
                .where(
                    ReviewStep.run_id == snap.run_id,
                    ReviewStep.idx == step.idx,
                    ReviewStep.state == "pending",
                )
                .values(
                    state="running",
                    sha=head,
                    task_id=task_id,
                    workspace=workspace,
                    started_at=datetime.now(UTC),
                    outcome=_without_since({**(step.outcome or {}), "attempts": step.attempts + 1}),
                )
            )
        if started.rowcount != 1:  # type: ignore[attr-defined]
            self.abort_task(task_id, "review run ended while the seat was being prepared")
            await self._cleanup(workspace)
            log.info("review.seat_dropped", run_id=snap.run_id, seat=step.seat, task_id=task_id)
            return
        log.info("review.seat_started", run_id=snap.run_id, seat=step.seat, task_id=task_id)

    async def _round_notes(self, snap: _Snapshot, seat: str) -> str:
        login = self._cfg.review_logins.get(seat)
        if not login:
            return ""
        try:
            reviews = await self._gh.reviews(snap.repo, snap.pr)
        except Exception as exc:  # noqa: BLE001 -- notes are a courtesy, not a gate
            log.warning("review.reviews_unreadable", run_id=snap.run_id, error=repr(exc))
            return ""
        round_, prev = prior_rounds(reviews, login, snap.sha)
        async with open_session(self._state.sessionmaker) as session:
            await session.execute(
                update(ReviewRun).where(ReviewRun.id == snap.run_id).values(round=round_, prev_verdict=prev)
            )
        if prev is None:
            return ""
        return (
            f"This is round {round_}. Your round {round_ - 1} verdict was {prev['state']} at "
            f"{prev['sha'][:12]}; check that each item you raised then was addressed."
        )

    async def _prepass_text(self, snap: _Snapshot) -> str:
        """The reply of the latest earlier pre-pass seat that passed, for the next
        seat's brief (Prudence reads Temperance's report). Empty if there was none."""
        for seat, task_id in reversed(snap.passed):
            if self._kind(seat) != "prepass":
                continue
            async with open_session(self._state.sessionmaker) as session:
                row = await session.get(Conversation, task_id)
            return _reply_text(row) if row is not None else ""
        return ""

    async def _prepare(self, snap: _Snapshot, seat: str, notes: str, prepass: str = "") -> dict[str, Any]:
        if not self._cfg.prepare_command:
            raise StepError("review.prepare_command is not set")
        files: dict[str, str] = {}
        for name, text in (("notes", notes), ("prepass", prepass)):
            if text:
                with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
                    fh.write(text)
                files[name] = fh.name
        try:
            argv = _fill(
                self._cfg.prepare_command, seat=seat, repo=snap.repo, pr=snap.pr, sha=snap.sha,
                notes=files.get("notes", ""), prepass=files.get("prepass", ""),
            )
            rc, out, err = await self._run_command(argv)
        finally:
            for path in files.values():
                os.unlink(path)
        if rc != 0:
            raise StepError(f"prepare exited {rc}: {err.strip()[-300:]}")
        lines = [ln for ln in out.splitlines() if ln.strip()]
        try:
            prepared = json.loads(lines[-1]) if lines else None
        except json.JSONDecodeError:
            prepared = None
        if not isinstance(prepared, dict) or not isinstance(prepared.get("brief"), str):
            raise StepError("prepare printed no JSON object with a brief on its last line")
        return prepared

    async def _dispatch(self, seat: str, brief: str, metadata: dict[str, Any]) -> str:
        from cabal.core.broker.router import DispatchError, DrainingError
        from cabal.core.routes._dispatch_auth import DispatchRefusal, review_dispatch_token

        token, claims = await review_dispatch_token(self._state, seat, self._cfg.dispatch_sub)
        if isinstance(token, DispatchRefusal):
            raise StepError(f"dispatch refused: {token.message}")
        detached = self._state.detached
        if not detached.try_reserve():
            raise StepError("too many tasks are running detached")
        message = Message(role="user", parts=[TextPart(text=brief)])
        task = Task(
            **{
                "id": str(uuid.uuid4()),
                "contextId": str(uuid.uuid4()),
                "status": TaskStatus(state="submitted", message=message),
                "metadata": inbound_metadata(metadata),
            }
        )
        try:
            started, run = await self._state.dispatch_router.start_detached(
                target_agent=seat, target_generation=None, task=task, caller_jwt=token, caller_claims=claims,
            )
        except (DrainingError, DispatchError) as exc:
            detached.release()
            raise StepError(f"dispatch failed: {exc}") from exc
        except BaseException:
            detached.release()
            raise
        detached.spawn(started.id, run)
        return str(started.id)

    # -- collecting a seat

    async def _check_step(self, snap: _Snapshot, now: datetime) -> None:
        step = snap.step
        assert step is not None
        async with open_session(self._state.sessionmaker) as session:
            row = await session.get(Conversation, step.task_id) if step.task_id else None
        if row is not None and row.state in _LIVE_TASK:
            started = _aware(step.started_at)
            if started is not None and (now - started).total_seconds() > self._cfg.step_timeout_s:
                # A github_review seat may have posted her review and still be
                # winding down (issue 500): her review is the outcome, not the
                # task's end. Read it once before giving up on her.
                late = await self._posted_review(snap)
                # Stop the seat either way, so a retry doesn't run beside it (two
                # reviews posted on one PR).
                self.abort_task(step.task_id, "review posted" if late else "review step timed out")
                if late is not None:
                    await self._collect_review(snap, late, read_after="timeout")
                    return
                await self._step_failed(snap, f"no outcome within {self._cfg.step_timeout_s:.0f}s", step.workspace)
            return
        kind = self._kind(step.seat)
        if kind == "prepass":
            counts = parse_prepass(_reply_text(row)) if row is not None and row.state == "completed" else None
            if counts is None:
                why = "no verdict" if row is None or row.state == "completed" else f"task {row.state}"
                await self._step_failed(snap, why, step.workspace)
                return
            if counts["wrong"] > 0:
                await self._end_step(snap, "stopped", counts)
                await self._finish(snap, "stopped", f"{step.seat} found {counts['wrong']} wrong")
                return
            await self._end_step(snap, "passed", counts)
            await self._advance_after(snap)
            return
        login = self._cfg.review_logins.get(step.seat, "")
        try:
            reviews = await self._gh.reviews(snap.repo, snap.pr)
        except Exception as exc:  # noqa: BLE001 -- sorted by _github_unreadable
            await self._github_unreadable(snap, exc, now, "reviews")
            return
        found = review_at(reviews, login, snap.sha) if login else None
        if found is None:
            await self._step_failed(snap, f"no review by {login or '?'} at {snap.sha[:12]}", step.workspace)
            return
        await self._collect_review(snap, found)

    async def _collect_review(self, snap: _Snapshot, found: Review, read_after: str | None = None) -> None:
        """A github_review seat's review at the run's sha is her outcome:
        APPROVED passes, CHANGES_REQUESTED ends the run as `changes`.
        `read_after` records a review taken on the timeout or retry path
        (issue 500) rather than after her task ended."""
        outcome: dict[str, Any] = {"verdict": found.state, "review_id": found.review_id}
        if read_after is not None:
            outcome["read_after"] = read_after
        await self._end_step(snap, "passed", outcome)
        if found.state == "CHANGES_REQUESTED":
            await self._finish(snap, "changes", None)
            return
        await self._advance_after(snap)

    async def _posted_review(self, snap: _Snapshot) -> Review | None:
        """The review a github_review seat has already posted at the run's sha,
        read once on the timeout and retry paths (issue 500). None for any other
        seat kind, a seat with no login, no such review, or a read that failed:
        this read only spares a retry, so a GitHub error leaves the step to
        today's timeout and retry handling instead of holding it."""
        step = snap.step
        assert step is not None
        if self._kind(step.seat) != "github_review":
            return None
        login = self._cfg.review_logins.get(step.seat)
        if not login:
            return None
        try:
            reviews = await self._gh.reviews(snap.repo, snap.pr)
        except Exception as exc:  # noqa: BLE001 -- a courtesy read, never a gate
            log.warning("review.reviews_unreadable", run_id=snap.run_id, error=repr(exc))
            return None
        found = review_at(reviews, login, snap.sha)
        if found is not None:
            log.info("review.late_review", run_id=snap.run_id, seat=step.seat, review_id=found.review_id)
        return found

    async def _advance_after(self, snap: _Snapshot) -> None:
        assert snap.step is not None
        if snap.step.idx == snap.last_idx:
            await self._finish(snap, "approved", None)

    # -- writes

    async def _end_step(self, snap: _Snapshot, state: str, outcome: dict[str, Any] | None) -> None:
        step = snap.step
        assert step is not None
        async with open_session(self._state.sessionmaker) as session:
            await session.execute(
                update(ReviewStep)
                .where(ReviewStep.run_id == snap.run_id, ReviewStep.idx == step.idx)
                .values(
                    state=state,
                    outcome=_without_since({**(step.outcome or {}), **(outcome or {})}),
                    finished_at=datetime.now(UTC),
                )
            )
        await self._cleanup(step.workspace)
        log.info("review.seat_ended", run_id=snap.run_id, seat=step.seat, state=state, outcome=outcome)

    async def _step_failed(self, snap: _Snapshot, why: str, workspace: str | None) -> None:
        """Retry the seat once (back to pending), then fail the run."""
        step = snap.step
        assert step is not None
        attempts = step.attempts + (0 if step.state == "running" else 1)
        await self._cleanup(workspace)
        if attempts < MAX_ATTEMPTS:
            async with open_session(self._state.sessionmaker) as session:
                await session.execute(
                    update(ReviewStep)
                    .where(ReviewStep.run_id == snap.run_id, ReviewStep.idx == step.idx)
                    .values(
                        state="pending", task_id=None, workspace=None, started_at=None,
                        outcome=_without_since({**(step.outcome or {}), "attempts": attempts, "last_error": why}),
                    )
                )
            log.warning("review.seat_retry", run_id=snap.run_id, seat=step.seat, reason=why)
            return
        async with open_session(self._state.sessionmaker) as session:
            await session.execute(
                update(ReviewStep)
                .where(ReviewStep.run_id == snap.run_id, ReviewStep.idx == step.idx)
                .values(
                    state="failed", finished_at=datetime.now(UTC),
                    outcome=_without_since({**(step.outcome or {}), "attempts": attempts, "last_error": why}),
                )
            )
        await self._finish(snap, "failed", f"{step.seat}: {why}")

    async def _finish(self, snap: _Snapshot, state: str, reason: str | None) -> None:
        """End the run, if nobody moved it since this tick read it (a cancel wins).
        An approved run goes to the merge gate instead, when its repo merges."""
        if state == "approved" and await self._merge_wanted(snap.run_id, snap.repo):
            state = "merging"
        async with open_session(self._state.sessionmaker) as session:
            done = await session.execute(
                update(ReviewRun)
                .where(ReviewRun.id == snap.run_id, ReviewRun.state == "running")
                .values(state=state, reason=reason, version=ReviewRun.version + 1, updated_at=datetime.now(UTC))
            )
            if done.rowcount != 1:  # type: ignore[attr-defined]
                return
            await session.execute(
                update(ReviewStep)
                .where(ReviewStep.run_id == snap.run_id, ReviewStep.state == "pending")
                .values(state="skipped")
            )
        log.info("review.ended", run_id=snap.run_id, repo=snap.repo, pr=snap.pr, sha=snap.sha, state=state, reason=reason)
        await self._notify(snap.run_id)

    # -- the merge gate (step 5)

    async def _merge_wanted(self, run_id: str, repo: str) -> bool:
        """The repo merges, and a review in this run APPROVED. A run of pre-pass
        seats alone is never merged."""
        repo_cfg = self._cfg.repos.get(repo)
        if repo_cfg is None or not repo_cfg.merge:
            return False
        async with open_session(self._state.sessionmaker) as session:
            run = await get_run(session, run_id)
            steps = list(run.steps) if run is not None else []
        return any(
            s.state == "passed" and (s.outcome or {}).get("verdict") == "APPROVED" for s in steps
        )

    async def _gate(self, run_id: str, now: datetime) -> None:
        """Merge a `merging` run once CI is green at its sha and the approval it
        entered the gate with still stands, pinned to that sha."""
        async with open_session(self._state.sessionmaker) as session:
            run = await get_run(session, run_id)
            if run is None or run.state != "merging":
                return
            repo, pr, sha, since = run.repo, run.pr, run.sha, _aware(run.updated_at)
            approvers = [
                self._cfg.review_logins.get(s.seat, "")
                for s in run.steps
                if s.state == "passed" and (s.outcome or {}).get("verdict") == "APPROVED"
            ]
        repo_cfg = self._cfg.repos.get(repo)
        if repo_cfg is None or not repo_cfg.merge:
            await self._end_merge(run_id, "unmerged", "merge turned off for the repo before the gate ran")
            return
        waited = (now - since).total_seconds() if since is not None else 0.0
        late = waited > self._cfg.ci_timeout_s
        if repo_cfg.ci == "github":
            try:
                state, names = ci_state(*await self._gh.ci(repo, sha))
            except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
                await self._gate_unreadable(run_id, exc, "CI", waited, late)
                return
            if state == "failure":
                await self._end_merge(run_id, "unmerged", f"CI failed at {sha[:12]}: {names}"[:300])
                return
            if state == "pending":
                if late:
                    await self._end_merge(
                        run_id, "unmerged", f"CI not green within {self._cfg.ci_timeout_s:.0f}s: {names}"[:300]
                    )
                else:
                    log.info("review.ci_waiting", run_id=run_id, waiting=names)
                return
        # The approval was read when the run entered the gate, up to ci_timeout_s
        # ago. Read it again: a dismissal or a CHANGES_REQUESTED since then stops it.
        try:
            reviews = await self._gh.reviews(repo, pr)
        except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
            await self._gate_unreadable(run_id, exc, "reviews", waited, late)
            return
        blocked = approval_blocked(reviews, approvers, sha)
        if blocked is not None:
            await self._end_merge(run_id, "unmerged", blocked[:300])
            return
        # The merge is pinned to the head, not the base. If the base has since
        # changed a file the PR changes, the merged tree is one nobody reviewed
        # (agents issue 167). The base can still move between this read and the
        # merge call: GitHub's merge takes no base sha, so that window stays open.
        try:
            moved = base_overlap(await self._gh.base_changes(repo, pr, sha), *await self._gh.pr_files(repo, pr))
        except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
            await self._gate_unreadable(run_id, exc, "the base's changes", waited, late)
            return
        if moved is not None:
            await self._end_merge(run_id, "unmerged", moved[:300])
            return
        # Claim the run before merging: a cancel that landed during the reads
        # has moved it off `merging`, and wins. (updated_at stays: it times the wait.)
        async with open_session(self._state.sessionmaker) as session:
            claimed = await session.execute(
                update(ReviewRun)
                .where(ReviewRun.id == run_id, ReviewRun.state == "merging")
                .values(version=ReviewRun.version + 1)
            )
        if claimed.rowcount != 1:  # type: ignore[attr-defined]
            log.info("review.merge_dropped", run_id=run_id)
            return
        try:
            merged = await self._gh.merge(repo, pr, sha, repo_cfg.merge_method)
        except Exception as exc:  # noqa: BLE001 -- sorted below
            status = _hard_status(exc)
            if status is not None or late:
                # Before ending the run unmerged, ask whether a merge call landed
                # with its reply lost (this one, or an earlier one GitHub now
                # refuses): the PR is then merged, and the run must say so.
                done = await self._merged_already(repo, pr, sha)
                if done is not None:
                    seen = f"HTTP {status}" if status is not None else repr(exc)
                    await self._end_merge(run_id, "merged", f"merged as {done[:12]} (found after {seen})"[:300])
                elif status is not None:
                    await self._end_merge(
                        run_id, "unmerged", f"GitHub refused the merge: HTTP {status} {_message(exc)}"[:300]
                    )
                else:
                    await self._end_merge(run_id, "unmerged", f"merge failed for {waited:.0f}s: {exc!r}"[:300])
            else:
                log.warning("review.merge_failed", run_id=run_id, error=repr(exc))
            return
        await self._end_merge(run_id, "merged", f"merged as {merged[:12]}")

    async def _gate_unreadable(self, run_id: str, exc: Exception, what: str, waited: float, late: bool) -> None:
        status = _hard_status(exc)
        if status is not None:
            await self._end_merge(run_id, "unmerged", f"{what} unreadable: HTTP {status}")
        elif late:
            await self._end_merge(run_id, "unmerged", f"{what} unreadable for {waited:.0f}s: {exc!r}"[:300])
        else:
            log.warning("review.gate_unreadable", run_id=run_id, what=what, error=repr(exc))

    async def _merged_already(self, repo: str, pr: int, sha: str) -> str | None:
        try:
            return await self._gh.merged_as(repo, pr, sha)
        except Exception as exc:  # noqa: BLE001 -- the refusal stands
            log.warning("review.merged_check_failed", repo=repo, pr=pr, error=repr(exc))
            return None

    async def _end_merge(self, run_id: str, state: str, reason: str) -> None:
        """End a `merging` run. `merged` is recorded even over a cancel that came
        in during the merge call: the PR is merged, and the run must say so."""
        allowed = ("merging", "canceled") if state == "merged" else ("merging",)
        async with open_session(self._state.sessionmaker) as session:
            done = await session.execute(
                update(ReviewRun)
                .where(ReviewRun.id == run_id, ReviewRun.state.in_(allowed))
                .values(state=state, reason=reason, version=ReviewRun.version + 1, updated_at=datetime.now(UTC))
            )
        if done.rowcount != 1:  # type: ignore[attr-defined]
            return  # canceled meanwhile, before anything was merged
        log.info("review.merge_gate", run_id=run_id, state=state, reason=reason)
        await self._notify(run_id)

    async def _cleanup(self, workspace: str | None) -> None:
        if not workspace or not self._cfg.cleanup_command:
            return
        rc, _out, err = await self._run_command(_fill(self._cfg.cleanup_command, workspace=workspace), limit_s=120.0)
        if rc != 0:
            log.warning("review.cleanup_failed", workspace=workspace, rc=rc, error=err.strip()[-300:])

    async def _notify(self, run_id: str) -> None:
        if not self._cfg.notify_command:
            return
        from cabal.core.reviews import to_dict

        async with open_session(self._state.sessionmaker) as session:
            run = await get_run(session, run_id)
            body = json.dumps(to_dict(run)).encode() if run is not None else b"{}"
        rc, _out, err = await self._run_command(self._cfg.notify_command, stdin=body, limit_s=60.0)
        if rc != 0:
            log.warning("review.notify_failed", run_id=run_id, rc=rc, error=err.strip()[-300:])

    async def _github_unreadable(self, snap: _Snapshot, exc: Exception, now: datetime, what: str) -> None:
        """A GitHub read the step needs failed. A 4xx other than 429 won't go away
        (a wrong PR number, a private repo and no token): the step fails, retried
        once like any failure. Anything else (5xx, 429, network) is an outage:
        try again next tick, but no longer than `step_timeout_s` from the first
        such error, so a run never sits in `running` holding a slot forever."""
        step = snap.step
        assert step is not None
        workspace = step.workspace if step.state == "running" else None
        status = _hard_status(exc)
        if status is not None:
            await self._step_failed(snap, f"GitHub {what}: HTTP {status}", workspace)
            return
        outcome = dict(step.outcome or {})
        since = outcome.get("github_error_since")
        if since is None:
            outcome["github_error_since"] = now.isoformat()
            outcome["last_error"] = f"GitHub {what}: {exc!r}"[:300]
            async with open_session(self._state.sessionmaker) as session:
                await session.execute(
                    update(ReviewStep)
                    .where(ReviewStep.run_id == snap.run_id, ReviewStep.idx == step.idx)
                    .values(outcome=outcome)
                )
            log.warning("review.github_unreadable", run_id=snap.run_id, what=what, error=repr(exc))
            return
        waited = (now - datetime.fromisoformat(since)).total_seconds()
        if waited > self._cfg.step_timeout_s:
            await self._step_failed(snap, f"GitHub {what} unreadable for {waited:.0f}s: {exc!r}"[:300], workspace)
            return
        log.warning("review.github_unreadable", run_id=snap.run_id, what=what, waited_s=round(waited), error=repr(exc))

    def abort_task(self, task_id: str | None, reason: str) -> int:
        """Signal a seat's running task to stop, through the abort graph (the
        same path as POST /admin/tasks/{id}/abort). 0 if it isn't running."""
        if not task_id:
            return 0
        signalled = int(self._state.dispatch_router.abort_coordinator.abort(task_id, reason=reason))
        if signalled:
            log.info("review.seat_aborted", task_id=task_id, reason=reason)
        return signalled

    def _kind(self, seat: str) -> str:
        return self._cfg.seat_kinds.get(seat, "prepass")


def _hard_status(exc: Exception) -> int | None:
    """The HTTP status of a GitHub error that won't go away by waiting (a 4xx
    other than 429), or None for an outage (5xx, 429, network)."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if 400 <= status < 500 and status != 429:
            return status
    return None


def _message(exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            return str(exc.response.json().get("message", ""))
        except ValueError:
            return ""
    return ""


def _without_since(outcome: dict[str, Any]) -> dict[str, Any]:
    outcome.pop("github_error_since", None)
    return outcome


@dataclass(frozen=True)
class _Step:
    idx: int
    seat: str
    state: str
    task_id: str | None
    workspace: str | None
    started_at: datetime | None
    outcome: dict[str, Any] | None

    @property
    def attempts(self) -> int:
        return int((self.outcome or {}).get("attempts", 0))


@dataclass(frozen=True)
class _Snapshot:
    """What one tick read of a run, so no ORM row outlives its session."""

    run_id: str
    repo: str
    pr: int
    sha: str
    last_idx: int
    step: _Step | None
    # (seat, task_id) of each earlier step that passed, in order.
    passed: tuple[tuple[str, str], ...] = ()

    @classmethod
    def of(cls, run: ReviewRun, step: ReviewStep | None) -> _Snapshot:
        return cls(
            run_id=run.id,
            repo=run.repo,
            pr=run.pr,
            sha=run.sha,
            last_idx=max((s.idx for s in run.steps), default=-1),
            passed=tuple(
                (s.seat, s.task_id) for s in run.steps
                if s.state == "passed" and s.task_id and (step is None or s.idx < step.idx)
            ),
            step=None
            if step is None
            else _Step(
                idx=step.idx, seat=step.seat, state=step.state, task_id=step.task_id,
                workspace=step.workspace, started_at=step.started_at, outcome=step.outcome,
            ),
        )
