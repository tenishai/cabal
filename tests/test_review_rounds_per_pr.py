"""A PR's rounds are its own: a recreated repository reuses PR numbers (cabal issue 570)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select, update

from cabal.config.identity import ReviewConfig, ReviewRepoConfig, ReviewRoundsConfig
from cabal.core import reviews as store
from cabal.core.db import open_session
from cabal.core.models import BootstrapCode, ReviewRun, ReviewStep
from cabal.core.review_engine import GitHubREST, ReviewEngine

REPO = "tenishai/ergon"
PR = 81
HEADS = [c * 40 for c in "abcdef"]
SEATS = ["constance", "temperance", "prudence"]
OLD = datetime(2026, 12, 6, 16, 0, tzinfo=UTC)  # the deleted repository's PR 81
NEW = datetime(2026, 12, 23, 18, 0, tzinfo=UTC)  # today's PR 81


async def _seed(app: FastAPI, opened_at: datetime | None, *heads: str, state: str = "stopped") -> list[str]:
    ids = []
    async with open_session(app.state.sessionmaker) as session:
        for sha in heads:
            run, _ = await store.create_run(session, repo=REPO, pr=PR, sha=sha, seats=list(SEATS),
                                            pr_opened_at=opened_at)
            await session.execute(update(ReviewRun).where(ReviewRun.id == run.id).values(state=state))
            ids.append(run.id)
    return ids


async def _made_at(app: FastAPI, run_ids: list[str], when: datetime) -> None:
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(ReviewRun).where(ReviewRun.id.in_(run_ids)).values(created_at=when))


async def _create(app: FastAPI, sha: str, opened_at: datetime | None, max_rounds: int = 3) -> ReviewRun:
    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(session, repo=REPO, pr=PR, sha=sha, seats=list(SEATS),
                                        max_rounds=max_rounds, pr_opened_at=opened_at)
        return run


async def test_an_old_prs_runs_are_not_this_prs_rounds(app: FastAPI) -> None:
    await _seed(app, OLD, *HEADS[:4])
    run = await _create(app, HEADS[4], NEW)
    assert run.state == "queued"
    assert store.to_dict(run)["pr_opened_at"].startswith("2026-12-23T18:00")


async def test_this_prs_own_runs_still_count(app: FastAPI) -> None:
    await _seed(app, OLD, *HEADS[:4])
    await _seed(app, NEW, HEADS[4])
    with pytest.raises(store.RoundCapped, match="round 2, past the cap of 1"):
        await _create(app, HEADS[5], NEW, max_rounds=1)


async def test_runs_from_before_the_column_are_judged_by_when_they_were_made(app: FastAPI) -> None:
    before = await _seed(app, None, *HEADS[:3])
    await _made_at(app, before, OLD + timedelta(hours=1))
    assert (await _create(app, HEADS[3], NEW, max_rounds=1)).state == "queued"
    after = await _seed(app, None, HEADS[4])
    await _made_at(app, after, NEW + timedelta(hours=1))
    with pytest.raises(store.RoundCapped, match="round 3, past the cap of 2"):
        await _create(app, HEADS[5], NEW, max_rounds=2)


async def test_an_unknown_opening_time_counts_every_run(app: FastAPI) -> None:
    await _seed(app, OLD, *HEADS[:3])
    with pytest.raises(store.RoundCapped, match="round 4"):
        await _create(app, HEADS[3], None)


# ---- narrowing ignores the old PR ------------------------------------------------------


class CompareGitHub:
    def __init__(self) -> None:
        self.compared: list[tuple[str, str]] = []

    async def compare_files(self, repo: str, base: str, head: str) -> tuple[frozenset[str], bool]:
        self.compared.append((base, head))
        return frozenset({"docs/a.md"}), True


async def test_an_old_prs_stop_doesnt_narrow_a_new_prs_first_round(app: FastAPI) -> None:
    [old] = await _seed(app, OLD, HEADS[0])
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(ReviewStep).where(ReviewStep.run_id == old, ReviewStep.seat == "constance")
                              .values(state="stopped", outcome={"attempts": 1, "wrong": 1, "risky": 0}))
    run = await _create(app, HEADS[1], NEW, max_rounds=0)
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(ReviewRun).where(ReviewRun.id == run.id).values(state="running"))
    gh = CompareGitHub()
    cfg = ReviewConfig(enabled=True, rounds=ReviewRoundsConfig(prose_paths=["docs/**"]))
    await ReviewEngine(app_state=app.state, config=cfg, github=gh)._narrow(run.id)  # type: ignore[arg-type]
    async with open_session(app.state.sessionmaker) as session:
        fresh = await store.get_run(session, run.id)
        assert fresh is not None
        assert {s.state for s in fresh.steps} == {"pending"}
    assert gh.compared == []


# ---- the route reads the opening time --------------------------------------------------


class OpenedAt:
    def __init__(self, when: datetime | None) -> None:
        self.when = when
        self.asked: list[tuple[str, int]] = []

    async def pr_opened_at(self, repo: str, pr: int) -> datetime | None:
        self.asked.append((repo, pr))
        return self.when


async def _operator(app: FastAPI, client: AsyncClient) -> dict[str, str]:
    async with app.state.sessionmaker() as s:
        row = (await s.execute(select(BootstrapCode).where(BootstrapCode.used_at.is_(None)))).scalar_one()
    r = await client.post("/auth/bootstrap", json={"code": row.code})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_the_route_queues_a_new_prs_first_round_past_an_old_prs_cap(app: FastAPI, client: AsyncClient) -> None:
    app.state.review_config = ReviewConfig(repos={REPO: ReviewRepoConfig(max_rounds=1)})
    engine = OpenedAt(NEW)
    app.state.review_engine = engine
    auth = await _operator(app, client)
    try:
        await _seed(app, OLD, *HEADS[:3])
        r = await client.post("/reviews", json={"repo": REPO, "pr": PR, "sha": HEADS[3]}, headers=auth)
        assert r.status_code == 200, r.text
        assert r.json()["run"]["pr_opened_at"].startswith("2026-12-23T18:00")
        assert engine.asked == [(REPO, PR)]
    finally:
        app.state.review_config = None
        app.state.review_engine = None


# ---- GitHub's created_at ---------------------------------------------------------------


def _client(created: Any) -> GitHubREST:
    def handler(request: httpx.Request) -> httpx.Response:
        pull = {"number": PR, "head": {"sha": HEADS[0]}, "draft": False, "labels": [], "created_at": created}
        if request.url.path.endswith("/pulls"):
            return httpx.Response(200, json=[pull])
        return httpx.Response(200, json=pull)

    return GitHubREST("https://api.example/", None, transport=httpx.MockTransport(handler))


@pytest.mark.parametrize("created, expected", [("2026-12-23T18:00:00Z", NEW), (None, None), ("soon", None)])
async def test_the_opening_time_is_read_from_github(created: Any, expected: datetime | None) -> None:
    gh = _client(created)
    try:
        assert await gh.opened_at(REPO, PR) == expected
        [pull] = await gh.open_pulls(REPO)
        assert pull.opened_at == expected
    finally:
        await gh.aclose()


async def test_an_unreadable_opening_time_is_none() -> None:
    class Down:
        async def opened_at(self, repo: str, pr: int) -> datetime | None:
            raise RuntimeError("github down")

    engine = ReviewEngine(app_state=object(), config=ReviewConfig(enabled=True), github=Down())  # type: ignore[arg-type]
    assert await engine.pr_opened_at(REPO, PR) is None


# ---- a reply_review seat's round notes and a retry ignore the old PR -------------------


class ReviewsGitHub:
    def __init__(self, head: str) -> None:
        self.head = head

    async def head_sha(self, repo: str, pr: int) -> str:
        return self.head

    async def reviews(self, repo: str, pr: int) -> list[Any]:
        return []


async def test_a_reply_review_seat_isnt_told_an_old_prs_ruling(app: FastAPI) -> None:
    import json
    from pathlib import Path

    from cabal.core.models import ReviewStep as Step

    async with open_session(app.state.sessionmaker) as session:
        old, _ = await store.create_run(session, repo=REPO, pr=PR, sha=HEADS[0], seats=["echo"], pr_opened_at=OLD)
        await session.execute(update(Step).where(Step.run_id == old.id).values(
            state="passed", outcome={"reply_verdict": "Needs Major Changes", "attempts": 1},
            finished_at=OLD + timedelta(hours=1)))
        await session.execute(update(ReviewRun).where(ReviewRun.id == old.id).values(state="changes"))
        new, _ = await store.create_run(session, repo=REPO, pr=PR, sha=HEADS[1], seats=["echo"], pr_opened_at=NEW)
        new_id = new.id
    seen: list[str] = []

    async def capture(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        notes = argv[-1]
        seen.append(Path(notes).read_text() if notes else "")  # noqa: ASYNC240
        return 0, json.dumps({"workspace": "w", "brief": "b"}), ""

    engine = ReviewEngine(
        app_state=app.state,
        config=ReviewConfig(enabled=True, prepare_command=["prep", "{notes}"], seat_kinds={"echo": "reply_review"}),
        github=ReviewsGitHub(HEADS[1]), commands=capture,  # type: ignore[arg-type]
    )
    await engine.tick()
    assert seen and "round 2" not in seen[0] and "Needs Major Changes" not in seen[0]
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, new_id)
        assert run is not None and run.round == 1 and run.prev_verdict is None


async def test_a_retry_finds_only_this_prs_runs(app: FastAPI) -> None:
    await _seed(app, OLD, HEADS[0], state="failed")
    async with open_session(app.state.sessionmaker) as session:
        assert await store.latest_run(session, REPO, PR, NEW) is None
        assert (await store.latest_run(session, REPO, PR, OLD)).sha == HEADS[0]  # type: ignore[union-attr]
        assert (await store.latest_run(session, REPO, PR)).sha == HEADS[0]  # type: ignore[union-attr]
