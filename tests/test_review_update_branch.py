"""The merge gate's base update: an approved branch that is behind its base is
updated once, and merged when its own diff didn't change (cabal issue 499)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from cabal.config.identity import ReviewRepoConfig
from cabal.core import reviews as store
from cabal.core.db import open_session
from cabal.core.review_engine import (
    COMPARE_FILE_CAP,
    BaseChanges,
    CheckRun,
    FileDiff,
    GitHubREST,
    PrDiff,
    Review,
    diff_change,
)
from tests.test_review_merge import (
    MERGED,
    REPO,
    SHA,
    MergeGitHub,
    _cancel,
    _engine,
    _error,
    _merging,
    _run,
)

NEW = "e1f0c2a7b3d94e5f8a6b1c0d2e3f4a5b6c7d8e9f"  # the merge commit the update makes
BASE_TIP = "b0b1b2b3b4b5b6b7b8b9c0c1c2c3c4c5c6c7c8c9"
OTHER = "0123456789abcdef0123456789abcdef01234567"
OVERLAP = BaseChanges("main", 2, frozenset({"src/app.py"}), True)
CURRENT = BaseChanges("main", 0, frozenset(), True)
PENDING = ([CheckRun("unit", "in_progress", None)], [])
RED = ([CheckRun("unit", "completed", "failure")], [])


def _diff(app_patch: str = "@@ -10,3 +10,4 @@ def run():\n a\n+b\n c") -> PrDiff:
    return PrDiff(
        files={
            "src/app.py": FileDiff("modified", "", app_patch),
            "tests/test_app.py": FileDiff("added", "", "@@ -0,0 +1,2 @@\n+def test(): ...\n+"),
        },
        complete=True,
    )


class UpdateGitHub(MergeGitHub):
    """The merge gate's fake, with a PR branch that GitHub can update."""

    def __init__(self, **kw: Any) -> None:
        super().__init__(**kw)
        self.head = SHA
        self.updates: list[str] = []
        self.update_error: Exception | None = None
        self.lands = True  # a 202 is followed by the merge commit NEW
        self.parents = {NEW: [SHA, BASE_TIP]}
        # The base moved under SHA; NEW is current with it.
        self.changes = OVERLAP
        self.changes_at: dict[str, BaseChanges] = {NEW: CURRENT}
        self.ci_at: dict[str, Any] = {}
        self.ci_shas: list[str] = []
        # The same diff, its hunk moved down by the base's change.
        self.diffs = {SHA: _diff(), NEW: _diff("@@ -14,3 +14,4 @@ def run():\n a\n+b\n c")}
        self.diff_reads: list[str] = []
        self.comments: list[str] = []

    async def head_sha(self, repo: str, pr: int) -> str:
        return self.head

    async def ci(self, repo: str, sha: str) -> tuple[list[CheckRun], list[tuple[str, str]]]:
        self.ci_shas.append(sha)
        if sha in self.ci_at:
            return self.ci_at[sha]
        return await super().ci(repo, sha)

    async def base_changes(self, repo: str, pr: int, sha: str) -> BaseChanges:
        if sha in self.changes_at:
            return self.changes_at[sha]
        return await super().base_changes(repo, pr, sha)

    async def update_branch(self, repo: str, pr: int, sha: str) -> None:
        if self.update_error is not None:
            raise self.update_error
        assert sha == self.head, "the update is pinned to the approved head"
        self.updates.append(sha)
        if self.lands:
            self.head = NEW

    async def commit_parents(self, repo: str, sha: str) -> list[str]:
        return list(self.parents.get(sha, []))

    async def pr_diff(self, repo: str, pr: int, sha: str) -> PrDiff:
        self.diff_reads.append(sha)
        return self.diffs[sha]

    async def comment(self, repo: str, pr: int, body: str) -> None:
        self.comments.append(body)


def _on(**kw: Any) -> ReviewRepoConfig:
    return ReviewRepoConfig(merge=True, update_branch=True, **kw)


async def _step_outcome(app: FastAPI, run_id: str) -> dict[str, Any]:
    return (await _run(app, run_id))["steps"][0]["outcome"]


# ---- the setting ------------------------------------------------------------------------


def test_update_branch_is_off_by_default_and_needs_merge() -> None:
    assert ReviewRepoConfig().update_branch is False
    assert _on().update_branch is True
    with pytest.raises(ValidationError, match="update_branch needs merge"):
        ReviewRepoConfig(update_branch=True)


async def test_setting_off_ends_unmerged_as_today(app: FastAPI) -> None:
    gh = UpdateGitHub()
    engine = _engine(app, gh)  # merge on, update_branch off
    run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged"
    assert body["reason"] == "main moved since the merge-base (2 commits) and touches src/app.py; update the branch"
    assert gh.updates == [] and gh.merges == [] and gh.comments == []
    assert "base_update" not in await _step_outcome(app, run_id)


# ---- the update, and the merge after it ---------------------------------------------------


async def test_an_update_with_green_ci_and_the_same_diff_merges_the_new_head(app: FastAPI) -> None:
    gh = UpdateGitHub()
    engine = _engine(app, gh, _on())
    run_id = await _merging(app)
    await engine.tick()  # refused at SHA: the branch is updated
    assert (await _run(app, run_id))["state"] == "merging"
    assert gh.updates == [SHA] and gh.merges == []
    await engine.tick()  # NEW: same diff, green CI, base current
    body = await _run(app, run_id)
    assert body["state"] == "merged"
    assert body["reason"] == f"merged as {MERGED[:12]} after a base update to {NEW[:12]}, approval at {SHA[:12]}"
    assert gh.merges == [(REPO, 139, NEW, "squash")]
    assert NEW in gh.ci_shas and sorted(gh.diff_reads) == sorted([SHA, NEW])
    record = (await _step_outcome(app, run_id))["base_update"]
    assert record["from"] == SHA and record["to"] == NEW and record["diff"] == "same"
    assert "touches src/app.py" in record["refused"]
    assert len(gh.comments) == 1 and gh.comments[0].startswith("cabal merged this PR")


async def test_a_conflict_stops_with_a_comment(app: FastAPI) -> None:
    gh = UpdateGitHub()
    gh.update_error = _error(422, "merge conflict between base and head")
    engine = _engine(app, gh, _on())
    run_id = await _merging(app)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged"
    assert "GitHub refused to update the branch (HTTP 422 merge conflict between base and head)" in body["reason"]
    assert body["reason"].startswith("main moved since the merge-base")
    assert gh.merges == [] and len(gh.comments) == 1 and "merge conflict" in gh.comments[0]


async def test_an_outage_on_the_update_is_retried(app: FastAPI) -> None:
    gh = UpdateGitHub()
    gh.update_error = httpx.ConnectError("down")
    engine = _engine(app, gh, _on())
    run_id = await _merging(app)
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "merging"
    assert "base_update" not in await _step_outcome(app, run_id)
    gh.update_error = None
    await engine.tick()
    assert gh.updates == [SHA]
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "merged"


async def test_red_ci_on_the_new_head_stops_with_a_comment(app: FastAPI) -> None:
    gh = UpdateGitHub()
    gh.ci_at[NEW] = RED
    engine = _engine(app, gh, _on())
    run_id = await _merging(app)
    await engine.tick()
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"] == f"CI failed at {NEW[:12]}: unit"
    assert gh.merges == [] and gh.comments == [f"cabal didn't merge this PR (review run {run_id}): CI failed at {NEW[:12]}: unit."]


async def test_the_new_head_gets_a_full_ci_wait_from_the_update(app: FastAPI) -> None:
    gh = UpdateGitHub()
    gh.ci_at[NEW] = PENDING
    engine = _engine(app, gh, _on(), ci_timeout_s=600)
    run_id = await _merging(app)
    t0 = datetime.now(UTC)
    await engine.tick(now=t0 + timedelta(seconds=500))  # the update, 500s into the wait
    await engine.tick(now=t0 + timedelta(seconds=900))  # 400s after it: still waiting
    assert (await _run(app, run_id))["state"] == "merging"
    await engine.tick(now=t0 + timedelta(seconds=1200))
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"] == "CI not green within 600s: unit"
    assert gh.merges == [] and len(gh.comments) == 1


async def test_a_slow_update_waits_then_stops(app: FastAPI) -> None:
    gh = UpdateGitHub()
    gh.lands = False
    engine = _engine(app, gh, _on(), ci_timeout_s=600)
    run_id = await _merging(app)
    t0 = datetime.now(UTC)
    await engine.tick(now=t0)
    await engine.tick(now=t0 + timedelta(seconds=60))
    assert (await _run(app, run_id))["state"] == "merging"
    await engine.tick(now=t0 + timedelta(seconds=700))
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and f"the head was still {SHA[:12]} after 600s" in body["reason"]
    assert gh.updates == [SHA] and gh.merges == []


# ---- the approval at the new head -------------------------------------------------------


async def test_an_unequal_diff_requeues_a_review_of_the_new_head(app: FastAPI) -> None:
    gh = UpdateGitHub()
    gh.diffs[NEW] = _diff("@@ -14,3 +14,4 @@ def run():\n a\n+b\n d")  # the merge changed a context line
    engine = _engine(app, gh, _on())
    run_id = await _merging(app)
    await engine.tick()
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and "changes differently src/app.py" in body["reason"]
    assert gh.merges == [] and NEW not in gh.ci_shas
    async with open_session(app.state.sessionmaker) as session:
        queued = await store.find_run(session, REPO, 139, NEW)
        assert queued is not None
        # The same tick claims it, once the gate is done.
        assert queued.state in ("queued", "running") and queued.trigger == "base_update"
        assert queued.requested_by == f"base-update:{run_id}" and list(queued.seats) == ["echo"]
    assert f"queued review run {queued.id}" in body["reason"]
    assert len(gh.comments) == 1


async def test_a_head_that_isnt_the_updates_merge_stops(app: FastAPI) -> None:
    gh = UpdateGitHub()
    gh.parents[NEW] = [OTHER, BASE_TIP]  # someone pushed in the meantime
    engine = _engine(app, gh, _on())
    run_id = await _merging(app)
    await engine.tick()
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and f"the head moved to {NEW[:12]} after the base update" in body["reason"]
    assert gh.merges == [] and gh.diff_reads == []


async def test_a_head_that_moves_after_the_update_stops(app: FastAPI) -> None:
    gh = UpdateGitHub()
    gh.ci_at[NEW] = PENDING
    engine = _engine(app, gh, _on())
    run_id = await _merging(app)
    await engine.tick()
    await engine.tick()  # NEW recorded, CI pending
    gh.head = OTHER
    gh.ci_at[OTHER] = ([CheckRun("unit", "completed", "success")], [])
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged"
    assert body["reason"] == f"the head moved from {NEW[:12]} to {OTHER[:12]} after the base update"
    assert gh.merges == []


async def test_a_change_request_after_the_update_stops(app: FastAPI) -> None:
    gh = UpdateGitHub()
    engine = _engine(app, gh, _on())
    run_id = await _merging(app)
    await engine.tick()
    gh.review_list.append(Review("someone", "CHANGES_REQUESTED", NEW, 9, "2026-11-13T14:00:00Z"))
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and body["reason"] == f"changes requested at {NEW[:12]} by someone"
    assert gh.merges == []


async def test_a_dismissal_by_the_update_doesnt_stop_the_merge(app: FastAPI) -> None:
    gh = UpdateGitHub()
    engine = _engine(app, gh, _on())
    run_id = await _merging(app)
    await engine.tick()
    # A branch rule that dismisses stale approvals dismissed the one at SHA.
    gh.review_list = [Review("prudence-tenishai", "DISMISSED", SHA, 7, "2026-11-13T12:00:00Z")]
    await engine.tick()
    assert (await _run(app, run_id))["state"] == "merged"
    assert gh.merges == [(REPO, 139, NEW, "squash")]


async def test_a_second_refusal_after_the_update_stops(app: FastAPI) -> None:
    gh = UpdateGitHub()
    gh.changes_at[NEW] = BaseChanges("main", 1, frozenset({"tests/test_app.py"}), True)
    engine = _engine(app, gh, _on())
    run_id = await _merging(app)
    await engine.tick()
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "unmerged" and "touches tests/test_app.py" in body["reason"]
    assert "at most once per approval" in body["reason"]
    assert gh.updates == [SHA] and gh.merges == [] and len(gh.comments) == 1


async def test_a_cancel_before_the_update_call_wins(app: FastAPI) -> None:
    class Canceling(UpdateGitHub):
        async def base_changes(self, repo: str, pr: int, sha: str) -> BaseChanges:
            await _cancel(app, self.run_id)
            return await super().base_changes(repo, pr, sha)

    gh = Canceling()
    engine = _engine(app, gh, _on())
    gh.run_id = await _merging(app)
    await engine.tick()
    assert (await _run(app, gh.run_id))["state"] == "canceled"
    assert gh.updates == []


# ---- the diff rule ------------------------------------------------------------------------


def test_diff_change() -> None:
    a = _diff()
    assert diff_change(a, a) is None
    # Only the hunk's line numbers moved.
    assert diff_change(a, _diff("@@ -99,3 +99,4 @@ other\n a\n+b\n c")) is None
    assert diff_change(a, _diff("@@ -10,3 +10,4 @@\n a\n+B\n c")) == "changes differently src/app.py"
    more = PrDiff({**a.files, "src/new.py": FileDiff("added", "", "@@ -0,0 +1 @@\n+x")}, True)
    assert diff_change(a, more) == "now also changes src/new.py"
    assert diff_change(more, a) == "no longer changes src/new.py"
    renamed = PrDiff({**a.files, "src/app.py": FileDiff("renamed", "src/old.py", a.files["src/app.py"].patch)}, True)
    assert diff_change(a, renamed) == "changes differently src/app.py"
    # A file GitHub sent no patch for can't be compared, even against itself.
    blob = PrDiff({"logo.png": FileDiff("modified", "", None)}, True)
    assert diff_change(blob, blob) == "GitHub sent no patch for logo.png"
    assert "can't be compared" in (diff_change(a, PrDiff(a.files, False)) or "")
    assert "can't be compared" in (diff_change(PrDiff(a.files, False), a) or "")


# ---- the REST client ----------------------------------------------------------------------


async def test_rest_update_branch_parents_and_diff() -> None:
    seen: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen.append((request.method, path, json.loads(request.content) if request.content else None))
        if path == "/repos/o/r/pulls/5/update-branch":
            return httpx.Response(202, json={"message": "Updating pull request branch."})
        if path == f"/repos/o/r/git/commits/{NEW}":
            return httpx.Response(200, json={"sha": NEW, "parents": [{"sha": SHA}, {"sha": BASE_TIP}]})
        if path == "/repos/o/r/pulls/5":
            return httpx.Response(200, json={"base": {"ref": "release/1.x"}})
        if path == f"/repos/o/r/compare/release/1.x...{NEW}":
            files = [
                {"filename": "a.py", "status": "modified", "changes": 2, "patch": "@@ -1 +1 @@\n-x\n+y"},
                {"filename": "b.py", "status": "renamed", "previous_filename": "old_b.py", "changes": 0},
                {"filename": "c.png", "status": "modified", "changes": 4},
            ]
            return httpx.Response(200, json={"files": files})
        return httpx.Response(500)

    gh = GitHubREST("https://api.example/", "t0k", transport=httpx.MockTransport(handler))
    try:
        await gh.update_branch("o/r", 5, SHA)
        parents = await gh.commit_parents("o/r", NEW)
        diff = await gh.pr_diff("o/r", 5, NEW)
    finally:
        await gh.aclose()
    assert seen[0] == ("PUT", "/repos/o/r/pulls/5/update-branch", {"expected_head_sha": SHA})
    assert parents == [SHA, BASE_TIP]
    assert diff == PrDiff(
        files={
            "a.py": FileDiff("modified", "", "@@ -1 +1 @@\n-x\n+y"),
            "b.py": FileDiff("renamed", "old_b.py", ""),  # a pure rename has nothing to show
            "c.png": FileDiff("modified", "", None),  # a binary has changes and no patch
        },
        complete=True,
    )


async def test_rest_update_branch_raises_on_a_conflict() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(422, json={"message": "merge conflict between base and head"})

    gh = GitHubREST("https://api.example/", "t0k", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await gh.update_branch("o/r", 5, SHA)
    finally:
        await gh.aclose()


async def test_rest_pr_diff_marks_a_capped_compare_incomplete() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls/5"):
            return httpx.Response(200, json={"base": {"ref": "main"}})
        files = [{"filename": f"f{i}", "status": "added", "changes": 1, "patch": "+x"} for i in range(COMPARE_FILE_CAP)]
        return httpx.Response(200, json={"files": files})

    gh = GitHubREST("https://api.example/", "t0k", transport=httpx.MockTransport(handler))
    try:
        diff = await gh.pr_diff("o/r", 5, NEW)
    finally:
        await gh.aclose()
    assert not diff.complete and len(diff.files) == COMPARE_FILE_CAP
