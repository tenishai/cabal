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
  No verdict is a failure, never a pass. With `prepass_findings = "stop"` any
  WRONG stops the run. With "collect" (issue 577) the seat's step ends `found`
  and the next seat starts; a run that would end approved ends `changes` if a
  finding is about behaviour (`blocking`).
- "github_review": the outcome is the review `review_logins[seat]` posted on the
  PR with `commit_id` equal to the run's sha. APPROVED passes, CHANGES_REQUESTED
  ends the run as `changes`; no such review is a failure. The seat's reply and
  exit code are not read. On a PR opened by `review_logins[seat]` itself, GitHub
  refuses her approval and she leaves a COMMENTED review instead: there, a
  COMMENTED review at the sha with exactly one ruling (`parse_reply_review`) is
  her outcome, recorded as `reply_verdict` like a reply_review seat's, so the
  merge gate never counts it as an approval.
- "reply_review": a review seat that doesn't post (issue 514). The outcome is the
  ruling in her reply's verdict (`parse_reply_review`): LGTM passes, Needs Minor
  or Needs Major Changes ends the run as `changes`; no ruling, or two different
  ones, is a failure. It is briefed like a github_review seat. Its LGTM is never
  an approval the merge gate counts, because nothing is on the PR.

A seat that fails (a dispatch error that may have reached the agent, no
verdict, timeout) is retried once, then fails the run. A github_review seat's reviews are read once more before it
times out and before its retry dispatches (issue 500): a review she already
posted at the sha is her outcome, as if her task had ended. A GitHub read the step needs that fails with a 4xx (not 429) is
such a failure; an outage (5xx, 429, network) is waited out for at most
`step_timeout_s`, then is one too. A timed-out seat's task is aborted before
the retry. When a run ends, `cleanup_command` and `notify_command` run.

A seat that was never reached isn't a failure (issue 569). It is one whose
request never left cabal: the router's `NotSentError` (the agent wasn't
listening yet, as just after a restart), or a task a restart cut off while it
was still `submitted`. A `prepare_command` stopped by SIGTERM, SIGINT or
SIGHUP (exit -15, -2, -1, or 143, 130, 129 from a shell), or ending non-zero
while the engine stops, counts the same. Such a seat goes back to pending
without counting an attempt and is tried again `NOT_REACHED_RETRY_S` later.
The run fails once `step_timeout_s` has passed since the engine first saw the
seat not reached, so an agent that never comes up still ends the run. That
clock starts again after a cabal restart, and a real outcome clears it. A
seat's task that failed has its error in the run's reason.

Seat tasks the engine has let go of (issue 503). A timed-out attempt is
aborted when it times out. Each tick, after the runs move on, the engine also
aborts a live task named by a step that isn't running or whose run has ended
(head moved, cancel, failure), and a timed-out attempt it aborted earlier,
held in memory (`_aborts`), whose run has since ended. A task is live while
it is `submitted`, `working` or `scheduled` (`_LIVE_TASK`). Each such abort is
checked: a task still live `ABORT_GRACE_S` after its abort is logged
(`review.abort_not_taken`) and marked on its step
(`outcome.aborts[].took = false`). A task the engine dispatched that is still
live `OVERDUE_FACTOR` times `step_timeout_s` after it was dispatched is logged
(`review.task_overdue`), whether or not anything aborted it, and marked on its
step (`outcome.overdue`) if a step names it. `_aborts` does not survive an
engine restart, so after one a live task that no step names (a timed-out
attempt) is flagged overdue but not aborted. The abort is the
AbortGraph signal: it ends a task whose seat runs in this process, and for
a seat cabal dispatches to over HTTP the router sends the agent a cancel
(issue 508). The task ends only if the agent confirms it stopped; one that
doesn't confirm stays live and is marked, which is what tells the operator
the seat is wedged.

The merge gate (step 5) merges a run approved by a posted APPROVED review once CI is green at its sha,
pinned to it, and refuses when the base changed one of the PR's files. With the
repo's `update_branch` on (issue 499), that refusal instead asks GitHub to merge
the base into the PR branch, once per approval. The gate then follows the merge
commit GitHub makes: if the PR's own diff is the same there (diff_change), it
waits for CI on it and merges it, pinned to it; if not, it queues an ordinary
review of it. A conflict, red CI, a moved head or a second refusal ends the run
unmerged, with a comment on the PR.

The watch loop (step 4) runs in the same tick, every `watch_poll_seconds`: in each
repo under `[review.repos]`, an open, non-draft PR carrying `label` (default
`ready-for-review`) is looked at, and the label is removed. A new head gets a
run. A head whose run ended `failed` is queued again at the next round (issue
505). A head whose run ended any other way gets nothing, and `notify_command`
gets a `label_ignored` notice saying why. A head whose run is still open gets
nothing.

The rules table (issue 456, `[[review.on]]`, core/review_rules.py). When a run
ends, after `notify_command`, the first row whose `event` and `when` match the
run fires: its template is filled from the run and dispatched, queued through the
Scheduler so a group task waits for an idle member and a `key = "pr"` task waits
for the PR's concurrency key. No match leaves `notify_command` alone. A rule
never merges. Each run records what its rule did in `review_runs.rule_state`,
written before the dispatch with the task id it will use, so a rule fires at most
once per run: the tick's reconcile pass re-fires an ended run that
matches a row and has no dispatched task, and treats a
planned task id that already exists as dispatched. After `rules_max_attempts`
failed attempts the rule stops and `notify_command` gets `event: "rule_failed"`.
A stop flag (global or per repo; `stop_file`, `stop_dir`) holds every rule: the
run is marked held and fires on the first tick after the flag is cleared, however long
the stop lasted. The reconcile pass looks at a run with no record only within
`rules_window_s` of its end, and at a run with any record (held, or after a failed or
interrupted attempt) however long ago it ended.
Not in this version: conditions on findings (issue 548), `then = "merge"`, a
fresh worker or stronger model on later rounds, carrying a review over a rebase,
events other than `run.ended`.

Declared background work, in the shape cabal issue 260 asks for:
    what: one asyncio loop, every `review.poll_seconds`
    started by: the app lifespan, after the Scheduler, only if `review.enabled`
    reason: review a PR head without a session launching it
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import signal
import tempfile
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

import httpx
import structlog
from sqlalchemy import case, func, or_, select, update

from cabal.config.identity import ReviewConfig, ReviewRepoConfig, ReviewRoundsConfig, ReviewRule
from cabal.core import review_rules as rules
from cabal.core.a2a.inbound import inbound_metadata
from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart
from cabal.core.db import open_session
from cabal.core.models import Conversation, Event, ReviewRun, ReviewStep
from cabal.core.reviews import (
    OPEN_STATES,
    RETRYABLE_STATES,
    InvalidRun,
    RoundCapped,
    create_run,
    earlier_runs,
    find_run,
    get_run,
    same_pr,
)

log = structlog.get_logger(__name__)

#: A conversation in one of these hasn't ended.
_LIVE_TASK = frozenset({"submitted", "working", "scheduled"})
# Seats briefed as reviewers: the round's notes and the reports of the pre-pass seats before them.
_REVIEW_KINDS = frozenset({"github_review", "reply_review"})
# A step whose seat finished and reported: `found` is a pre-pass with findings (issue 577).
_REPORTED = frozenset({"passed", "found"})
_VERDICT = re.compile(r"^##\s*Verdict\b", re.MULTILINE)
# "0 wrong", or as a sentence, "0 are wrong" / "1 is wrong" (issue 554).
_COUNT = re.compile(r"(\d+)\s+(?:(?:are|is)\s+)?(wrong|risky)\b", re.IGNORECASE)
# The kinds behind a wrong count: "2 wrong (1 behaviour, 1 wording)" (issue 577).
_SPLIT = re.compile(
    r"(\d+)\s+(?:(?:are|is)\s+)?wrong\s*\(\s*(\d+)\s+behaviou?r\s*,\s*(\d+)\s+wording\s*\)", re.IGNORECASE
)
# A review's ruling, in the forms tenishai/agents scripts/check_review_verdict.sh reads:
# `## Verdict: LGTM`, `**Verdict: LGTM**`, `**Verdict:** LGTM`, or a `## Verdict`
# heading whose section holds `**LGTM**`.
_RULING = r"(LGTM|Needs Minor Changes|Needs Major Changes)"
_RULING_LINES = (
    re.compile(rf"^#{{1,3}}[ \t]*Verdict[ \t]*:[ \t]*\**[ \t]*{_RULING}", re.MULTILINE | re.IGNORECASE),
    re.compile(rf"^[ \t]*\*\*[ \t]*Verdict[ \t]*:[ \t]*{_RULING}", re.MULTILINE | re.IGNORECASE),
    re.compile(rf"^[ \t]*\*\*[ \t]*Verdict[ \t]*:?[ \t]*\*\*[ \t]*:?[ \t]*{_RULING}", re.MULTILINE | re.IGNORECASE),
)
_VERDICT_HEADING = re.compile(r"^#{1,3}[ \t]*Verdict[ \t]*$", re.MULTILINE | re.IGNORECASE)
_BOLD_RULING = re.compile(rf"\*\*[ \t]*{_RULING}", re.IGNORECASE)
MAX_ATTEMPTS = 2
#: How long a seat that was never reached (issue 569) waits before it is tried again.
NOT_REACHED_RETRY_S = 10.0
#: The signals a stop sends: a prepare_command they ended was interrupted, not failed.
_STOP_SIGNALS = frozenset({signal.SIGTERM, signal.SIGINT, signal.SIGHUP})
#: The exit codes such an end reads as: -n for the process itself, 128+n from a shell around it.
_STOP_CODES = frozenset({-s for s in _STOP_SIGNALS} | {128 + s for s in _STOP_SIGNALS})
#: How long an abort has to take (the task leaves _LIVE_TASK) before the
#: engine says it didn't (issue 503). An in-process seat sees the abort at its
#: next await, so a minute is generous.
ABORT_GRACE_S = 60.0
#: A seat task still live this many `step_timeout_s` after its dispatch is
#: overdue (issue 503): its step would have timed out long ago.
OVERDUE_FACTOR = 2.0


# ---- GitHub -------------------------------------------------------------------


@dataclass(frozen=True)
class Review:
    login: str
    state: str
    commit_id: str
    review_id: int
    submitted_at: str
    body: str = ""


@dataclass(frozen=True)
class OpenPull:
    number: int
    sha: str
    draft: bool
    labels: frozenset[str]
    # The head branch lives in another repo, or its repo is gone (issue 431).
    fork: bool = False
    # When GitHub says the PR was opened (issue 570); None if it didn't say.
    opened_at: datetime | None = None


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
    async def opened_at(self, repo: str, pr: int) -> datetime | None: ...
    async def author(self, repo: str, pr: int) -> str: ...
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
    async def update_branch(self, repo: str, pr: int, sha: str) -> None: ...
    async def commit_parents(self, repo: str, sha: str) -> list[str]: ...
    async def branch_head(self, repo: str, ref: str) -> str: ...
    async def on_branch(self, repo: str, ref: str, sha: str) -> bool: ...
    async def pr_diff(self, repo: str, pr: int, sha: str) -> PrDiff: ...
    async def compare_files(self, repo: str, base: str, head: str) -> tuple[frozenset[str], bool]: ...
    async def closing(self, repo: str, pr: int) -> tuple[str, dict[str, str]]: ...


@dataclass(frozen=True)
class FileDiff:
    status: str  # added, modified, removed, renamed, ...
    previous: str  # a rename's old path, else ""
    # The unified diff, or None when GitHub sent none: a binary file, one too
    # large to show, a pure rename or a mode change.
    patch: str | None
    # The file's blob sha at the head ("" when GitHub sent none). It is what
    # diff_change compares for a file without a patch.
    blob: str = ""


@dataclass(frozen=True)
class PullState:
    """Whether a PR was merged, and as what (issue 581)."""

    closed: bool
    merged_at: datetime | None  # None: not merged
    merge_sha: str
    branch: str
    base: str


@dataclass(frozen=True)
class PrDiff:
    """A PR head's own diff: from its merge-base with the base branch to the head."""

    files: dict[str, FileDiff]
    complete: bool  # False when GitHub cut the file list short


class GitHubREST:
    """The two reads the engine needs, over GitHub's REST API."""

    def __init__(self, api: str, token: str | None, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._client = httpx.AsyncClient(
            base_url=api.rstrip("/"), headers=headers, timeout=30.0, transport=transport
        )
        root = api.rstrip("/")
        self._graphql = root[: -len("/v3")] + "/graphql" if root.endswith("/api/v3") else root + "/graphql"

    async def aclose(self) -> None:
        await self._client.aclose()

    async def head_sha(self, repo: str, pr: int) -> str:
        resp = await self._client.get(f"/repos/{repo}/pulls/{pr}")
        resp.raise_for_status()
        return str(resp.json()["head"]["sha"])

    async def opened_at(self, repo: str, pr: int) -> datetime | None:
        resp = await self._client.get(f"/repos/{repo}/pulls/{pr}")
        resp.raise_for_status()
        return _gh_time(resp.json().get("created_at"))

    async def pull(self, repo: str, pr: int) -> PullState | None:
        """The PR as it stands, or None if GitHub shows this token none by that number."""
        resp = await self._client.get(f"/repos/{repo}/pulls/{pr}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        body = resp.json()
        return PullState(
            closed=body.get("state") == "closed",
            merged_at=_gh_time(body.get("merged_at")),
            merge_sha=str(body.get("merge_commit_sha") or ""),
            branch=str((body.get("head") or {}).get("ref") or ""),
            base=str((body.get("base") or {}).get("ref") or ""),
        )

    async def author(self, repo: str, pr: int) -> str:
        """The login that opened the PR."""
        resp = await self._client.get(f"/repos/{repo}/pulls/{pr}")
        resp.raise_for_status()
        return str((resp.json().get("user") or {}).get("login") or "")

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
                    opened_at=_gh_time(p.get("created_at")),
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

    async def compare_files(self, repo: str, base: str, head: str) -> tuple[frozenset[str], bool]:
        """The paths changed from `base` to `head`, and whether that is a plain fast-forward
        listed in full (issue 555). A rebase (status other than `ahead`) or a list cut at
        COMPARE_FILE_CAP is False: the caller can't tell prose from code."""
        files: list[dict[str, Any]] = []
        status = ""
        page = 1
        while True:
            resp = await self._client.get(
                f"/repos/{repo}/compare/{base}...{head}", params={"per_page": 100, "page": page}
            )
            resp.raise_for_status()
            body = resp.json()
            status = status or str(body.get("status", ""))
            batch = body.get("files") or []
            files += batch
            if len(batch) < 100 or len(files) >= COMPARE_FILE_CAP:
                break
            page += 1
        return frozenset(_paths(files)), status == "ahead" and len(files) < COMPARE_FILE_CAP

    async def closing(self, repo: str, pr: int) -> tuple[str, dict[str, str]]:
        """The PR's body, and the issues GitHub binds it to close, as "owner/name#N"
        (lower case) -> "OPEN" or "CLOSED" (issue 556). REST doesn't return the binding,
        so this is GraphQL, at the API root's /graphql (GitHub Enterprise: /api/graphql)."""
        owner, name = repo.split("/", 1)
        query = (
            "query($o:String!,$n:String!,$p:Int!){repository(owner:$o,name:$n){pullRequest(number:$p){"
            "body closingIssuesReferences(first:50){nodes{number state repository{nameWithOwner}}}}}}"
        )
        resp = await self._client.post(self._graphql, json={"query": query, "variables": {"o": owner, "n": name, "p": pr}})
        resp.raise_for_status()
        data = resp.json()
        if data.get("errors"):
            raise RuntimeError(f"GraphQL: {str(data['errors'])[:200]}")
        node = data["data"]["repository"]["pullRequest"]
        bound = {
            f"{i['repository']['nameWithOwner']}#{i['number']}".lower(): str(i["state"])
            for i in node["closingIssuesReferences"]["nodes"]
        }
        return str(node.get("body") or ""), bound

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

    async def update_branch(self, repo: str, pr: int, sha: str) -> None:
        """Ask GitHub to merge the base into the PR branch, only if its head is
        still `sha`. GitHub answers 202 and makes the merge commit afterwards; a
        conflict, or a head that is no longer `sha`, is a 422."""
        resp = await self._client.put(f"/repos/{repo}/pulls/{pr}/update-branch", json={"expected_head_sha": sha})
        resp.raise_for_status()

    async def commit_parents(self, repo: str, sha: str) -> list[str]:
        resp = await self._client.get(f"/repos/{repo}/git/commits/{sha}")
        resp.raise_for_status()
        return [str(p.get("sha", "")) for p in resp.json().get("parents") or []]

    async def branch_head(self, repo: str, ref: str) -> str:
        """The sha at the tip of branch `ref`."""
        resp = await self._client.get(f"/repos/{repo}/git/ref/heads/{quote(ref, safe='/')}")
        resp.raise_for_status()
        return str(resp.json()["object"]["sha"])

    async def on_branch(self, repo: str, ref: str, sha: str) -> bool:
        """Whether `sha` is reachable from the tip of branch `ref`: the compare
        from `sha` to the branch is ahead or identical, never behind or diverged."""
        resp = await self._client.get(f"/repos/{repo}/compare/{sha}...{quote(ref, safe='/')}")
        resp.raise_for_status()
        return resp.json().get("status") in ("ahead", "identical")

    async def pr_diff(self, repo: str, pr: int, sha: str) -> PrDiff:
        """The diff from the merge-base of `sha` and the PR's base branch to `sha`."""
        resp = await self._client.get(f"/repos/{repo}/pulls/{pr}")
        resp.raise_for_status()
        ref = str(resp.json()["base"]["ref"])
        resp = await self._client.get(f"/repos/{repo}/compare/{quote(ref, safe='/')}...{sha}")
        resp.raise_for_status()
        files = resp.json().get("files") or []
        out: dict[str, FileDiff] = {}
        for f in files:
            # GitHub sends a binary file with changes 0 and no patch, the same
            # shape as a pure rename, so `changes` can't tell them apart; the
            # blob sha can (diff_change).
            patch = f.get("patch")
            out[str(f.get("filename", ""))] = FileDiff(
                status=str(f.get("status", "")),
                previous=str(f.get("previous_filename") or ""),
                patch=None if patch is None else str(patch),
                blob=str(f.get("sha") or ""),
            )
        return PrDiff(files=out, complete=len(files) < COMPARE_FILE_CAP)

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
                    body=r.get("body") or "",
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


# A closing keyword and what it names (issue 556): the line forms tenishai/agents
# scripts/fates-merge.sh checks, which are the forms GitHub might bind.
_CLOSING = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b[\s:]+(\[[^\]\n]*\]\([^)\s]*\)|\S*?#\d+|\S*?/issues/\d+)",
    re.IGNORECASE,
)
_LINK = re.compile(r"\[([^\]\n]*)\]\(([^)\s]*)\)")
_HTML_COMMENT = re.compile(r"(?s)<!--.*?-->")
_FENCE = re.compile(r"(?ms)^ {0,3}(```|~~~).*?^ {0,3}\1[^\n]*$")
_INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)+?\1")


def closing_problems(body: str, repo: str, bound: dict[str, str]) -> list[str]:
    """Why the PR's closing lines are unsafe to merge (issue 556): a keyword that binds
    no issue (techne PR 934 wrote "Closes 🎫techne#831", merged, and left the issue
    open), or a bound issue that is already closed. `bound` maps "owner/name#N", lower
    case, to GitHub's state. Quoted examples (fenced blocks, inline code) and HTML
    comments don't count. A markdown link (`Closes [#9](<issue url>)`) is read by its
    URL, else its text (issue 564)."""
    text = _INLINE_CODE.sub("", _FENCE.sub("", _HTML_COMMENT.sub("", body)))
    out: list[str] = []
    for line in text.splitlines():
        for m in _CLOSING.finditer(line):
            tok = m.group(1)
            if link := _LINK.fullmatch(tok):
                tok = link.group(2) if "/issues/" in link.group(2) else link.group(1)
            url = re.search(r"github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)", tok)
            ref = re.fullmatch(r"([\w.-]+/[\w.-]+)?#(\d+)", tok)
            key = (f"{url.group(1)}#{url.group(2)}" if url
                   else f"{ref.group(1) or repo}#{ref.group(2)}" if ref else None)
            if key is None or key.lower() not in bound:
                out.append(f'"{line.strip()[:80]}" binds no issue; GitHub binds only a closing keyword '
                           '(Closes, Fixes, Resolves) followed by "#N" or "owner/repo#N", one keyword per issue')
    out += [f"{key} is bound but already closed" for key, state in sorted(bound.items()) if state.upper() != "OPEN"]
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


def _gh_time(value: Any) -> datetime | None:
    """GitHub's `2026-12-23T18:00:00Z`, or None for anything else."""
    if not isinstance(value, str) or not value:
        return None
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return t if t.tzinfo is not None else t.replace(tzinfo=UTC)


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
    count must never pass as zero. `behaviour` is there only when the section says
    once how its wrong count splits, and the split adds up (issue 577)."""
    match = _VERDICT.search(text)
    if match is None:
        return None
    section = text[match.end():]
    nxt = re.search(r"^##\s", section, re.MULTILINE)
    if nxt is not None:
        section = section[: nxt.start()]
    found = [(kind.lower(), int(n)) for n, kind in _COUNT.findall(section)]
    counts = dict(found)
    if "wrong" not in counts:
        return None
    out = {"wrong": counts["wrong"], "risky": counts.get("risky", 0)}
    splits = _SPLIT.findall(section)
    if len(splits) == 1 and {n for kind, n in found if kind == "wrong"} == {out["wrong"]}:
        behaviour, wording = int(splits[0][1]), int(splits[0][2])
        if behaviour + wording == out["wrong"]:
            out["behaviour"] = behaviour
    return out


def blocking(counts: dict[str, Any]) -> int:
    """How many of a pre-pass seat's wrong items block a merge: the behaviour ones, or
    all of them when the report didn't say which they are (issue 577)."""
    return int(counts.get("behaviour", counts["wrong"]))


def _findings_line(seat: str, counts: dict[str, Any]) -> str:
    wrong = int(counts["wrong"])
    if "behaviour" not in counts:
        return f"{seat} found {wrong} wrong"
    return f"{seat} found {wrong} wrong ({counts['behaviour']} behaviour, {wrong - int(counts['behaviour'])} wording)"


def parse_reply_review(text: str) -> str | None:
    """The ruling in a review reply's verdict ("LGTM", "Needs Minor Changes" or
    "Needs Major Changes"), or None when it has none, or more than one different
    ruling: an unreadable verdict must never pass as LGTM."""
    found = [m.group(1) for rx in _RULING_LINES for m in rx.finditer(text)]
    for heading in _VERDICT_HEADING.finditer(text):
        section = text[heading.end():]
        nxt = re.search(r"^#{1,3}\s", section, re.MULTILINE)
        match = _BOLD_RULING.search(section[: nxt.start()] if nxt else section)
        if match is not None:
            found.append(match.group(1))
    rulings = {r.lower() for r in found}
    if len(rulings) != 1:
        return None
    return {"lgtm": "LGTM", "needs minor changes": "Needs Minor Changes",
            "needs major changes": "Needs Major Changes"}[rulings.pop()]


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


def own_pr_ruling(reviews: Sequence[Review], login: str, sha: str) -> tuple[Review, str] | None:
    """`login`'s latest COMMENTED review at `sha` that has exactly one ruling, and
    that ruling, or None when there is none. A later comment with no ruling (a
    follow-up note) doesn't hide it. Counts only on a PR `login` opened, which the
    caller checks: GitHub refuses an approval of your own PR."""
    ruled = [
        (r, ruling) for r in reviews
        if r.login == login and r.commit_id == sha and r.state == "COMMENTED"
        and (ruling := parse_reply_review(r.body)) is not None
    ]
    return max(ruled, key=lambda x: (x[0].submitted_at, x[0].review_id)) if ruled else None


def approval_blocked(reviews: Sequence[Review], approvers: Sequence[str], sha: str) -> str | None:
    """Why the run's approval no longer stands at `sha`, or None if it does: an
    approver has no verdict left there (a dismissed review drops out), or anyone's
    latest verdict there, an approver's included, is CHANGES_REQUESTED."""
    if not approvers:
        return "no approving review in the run"
    for login in approvers:
        if review_at(reviews, login, sha) is None:  # dismissed, so it dropped out
            return f"{login or '?'}'s approval at {sha[:12]} no longer stands"
    return changes_requested(reviews, sha)


def changes_requested(reviews: Sequence[Review], sha: str) -> str | None:
    """Who stands against `sha`: anyone whose latest verdict there is CHANGES_REQUESTED."""
    against = sorted(
        {r.login for r in reviews if (found := review_at(reviews, r.login, sha)) and found.state == "CHANGES_REQUESTED"}
    )
    if against:
        return f"changes requested at {sha[:12]} by {', '.join(against)}"
    return None


def _hunks(patch: str) -> list[str]:
    """A patch with each hunk header reduced to a bare ``@@``: a base change above a
    hunk moves it, and that alone isn't a change to the PR's own diff. The header's
    counts and trailing function context go too; the hunk body still pins both."""
    return ["@@" if line.startswith("@@") else line for line in patch.split("\n")]


def diff_change(before: PrDiff, after: PrDiff) -> str | None:
    """How the PR's own diff differs between two heads, or None if it doesn't.

    Equal means: the same files, each with the same status and the same old
    path, and then the same hunk bodies (added, removed and context lines), with
    hunk headers not compared at all. A file without a patch on either side (a
    binary, a file too large to show, a pure rename or a mode change) is equal
    only if its blob sha is the same on both sides; a differing blob is a change.
    Whatever can't be compared counts as a difference: a file list GitHub cut
    short, or a file without a patch whose blob sha GitHub didn't send."""
    if not (before.complete and after.complete):
        return f"GitHub lists only {COMPARE_FILE_CAP} files of the diff, so it can't be compared"
    gone = sorted(before.files.keys() - after.files.keys())
    new = sorted(after.files.keys() - before.files.keys())
    both = before.files.keys() & after.files.keys()
    unseen: list[str] = []
    changed: list[str] = []
    for path in sorted(both):
        b, a = before.files[path], after.files[path]
        if b.patch is None or a.patch is None:
            if not (b.blob and a.blob):
                unseen.append(path)
            elif (b.status, b.previous, b.blob) != (a.status, a.previous, a.blob):
                changed.append(path)
        elif (b.status, b.previous) != (a.status, a.previous) or _hunks(b.patch) != _hunks(a.patch):
            changed.append(path)
    if not (gone or new or changed or unseen):
        return None
    parts = []
    if new:
        parts.append("now also changes " + _shown(new))
    if gone:
        parts.append("no longer changes " + _shown(gone))
    if changed:
        parts.append("changes differently " + _shown(changed))
    if unseen:
        parts.append("GitHub sent no patch for " + _shown(unseen))
    return "; ".join(parts)


def _shown(paths: list[str]) -> str:
    return ", ".join(paths[:5]) + (f" and {len(paths) - 5} more" if len(paths) > 5 else "")


def _matches(path: str, pattern: str) -> bool:
    # fnmatch's * crosses /, so "docs/**" covers every depth; "**/x" also matches x at the root.
    return fnmatch.fnmatchcase(path, pattern) or (
        pattern.startswith("**/") and fnmatch.fnmatchcase(path, pattern[3:])
    )


def prose_only(paths: frozenset[str], patterns: Sequence[str]) -> bool:
    """Every changed path matches a prose pattern (issue 555). No paths, or no patterns: False."""
    return bool(paths) and bool(patterns) and all(any(_matches(p, pat) for pat in patterns) for p in paths)


@dataclass(frozen=True)
class PriorRun:
    """The PR's newest earlier run (`earlier_runs`), as seat narrowing reads it. It may be one a
    pre-pass seat stopped, which the round cap leaves out (issue 577)."""

    sha: str
    state: str
    stopped_seat: str | None
    # Pre-pass seats whose findings the run collected (issue 577).
    found_seats: frozenset[str] = frozenset()


def plan_skips(
    seats: Sequence[str],
    kind_of: Callable[[str], str],
    prior: PriorRun | None,
    prose: bool,
    rounds: ReviewRoundsConfig,
    keep: frozenset[str] = frozenset(),
) -> dict[str, str]:
    """The seats to skip on a run, each with why (issue 555). Never every review seat:
    a plan that would leave none is dropped, so the run keeps all its seats. A `final`
    run is planned like any other (issue 566)."""
    reviewers = [s for s in seats if kind_of(s) in _REVIEW_KINDS]
    skips: dict[str, str] = {}
    if prior is not None:
        if prior.state == "stopped" and prior.stopped_seat and kind_of(prior.stopped_seat) == "prepass" and prose:
            why = f"the last run stopped at {prior.stopped_seat} and the fix since {prior.sha[:12]} is prose only"
            skips = {s: why for s in seats if kind_of(s) == "prepass" and s not in keep}
        elif prior.state in ("changes", "approved"):
            why = f"skipped after the verdict at {prior.sha[:12]} ([review.rounds] after_verdict_skip)"
            # A seat with findings checks the fix itself: skipping it would drop them (issue 577).
            keep = keep | prior.found_seats
            skips = {s: why for s in seats if s in rounds.after_verdict_skip and s not in reviewers and s not in keep}
    if not reviewers or all(s in skips for s in reviewers):
        return {}
    return skips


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
    """A seat couldn't be started or read; retried once, then fails the run
    (an `_Interrupted` one isn't counted, issue 569)."""


class _Interrupted(StepError):
    """prepare_command was stopped from outside (issue 569): not counted as an attempt."""


class _CheckUnreadable(Exception):
    """A merge check's read failed: `what` names it for the run's reason (issue 564)."""

    def __init__(self, what: str, cause: Exception) -> None:
        super().__init__(f"{what}: {cause!r}")
        self.what = what
        self.cause = cause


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
        # Tasks this engine asked to stop and hasn't yet seen end (issue 503).
        # In memory: a cabal restart ends its detached runs anyway, and the
        # overdue check still finds a live row by its caller.
        self._aborts: dict[str, _Abort] = {}
        self._overdue: set[str] = set()
        # A not-reached clock older than this engine restarts (issue 569): cabal
        # was down in between, which says nothing about the agent.
        self._born = datetime.now(UTC)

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
        # Before any new run is claimed, so a seat a run just let go of is told
        # to stop before the next dispatch to it (issue 503).
        await self._check_seats(now)
        while await self._count("running") < self._cfg.max_running:
            claimed = await self._claim_next()
            if claimed is None:
                break
            await self._narrow(claimed)
            await self._advance(claimed, now)
        await self._reconcile_rules(now)

    # -- the watch loop (step 4)

    async def watch(self) -> int:
        """Queue a run for each open, non-draft PR carrying the label in a watched
        repo, at its head, then take the label off. Returns how many runs it
        queued, retries included.

        A head whose run ended `failed` is queued again as that run's next round
        (issue 505): a failure in the review set is not a verdict on the code.
        A head whose run is still open (`queued`, `running`, or `merging` while
        its merge is in progress) gets nothing new (`review.watch_known`).
        A head whose run ended any other way (`approved`, `changes`, ...) has had
        its review: nothing runs, and `notify_command` is told the label was
        ignored and why (`review.watch_final`). In every case the label comes off."""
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
                            requested_by=f"label:{actor}", trigger="label", retry_failed=True,
                            max_rounds=self._cfg.max_rounds(repo), pr_opened_at=pull.opened_at,
                        )
                        run_id, state, round_ = run.id, run.state, run.round
                except RoundCapped as exc:
                    await self._refuse_label(repo, pull, str(exc))
                    continue
                except InvalidRun as exc:
                    log.warning("review.watch_refused", repo=repo, pr=pull.number, error=str(exc))
                    continue
                created += int(new)
                if new:
                    log.info("review.watch_queued", repo=repo, pr=pull.number, sha=pull.sha,
                             run_id=run_id, state=state, round=round_)
                elif state in OPEN_STATES or state in RETRYABLE_STATES:
                    # Still failed here only when this read missed another writer's retry.
                    log.info("review.watch_known", repo=repo, pr=pull.number, sha=pull.sha,
                             run_id=run_id, state=state)
                else:
                    await self._label_on_final(repo, pull, run_id, state)
                    continue
                try:
                    await self._gh.remove_label(repo, pull.number, label)
                except Exception as exc:  # noqa: BLE001 -- the run exists; a stuck label only repeats "known"
                    log.warning("review.label_not_removed", repo=repo, pr=pull.number, error=repr(exc))
        return created

    async def _label_on_final(self, repo: str, pull: OpenPull, run_id: str, state: str) -> None:
        """The label is on a head whose run already ended with something other
        than a failure (issue 505). Take the label off, then tell
        `notify_command` why nothing ran: the run's JSON with `event` set to
        `label_ignored` and a `note`. A label that won't come off is left for the
        next poll without a notice, so the notice is sent once per labelling."""
        label = self._cfg.label
        if state in ("approved", "changes", "merged", "unmerged"):
            how = "a verdict is final for its head; push a new commit to review again"
        else:
            how = "only a failed run is queued again; push a new commit to review again"
        note = f"{pull.sha[:12]} already has a review run that ended {state}, so the label queued nothing: {how}"
        log.info("review.watch_final", repo=repo, pr=pull.number, sha=pull.sha, run_id=run_id, state=state, note=note)
        try:
            await self._gh.remove_label(repo, pull.number, label)
        except Exception as exc:  # noqa: BLE001 -- the next poll tries again
            log.warning("review.label_not_removed", repo=repo, pr=pull.number, error=repr(exc))
            return
        await self._notify(run_id, extra={"event": "label_ignored", "note": note})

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

    async def pr_opened_at(self, repo: str, pr: int) -> datetime | None:
        """When GitHub says `repo#pr` was opened (issue 570), or None if it can't be read:
        the round count then covers every run under that number, as before."""
        try:
            return await self._gh.opened_at(repo, pr)
        except Exception as exc:  # noqa: BLE001 -- an unknown time only widens the count
            log.warning("review.opened_at_unreadable", repo=repo, pr=pr, error=repr(exc))
            return None

    async def _narrow(self, run_id: str) -> None:
        """Mark the seats this run can skip (issue 555), before its first seat starts."""
        async with open_session(self._state.sessionmaker) as session:
            run = await get_run(session, run_id)
            if run is None or run.state != "running" or any(s.state != "pending" for s in run.steps):
                return
            repo, pr, sha = run.repo, run.pr, run.sha
            seats = [s.seat for s in sorted(run.steps, key=lambda s: s.idx)]
            earlier = await earlier_runs(session, repo, pr, sha, run.pr_opened_at)
        prior = None
        if earlier:
            last = earlier[0]
            # A seat that stopped the run on its findings; a stop because the head moved isn't one.
            stopped = next((s.seat for s in sorted(last.steps, key=lambda s: s.idx)
                            if s.state == "stopped" and "wrong" in (s.outcome or {})), None)
            prior = PriorRun(sha=last.sha, state=last.state, stopped_seat=stopped,
                             found_seats=frozenset(s.seat for s in last.steps if s.state == "found"))
        prose = False
        if prior is not None and prior.state == "stopped" and self._cfg.rounds.prose_paths:
            try:
                paths, plain = await self._gh.compare_files(repo, prior.sha, sha)
                prose = plain and prose_only(paths, self._cfg.rounds.prose_paths)
            except Exception as exc:  # noqa: BLE001 -- unread means a full round, never a skipped seat
                log.warning("review.compare_unreadable", run_id=run_id, error=repr(exc))
        repo_cfg = self._cfg.repos.get(repo)
        keep = frozenset({repo_cfg.concordance_seat}) if repo_cfg and repo_cfg.concordance_seat else frozenset()
        skips = plan_skips(seats, self._kind, prior, prose, self._cfg.rounds, keep)
        if not skips:
            return
        async with open_session(self._state.sessionmaker) as session:
            for seat, why in skips.items():
                await session.execute(
                    update(ReviewStep)
                    .where(ReviewStep.run_id == run_id, ReviewStep.seat == seat, ReviewStep.state == "pending")
                    .values(state="skipped", outcome={"skipped": why})
                )
        log.info("review.narrowed", run_id=run_id, repo=repo, pr=pr, skipped=sorted(skips))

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
        retry_after = (step.outcome or {}).get("retry_after")
        if retry_after and now < datetime.fromisoformat(retry_after):
            return  # a seat not reached last time waits a little (issue 569)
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
                await self._collect_review(snap, late[0], read_after="retry", ruling=late[1])
                return
        notes = ""
        reviewer = self._kind(step.seat) in _REVIEW_KINDS
        if reviewer:
            notes = await self._round_notes(snap, step.seat)
            if snap.trigger == "final":
                notes = (notes + "\n\n" if notes else "") + (
                    "This is a final run past the round cap. Report every finding; anything below "
                    "Critical will be filed as an issue rather than fixed on another head."
                )
            if findings := await self._findings(snap.run_id):
                lines = "; ".join(_findings_line(seat, counts) for seat, counts in findings)
                notes = (notes + "\n\n" if notes else "") + (
                    f"Pre-pass findings on this commit: {lines}. This run went on so that the author gets every "
                    "finding at once. Check the ones about behaviour, and don't approve if one is right. While one "
                    "is reported, or a report doesn't say which kind its findings are, the run ends as changes "
                    "asked, whatever you rule."
                )
        reports = await self._prepass_reports(snap) if reviewer else []
        try:
            prepared = await self._prepare(snap, step.seat, notes, reports)
            task_id = await self._dispatch(step.seat, prepared["brief"], prepared.get("metadata") or {})
        except _Interrupted as exc:
            await self._not_reached(snap, str(exc), now)
            return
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
                    outcome=_without_since(
                        {k: v for k, v in {**(step.outcome or {}), "attempts": step.attempts + 1}.items()
                         if k != "retry_after"}
                    ),
                )
            )
        if started.rowcount != 1:  # type: ignore[attr-defined]
            self.abort_task(task_id, "review run ended while the seat was being prepared")
            await self._cleanup(workspace)
            log.info("review.seat_dropped", run_id=snap.run_id, seat=step.seat, task_id=task_id)
            return
        log.info("review.seat_started", run_id=snap.run_id, seat=step.seat, task_id=task_id)

    async def _round_notes(self, snap: _Snapshot, seat: str) -> str:
        if self._kind(seat) == "reply_review":
            # Her rulings were never posted (issue 516): read them from earlier runs.
            round_, prev = await self._prior_replies(snap, seat)
        else:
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
            # A retried run (issue 505) is already past this count at its head:
            # keep the larger round, so the retry still reads as round N+1.
            stored = case((ReviewRun.round > round_, ReviewRun.round), else_=round_)
            await session.execute(
                update(ReviewRun).where(ReviewRun.id == snap.run_id).values(round=stored, prev_verdict=prev)
            )
        if prev is None:
            return ""
        return (
            f"This is round {round_}. Your round {round_ - 1} verdict was {prev['state']} at "
            f"{prev['sha'][:12]}; check that each item you raised then was addressed."
        )

    async def _prior_replies(self, snap: _Snapshot, seat: str) -> tuple[int, dict[str, Any] | None]:
        """prior_rounds for a reply_review seat: 1 + the other heads of this PR
        where `seat` gave a ruling, and the latest of those rulings. Only runs of
        this PR count, not an older PR that had its number (issue 570)."""
        async with open_session(self._state.sessionmaker) as session:
            opened = (await session.execute(
                select(ReviewRun.pr_opened_at).where(ReviewRun.id == snap.run_id)
            )).scalar_one_or_none()
            rows = (
                await session.execute(
                    select(ReviewStep.outcome, ReviewStep.finished_at, ReviewRun)
                    .join(ReviewRun, ReviewRun.id == ReviewStep.run_id)
                    .where(
                        ReviewRun.repo == snap.repo,
                        ReviewRun.pr == snap.pr,
                        ReviewRun.sha != snap.sha,
                        ReviewStep.seat == seat,
                    )
                )
            ).all()
        ruled = [(when, r.ReviewRun.sha, r.outcome["reply_verdict"])
                 for r in rows
                 if (when := _aware(r.finished_at)) is not None and (r.outcome or {}).get("reply_verdict")
                 and same_pr(r.ReviewRun, opened)]
        if not ruled:
            return 1, None
        _, sha, ruling = max(ruled, key=lambda r: r[0])
        return 1 + len({r[1] for r in ruled}), {"state": ruling, "sha": sha}

    async def _prepass_reports(self, snap: _Snapshot) -> list[tuple[str, str]]:
        """(seat, reply) of every earlier pre-pass seat that reported, in seat order, for a
        review seat's brief (issue 563), findings included (issue 577). Empty if there was none."""
        out: list[tuple[str, str]] = []
        for seat, task_id in snap.reported:
            if self._kind(seat) != "prepass":
                continue
            async with open_session(self._state.sessionmaker) as session:
                row = await session.get(Conversation, task_id)
            if row is not None and (text := _reply_text(row)):
                out.append((seat, text))
        return out

    async def _prepare(
        self, snap: _Snapshot, seat: str, notes: str, reports: Sequence[tuple[str, str]] = ()
    ) -> dict[str, Any]:
        if not self._cfg.prepare_command:
            raise StepError("review.prepare_command is not set")
        files: dict[str, str] = {}
        # {prepass}: the last report, as before issue 563; {prepass_dir}: all of them.
        for name, text in (("notes", notes), ("prepass", reports[-1][1] if reports else "")):
            if text:
                with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
                    fh.write(text)
                files[name] = fh.name
        tmpdir = tempfile.TemporaryDirectory(prefix="cabal-prepass-") if reports else None
        if tmpdir is not None:
            for i, (who, text) in enumerate(reports):
                # The index keeps seat order for a reader that lists the directory.
                Path(tmpdir.name, f"{i}-{who}.md").write_text(text)
        try:
            argv = _fill(
                self._cfg.prepare_command, seat=seat, repo=snap.repo, pr=snap.pr, sha=snap.sha,
                notes=files.get("notes", ""), prepass=files.get("prepass", ""),
                prepass_dir=tmpdir.name if tmpdir is not None else "",
            )
            rc, out, err = await self._run_command(argv)
        finally:
            for path in files.values():
                os.unlink(path)
            if tmpdir is not None:
                tmpdir.cleanup()
        if rc != 0:
            if rc in _STOP_CODES or self._stop.is_set():
                raise _Interrupted(f"prepare interrupted (exit {rc}): {err.strip()[-300:]}")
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
                # reviews posted on one PR). The abort is recorded on the step,
                # and _check_seats checks that it took (issue 503).
                snap = self._abort_step_task(snap, "review posted" if late else "review step timed out", now)
                if late is not None:
                    await self._collect_review(snap, late[0], read_after="timeout", ruling=late[1])
                    return
                await self._step_failed(snap, f"no outcome within {self._cfg.step_timeout_s:.0f}s", step.workspace)
            return
        failure = await self._failure(step.task_id) if row is not None and row.state == "failed" else None
        if failure is not None and failure[0] == _NEVER_SENT:
            await self._not_reached(snap, failure[1], now)
            return
        kind = self._kind(step.seat)
        if kind == "prepass":
            counts = parse_prepass(_reply_text(row)) if row is not None and row.state == "completed" else None
            if counts is None:
                why = "no verdict" if row is None or row.state == "completed" else _ended(row.state, failure)
                await self._step_failed(snap, why, step.workspace)
                return
            if counts["wrong"] > 0 and self._cfg.prepass_findings == "collect":
                await self._end_step(snap, "found", counts)
                await self._advance_after(snap)
                return
            if counts["wrong"] > 0:
                await self._end_step(snap, "stopped", counts)
                await self._finish(snap, "stopped", f"{step.seat} found {counts['wrong']} wrong")
                return
            await self._end_step(snap, "passed", counts)
            await self._advance_after(snap)
            return
        if kind == "reply_review":
            ruling = parse_reply_review(_reply_text(row)) if row is not None and row.state == "completed" else None
            if ruling is None:
                why = "no verdict" if row is None or row.state == "completed" else _ended(row.state, failure)
                await self._step_failed(snap, why, step.workspace)
                return
            # "reply_verdict", not "verdict": the merge gate counts only a verdict
            # posted on the PR, and this one isn't.
            await self._end_step(snap, "passed", {"reply_verdict": ruling})
            if ruling != "LGTM":
                await self._finish(snap, "changes", None)
                return
            await self._advance_after(snap)
            return
        login = self._cfg.review_logins.get(step.seat, "")
        try:
            reviews = await self._gh.reviews(snap.repo, snap.pr)
        except Exception as exc:  # noqa: BLE001 -- sorted by _github_unreadable
            await self._github_unreadable(snap, exc, now, "reviews")
            return
        found = review_at(reviews, login, snap.sha) if login else None
        own: tuple[Review, str] | None = None
        if found is None and login:
            try:
                own = await self._own_pr_review(snap, reviews, login)
            except Exception as exc:  # noqa: BLE001 -- sorted by _github_unreadable
                await self._github_unreadable(snap, exc, now, "author")
                return
        if own is not None:
            await self._collect_review(snap, own[0], ruling=own[1])
            return
        if found is None:
            why = f"no review by {login or '?'} at {snap.sha[:12]}"
            if failure is not None:
                why = f"{why}, {_ended('failed', failure)}"
            await self._step_failed(snap, why, step.workspace)
            return
        await self._collect_review(snap, found)

    async def _own_pr_review(self, snap: _Snapshot, reviews: Sequence[Review], login: str) -> tuple[Review, str] | None:
        """`login`'s COMMENTED review with a ruling at the run's sha, when `login`
        opened the PR. The author is read only when there is such a review, and a
        failed read raises."""
        found = own_pr_ruling(reviews, login, snap.sha)
        if found is None:
            return None
        author = await self._gh.author(snap.repo, snap.pr)
        if author != login:
            return None
        log.info("review.own_pr_review", run_id=snap.run_id, login=login, review_id=found[0].review_id, ruling=found[1])
        return found

    async def _collect_review(
        self, snap: _Snapshot, found: Review, read_after: str | None = None, ruling: str | None = None
    ) -> None:
        """A github_review seat's review at the run's sha is her outcome:
        APPROVED passes, CHANGES_REQUESTED ends the run as `changes`.
        `read_after` records a review taken on the timeout or retry path
        (issue 500) rather than after her task ended. `ruling` is set for a
        COMMENTED review on her own PR: LGTM passes, anything else ends the
        run as `changes`, and it is kept as "reply_verdict", never "verdict",
        so the merge gate doesn't count it."""
        outcome: dict[str, Any]
        if ruling is not None:
            outcome = {"reply_verdict": ruling, "review_id": found.review_id, "own_pr": True}
        else:
            outcome = {"verdict": found.state, "review_id": found.review_id}
        if read_after is not None:
            outcome["read_after"] = read_after
        await self._end_step(snap, "passed", outcome)
        if found.state == "CHANGES_REQUESTED" or (ruling is not None and ruling != "LGTM"):
            await self._finish(snap, "changes", None)
            return
        await self._advance_after(snap)

    async def _posted_review(self, snap: _Snapshot) -> tuple[Review, str | None] | None:
        """The review a github_review seat has already posted at the run's sha,
        read once on the timeout and retry paths (issue 500). None for any other
        seat kind, a seat with no login, no such review, or a read that failed:
        this read only spares a retry, so a GitHub error leaves the step to
        today's timeout and retry handling instead of holding it. The ruling is
        set for a COMMENTED review on her own PR (`_own_pr_review`)."""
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
            return found, None
        try:
            return await self._own_pr_review(snap, reviews, login)
        except Exception as exc:  # noqa: BLE001 -- a courtesy read, never a gate
            log.warning("review.author_unreadable", run_id=snap.run_id, error=repr(exc))
            return None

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
                    outcome=_reached(_without_since({**(step.outcome or {}), **(outcome or {})})),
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
                        outcome=_reached(_without_since(
                            {**(step.outcome or {}), "attempts": attempts, "last_error": why}
                        )),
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
                    outcome=_reached(_without_since(
                        {**(step.outcome or {}), "attempts": attempts, "last_error": why}
                    )),
                )
            )
        await self._finish(snap, "failed", f"{step.seat}: {why}"[:300])

    async def _not_reached(self, snap: _Snapshot, why: str, now: datetime) -> None:
        """The seat was never reached (issue 569): its dispatch never left cabal,
        or its prepare_command was stopped from outside. Back to pending, the
        attempt not counted, tried again NOT_REACHED_RETRY_S later. Once
        `step_timeout_s` has passed since this engine first saw it not reached,
        the run fails."""
        step = snap.step
        assert step is not None
        workspace = step.workspace if step.state == "running" else None
        await self._cleanup(workspace)
        outcome = dict(step.outcome or {})
        # A running step's attempts already count this try; take it back.
        attempts = step.attempts - (1 if step.state == "running" else 0)
        since = outcome.get("unreached_since")
        if since is None or datetime.fromisoformat(since) < self._born:
            since = now.isoformat()
        waited = (now - datetime.fromisoformat(since)).total_seconds()
        if waited > self._cfg.step_timeout_s:
            async with open_session(self._state.sessionmaker) as session:
                await session.execute(
                    update(ReviewStep)
                    .where(ReviewStep.run_id == snap.run_id, ReviewStep.idx == step.idx)
                    .values(
                        state="failed", finished_at=datetime.now(UTC),
                        outcome=_reached(_without_since({**outcome, "attempts": attempts, "last_error": why[:300]})),
                    )
                )
            log.warning("review.seat_never_reached", run_id=snap.run_id, seat=step.seat, waited_s=round(waited))
            await self._finish(snap, "failed", f"{step.seat}: not reached in {waited:.0f}s: {why}"[:300])
            return
        outcome.update(
            attempts=attempts, last_error=why[:300], unreached_since=since,
            retry_after=(now + timedelta(seconds=NOT_REACHED_RETRY_S)).isoformat(),
        )
        async with open_session(self._state.sessionmaker) as session:
            await session.execute(
                update(ReviewStep)
                .where(ReviewStep.run_id == snap.run_id, ReviewStep.idx == step.idx)
                .values(state="pending", task_id=None, workspace=None, started_at=None, outcome=_without_since(outcome))
            )
        log.warning("review.seat_not_reached", run_id=snap.run_id, seat=step.seat, waited_s=round(waited), reason=why)

    async def _failure(self, task_id: str | None) -> tuple[str, str] | None:
        """(kind, error) of why a failed task failed, or None if nothing says.
        The kind is `_NEVER_SENT` for a dispatch that never left cabal: a
        `NotSentError`, or a restart that cut the task off while it was still
        `submitted` (issue 569). Otherwise it is the dispatch error's type."""
        if not task_id:
            return None
        async with open_session(self._state.sessionmaker) as session:
            event = (await session.execute(
                select(Event.event_type, Event.payload_json)
                .where(Event.task_id == task_id, Event.event_type.in_(("dispatch_failure", "dispatch_interrupted")))
                .order_by(Event.id.desc())
                .limit(1)
            )).first()
        if event is None:
            return None
        payload = event.payload_json or {}
        if event.event_type == "dispatch_interrupted":
            if payload.get("previous_state") == "submitted":
                return _NEVER_SENT, "interrupted by a restart before it was sent"
            return "interrupted", "interrupted by a restart"
        kind = str(payload.get("error_type") or "")
        return (_NEVER_SENT if kind == "NotSentError" else kind), str(payload.get("error") or "")

    async def _findings(self, run_id: str) -> list[tuple[str, dict[str, Any]]]:
        """(seat, counts) of each pre-pass seat whose findings this run collected (issue 577)."""
        async with open_session(self._state.sessionmaker) as session:
            run = await get_run(session, run_id)
            return [(s.seat, dict(s.outcome or {})) for s in run.steps if s.state == "found"] if run else []

    async def _finish(self, snap: _Snapshot, state: str, reason: str | None) -> None:
        """End the run, if nobody moved it since this tick read it (a cancel wins).
        A run approved by a posted APPROVED review goes to the merge gate instead, when its repo merges.
        Collected findings (issue 577) are named in the reason, and one about behaviour
        turns an approval into `changes`, so it never reaches the gate."""
        if state in ("approved", "changes") and (findings := await self._findings(snap.run_id)):
            if state == "approved" and any(blocking(counts) for _, counts in findings):
                state = "changes"
            reason = reason or "; ".join(_findings_line(seat, counts) for seat, counts in findings)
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
        await self._fire_rules(snap.run_id)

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
            approving = [
                s for s in run.steps if s.state == "passed" and (s.outcome or {}).get("verdict") == "APPROVED"
            ]
            approvers = [self._cfg.review_logins.get(s.seat, "") for s in approving]
            # Where the base update (issue 499) is recorded: the last approving step.
            update_idx = approving[-1].idx if approving else None
            record = dict((approving[-1].outcome or {}).get("base_update") or {}) if approving else {}
            seats = list(run.seats)
        repo_cfg = self._cfg.repos.get(repo)
        if repo_cfg is None or not repo_cfg.merge:
            await self._end_merge(run_id, "unmerged", "merge turned off for the repo before the gate ran")
            return
        waited = (now - since).total_seconds() if since is not None else 0.0
        late = waited > self._cfg.ci_timeout_s
        if record:
            await self._gate_updated(
                run_id, repo, pr, sha, record, update_idx, seats, repo_cfg, now, waited, late
            )
            return
        if not await self._ci_green(run_id, repo, sha, waited, late, None):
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
            changes = await self._gh.base_changes(repo, pr, sha)
            moved = base_overlap(changes, *await self._gh.pr_files(repo, pr))
        except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
            await self._gate_unreadable(run_id, exc, "the base's changes", waited, late)
            return
        if moved is not None:
            if repo_cfg.update_branch and update_idx is not None:
                await self._update_branch(
                    run_id, repo, pr, sha, changes.ref, moved, update_idx, now, waited, late
                )
            else:
                await self._end_merge(run_id, "unmerged", moved[:300])
            return
        await self._merge_pinned(run_id, repo, pr, sha, repo_cfg.merge_method, waited, late)

    async def _ci_green(
        self, run_id: str, repo: str, sha: str, waited: float, late: bool, say: int | None
    ) -> bool:
        """Whether CI is green at `sha` for the gate to go on. A red run, or one not
        done within ci_timeout_s, ends the run; pending or unreadable waits. `say`:
        the PR to comment on when it ends the run, if any."""
        repo_cfg = self._cfg.repos.get(repo)
        if repo_cfg is None or repo_cfg.ci != "github":
            return True
        try:
            state, names = ci_state(*await self._gh.ci(repo, sha))
        except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
            await self._gate_unreadable(run_id, exc, "CI", waited, late, say)
            return False
        if state == "failure":
            await self._end_merge(run_id, "unmerged", f"CI failed at {sha[:12]}: {names}"[:300], say)
            return False
        if state == "pending":
            if late:
                await self._end_merge(
                    run_id, "unmerged", f"CI not green within {self._cfg.ci_timeout_s:.0f}s: {names}"[:300], say
                )
            else:
                log.info("review.ci_waiting", run_id=run_id, waiting=names)
            return False
        return True

    # -- the base update (issue 499)

    async def _update_branch(
        self, run_id: str, repo: str, pr: int, sha: str, ref: str, moved: str, idx: int, now: datetime,
        waited: float, late: bool,
    ) -> None:
        """The gate refused `sha` because the base `ref` moved under it: ask GitHub
        to merge the base into the PR branch, pinned to `sha`, and record that the
        run did, with the base tip it updated against. The gate then follows the
        new head (_gate_updated)."""
        try:
            base = await self._gh.branch_head(repo, ref)
        except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
            await self._gate_unreadable(run_id, exc, "the base's head", waited, late, pr)
            return
        if not await self._claim(run_id):
            return
        try:
            await self._gh.update_branch(repo, pr, sha)
        except Exception as exc:  # noqa: BLE001 -- sorted below
            status = _hard_status(exc)
            if status is None and not late:
                log.warning("review.update_branch_failed", run_id=run_id, error=repr(exc))
                return
            if status is None:
                # An outage, not a refusal: the update may even have landed with
                # its reply lost. The run ends; it never merges what it didn't follow.
                why = (
                    f"{moved}; the call to update the branch failed for {waited:.0f}s ({exc!r}), so cabal "
                    "can't tell whether GitHub updated it, and stopped"
                )
            else:
                why = (
                    f"{moved}; GitHub refused to update the branch (HTTP {status} {_message(exc)}".rstrip()
                    + "): a conflict with the base, or a head that moved. cabal doesn't resolve conflicts"
                )
            await self._end_merge(run_id, "unmerged", why[:500], pr)
            return
        record = {"from": sha, "ref": ref, "base": base, "requested_at": now.isoformat(), "refused": moved[:300]}
        if not await self._write_update(run_id, idx, record, restart_clock=now):
            return
        log.info("review.branch_updated", run_id=run_id, repo=repo, pr=pr, sha=sha)

    async def _gate_updated(
        self, run_id: str, repo: str, pr: int, sha: str, record: dict[str, Any], idx: int | None,
        seats: list[str], repo_cfg: ReviewRepoConfig, now: datetime, waited: float, late: bool,
    ) -> None:
        """The gate after a base update: find the head GitHub made, decide whether
        the approval at `sha` covers it, wait for CI there, then merge it pinned to
        it. Every wait is bounded by ci_timeout_s from the update request."""
        assert idx is not None
        try:
            head = await self._gh.head_sha(repo, pr)
        except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
            await self._gate_unreadable(run_id, exc, "the PR's head", waited, late, pr)
            return
        new = record.get("to")
        if new is None:
            if head == sha:  # GitHub makes the merge commit after its 202
                if late:
                    await self._end_merge(
                        run_id, "unmerged",
                        f"asked GitHub to update the branch, and the head was still {sha[:12]} after "
                        f"{self._cfg.ci_timeout_s:.0f}s",
                        pr,
                    )
                else:
                    log.info("review.update_waiting", run_id=run_id)
                return
            try:
                parents = await self._gh.commit_parents(repo, head)
            except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
                await self._gate_unreadable(run_id, exc, "the new head's parents", waited, late, pr)
                return
            # The update is a merge commit whose first parent is the approved head.
            if len(parents) != 2 or parents[0] != sha:
                await self._end_merge(
                    run_id, "unmerged",
                    f"the head moved to {head[:12]} after the base update, and it isn't the update's merge "
                    f"of the base into {sha[:12]}",
                    pr,
                )
                return
            # And its second parent is the base: the tip the update was asked
            # against, or a later one, reachable from the base branch. A merge
            # someone made by hand of anything else is refused.
            if parents[1] != record.get("base"):
                ref = str(record.get("ref") or "")
                try:
                    on_base = bool(ref) and await self._gh.on_branch(repo, ref, parents[1])
                except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
                    await self._gate_unreadable(run_id, exc, "the new head's second parent", waited, late, pr)
                    return
                if not on_base:
                    await self._end_merge(
                        run_id, "unmerged",
                        f"the head moved to {head[:12]} after the base update, a merge into {sha[:12]} of "
                        f"{parents[1][:12]}, which isn't on {ref or 'the base branch'}",
                        pr,
                    )
                    return
            new = head
            record["to"] = new
            if not await self._write_update(run_id, idx, record):
                return
        elif head != new:
            await self._end_merge(
                run_id, "unmerged", f"the head moved from {new[:12]} to {head[:12]} after the base update", pr
            )
            return
        # Does the approval at `sha` cover `new`? Once per update: it can't change.
        if record.get("diff") is None:
            try:
                why = diff_change(await self._gh.pr_diff(repo, pr, sha), await self._gh.pr_diff(repo, pr, new))
            except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
                await self._gate_unreadable(run_id, exc, "the PR's diff", waited, late, pr)
                return
            if why is not None:
                await self._requeue(run_id, repo, pr, sha, new, seats, why)
                return
            record["diff"] = "same"
            if not await self._write_update(run_id, idx, record):
                return
        if not await self._ci_green(run_id, repo, new, waited, late, pr):
            return
        # The approval is cabal's record of a review at `sha`. A branch rule that
        # dismisses stale approvals dismisses it on the update, so a dismissal
        # doesn't stop the merge here; a change request at either head does.
        try:
            reviews = await self._gh.reviews(repo, pr)
        except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
            await self._gate_unreadable(run_id, exc, "reviews", waited, late, pr)
            return
        blocked = changes_requested(reviews, sha) or changes_requested(reviews, new)
        if blocked is not None:
            await self._end_merge(run_id, "unmerged", blocked[:300], pr)
            return
        # One update per approval: a base that moved again since stops the run.
        try:
            moved = base_overlap(await self._gh.base_changes(repo, pr, new), *await self._gh.pr_files(repo, pr))
        except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
            await self._gate_unreadable(run_id, exc, "the base's changes", waited, late, pr)
            return
        if moved is not None:
            await self._end_merge(
                run_id, "unmerged",
                f"{moved} (the base moved again after cabal updated the branch once, to {new[:12]}; "
                "it updates a branch at most once per approval)"[:500],
                pr,
            )
            return
        await self._merge_pinned(
            run_id, repo, pr, new, repo_cfg.merge_method, waited, late,
            note=f" after a base update to {new[:12]}, approval at {sha[:12]}",
        )

    async def _requeue(
        self, run_id: str, repo: str, pr: int, sha: str, new: str, seats: list[str], why: str
    ) -> None:
        """The base update changed the PR's own diff: the approval at `sha` doesn't
        cover `new`. Queue an ordinary review of `new` and end this run. The run is
        claimed in the same transaction as the insert, so a cancel that landed
        during the diff reads wins and nothing is queued."""
        try:
            async with open_session(self._state.sessionmaker) as session:
                claimed = await session.execute(
                    update(ReviewRun)
                    .where(ReviewRun.id == run_id, ReviewRun.state == "merging")
                    .values(version=ReviewRun.version + 1)
                )
                if claimed.rowcount != 1:  # type: ignore[attr-defined]
                    log.info("review.requeue_dropped", run_id=run_id)
                    return
                opened = (await session.execute(
                    select(ReviewRun.pr_opened_at).where(ReviewRun.id == run_id)
                )).scalar_one_or_none()
                queued, _ = await create_run(
                    session, repo=repo, pr=pr, sha=new, seats=seats,
                    requested_by=f"base-update:{run_id}", trigger="base_update", pr_opened_at=opened,
                )
                queued_id = queued.id
        except InvalidRun as exc:
            await self._end_merge(
                run_id, "unmerged",
                f"the base update to {new[:12]} changed the PR's diff ({why}), and a review of it couldn't "
                f"be queued: {exc}"[:500],
                pr,
            )
            return
        await self._end_merge(
            run_id, "unmerged",
            f"the base update to {new[:12]} changed the PR's diff ({why}); queued review run {queued_id} "
            f"of {new[:12]}"[:500],
            pr,
        )

    async def _write_update(
        self, run_id: str, idx: int, record: dict[str, Any], *, restart_clock: datetime | None = None
    ) -> bool:
        """Save the base-update record on the approving step, if the run is still
        merging. `restart_clock` restarts the gate's wait there, so the new head
        gets a full ci_timeout_s."""
        values: dict[str, Any] = {"version": ReviewRun.version + 1}
        if restart_clock is not None:
            values["updated_at"] = restart_clock
        async with open_session(self._state.sessionmaker) as session:
            done = await session.execute(
                update(ReviewRun).where(ReviewRun.id == run_id, ReviewRun.state == "merging").values(**values)
            )
            if done.rowcount != 1:  # type: ignore[attr-defined]
                log.info("review.update_dropped", run_id=run_id)
                return False
            step = (
                await session.execute(
                    select(ReviewStep).where(ReviewStep.run_id == run_id, ReviewStep.idx == idx)
                )
            ).scalar_one()
            step.outcome = {**(step.outcome or {}), "base_update": dict(record)}
        return True

    async def _claim(self, run_id: str) -> bool:
        """Claim the run before a write to GitHub: a cancel that landed during the
        reads has moved it off `merging`, and wins. (updated_at stays: it times the wait.)"""
        async with open_session(self._state.sessionmaker) as session:
            claimed = await session.execute(
                update(ReviewRun)
                .where(ReviewRun.id == run_id, ReviewRun.state == "merging")
                .values(version=ReviewRun.version + 1)
            )
        if claimed.rowcount != 1:  # type: ignore[attr-defined]
            log.info("review.merge_dropped", run_id=run_id)
            return False
        return True

    async def _merge_pinned(
        self, run_id: str, repo: str, pr: int, sha: str, method: str, waited: float, late: bool, note: str = ""
    ) -> None:
        """Merge the PR pinned to `sha`, and end the run with the result. `note`
        is said after "merged as <sha>"."""
        # A comment goes on the PR only on the base-update path, where the run
        # did something to the branch that its author should hear about.
        said = pr if note else None
        try:
            refused = await self._merge_refusal(run_id, repo, pr, sha)
        except _CheckUnreadable as exc:
            await self._gate_unreadable(run_id, exc.cause, exc.what, waited, late, said)
            return
        except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
            await self._gate_unreadable(run_id, exc, "the merge checks", waited, late, said)
            return
        if refused:
            # An earlier merge call may have landed with its reply lost: its issue is now
            # closed, which reads as a refusal here. The PR is then merged, and the run
            # must say so.
            done = await self._merged_already(repo, pr, sha)
            if done is not None:
                await self._end_merge(
                    run_id, "merged", f"merged as {done[:12]}{note} (found before the merge checks)"[:300], said
                )
            else:
                await self._end_merge(run_id, "unmerged", refused[:300], said)
            return
        if not await self._claim(run_id):
            return
        try:
            merged = await self._gh.merge(repo, pr, sha, method)
        except Exception as exc:  # noqa: BLE001 -- sorted below
            status = _hard_status(exc)
            if status is not None or late:
                # Before ending the run unmerged, ask whether a merge call landed
                # with its reply lost (this one, or an earlier one GitHub now
                # refuses): the PR is then merged, and the run must say so.
                done = await self._merged_already(repo, pr, sha)
                if done is not None:
                    seen = f"HTTP {status}" if status is not None else repr(exc)
                    await self._end_merge(
                        run_id, "merged", f"merged as {done[:12]}{note} (found after {seen})"[:300], said
                    )
                elif status is not None:
                    await self._end_merge(
                        run_id, "unmerged", f"GitHub refused the merge: HTTP {status} {_message(exc)}"[:300], said
                    )
                else:
                    await self._end_merge(
                        run_id, "unmerged", f"merge failed for {waited:.0f}s: {exc!r}"[:300], said
                    )
            else:
                log.warning("review.merge_failed", run_id=run_id, error=repr(exc))
            return
        await self._end_merge(run_id, "merged", f"merged as {merged[:12]}{note}"[:300], said)

    async def _merge_refusal(self, run_id: str, repo: str, pr: int, sha: str) -> str:
        """Why this PR may not merge yet beyond its approval, CI and base (issue 556),
        or "" if nothing stops it. Raises _CheckUnreadable, naming the read, when one fails."""
        repo_cfg = self._cfg.repos.get(repo)
        if repo_cfg is None:
            return ""
        problems: list[str] = []
        if repo_cfg.concordance_seat:
            try:
                missing = await self._concordance_missing(repo, pr, sha, repo_cfg.concordance_seat)
            except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
                raise _CheckUnreadable("the PR's earlier review runs", exc) from exc
            if missing:
                problems.append(missing)
        if repo_cfg.check_closing:
            try:
                body, bound = await self._gh.closing(repo, pr)
            except Exception as exc:  # noqa: BLE001 -- sorted by _gate_unreadable
                raise _CheckUnreadable("the PR's closing issues", exc) from exc
            problems += closing_problems(body, repo, bound)
        if problems:
            log.warning("review.merge_refused", run_id=run_id, repo=repo, pr=pr, problems=problems)
        return "; ".join(problems)

    async def _concordance_missing(self, repo: str, pr: int, sha: str, seat: str) -> str:
        """From round 3 on, `seat` must have passed in a run of this PR at round 2 or
        later (REVIEW-PROCESS §4 rule 5: the body becomes the squash commit message)."""
        async with open_session(self._state.sessionmaker) as session:
            current = await find_run(session, repo, pr, sha)
            earlier = await earlier_runs(session, repo, pr, sha, current.pr_opened_at if current else None)
            runs = [*reversed(earlier), *([current] if current is not None else [])]
            if len(runs) < 3:
                return ""
            ok = any(s.seat == seat and s.state == "passed" for r in runs[1:] for s in r.steps)
        return "" if ok else f"round {len(runs)} and no passing {seat} step since round 2 (concordance_seat)"

    async def _gate_unreadable(
        self, run_id: str, exc: Exception, what: str, waited: float, late: bool, say: int | None = None
    ) -> None:
        status = _hard_status(exc)
        if status is not None:
            await self._end_merge(run_id, "unmerged", f"{what} unreadable: HTTP {status}", say)
        elif late:
            await self._end_merge(run_id, "unmerged", f"{what} unreadable for {waited:.0f}s: {exc!r}"[:300], say)
        else:
            log.warning("review.gate_unreadable", run_id=run_id, what=what, error=repr(exc))

    async def _merged_already(self, repo: str, pr: int, sha: str) -> str | None:
        try:
            return await self._gh.merged_as(repo, pr, sha)
        except Exception as exc:  # noqa: BLE001 -- the refusal stands
            log.warning("review.merged_check_failed", repo=repo, pr=pr, error=repr(exc))
            return None

    async def _end_merge(self, run_id: str, state: str, reason: str, say: int | None = None) -> None:
        """End a `merging` run. `merged` is recorded even over a cancel that came
        in during the merge call: the PR is merged, and the run must say so.
        With `say`, the reason is also left as a comment on that PR (the base
        update's path, issue 499)."""
        allowed = ("merging", "canceled") if state == "merged" else ("merging",)
        async with open_session(self._state.sessionmaker) as session:
            done = await session.execute(
                update(ReviewRun)
                .where(ReviewRun.id == run_id, ReviewRun.state.in_(allowed))
                .values(state=state, reason=reason, version=ReviewRun.version + 1, updated_at=datetime.now(UTC))
            )
            repo = (await session.execute(select(ReviewRun.repo).where(ReviewRun.id == run_id))).scalar_one_or_none()
        if done.rowcount != 1:  # type: ignore[attr-defined]
            return  # canceled meanwhile, before anything was merged
        log.info("review.merge_gate", run_id=run_id, state=state, reason=reason)
        if say is not None and repo is not None:
            verb = "merged this PR" if state == "merged" else "didn't merge this PR"
            try:
                await self._gh.comment(repo, say, f"cabal {verb} (review run {run_id}): {reason}.")
            except Exception as exc:  # noqa: BLE001 -- the run and the log line still have it
                log.warning("review.gate_comment_failed", run_id=run_id, error=repr(exc))
        await self._notify(run_id)
        await self._fire_rules(run_id)

    async def _cleanup(self, workspace: str | None) -> None:
        """Run `cleanup_command` on a step's workspace. A failure is logged, and
        recorded on the outcome of the step that holds the workspace as
        `cleanup: {ok: false, rc, error, workspace}`, so `cbl review show` shows
        the leaked checkout (issue 476). The record is a courtesy: if it can't be
        written, the log line still has it and the step goes on."""
        if not workspace or not self._cfg.cleanup_command:
            return
        rc, _out, err = await self._run_command(_fill(self._cfg.cleanup_command, workspace=workspace), limit_s=120.0)
        if rc == 0:
            return
        error = err.strip()[-300:]
        log.warning("review.cleanup_failed", workspace=workspace, rc=rc, error=error)
        record = {"ok": False, "rc": rc, "error": error, "workspace": workspace}
        try:
            async with open_session(self._state.sessionmaker) as session:
                step = (
                    await session.execute(
                        select(ReviewStep)
                        .where(ReviewStep.workspace == workspace)
                        .order_by(ReviewStep.started_at.desc().nulls_last())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if step is not None:
                    step.outcome = {**(step.outcome or {}), "cleanup": record}
        except Exception as exc:  # noqa: BLE001 -- the log line above has the failure
            log.warning("review.cleanup_unrecorded", workspace=workspace, error=repr(exc))

    async def _notify(self, run_id: str, extra: dict[str, Any] | None = None) -> None:
        """Run `notify_command` with the run's JSON on stdin, plus `extra`'s keys
        (a label the watch loop ignored adds `event` and `note`, issue 505)."""
        if not self._cfg.notify_command:
            return
        from cabal.core.reviews import to_dict

        async with open_session(self._state.sessionmaker) as session:
            run = await get_run(session, run_id)
            body = json.dumps({**to_dict(run), **(extra or {})}).encode() if run is not None else b"{}"
        rc, _out, err = await self._run_command(self._cfg.notify_command, stdin=body, limit_s=60.0)
        if rc != 0:
            log.warning("review.notify_failed", run_id=run_id, rc=rc, error=err.strip()[-300:])

    # -- the rules table (issue 456)

    def _stop_paths(self) -> tuple[Path, Path]:
        data_dir = getattr(self._state, "data_dir", None) or Path("data")
        return rules.stop_paths(self._cfg.stop_file, self._cfg.stop_dir, Path(data_dir))

    async def _write_rule_state(self, run_id: str, state: dict[str, Any]) -> None:
        """Replace the run's `rule_state`. Not a move of the run: `version` and
        `updated_at` (the end time the reconcile window counts from) stay."""
        async with open_session(self._state.sessionmaker) as session:
            await session.execute(
                update(ReviewRun).where(ReviewRun.id == run_id).values(rule_state=state)
                .execution_options(synchronize_session=False)
            )

    async def _reconcile_rules(self, now: datetime) -> None:
        """Fire the rules of ended runs that have no dispatched task: a restart
        between the end and the dispatch, a dispatch that failed and has attempts
        left. A run with no record is looked at only if it ended within
        `rules_window_s`. A run with a record (held by a stop, or an attempt that
        failed or was cut short) is looked at however long ago it ended, so a stop
        of any length, or a failure after one, still fires it or reports it."""
        if not self._cfg.on:
            return
        cutoff = now - timedelta(seconds=self._cfg.rules_window_s)
        async with open_session(self._state.sessionmaker) as session:
            rows = (
                await session.execute(
                    # SQL narrows to recent runs and runs with a record. A retried run's
                    # rule_state is stored as JSON null, not SQL NULL, so it is read here
                    # too, and the loop below skips it unless it is recent (issue 552).
                    select(ReviewRun.id, ReviewRun.rule_state, ReviewRun.updated_at).where(
                        ReviewRun.state.in_(sorted(rules.RULE_STATES)),
                        or_(ReviewRun.updated_at >= cutoff, ReviewRun.rule_state.is_not(None)),
                    )
                )
            ).all()
        for run_id, state, updated in rows:
            if state and (state.get("dispatched") or state.get("gave_up")):
                continue
            recent = (_aware(updated) or now) >= cutoff
            if recent or state:
                await self._fire_rules(run_id, now)

    async def _fire_rules(self, run_id: str, now: datetime | None = None) -> None:
        """Apply the first matching `[[review.on]]` row to an ended run, at most
        once. Never raises: the run has ended whatever the rule does."""
        if not self._cfg.on:
            return
        try:
            await self._fire_rules_inner(run_id, now or datetime.now(UTC))
        except Exception as exc:  # noqa: BLE001 -- the run's end must not fail on a rule
            log.warning("review.rule_error", run_id=run_id, error=repr(exc))

    async def _fire_rules_inner(self, run_id: str, now: datetime) -> None:
        from cabal.core.reviews import to_dict

        async with open_session(self._state.sessionmaker) as session:
            run = await get_run(session, run_id)
            body = to_dict(run) if run is not None else None
        if body is None:
            return
        rec: dict[str, Any] = dict(body.get("rule_state") or {})
        if rec.get("dispatched") or rec.get("gave_up"):
            return
        row = rules.first_match(self._cfg.on, body)
        if row is None:
            return
        stop = rules.active_stop(*self._stop_paths(), body["repo"])
        if stop is not None:
            held = stop.as_record()
            before = rec.get("held") or {}
            if before.get("path") != held["path"] or before.get("by") != held["by"]:
                log.info("review.rule_held", run_id=run_id, row=row, **held)
                await self._write_rule_state(run_id, {**rec, "row": row, "held": {**held, "held_at": now.isoformat()}})
            return
        task_id = rec.get("task_id") or str(uuid.uuid4())
        attempts = int(rec.get("attempts", 0))
        if rec.get("task_id"):
            # An earlier attempt got as far as planning this id. If the task exists
            # the dispatch happened and only its record was lost.
            async with open_session(self._state.sessionmaker) as session:
                existing = await session.get(Conversation, task_id)
            if existing is not None:
                log.info("review.rule_already_dispatched", run_id=run_id, row=row, task_id=task_id)
                await self._write_rule_state(run_id, {**rec, "row": row, "held": None, "dispatched": True})
                return
        if attempts >= self._cfg.rules_max_attempts:
            await self._rule_gave_up(run_id, {**rec, "row": row, "task_id": task_id})
            return
        attempts += 1
        rec = {
            "row": row, "task_id": task_id, "attempts": attempts, "held": None, "dispatched": False,
            "fired_at": rec.get("fired_at") or now.isoformat(), "last_error": None,
        }
        # Before the dispatch: a crash after this line is found by the reconcile pass.
        await self._write_rule_state(run_id, rec)
        try:
            await self._dispatch_rule(self._cfg.on[row], row, body, task_id)
        except Exception as exc:  # noqa: BLE001 -- recorded; retried by the tick up to the cap
            error = f"{type(exc).__name__}: {exc}"[:300]
            log.warning("review.rule_failed", run_id=run_id, row=row, attempt=attempts, error=error)
            rec["last_error"] = error
            await self._write_rule_state(run_id, rec)
            if attempts >= self._cfg.rules_max_attempts:
                await self._rule_gave_up(run_id, rec)
            return
        rec["dispatched"] = True
        await self._write_rule_state(run_id, rec)
        log.info("review.rule_fired", run_id=run_id, row=row, task_id=task_id, attempt=attempts)

    async def _rule_gave_up(self, run_id: str, rec: dict[str, Any]) -> None:
        rec = {**rec, "gave_up": True}
        await self._write_rule_state(run_id, rec)
        note = (
            f"rule {rec.get('row')} failed {rec.get('attempts', 0)} time(s) and was dropped; "
            f"last error: {rec.get('last_error')}"
        )
        log.warning("review.rule_gave_up", run_id=run_id, note=note)
        await self._notify(run_id, extra={"event": "rule_failed", "note": note})

    async def _dispatch_rule(self, rule: ReviewRule, row: int, run: dict[str, Any], task_id: str) -> None:
        """Fill the rule's template and queue it for the target through the
        Scheduler, due now. The task id is the one the record names."""
        from cabal.core.a2a.inbound import CONCURRENCY_KEY_MAX
        from cabal.core.routes._dispatch_auth import DispatchRefusal, review_dispatch_token
        from cabal.core.scheduler import group_members

        template = Path(rule.do.template).expanduser()
        if not template.is_absolute():
            template = Path(getattr(self._state, "data_dir", None) or ".") / template
        try:
            text = template.read_text()
        except OSError as exc:
            raise rules.RuleError(f"template {template} unreadable: {exc}") from exc
        brief = rules.fill_template(text, rules.run_values(run))
        key = rules.concurrency_key(rule.do.key, run)
        if key is not None and len(key) > CONCURRENCY_KEY_MAX:
            raise rules.RuleError(f"concurrency key {key!r} is longer than {CONCURRENCY_KEY_MAX}")
        target, group = rule.do.dispatch, None
        if target.startswith("group:"):
            group = target[len("group:"):]
            members = group_members(self._state, group)
            if not members:
                raise rules.RuleError(f"{group!r} is not a group in [groups]")
            target = members[0]
        token, claims = await review_dispatch_token(self._state, target, self._cfg.dispatch_sub)
        if isinstance(token, DispatchRefusal):
            raise rules.RuleError(f"dispatch refused: {token.message}")
        # The task may wait a long time (a busy group, a held key). `iat` is the
        # schedule time, so a revocation cutoff after it refuses the task at its
        # start, as for any scheduled task. No `exp`: the claims are the engine's
        # own, not a caller's token, and a queue wait has no natural bound.
        claims = {**claims, "iat": int(datetime.now(UTC).timestamp())}
        metadata = inbound_metadata({"cabal_concurrency_key": key} if key else None, operator=True)
        metadata.update({"review_run": run["id"], "review_rule": row})
        if group is not None:
            metadata.update({"cabal_group": group, "cabal_group_brief": brief})
        else:
            metadata["cabal_brief"] = brief
        message = Message(role="user", parts=[TextPart(text=brief)])
        task = Task(
            **{
                "id": task_id,
                "contextId": str(uuid.uuid4()),
                "status": TaskStatus(state="submitted", message=message),
                "metadata": metadata,
            }
        )
        try:
            await self._state.dispatch_router.schedule(
                target_agent=target, task=task, caller_jwt=token, not_before=datetime.now(UTC),
                claims=claims, target_group=group,
            )
        except Exception as exc:
            raise rules.RuleError(f"dispatch failed: {exc}") from exc
        scheduler = getattr(self._state, "scheduler", None)
        if scheduler is not None:
            scheduler.wake()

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

    def abort_task(
        self, task_id: str | None, reason: str, *, run_id: str | None = None, idx: int | None = None,
        now: datetime | None = None,
    ) -> int:
        """Signal a seat's running task to stop, through the abort graph (the
        same path as POST /admin/tasks/{id}/abort). 0 if it isn't running.

        The signal ends a task whose seat runs here, and for a seat over HTTP
        the router sends the agent a cancel (issue 508), and the task stays
        live unless the agent confirms. So the task is also kept until
        _check_seats sees it end,
        or says the abort didn't take (issue 503). `run_id` and `idx` name the
        step to mark; without them the check only logs."""
        if not task_id:
            return 0
        signalled = int(self._state.dispatch_router.abort_coordinator.abort(task_id, reason=reason))
        if signalled:
            log.info("review.seat_aborted", task_id=task_id, reason=reason)
        known = self._aborts.get(task_id)
        self._aborts[task_id] = _Abort(
            run_id=run_id if run_id is not None else (known.run_id if known else None),
            idx=idx if idx is not None else (known.idx if known else None),
            reason=reason,
            at=now or datetime.now(UTC),
            run_ended=known.run_ended if known else False,
        )
        return signalled

    def _abort_step_task(self, snap: _Snapshot, reason: str, now: datetime) -> _Snapshot:
        """Abort the step's running task, and return the snapshot with the abort
        in the step's outcome (`aborts`), for the write that ends or retries the
        step to keep (issue 503)."""
        step = snap.step
        assert step is not None and step.task_id
        self.abort_task(step.task_id, reason, run_id=snap.run_id, idx=step.idx, now=now)
        outcome = _with_abort(dict(step.outcome or {}), step.task_id, reason, now)
        return replace(snap, step=replace(step, outcome=outcome))

    # -- seat tasks the engine let go of (issue 503)

    async def _check_seats(self, now: datetime) -> None:
        """Abort the live tasks `_abort_let_go` finds, check that each abort
        took, and flag a task that runs far past `step_timeout_s`."""
        try:
            await self._abort_let_go(now)
            await self._check_aborts(now)
            await self._check_overdue(now)
        except Exception as exc:  # noqa: BLE001 -- a check, never a reason to stop the tick
            log.warning("review.seat_check_failed", error=repr(exc))

    async def _abort_let_go(self, now: datetime) -> None:
        """A live task that a run no longer waits on is told to stop: one named
        by a step that isn't running in a running run (the run stopped, was
        canceled or failed with the seat still working), or one this engine
        already aborted (a timed-out attempt) whose run has since ended without
        that step passing. The second signal is a no-op in the abort graph, but
        the step records why the run let the task go, and the grace starts
        again. A step that passed on a late review (issue 500) keeps the
        abort it had."""
        from sqlalchemy import or_

        async with open_session(self._state.sessionmaker) as session:
            named = (
                await session.execute(
                    select(ReviewStep.task_id, ReviewStep.run_id, ReviewStep.idx, ReviewRun.state, ReviewStep.state)
                    .join(ReviewRun, ReviewRun.id == ReviewStep.run_id)
                    .join(Conversation, Conversation.task_id == ReviewStep.task_id)
                    .where(
                        Conversation.state.in_(_LIVE_TASK),
                        or_(ReviewRun.state != "running", ReviewStep.state != "running"),
                    )
                )
            ).all()
            owners = {str(t): (str(r), int(i), str(rs), str(ss)) for t, r, i, rs, ss in named}
            loose = [t for t, a in self._aborts.items() if t not in owners and a.run_id and a.idx is not None]
            live_loose = set(
                (
                    await session.execute(
                        select(Conversation.task_id).where(
                            Conversation.task_id.in_(loose), Conversation.state.in_(_LIVE_TASK)
                        )
                    )
                ).scalars()
            ) if loose else set()
            for task_id in live_loose:
                abort = self._aborts[task_id]
                found = (
                    await session.execute(
                        select(ReviewRun.state, ReviewStep.state)
                        .join(ReviewRun, ReviewRun.id == ReviewStep.run_id)
                        .where(ReviewStep.run_id == abort.run_id, ReviewStep.idx == abort.idx)
                    )
                ).first()
                if found is not None:
                    assert abort.run_id is not None and abort.idx is not None
                    owners[task_id] = (abort.run_id, abort.idx, str(found[0]), str(found[1]))
        for task_id, (run_id, idx, run_state, step_state) in owners.items():
            known = self._aborts.get(task_id)
            ended = run_state != "running"
            if known is not None and (known.run_ended or not ended or step_state in _REPORTED):
                continue  # already told, and nothing has changed since
            reason = f"review run {run_state}" if ended else "review step ended"
            self.abort_task(task_id, reason, run_id=run_id, idx=idx, now=now)
            self._aborts[task_id].run_ended = ended
            await self._mark(run_id, idx, lambda o, t=task_id, r=reason: _with_abort(o, t, r, now))

    async def _check_aborts(self, now: datetime) -> None:
        """Each aborted task that has ended is dropped, its step marked
        `took: true`. One still live `ABORT_GRACE_S` after the abort is logged
        once and its step marked `took: false`; it is kept, so a late end still
        flips the mark."""
        if not self._aborts:
            return
        async with open_session(self._state.sessionmaker) as session:
            live = set(
                (
                    await session.execute(
                        select(Conversation.task_id).where(
                            Conversation.task_id.in_(list(self._aborts)), Conversation.state.in_(_LIVE_TASK)
                        )
                    )
                ).scalars()
            )
        for task_id, abort in list(self._aborts.items()):
            if task_id not in live:
                del self._aborts[task_id]
                log.info("review.abort_took", task_id=task_id, run_id=abort.run_id, reason=abort.reason,
                         late=abort.reported)
                await self._mark_took(abort, task_id, True)
                continue
            waited = (now - abort.at).total_seconds()
            if waited > ABORT_GRACE_S and not abort.reported:
                abort.reported = True
                log.warning(
                    "review.abort_not_taken", task_id=task_id, run_id=abort.run_id, reason=abort.reason,
                    waited_s=round(waited),
                )
                await self._mark_took(abort, task_id, False)

    async def _check_overdue(self, now: datetime) -> None:
        """A task this engine dispatched (its caller is `dispatch_sub`) that is
        still live `OVERDUE_FACTOR * step_timeout_s` after its dispatch is
        logged once, and its step, if one is known, gets the task in
        `outcome.overdue`. Found by the task's row, so a task this engine never
        aborted (one let go before a restart of the engine) is found too. A
        flagged task that is no longer live is dropped from `_overdue`, whether
        or not it was aborted, so the set holds only live tasks."""
        bound = OVERDUE_FACTOR * self._cfg.step_timeout_s
        async with open_session(self._state.sessionmaker) as session:
            rows = (
                await session.execute(
                    select(Conversation.task_id, Conversation.target_agent, Conversation.created_at).where(
                        Conversation.caller_agent == self._cfg.dispatch_sub, Conversation.state.in_(_LIVE_TASK)
                    )
                )
            ).all()
            self._overdue &= {str(task_id) for task_id, _, _ in rows}
            fresh = []
            for task_id, seat, created in rows:
                dispatched = _aware(created)
                if task_id in self._overdue or dispatched is None:
                    continue
                age = (now - dispatched).total_seconds()
                if age > bound:
                    fresh.append((str(task_id), str(seat), age))
            steps = {
                str(t): (str(r), int(i))
                for t, r, i in (
                    await session.execute(
                        select(ReviewStep.task_id, ReviewStep.run_id, ReviewStep.idx).where(
                            ReviewStep.task_id.in_([t for t, _, _ in fresh])
                        )
                    )
                ).all()
            } if fresh else {}
        for task_id, seat, age in fresh:
            self._overdue.add(task_id)
            abort = self._aborts.get(task_id)
            where = (abort.run_id, abort.idx) if abort and abort.run_id and abort.idx is not None else steps.get(task_id)
            log.warning(
                "review.task_overdue", task_id=task_id, seat=seat, age_s=round(age),
                step_timeout_s=self._cfg.step_timeout_s, run_id=where[0] if where else None,
            )
            if where is not None:
                await self._mark(where[0], where[1], lambda o, t=task_id: _with_overdue(o, t))

    async def _mark_took(self, abort: _Abort, task_id: str, took: bool) -> None:
        if abort.run_id is None or abort.idx is None:
            return
        await self._mark(abort.run_id, abort.idx, lambda o: _with_took(o, task_id, took))

    async def _mark(self, run_id: str, idx: int, change: Any) -> None:
        """Rewrite one step's outcome with `change(outcome)`, read fresh."""
        async with open_session(self._state.sessionmaker) as session:
            current = (
                await session.execute(
                    select(ReviewStep.outcome).where(ReviewStep.run_id == run_id, ReviewStep.idx == idx)
                )
            ).scalar_one_or_none()
            outcome = change(json.loads(json.dumps(current or {})))
            await session.execute(
                update(ReviewStep).where(ReviewStep.run_id == run_id, ReviewStep.idx == idx).values(outcome=outcome)
            )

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


#: The kind `_failure` gives a task whose request never left cabal (issue 569).
_NEVER_SENT = "never_sent"


def _reached(outcome: dict[str, Any]) -> dict[str, Any]:
    """`outcome` without the not-reached clock (issue 569): the seat had a real outcome."""
    outcome.pop("unreached_since", None)
    outcome.pop("retry_after", None)
    return outcome


def _ended(state: str, failure: tuple[str, str] | None) -> str:
    """'task failed', with the dispatch's error when there is one (issue 569)."""
    if failure is None or not failure[1]:
        return f"task {state}"
    return f"task {state}: {failure[1]}"[:300]


def _with_abort(outcome: dict[str, Any], task_id: str, reason: str, at: datetime) -> dict[str, Any]:
    """`outcome` with an abort of `task_id` in `aborts` (issue 503): one entry
    per task, holding the latest reason and time. `took` comes later."""
    aborts = [dict(a) for a in outcome.get("aborts") or [] if a.get("task_id") != task_id]
    aborts.append({"task_id": task_id, "reason": reason, "at": at.isoformat()})
    return {**outcome, "aborts": aborts}


def _with_took(outcome: dict[str, Any], task_id: str, took: bool) -> dict[str, Any]:
    aborts = [dict(a) for a in outcome.get("aborts") or []]
    for entry in aborts:
        if entry.get("task_id") == task_id:
            entry["took"] = took
    return {**outcome, "aborts": aborts}


def _with_overdue(outcome: dict[str, Any], task_id: str) -> dict[str, Any]:
    return {**outcome, "overdue": sorted({*(outcome.get("overdue") or []), task_id})}


@dataclass
class _Abort:
    """A task the engine asked to stop and hasn't yet seen end (issue 503)."""

    run_id: str | None
    idx: int | None
    reason: str
    at: datetime
    # The abort was sent (again) after the task's run ended.
    run_ended: bool = False
    # review.abort_not_taken was logged and the step marked.
    reported: bool = False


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
    trigger: str = "cli"
    # (seat, task_id) of each earlier step that passed or found something, in order.
    reported: tuple[tuple[str, str], ...] = ()

    @classmethod
    def of(cls, run: ReviewRun, step: ReviewStep | None) -> _Snapshot:
        return cls(
            run_id=run.id,
            repo=run.repo,
            pr=run.pr,
            sha=run.sha,
            trigger=run.trigger or "cli",
            last_idx=max((s.idx for s in run.steps), default=-1),
            reported=tuple(
                (s.seat, s.task_id) for s in run.steps
                if s.state in _REPORTED and s.task_id and (step is None or s.idx < step.idx)
            ),
            step=None
            if step is None
            else _Step(
                idx=step.idx, seat=step.seat, state=step.state, task_id=step.task_id,
                workspace=step.workspace, started_at=step.started_at, outcome=step.outcome,
            ),
        )
