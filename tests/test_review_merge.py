"""The merge gate: a run approved by a posted APPROVED review is merged once CI is green
(cabal issue 399, step 5)."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from cabal.config.identity import ReviewConfig, ReviewRepoConfig
from cabal.core import reviews as store
from cabal.core.db import open_session
from cabal.core.review_engine import (
    COMPARE_FILE_CAP,
    PR_FILE_CAP,
    BaseChanges,
    CheckRun,
    GitHubREST,
    OpenPull,
    Review,
    ReviewEngine,
    base_overlap,
    ci_state,
)
from tests.test_review_engine import _drive, _prepare

SHA = "4cc6d008c35e6f21f8fb58140c17350bfa22ca1d"
MERGED = "d5ad1be5a266e20379e042805372b8e2f090e830"
REPO = "tenishai/techne-next"
GREEN = ([CheckRun("unit", "completed", "success"), CheckRun("docker", "completed", "skipped")], [("dco", "success")])


def _error(status: int, message: str = "") -> httpx.HTTPStatusError:
    request = httpx.Request("PUT", "https://api.github.com/x")
    return httpx.HTTPStatusError(
        "boom", request=request, response=httpx.Response(status, request=request, json={"message": message})
    )


class MergeGitHub:
    def __init__(self, ci: Any = GREEN, *, approve: bool = True) -> None:
        self.ci_result = ci
        self.merge_error: Exception | None = None
        self.already: str | None = None  # merged_as: the PR is already merged at the sha
        self.ci_reads = 0
        self.merges: list[tuple[str, int, str, str]] = []
        self.review_list = [Review("prudence-tenishai", "APPROVED", SHA, 7, "2026-11-13T12:00:00Z")] if approve else []
        self.changes: BaseChanges | Exception = BaseChanges("main", 0, frozenset(), True)
        self.files = frozenset({"src/app.py", "tests/test_app.py"})
        self.files_complete = True
        self.body = ""
        self.bound: dict[str, str] = {}
        self.closing_error: Exception | None = None

    async def closing(self, repo: str, pr: int) -> tuple[str, dict[str, str]]:
        if self.closing_error is not None:
            raise self.closing_error
        return self.body, dict(self.bound)

    async def head_sha(self, repo: str, pr: int) -> str:
        return SHA

    async def reviews(self, repo: str, pr: int) -> list[Review]:
        return list(self.review_list)

    async def open_pulls(self, repo: str) -> list[OpenPull]:
        return []

    async def remove_label(self, repo: str, pr: int, label: str) -> None:
        return None

    async def ci(self, repo: str, sha: str) -> tuple[list[CheckRun], list[tuple[str, str]]]:
        self.ci_reads += 1
        if isinstance(self.ci_result, Exception):
            raise self.ci_result
        return self.ci_result

    async def merged_as(self, repo: str, pr: int, sha: str) -> str | None:
        return self.already

    async def base_changes(self, repo: str, pr: int, sha: str) -> BaseChanges:
        if isinstance(self.changes, Exception):
            raise self.changes
        return self.changes

    async def pr_files(self, repo: str, pr: int) -> tuple[frozenset[str], bool]:
        return self.files, self.files_complete

    async def merge(self, repo: str, pr: int, sha: str, method: str) -> str:
        if self.merge_error is not None:
            raise self.merge_error
        self.merges.append((repo, pr, sha, method))
        return MERGED


def _engine(app: FastAPI, gh: MergeGitHub, repo: ReviewRepoConfig | None = None, **cfg: Any) -> ReviewEngine:
    cfg.setdefault("seat_kinds", {"echo": "github_review"})
    cfg.setdefault("review_logins", {"echo": "prudence-tenishai"})
    cfg.setdefault("prepare_command", _prepare("review it"))
    cfg.setdefault("repos", {REPO: repo if repo is not None else ReviewRepoConfig(merge=True)})
    return ReviewEngine(app_state=app.state, config=ReviewConfig(enabled=True, **cfg), github=gh)


async def _queue(app: FastAPI, seats: list[str] | None = None) -> str:
    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(session, repo=REPO, pr=139, sha=SHA, seats=seats or ["echo"])
        return run.id


async def _merging(app: FastAPI) -> str:
    """A run already approved (its one seat passed APPROVED) and handed to the gate."""
    from sqlalchemy import update

    from cabal.core.models import ReviewStep

    run_id = await _queue(app)
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        await store.set_state(session, run_id, expected_version=run.version, state="merging")
        await session.execute(
            update(ReviewStep)
            .where(ReviewStep.run_id == run_id)
            .values(state="passed", sha=SHA, outcome={"verdict": "APPROVED", "review_id": 7})
        )
    return run_id


async def _run(app: FastAPI, run_id: str) -> dict[str, Any]:
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        return store.to_dict(run)


# ---- the CI rule ----------------------------------------------------------------------


def test_ci_state() -> None:
    assert ci_state(*GREEN) == ("success", "")
    assert ci_state([], []) == ("pending", "no checks yet")
    assert ci_state([CheckRun("unit", "in_progress", None)], [("dco", "success")]) == ("pending", "unit")
    assert ci_state([], [("dco", "pending")]) == ("pending", "dco")
    assert ci_state([CheckRun("unit", "completed", "failure"), CheckRun("x", "queued", None)], []) == (
        "failure",
        "unit",
    )
    assert ci_state([CheckRun("unit", "completed", "cancelled")], []) == ("failure", "unit")
    assert ci_state([], [("dco", "error")]) == ("failure", "dco")


# ---- into the gate -------------------------------------------------------------------


async def test_an_approved_run_is_merged_at_its_sha(app: FastAPI) -> None:
    gh = MergeGitHub()
    engine = _engine(app, gh)
    run_id = await _queue(app)
    body = await _drive(app, engine, run_id, ticks=10)  # CI is green: the approving tick merges
    assert body["state"] == "merged" and body["reason"] == f"merged as {MERGED[:12]}"
    assert gh.merges == [(REPO, 139, SHA, "squash")]


async def test_merge_off_leaves_the_run_approved(app: FastAPI) -> None:
    gh = MergeGitHub()
    engine = _engine(app, gh, ReviewRepoConfig())
    body = await _drive(app, engine, await _queue(app), ticks=10)
    await engine.tick()
    assert (await _run(app, body["id"]))["state"] == "approved"
    assert gh.merges == [] and gh.ci_reads == 0


async def test_an_unlisted_repo_is_never_merged(app: FastAPI) -> None:
    gh = MergeGitHub()
    engine = _engine(app, gh, repos={})
    body = await _drive(app, engine, await _queue(app), ticks=10)
    assert body["state"] == "approved" and gh.merges == []


async def test_an_unposted_lgtm_is_never_merged(app: FastAPI) -> None:
    """A reply_review seat's LGTM approves the run, but nothing is on the PR, so
    the gate has no approval to merge on (issue 514)."""
    gh = MergeGitHub()
    engine = _engine(
        app, gh, seat_kinds={"echo": "reply_review"},
        prepare_command=_prepare("review\n## Verdict: LGTM"),
    )
    body = await _drive(app, engine, await _queue(app), ticks=10)
    await engine.tick()
    assert (await _run(app, body["id"]))["state"] == "approved"
    assert gh.merges == [] and gh.ci_reads == 0


async def test_a_prepass_only_run_is_never_merged(app: FastAPI) -> None:
    gh = MergeGitHub()
    engine = _engine(app, gh, seat_kinds={"echo": "prepass"}, prepare_command=_prepare("x\n## Verdict\n0 wrong"))
    body = await _drive(app, engine, await _queue(app), ticks=10)
    assert body["state"] == "approved"
    await engine.tick()
    assert gh.merges == []


# ---- the gate ------------------------------------------------------------------------


async def test_pending_ci_waits_then_gives_up(app: FastAPI) -> None:
    gh = MergeGitHub(([CheckRun("unit", "in_progress", None)], []))
    engine = _engine(app, gh, ci_timeout_s=600)
    run_id = await _merging(app)
    t0 = datetime.now(UTC)
    await engine.tick(now=t0 + timedelta(seconds=60))
    assert (await _run(app, run_id))["state"] == "merging"
    await engine.tick(now=t0 + timedelta(seconds=700))
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"] == "CI not green within 600s: unit"
    assert gh.merges == []


async def test_green_after_waiting_merges(app: FastAPI) -> None:
    gh = MergeGitHub(([], []))
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "merging"
    gh.ci_result = GREEN
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "merged"


async def test_failed_ci_ends_unmerged(app: FastAPI) -> None:
    gh = MergeGitHub(([CheckRun("unit (3.12)", "completed", "failure")], [("dco", "success")]))
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"] == f"CI failed at {SHA[:12]}: unit (3.12)"
    assert gh.merges == []


async def test_a_refused_merge_ends_unmerged_with_githubs_reason(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.merge_error = _error(409, "Head branch was modified. Review and try the merge again.")
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged"
    assert body["reason"] == "GitHub refused the merge: HTTP 409 Head branch was modified. Review and try the merge again."


@pytest.mark.parametrize("where", ["ci", "merge"])
async def test_an_outage_is_waited_out_within_the_timeout(app: FastAPI, where: str) -> None:
    gh = MergeGitHub()
    if where == "ci":
        gh.ci_result = _error(502)
    else:
        gh.merge_error = _error(502)
    engine = _engine(app, gh, ci_timeout_s=600)
    run_id = await _merging(app)
    t0 = datetime.now(UTC)
    await engine.tick(now=t0 + timedelta(seconds=60))
    assert (await _run(app, run_id))["state"] == "merging"
    await engine.tick(now=t0 + timedelta(seconds=700))
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and "for 7" in body["reason"]


async def test_a_403_reading_ci_ends_unmerged_at_once(app: FastAPI) -> None:
    gh = MergeGitHub(_error(403))
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"] == "CI unreadable: HTTP 403"


async def test_ci_none_merges_without_reading_ci(app: FastAPI) -> None:
    gh = MergeGitHub()
    engine = _engine(app, gh, ReviewRepoConfig(merge=True, ci="none", merge_method="rebase"))
    run_id = await _merging(app)
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "merged"
    assert gh.ci_reads == 0 and gh.merges == [(REPO, 139, SHA, "rebase")]


async def test_merge_turned_off_while_waiting_ends_unmerged(app: FastAPI) -> None:
    gh = MergeGitHub()
    engine = _engine(app, gh, ReviewRepoConfig(merge=False))
    run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"].startswith("merge turned off")
    assert gh.merges == []


async def test_a_merging_run_can_be_canceled(app: FastAPI) -> None:
    gh = MergeGitHub()
    engine = _engine(app, gh)
    run_id = await _merging(app)
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        assert await store.cancel_run(session, run, reason="hold it") == []
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "canceled"
    assert gh.merges == [] and gh.ci_reads == 0


async def test_the_gate_notifies(app: FastAPI) -> None:
    gh = MergeGitHub()
    engine = _engine(app, gh, notify_command=[sys.executable, "-c", "import sys; sys.stdin.read()"])
    seen: list[list[str]] = []
    real = engine._run_command

    async def recording(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        seen.append(argv)
        return await real(argv, **kw)

    engine._run_command = recording
    await _merging(app)
    await engine.tick()
    assert seen == [[sys.executable, "-c", "import sys; sys.stdin.read()"]]


# ---- the REST client ---------------------------------------------------------------------


async def test_the_rest_client_reads_ci_and_merges_pinned() -> None:
    import json

    from cabal.core.review_engine import GitHubREST

    seen: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        if request.url.path.endswith("/check-runs"):
            page = int(request.url.params["page"])
            runs = [{"name": f"c{page}-{i}", "status": "completed", "conclusion": "success"} for i in range(100)]
            return httpx.Response(200, json={"check_runs": runs if page == 1 else runs[:1]})
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"state": "success", "statuses": [{"context": "dco", "state": "success"}]})
        if request.method == "PUT":
            return httpx.Response(200, json={"sha": MERGED, "merged": True})
        return httpx.Response(500)

    gh = GitHubREST("https://api.example/", "t0k", transport=httpx.MockTransport(handler))
    try:
        runs, statuses = await gh.ci("o/r", SHA)
        assert len(runs) == 101 and statuses == [("dco", "success")]
        assert await gh.merge("o/r", 5, SHA, "squash") == MERGED
    finally:
        await gh.aclose()
    assert seen[-1] == ("PUT", "/repos/o/r/pulls/5/merge", {"sha": SHA, "merge_method": "squash"})


async def _cancel(app: FastAPI, run_id: str) -> None:
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        await store.cancel_run(session, run, reason="hold it")


class CancelingGitHub(MergeGitHub):
    """Cancels the run in the middle of one GitHub call."""

    def __init__(self, app: FastAPI, during: str, **kw: Any) -> None:
        super().__init__(**kw)
        self.app, self.during, self.run_id = app, during, ""

    async def ci(self, repo: str, sha: str) -> tuple[list[CheckRun], list[tuple[str, str]]]:
        if self.during == "ci":
            await _cancel(self.app, self.run_id)
        return await super().ci(repo, sha)

    async def merge(self, repo: str, pr: int, sha: str, method: str) -> str:
        if self.during == "merge":
            await _cancel(self.app, self.run_id)
        return await super().merge(repo, pr, sha, method)


async def test_a_cancel_while_ci_is_read_stops_the_merge(app: FastAPI) -> None:
    gh = CancelingGitHub(app, "ci")
    engine = _engine(app, gh)
    gh.run_id = await _merging(app)
    await engine.tick()
    assert (await _run(app, gh.run_id))["state"] == "canceled"
    assert gh.merges == []


async def test_a_cancel_while_ci_fails_stays_canceled(app: FastAPI) -> None:
    gh = CancelingGitHub(app, "ci", ci=([CheckRun("unit", "completed", "failure")], []))
    engine = _engine(app, gh)
    gh.run_id = await _merging(app)
    await engine.tick()
    assert (await _run(app, gh.run_id))["state"] == "canceled"


async def test_a_cancel_during_the_merge_call_still_records_merged(app: FastAPI) -> None:
    gh = CancelingGitHub(app, "merge")
    engine = _engine(app, gh)
    gh.run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, gh.run_id)
    assert body["state"] == "merged" and gh.merges == [(REPO, 139, SHA, "squash")]


# ---- Prudence, PR 427: the approval is read again before the merge ------------------


async def test_a_dismissed_approval_stops_the_merge(app: FastAPI) -> None:
    gh = MergeGitHub(([], []))
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()  # waiting on CI
    gh.review_list = [Review("prudence-tenishai", "DISMISSED", SHA, 7, "2026-11-13T12:00:00Z")]
    gh.ci_result = GREEN
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged"
    assert body["reason"] == f"prudence-tenishai's approval at {SHA[:12]} no longer stands"
    assert gh.merges == []


async def test_changes_requested_by_anyone_stops_the_merge(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.review_list.append(Review("rich", "CHANGES_REQUESTED", SHA, 8, "2026-11-13T13:00:00Z"))
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"] == f"changes requested at {SHA[:12]} by rich"
    assert gh.merges == []


async def test_a_later_approval_clears_an_earlier_change_request(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.review_list += [
        Review("rich", "CHANGES_REQUESTED", SHA, 8, "2026-11-13T13:00:00Z"),
        Review("rich", "APPROVED", SHA, 9, "2026-11-13T14:00:00Z"),
    ]
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "merged"


async def test_unreadable_reviews_wait_like_ci(app: FastAPI) -> None:
    class NoReviews(MergeGitHub):
        status = 502

        async def reviews(self, repo: str, pr: int) -> list[Review]:
            raise _error(self.status)

    gh = NoReviews()
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "merging"
    gh.status = 404
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"] == "reviews unreadable: HTTP 404"
    assert gh.merges == []


async def test_a_refusal_after_a_lost_merge_records_merged(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.merge_error = _error(405, "Pull Request is not mergeable")
    gh.already = MERGED
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "merged" and body["reason"] == f"merged as {MERGED[:12]} (found after HTTP 405)"


async def test_a_closed_issue_after_a_lost_merge_records_merged(app: FastAPI) -> None:
    # Prudence, PR 560: an earlier merge call landed and closed #12, its reply lost.
    gh = MergeGitHub()
    gh.body = "Closes #12"
    gh.bound = {f"{REPO}#12".lower(): "CLOSED"}
    gh.already = MERGED
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine._gate(run_id, datetime.now(UTC))
    body = await _run(app, run_id)
    assert body["state"] == "merged" and "found before the merge checks" in body["reason"]
    assert gh.merges == []


async def test_the_rest_client_reads_whether_a_pull_is_merged_at_the_sha() -> None:
    from cabal.core.review_engine import GitHubREST

    pulls = {
        1: {"merged": True, "head": {"sha": SHA}, "merge_commit_sha": MERGED},
        2: {"merged": True, "head": {"sha": "f" * 40}, "merge_commit_sha": MERGED},
        3: {"merged": False, "head": {"sha": SHA}, "merge_commit_sha": None},
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=pulls[int(request.url.path.rsplit("/", 1)[1])])

    gh = GitHubREST("https://api.example/", None, transport=httpx.MockTransport(handler))
    try:
        assert [await gh.merged_as("o/r", n, SHA) for n in (1, 2, 3)] == [MERGED, None, None]
    finally:
        await gh.aclose()


async def test_an_approver_who_now_requests_changes_stops_the_merge(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.review_list.append(Review("prudence-tenishai", "CHANGES_REQUESTED", SHA, 8, "2026-11-13T13:00:00Z"))
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"] == f"changes requested at {SHA[:12]} by prudence-tenishai"


async def test_a_merging_run_with_no_approving_step_is_not_merged(app: FastAPI) -> None:
    from sqlalchemy import update

    from cabal.core.models import ReviewStep

    gh = MergeGitHub()
    engine = _engine(app, gh)
    run_id = await _merging(app)
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(ReviewStep).where(ReviewStep.run_id == run_id).values(outcome={"wrong": 0}))
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"] == "no approving review in the run"
    assert gh.merges == []


async def test_a_lost_reply_on_the_late_tick_still_records_merged(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.merge_error = httpx.ReadTimeout("reply lost")
    gh.already = MERGED
    engine = _engine(app, gh, ci_timeout_s=600)
    run_id = await _merging(app)
    await engine.tick(now=datetime.now(UTC) + timedelta(seconds=700))
    body = await _run(app, run_id)
    assert body["state"] == "merged" and body["reason"].startswith(f"merged as {MERGED[:12]} (found after ReadTimeout")


async def test_a_lost_reply_before_the_timeout_is_retried_not_checked(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.merge_error = httpx.ReadTimeout("reply lost")
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "merging"


# ---- the base moved (agents issue 167) -------------------------------------------------


def test_base_overlap() -> None:
    pr = frozenset({"src/app.py", "README.md"})
    assert base_overlap(BaseChanges("main", 0, frozenset(), True), pr) is None
    assert base_overlap(BaseChanges("main", 3, frozenset({"docs/x.md"}), True), pr) is None
    why = base_overlap(BaseChanges("main", 3, frozenset({"src/app.py", "docs/x.md"}), True), pr)
    assert why == "main moved since the merge-base (3 commits) and touches src/app.py; update the branch"
    cut = base_overlap(BaseChanges("main", 400, frozenset({"docs/x.md"}), False), pr)
    assert cut is not None and "can't be ruled out" in cut
    many = frozenset(f"f{i}" for i in range(7))
    assert base_overlap(BaseChanges("main", 1, many, True), many).endswith("f4 and 2 more; update the branch")


async def test_a_base_that_touched_the_prs_files_is_not_merged(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.changes = BaseChanges("main", 2, frozenset({"src/app.py"}), True)
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and "touches src/app.py" in body["reason"]
    assert gh.merges == []


async def test_a_base_that_moved_elsewhere_still_merges(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.changes = BaseChanges("main", 2, frozenset({"docs/other.md"}), True)
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "merged"
    assert gh.merges == [(REPO, 139, SHA, "squash")]


async def test_an_unreadable_base_waits_then_refuses_on_a_hard_error(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.changes = httpx.ConnectError("down")
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "merging" and gh.merges == []
    gh.changes = _error(404)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"] == "the base's changes unreadable: HTTP 404"
    assert gh.merges == []


async def test_rest_base_changes_and_pr_files() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        path = request.url.path
        if path == "/repos/o/r/pulls/5":
            return httpx.Response(200, json={"base": {"ref": "release/1.x"}, "head": {"sha": SHA}})
        if path == f"/repos/o/r/compare/{SHA}...release/1.x":
            files = [{"filename": "a.py"}, {"filename": "b.py", "previous_filename": "old_b.py"}]
            return httpx.Response(200, json={"ahead_by": 2, "files": files})
        if path == "/repos/o/r/pulls/5/files":
            page = int(request.url.params["page"])
            batch = [{"filename": f"p{page}-{i}.py"} for i in range(100)]
            return httpx.Response(200, json=batch if page == 1 else [{"filename": "c.py", "previous_filename": "old_b.py"}])
        return httpx.Response(500)

    gh = GitHubREST("https://api.example/", "t0k", transport=httpx.MockTransport(handler))
    try:
        changes = await gh.base_changes("o/r", 5, SHA)
        files, complete = await gh.pr_files("o/r", 5)
    finally:
        await gh.aclose()
    assert changes == BaseChanges("release/1.x", 2, frozenset({"a.py", "b.py", "old_b.py"}), True)
    assert len(files) == 102 and {"c.py", "old_b.py"} <= files and complete
    # A rename on one side and an edit of the old path on the other still overlap.
    assert base_overlap(changes, files) is not None


async def test_rest_marks_a_capped_compare_incomplete() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls/5"):
            return httpx.Response(200, json={"base": {"ref": "main"}})
        files = [{"filename": f"f{i}"} for i in range(COMPARE_FILE_CAP)]
        return httpx.Response(200, json={"ahead_by": 900, "files": files})

    gh = GitHubREST("https://api.example/", None, transport=httpx.MockTransport(handler))
    try:
        changes = await gh.base_changes("o/r", 5, SHA)
    finally:
        await gh.aclose()
    assert changes.complete is False and changes.ahead == 900


def test_base_overlap_refuses_when_the_prs_file_list_is_cut_short() -> None:
    changes = BaseChanges("main", 2, frozenset({"docs/x.md"}), True)
    why = base_overlap(changes, frozenset({"src/app.py"}), False)
    assert why is not None and f"only {PR_FILE_CAP} of the PR's files" in why
    # Nothing new on the base: a long PR file list doesn't matter.
    assert base_overlap(BaseChanges("main", 0, frozenset(), True), frozenset({"a"}), False) is None
    # A hit among the files it did list is still reported as a hit.
    hit = base_overlap(BaseChanges("main", 1, frozenset({"a"}), True), frozenset({"a"}), False)
    assert hit is not None and "touches a" in hit


async def test_a_cut_short_pr_file_list_is_not_merged(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.changes = BaseChanges("main", 2, frozenset({"docs/other.md"}), True)
    gh.files_complete = False
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and "can't be ruled out" in body["reason"]
    assert gh.merges == []


async def test_rest_pr_files_stops_at_githubs_cap() -> None:
    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        pages.append(page)
        return httpx.Response(200, json=[{"filename": f"p{page}-{i}"} for i in range(100)])

    gh = GitHubREST("https://api.example/", None, transport=httpx.MockTransport(handler))
    try:
        files, complete = await gh.pr_files("o/r", 5)
    finally:
        await gh.aclose()
    assert len(files) == PR_FILE_CAP and complete is False and pages[-1] == PR_FILE_CAP // 100


async def test_rest_mergeable() -> None:
    answers = iter([None, False, True])

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"mergeable": next(answers)})

    gh = GitHubREST("https://api.example/", None, transport=httpx.MockTransport(handler))
    try:
        assert [await gh.mergeable("o/r", 5) for _ in range(3)] == [None, False, True]
    finally:
        await gh.aclose()


# ---- closing keywords and concordance (issue 556) -------------------------------------


@pytest.mark.parametrize(
    "body, bound, refused",
    [
        ("Closes #12", {f"{REPO}#12": "OPEN"}, None),
        ("Closes tenishai/cabal#3", {"tenishai/cabal#3": "OPEN"}, None),
        ("Closes 🎫techne#831", {}, "binds no issue"),
        ("Closes #12, #13", {f"{REPO}#12": "OPEN"}, None),
        ("Closes #12\nCloses #13", {f"{REPO}#12": "OPEN"}, "binds no issue"),
        ("Closes #12", {f"{REPO}#12": "CLOSED"}, "already closed"),
        ("Write `Closes #9` to close it.\n```\nFixes #10\n```", {}, None),
        ("<!-- Fixes #9 -->\nNo closing line.", {}, None),
        ("<!--\nCloses #9\n-->", {}, None),
        (f"Closes [#12](https://github.com/{REPO}/issues/12)", {f"{REPO}#12": "OPEN"}, None),
        ("Closes [#12](#12)", {f"{REPO}#12": "OPEN"}, None),
        ("Closes [tenishai/cabal#3](https://github.com/tenishai/cabal/issues/3)", {"tenishai/cabal#3": "OPEN"}, None),
        (f"Closes [#12](https://github.com/{REPO}/issues/12)", {}, "binds no issue"),
        ("Closes [the bug](https://example.com/x)", {}, "binds no issue"),
        ("No closing line.", {}, None),
    ],
)
def test_closing_problems(body: str, bound: dict[str, str], refused: str | None) -> None:
    from cabal.core.review_engine import closing_problems

    problems = closing_problems(body, REPO, {k.lower(): v for k, v in bound.items()})
    if refused is None:
        assert problems == []
    else:
        assert problems and refused in problems[0]


async def test_an_unbound_closing_keyword_stops_the_merge(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.body = "Closes 🎫techne#831"
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine._gate(run_id, datetime.now(UTC))
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and "binds no issue" in body["reason"]
    assert gh.merges == []


async def test_check_closing_off_merges_anyway(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.body = "Closes 🎫techne#831"
    engine = _engine(app, gh, ReviewRepoConfig(merge=True, check_closing=False))
    run_id = await _merging(app)
    await engine._gate(run_id, datetime.now(UTC))
    assert (await _run(app, run_id))["state"] == "merged"


async def test_an_unreadable_binding_waits_then_gives_up(app: FastAPI) -> None:
    gh = MergeGitHub()
    gh.closing_error = RuntimeError("GraphQL down")
    engine = _engine(app, gh)
    run_id = await _merging(app)
    await engine._gate(run_id, datetime.now(UTC))
    assert (await _run(app, run_id))["state"] == "merging" and gh.merges == []
    gh.closing_error = _error(403, "forbidden")
    await engine._gate(run_id, datetime.now(UTC))
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and "closing issues unreadable: HTTP 403" in body["reason"]


async def test_an_unreadable_concordance_history_is_named_for_it(app: FastAPI, monkeypatch: Any) -> None:
    # Issue 564: the database read isn't reported as the closing issues.
    gh = MergeGitHub()
    engine = _engine(app, gh, ReviewRepoConfig(merge=True, concordance_seat="constance"))

    async def broken(*a: Any, **kw: Any) -> str:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(engine, "_concordance_missing", broken)
    run_id = await _merging(app)
    await engine._gate(run_id, datetime.now(UTC))  # not yet late: it waits
    assert (await _run(app, run_id))["state"] == "merging"
    await engine._gate(run_id, datetime.now(UTC) + timedelta(days=1))  # past ci_timeout_s
    body = await _run(app, run_id)
    assert body["state"] == "unmerged", body
    assert "earlier review runs unreadable" in body["reason"] and "closing" not in body["reason"]
    assert gh.merges == []


def test_a_concordance_seat_must_be_one_of_the_repos_seats() -> None:
    from pydantic import ValidationError

    from cabal.config.identity import ReviewConfig

    # The built-in seats include constance, and a repo's own seats override them.
    assert ReviewConfig(repos={REPO: ReviewRepoConfig(concordance_seat="constance")})
    with pytest.raises(ValidationError, match="not one of the repo's seats"):
        ReviewConfig(repos={REPO: ReviewRepoConfig(concordance_seat="constanse")})
    with pytest.raises(ValidationError, match="not one of the repo's seats"):
        ReviewConfig(repos={REPO: ReviewRepoConfig(seats=["prudence"], concordance_seat="constance")})
    with pytest.raises(ValidationError, match="not one of the repo's seats"):
        ReviewConfig(seats_default=["temperance", "prudence"], repos={REPO: ReviewRepoConfig(concordance_seat="constance")})


async def _earlier(app: FastAPI, sha: str, steps: dict[str, str], hours_ago: int) -> None:
    from sqlalchemy import update

    from cabal.core.models import ReviewRun, ReviewStep

    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(session, repo=REPO, pr=139, sha=sha, seats=list(steps))
        # created_at has one-second resolution, and rounds are ordered by it.
        when = datetime.now(UTC) - timedelta(hours=hours_ago)
        await session.execute(
            update(ReviewRun).where(ReviewRun.id == run.id).values(state="changes", created_at=when)
        )
        for seat, state in steps.items():
            await session.execute(
                update(ReviewStep).where(ReviewStep.run_id == run.id, ReviewStep.seat == seat).values(state=state)
            )


@pytest.mark.parametrize(
    "history, merged",
    [
        ([{"constance": "passed"}, {"constance": "stopped"}], False),  # passed only in round 1
        ([{"constance": "stopped"}, {"constance": "passed"}], True),   # passed in round 2
        ([{"constance": "passed"}, {"constance": "found"}], False),    # findings aren't a pass (issue 577)
        ([{"constance": "passed"}], True),                              # this run is round 2
    ],
)
async def test_round_three_needs_a_concordance_pass_since_round_two(
    app: FastAPI, history: list[dict[str, str]], merged: bool
) -> None:
    for i, steps in enumerate(history):
        await _earlier(app, f"{i + 1:040x}", steps, hours_ago=10 - i)
    gh = MergeGitHub()
    engine = _engine(app, gh, ReviewRepoConfig(merge=True, concordance_seat="constance"))
    run_id = await _merging(app)
    await engine._gate(run_id, datetime.now(UTC))
    body = await _run(app, run_id)
    assert body["state"] == ("merged" if merged else "unmerged")
    if not merged:
        assert "no passing constance step since round 2" in body["reason"]


async def test_the_rest_client_reads_the_binding_over_graphql() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json={"data": {"repository": {"pullRequest": {
            "body": "Closes #5",
            "closingIssuesReferences": {"nodes": [
                {"number": 5, "state": "OPEN", "repository": {"nameWithOwner": "Tenishai/Techne-Next"}}
            ]},
        }}}})

    for api, url in [("https://api.github.com", "https://api.github.com/graphql"),
                     ("https://ghe.example/api/v3", "https://ghe.example/api/graphql")]:
        gh = GitHubREST(api, None, transport=httpx.MockTransport(handler))
        try:
            body, bound = await gh.closing(REPO, 139)
        finally:
            await gh.aclose()
        assert body == "Closes #5" and bound == {"tenishai/techne-next#5": "OPEN"}
        assert seen[-1] == url
