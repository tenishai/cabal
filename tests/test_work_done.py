"""An issue is done when its pull request merges, and a person is told once what waits for them (cabal issue 581)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from cabal.config.identity import load_identity
from cabal.core import work
from cabal.core.db import open_session
from cabal.core.review_engine import GitHubREST, PullState
from cabal.core.work_tasks import Keeper
from tests.test_work_tasks import _ended, _issue, _plan

SHA = "c" * 40


def pull(**over: Any) -> PullState:
    merged = {"closed": True, "merged_at": datetime.now(UTC) + timedelta(minutes=1), "merge_sha": SHA}
    return PullState(**{**merged, "branch": "feat/a", "base": "main", **over})


class _GitHub:
    def __init__(self, answer: PullState | None | Exception) -> None:
        self.answer = answer
        self.asked: list[tuple[str, int]] = []

    async def pull(self, repo: str, pr: int) -> PullState | None:
        self.asked.append((repo, pr))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


async def _handed_in(app: FastAPI, issue_id: str, *, pr: int | None = 7, branch: str | None = "feat/a") -> None:
    await _ended(app, issue_id, "completed")
    await app.state.work_keeper.sweep()
    if pr is not None:
        async with open_session(app.state.sessionmaker) as s:
            await work.record_pr(s, issue_id, pr=pr, branch=branch, by="primus")


async def test_a_merged_pull_request_finishes_its_issue_and_frees_the_next(app: FastAPI) -> None:
    ids = await _plan(app, "a", "b", needs={"b": ["a"]})
    await _handed_in(app, ids["a"])
    keeper = Keeper(app.state.sessionmaker, github=(gh := _GitHub(pull())))
    assert await keeper.check_merges() == 1
    assert await keeper.check_merges() == 0 and gh.asked == [("o/r", 7)]  # done: not asked about again
    async with open_session(app.state.sessionmaker) as s:
        view = await work.view(s, await work.get_plan(s, ids["plan"]))
        [done] = [e for e in await work.history(s, ids["plan"], ids["a"]) if e.event_type == "done"]
    assert [i["state"] for i in view["issues"]] == ["done", "open"] and view["issues"][1]["ready"]
    assert done.detail == {"pr": 7, "merge_sha": SHA, "base": "main"}


@pytest.mark.parametrize("answer", [pull(closed=False, merged_at=None), httpx.ConnectError("down")])
async def test_an_open_or_unreadable_pull_request_changes_nothing(app: FastAPI, answer) -> None:
    ids = await _plan(app, "a")
    await _handed_in(app, ids["a"])
    assert await Keeper(app.state.sessionmaker, github=_GitHub(answer)).check_merges() == 0
    assert (await _issue(app, ids["a"])).state == "in_review"


@pytest.mark.parametrize(
    ("answer", "why"),
    [
        (pull(merged_at=None), "closed without being merged"),
        (pull(merged_at=datetime(2026, 1, 1, tzinfo=UTC)), "merged before the plan was approved"),
        (pull(branch="feat/other"), "from branch feat/other, not feat/a"),
        (None, "shows cabal no pull request o/r#7"),
    ],
)
async def test_a_pull_request_that_cannot_be_the_work_asks_a_person_once(app: FastAPI, answer, why) -> None:
    ids = await _plan(app, "a")
    await _handed_in(app, ids["a"])
    keeper = Keeper(app.state.sessionmaker, github=_GitHub(answer))
    assert await keeper.check_merges() == 0
    row = await _issue(app, ids["a"])
    assert (row.state, row.blocked_on) == ("blocked", "operator") and why in row.blocked_reason
    async with open_session(app.state.sessionmaker) as s:
        await work.unblock(s, ids["a"], by="rich", note="try again")
    await keeper.check_merges()  # the old pull request says nothing about the next try
    assert (await _issue(app, ids["a"])).state == "open"


async def test_github_says_what_became_of_a_pull_request() -> None:
    bodies = {
        "/repos/o/r/pulls/1": {
            "state": "closed", "merged_at": "2026-12-29T06:00:00Z", "merge_commit_sha": SHA,
            "head": {"ref": "feat/a"}, "base": {"ref": "main"},
        },
        # GitHub gives an open pull request a merge_commit_sha too: a trial merge.
        "/repos/o/r/pulls/2": {
            "state": "open", "merged_at": None, "merge_commit_sha": SHA, "head": {"ref": "b"}, "base": {"ref": "main"},
        },
    }

    def answer(request: httpx.Request) -> httpx.Response:
        body = bodies.get(request.url.path)
        return httpx.Response(200, json=body) if body else httpx.Response(404, json={})

    gh = GitHubREST("https://gh.test", None, transport=httpx.MockTransport(answer))
    assert await gh.pull("o/r", 1) == PullState(True, datetime(2026, 12, 29, 6, tzinfo=UTC), SHA, "feat/a", "main")
    assert (await gh.pull("o/r", 2)).merged_at is None
    assert await gh.pull("o/r", 3) is None
    await gh.aclose()


# ---- who acts next --------------------------------------------------------------


async def test_each_issue_says_who_acts_next(app: FastAPI) -> None:
    ids = await _plan(app, "ready", "waits", "runs", "asks", "in", "handed", "blocked", needs={"waits": ["ready"]})
    await _ended(app, ids["runs"], "working")
    await _ended(app, ids["asks"], "input-required")
    await _handed_in(app, ids["in"])
    await _handed_in(app, ids["handed"], pr=None)
    async with open_session(app.state.sessionmaker) as s:
        await work.block(s, ids["blocked"], reason="needs a key", on="kyle", by="primus")
        view = await work.view(s, await work.get_plan(s, ids["plan"]))
    said = {i["title"].removeprefix("Issue "): (i["next"]["who"], i["next"]["why"]) for i in view["issues"]}
    assert said["ready"] == ("lead", "start it")
    assert said["waits"] == ("nobody", "waits for 1")
    assert said["runs"][0] == "echo" and said["runs"][1].startswith("working on it in task")
    assert said["asks"][0] == "lead" and said["asks"][1].endswith("waits for an answer")
    assert said["in"] == ("review", "o/r#7 isn't merged yet")
    assert said["handed"] == ("lead", "record its pull request")
    assert said["blocked"] == ("kyle", "needs a key")
    async with open_session(app.state.sessionmaker) as s:
        await work.drop(s, ids["ready"], by="rich", reason="no")
        view = await work.view(s, await work.get_plan(s, ids["plan"]))
    assert view["issues"][0]["next"] is None and view["issues"][1]["next"]["who"] == "operator"


# ---- telling a person -----------------------------------------------------------


class _Command:
    def __init__(self) -> None:
        self.said: list[dict[str, Any]] = []
        self.rc = 0

    async def __call__(self, argv: list[str], *, stdin: bytes, limit_s: float) -> tuple[int, str, str]:
        assert argv == ["tell-me"]
        self.said.append(json.loads(stdin))
        return self.rc, "", "no network"


async def test_a_person_is_told_once_about_each_thing(app: FastAPI) -> None:
    db = app.state.sessionmaker
    issue = work.NewIssue(
        key="a", title="A", brief="b", acceptance=[{"text": "t", "verify": "v"}], done_kind="pr_merged", repo="o/r"
    )
    async with open_session(db) as s:
        plan = await work.propose(s, title="P", goal="g", issues=[issue], by="primus")
        [row] = await work.plan_issues(s, plan.id)
    keeper = Keeper(db, notify=["tell-me"], command=(command := _Command()))

    command.rc = 1
    assert await keeper.tell() == 0  # it failed, so it is said again
    command.rc = 0
    assert await keeper.tell() == 1 and await keeper.tell() == 0
    assert command.said[-1]["issue"] is None and f"cbl work approve {plan.id}" in command.said[-1]["why"]

    async with open_session(db) as s:
        await work.approve(s, plan.id, digest=plan.digest, by="rich")
        await work.block(s, row.id, reason="needs a key", on="kyle", by="primus")
    assert await keeper.tell() == 1 and await keeper.tell() == 0
    assert command.said[-1] == {
        "plan": {"id": plan.id, "title": "P"}, "issue": {"id": row.id, "title": "A"}, "who": "kyle", "why": "needs a key",
    }

    async with open_session(db) as s:
        await work.unblock(s, row.id, by="rich", note="here")
    assert await keeper.tell() == 0
    for _ in range(work.OUTAGE_LIMIT):
        await _ended(app, row.id, "failed", start=False)
        await keeper.sweep()
    assert await keeper.tell() == 1 and "3 tasks in a row" in command.said[-1]["why"]
    async with open_session(db) as s:  # telling is on the record and changes nothing else
        events = await work.history(s, plan.id)
        assert [e.event_type for e in events].count("told") == 3
        assert work.replay(events).plan == work.to_dict(await work.get_plan(s, plan.id))


async def test_what_no_longer_waits_is_not_told(app: FastAPI) -> None:
    ids = await _plan(app, "a", "b")  # "b" keeps the plan open, so its events are read
    async with open_session(app.state.sessionmaker) as s:
        await work.block(s, ids["a"], reason="r", by="primus")
        await work.unblock(s, ids["a"], by="rich", note="here")
    assert await Keeper(app.state.sessionmaker, notify=["tell-me"], command=_Command()).tell() == 0


def test_the_work_section_is_read(tmp_path) -> None:
    path = tmp_path / "identity.toml"
    path.write_text('[work]\npoll_seconds = 5\nnotify_command = ["tell-me"]\n')
    found = load_identity(path).work
    assert (found.poll_seconds, found.notify_command) == (5, ["tell-me"])
