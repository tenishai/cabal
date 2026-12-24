"""A github_review seat on a PR its own login opened: GitHub refuses that login's
approval, so she leaves a COMMENTED review, and its ruling is her outcome."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI

from cabal.config.identity import ReviewRepoConfig
from cabal.core.review_engine import Review, own_pr_ruling
from tests import test_review_merge as merge
from tests.test_review_engine import (
    SHA,
    FakeGitHub,
    _aborts,
    _drive,
    _engine,
    _late_engine,
    _prepare,
    _queue,
    _run,
    _time_out_started,
)

LOGIN = "prudence-tenishai"
OTHER = "14347dc0000000000000000000000000000000ab"


def _c(body: str, rid: int = 90, sha: str = SHA, at: str = "2026-12-24T19:42:09Z", login: str = LOGIN) -> Review:
    return Review(login=login, state="COMMENTED", commit_id=sha, review_id=rid, submitted_at=at, body=body)


class OwnGitHub(FakeGitHub):
    def __init__(self, author: str = LOGIN, reviews: list[Review] | None = None) -> None:
        super().__init__(reviews=reviews)
        self.pr_author = author
        self.author_reads = 0

    async def author(self, repo: str, pr: int) -> str:
        self.author_reads += 1
        return self.pr_author


def _own_engine(app: FastAPI, gh: FakeGitHub) -> Any:
    engine, _ = _engine(
        app, gh, prepare_command=_prepare("review it"),
        seat_kinds={"echo": "github_review"}, review_logins={"echo": LOGIN},
    )
    return engine


def test_own_pr_ruling_takes_her_latest_comment_at_the_sha_with_one_ruling() -> None:
    reviews = [
        _c("## Verdict: Needs Minor Changes", rid=1, at="2026-12-24T19:00:00Z"),
        _c("**Verdict: LGTM**", rid=2, at="2026-12-24T19:30:00Z"),
        _c("**Verdict: Needs Major Changes**", rid=3, sha=OTHER, at="2026-12-24T19:40:00Z"),
        _c("**Verdict: Needs Major Changes**", rid=4, login="someone-else", at="2026-12-24T19:41:00Z"),
    ]
    found = own_pr_ruling(reviews, LOGIN, SHA)
    assert found is not None and found[0].review_id == 2 and found[1] == "LGTM"
    assert own_pr_ruling([_c("looks good to me")], LOGIN, SHA) is None
    assert own_pr_ruling([_c("**Verdict: LGTM**\n## Verdict: Needs Major Changes")], LOGIN, SHA) is None
    assert own_pr_ruling([], LOGIN, SHA) is None


async def test_her_lgtm_comment_on_her_own_pr_passes_as_a_reply_verdict(app: FastAPI) -> None:
    gh = OwnGitHub(reviews=[_c("findings\n\n**Verdict: LGTM**")])
    body = await _drive(app, _own_engine(app, gh), await _queue(app))
    assert body["state"] == "approved", body
    outcome = body["steps"][0]["outcome"]
    assert outcome["reply_verdict"] == "LGTM" and outcome["own_pr"] is True and outcome["review_id"] == 90
    assert "verdict" not in outcome  # never an approval the merge gate counts
    assert outcome["attempts"] == 1


async def test_her_needs_changes_comment_on_her_own_pr_ends_as_changes(app: FastAPI) -> None:
    gh = OwnGitHub(reviews=[_c("## Verdict: Needs Minor Changes\none Important finding")])
    body = await _drive(app, _own_engine(app, gh), await _queue(app, ["echo", "prudence"]))
    assert body["state"] == "changes", body
    assert [s["state"] for s in body["steps"]] == ["passed", "skipped"]
    assert body["steps"][0]["outcome"]["reply_verdict"] == "Needs Minor Changes"


async def test_a_comment_with_no_ruling_on_her_own_pr_still_fails(app: FastAPI) -> None:
    gh = OwnGitHub(reviews=[_c("I looked at this and it seems fine")])
    body = await _drive(app, _own_engine(app, gh), await _queue(app), ticks=10)
    assert body["state"] == "failed", body
    assert body["reason"].startswith(f"echo: no review by {LOGIN} at {SHA[:12]}")
    assert gh.author_reads == 0  # no ruling, so the author is never read


async def test_her_lgtm_comment_on_someone_elses_pr_still_fails(app: FastAPI) -> None:
    gh = OwnGitHub(author="a-person", reviews=[_c("**Verdict: LGTM**")])
    body = await _drive(app, _own_engine(app, gh), await _queue(app), ticks=10)
    assert body["state"] == "failed", body
    assert body["reason"].startswith(f"echo: no review by {LOGIN}")
    assert gh.author_reads >= 1


class OwnMergeGitHub(merge.MergeGitHub):
    def __init__(self) -> None:
        super().__init__(approve=False)
        self.review_list = [_c("**Verdict: LGTM**")]

    async def author(self, repo: str, pr: int) -> str:
        return LOGIN


async def test_the_merge_gate_never_merges_on_her_own_pr_comment(app: FastAPI) -> None:
    gh = OwnMergeGitHub()
    engine = merge._engine(app, gh, ReviewRepoConfig(merge=True))
    run_id = await merge._queue(app)
    body = await _drive(app, engine, run_id)
    assert body["state"] == "approved", body  # never "merging"
    assert body["steps"][0]["outcome"]["reply_verdict"] == "LGTM"
    assert gh.merges == []


async def test_a_timed_out_seat_takes_her_own_pr_comment_without_a_second_review(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = OwnGitHub()
    engine, calls = _late_engine(app, gh)
    aborted = _aborts(app, monkeypatch)
    run_id = await _queue(app)
    await engine.tick()
    task_id = (await _run(app, run_id))["steps"][0]["task_id"]
    gh.review_list = [_c("**Verdict: LGTM**", rid=91)]  # posted, task still winding down
    await _time_out_started(app, engine, task_id)
    body = await _run(app, run_id)
    assert body["state"] == "approved", body
    outcome = body["steps"][0]["outcome"]
    assert outcome["reply_verdict"] == "LGTM" and outcome["read_after"] == "timeout"
    assert aborted == [(task_id, "review posted")]
    assert len(calls) == 1  # no second review prepared
