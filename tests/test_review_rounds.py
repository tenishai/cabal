"""Review rounds: the round cap and seat narrowing (cabal issue 555)."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select, update

from cabal.config.identity import ReviewConfig, ReviewRepoConfig, ReviewRoundsConfig
from cabal.core import reviews as store
from cabal.core.db import open_session
from cabal.core.models import BootstrapCode, ReviewRun, ReviewStep
from cabal.core.review_engine import PriorRun, ReviewEngine, plan_skips, prose_only

REPO = "tenishai/techne-next"
PR = 139
HEADS = [c * 40 for c in "abcdef"]
KINDS = {"constance": "prepass", "temperance": "prepass", "prudence": "github_review"}
SEATS = ["constance", "temperance", "prudence"]
PROSE = ["docs/**", "**/*.md", "tests/**", "**/test_*", "CHANGELOG*"]


def kind(seat: str) -> str:
    return KINDS.get(seat, "prepass")


# ---- prose_only and plan_skips ---------------------------------------------------------


@pytest.mark.parametrize(
    "paths, prose",
    [
        ({"docs/guide/a.md"}, True),
        ({"README.md", "tests/test_a.py", "CHANGELOG.md"}, True),
        ({"src/pkg/tests/test_b.py"}, True),
        ({"docs/a.md", "src/a.py"}, False),
        ({"src/a.py"}, False),
        (set(), False),
    ],
)
def test_prose_only_needs_every_path_to_match(paths: set[str], prose: bool) -> None:
    assert prose_only(frozenset(paths), PROSE) is prose


def test_no_patterns_is_never_prose() -> None:
    assert prose_only(frozenset({"README.md"}), []) is False


def _plan(trigger: str = "cli", prior: PriorRun | None = None, prose: bool = False, **rounds: Any) -> dict[str, str]:
    return plan_skips(SEATS, kind, trigger, prior, prose, ReviewRoundsConfig(**rounds))


def test_a_first_round_skips_nothing() -> None:
    assert _plan() == {}


def test_a_prose_fix_after_a_prepass_stop_goes_to_the_review_seat() -> None:
    skips = _plan(prior=PriorRun(HEADS[0], "stopped", "constance"), prose=True)
    assert sorted(skips) == ["constance", "temperance"]
    assert "prose only" in skips["constance"]


def test_a_code_fix_after_a_prepass_stop_is_a_full_round() -> None:
    assert _plan(prior=PriorRun(HEADS[0], "stopped", "temperance"), prose=False) == {}


def test_a_stop_for_a_moved_head_is_a_full_round() -> None:
    assert _plan(prior=PriorRun(HEADS[0], "stopped", None), prose=True) == {}


@pytest.mark.parametrize("state", ["changes", "approved"])
def test_after_a_verdict_the_listed_seats_are_skipped(state: str) -> None:
    skips = _plan(prior=PriorRun(HEADS[0], state, None), after_verdict_skip=["constance"])
    assert sorted(skips) == ["constance"]


def test_after_verdict_skip_never_takes_a_review_seat() -> None:
    assert _plan(prior=PriorRun(HEADS[0], "changes", None), after_verdict_skip=["prudence"]) == {}


def test_after_verdict_skip_keeps_a_second_review_seat() -> None:
    kinds = {**KINDS, "lachesis": "github_review"}
    skips = plan_skips([*SEATS, "lachesis"], lambda s: kinds.get(s, "prepass"), "cli",
                       PriorRun(HEADS[0], "changes", None), False,
                       ReviewRoundsConfig(after_verdict_skip=["constance", "lachesis"]))
    assert sorted(skips) == ["constance"]


def test_the_concordance_seat_is_kept_after_a_verdict() -> None:
    skips = plan_skips(SEATS, kind, "cli", PriorRun(HEADS[0], "changes", None), False,
                       ReviewRoundsConfig(after_verdict_skip=["constance", "temperance"]), frozenset({"constance"}))
    assert sorted(skips) == ["temperance"]


def test_the_concordance_seat_is_kept_after_a_prose_fix() -> None:
    skips = plan_skips(SEATS, kind, "cli", PriorRun(HEADS[0], "stopped", "temperance"), True,
                       ReviewRoundsConfig(), frozenset({"constance"}))
    assert sorted(skips) == ["temperance"]


def test_the_final_round_runs_the_review_seats_only() -> None:
    assert sorted(_plan(trigger="final")) == ["constance", "temperance"]


def test_a_run_with_no_review_seat_is_never_narrowed() -> None:
    assert plan_skips(["constance", "temperance"], kind, "final", None, False, ReviewRoundsConfig()) == {}


# ---- the cap in create_run -------------------------------------------------------------


async def _seed(app: FastAPI, *runs: tuple[str, str]) -> None:
    """Earlier runs of the PR, oldest first, as (head, state)."""
    async with open_session(app.state.sessionmaker) as session:
        for sha, state in runs:
            run, _ = await store.create_run(session, repo=REPO, pr=PR, sha=sha, seats=list(SEATS))
            await session.execute(update(ReviewRun).where(ReviewRun.id == run.id).values(state=state))


async def _create(app: FastAPI, sha: str, trigger: str = "cli", max_rounds: int = 3) -> ReviewRun:
    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(
            session, repo=REPO, pr=PR, sha=sha, seats=list(SEATS), trigger=trigger, max_rounds=max_rounds
        )
        return run


async def test_round_four_is_refused(app: FastAPI) -> None:
    await _seed(app, (HEADS[0], "stopped"), (HEADS[1], "stopped"), (HEADS[2], "changes"))
    with pytest.raises(store.RoundCapped, match="round 4, past the cap of 3"):
        await _create(app, HEADS[3])


async def test_round_three_is_allowed(app: FastAPI) -> None:
    await _seed(app, (HEADS[0], "stopped"), (HEADS[1], "changes"))
    assert (await _create(app, HEADS[2])).state == "queued"


@pytest.mark.parametrize("trigger", ["final", "base_update"])
async def test_final_and_base_update_pass_the_cap(app: FastAPI, trigger: str) -> None:
    await _seed(app, (HEADS[0], "stopped"), (HEADS[1], "stopped"), (HEADS[2], "changes"))
    assert (await _create(app, HEADS[3], trigger=trigger)).trigger == trigger


async def test_canceled_and_failed_runs_are_not_rounds(app: FastAPI) -> None:
    await _seed(app, (HEADS[0], "canceled"), (HEADS[1], "failed"), (HEADS[2], "stopped"), (HEADS[3], "changes"))
    assert (await _create(app, HEADS[4])).state == "queued"


async def test_no_cap_by_default(app: FastAPI) -> None:
    await _seed(app, *[(h, "stopped") for h in HEADS[:5]])
    assert (await _create(app, HEADS[5], max_rounds=0)).state == "queued"


async def test_the_head_already_queued_is_returned_past_the_cap(app: FastAPI) -> None:
    await _seed(app, (HEADS[0], "stopped"), (HEADS[1], "stopped"), (HEADS[2], "stopped"))
    async with open_session(app.state.sessionmaker) as session:
        run, created = await store.create_run(session, repo=REPO, pr=PR, sha=HEADS[2], max_rounds=1)
    assert created is False and run.sha == HEADS[2]


async def _operator(app: FastAPI, client: AsyncClient) -> dict[str, str]:
    async with app.state.sessionmaker() as s:
        row = (await s.execute(select(BootstrapCode).where(BootstrapCode.used_at.is_(None)))).scalar_one()
    r = await client.post("/auth/bootstrap", json={"code": row.code})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_the_route_answers_409_past_the_cap(app: FastAPI, client: AsyncClient) -> None:
    app.state.review_config = ReviewConfig(repos={REPO: ReviewRepoConfig(max_rounds=1)})
    auth = await _operator(app, client)
    try:
        await _seed(app, (HEADS[0], "stopped"))
        r = await client.post("/reviews", json={"repo": REPO, "pr": PR, "sha": HEADS[1]}, headers=auth)
        assert r.status_code == 409 and "final" in r.json()["detail"]
        r = await client.post(
            "/reviews", json={"repo": REPO, "pr": PR, "sha": HEADS[1], "trigger": "final"}, headers=auth
        )
        assert r.status_code == 200 and r.json()["run"]["trigger"] == "final"
    finally:
        app.state.review_config = None


# ---- narrowing at claim ----------------------------------------------------------------


class CompareGitHub:
    def __init__(self, paths: set[str], plain: bool = True, fail: bool = False) -> None:
        self.paths, self.plain, self.fail = frozenset(paths), plain, fail
        self.compared: list[tuple[str, str]] = []

    async def compare_files(self, repo: str, base: str, head: str) -> tuple[frozenset[str], bool]:
        self.compared.append((base, head))
        if self.fail:
            raise RuntimeError("github down")
        return self.paths, self.plain


def _engine(app: FastAPI, gh: CompareGitHub, **rounds: Any) -> ReviewEngine:
    cfg = ReviewConfig(enabled=True, seat_kinds=dict(KINDS), rounds=ReviewRoundsConfig(**rounds))
    return ReviewEngine(app_state=app.state, config=cfg, github=gh)  # type: ignore[arg-type]


async def _claimed(app: FastAPI, sha: str, trigger: str = "cli") -> str:
    run = await _create(app, sha, trigger=trigger, max_rounds=0)
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(ReviewRun).where(ReviewRun.id == run.id).values(state="running"))
    return run.id


async def _stop_at(app: FastAPI, sha: str, seat: str, outcome: dict[str, Any] | None = None) -> None:
    async with open_session(app.state.sessionmaker) as session:
        run = await store.find_run(session, REPO, PR, sha)
        assert run is not None
        await session.execute(
            update(ReviewStep)
            .where(ReviewStep.run_id == run.id, ReviewStep.seat == seat)
            .values(state="stopped", outcome=outcome or {"attempts": 1, "wrong": 1, "risky": 0})
        )


async def _states(app: FastAPI, run_id: str) -> dict[str, str]:
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        return {s.seat: s.state for s in run.steps}


async def test_a_prose_fix_skips_the_prepass_seats(app: FastAPI) -> None:
    await _seed(app, (HEADS[0], "stopped"))
    await _stop_at(app, HEADS[0], "temperance")
    run_id = await _claimed(app, HEADS[1])
    gh = CompareGitHub({"docs/a.md", "README.md"})
    await _engine(app, gh, prose_paths=PROSE)._narrow(run_id)
    assert await _states(app, run_id) == {"constance": "skipped", "temperance": "skipped", "prudence": "pending"}
    assert gh.compared == [(HEADS[0], HEADS[1])]


@pytest.mark.parametrize(
    "gh",
    [CompareGitHub({"docs/a.md", "src/a.py"}), CompareGitHub({"docs/a.md"}, plain=False), CompareGitHub(set(), fail=True)],
    ids=["code", "rebased", "unreadable"],
)
async def test_code_a_rebase_or_an_unread_compare_is_a_full_round(app: FastAPI, gh: CompareGitHub) -> None:
    await _seed(app, (HEADS[0], "stopped"))
    await _stop_at(app, HEADS[0], "constance")
    run_id = await _claimed(app, HEADS[1])
    await _engine(app, gh, prose_paths=PROSE)._narrow(run_id)
    assert set((await _states(app, run_id)).values()) == {"pending"}


async def test_a_stop_because_the_head_moved_is_a_full_round(app: FastAPI) -> None:
    await _seed(app, (HEADS[0], "stopped"))
    await _stop_at(app, HEADS[0], "constance", {"head": HEADS[1]})
    run_id = await _claimed(app, HEADS[1])
    await _engine(app, CompareGitHub({"docs/a.md"}), prose_paths=PROSE)._narrow(run_id)
    assert set((await _states(app, run_id)).values()) == {"pending"}


async def test_without_prose_paths_nothing_is_compared(app: FastAPI) -> None:
    await _seed(app, (HEADS[0], "stopped"))
    await _stop_at(app, HEADS[0], "constance")
    run_id = await _claimed(app, HEADS[1])
    gh = CompareGitHub({"docs/a.md"})
    await _engine(app, gh)._narrow(run_id)
    assert gh.compared == [] and set((await _states(app, run_id)).values()) == {"pending"}


async def test_the_final_round_skips_the_prepass_seats(app: FastAPI) -> None:
    run_id = await _claimed(app, HEADS[0], trigger="final")
    await _engine(app, CompareGitHub(set()))._narrow(run_id)
    assert await _states(app, run_id) == {"constance": "skipped", "temperance": "skipped", "prudence": "pending"}


async def test_after_changes_the_listed_seat_is_skipped(app: FastAPI) -> None:
    await _seed(app, (HEADS[0], "changes"))
    run_id = await _claimed(app, HEADS[1])
    await _engine(app, CompareGitHub(set()), after_verdict_skip=["constance"])._narrow(run_id)
    assert await _states(app, run_id) == {"constance": "skipped", "temperance": "pending", "prudence": "pending"}


# ---- the REST compare ------------------------------------------------------------------


def _compare_client(total: int, status: str = "ahead") -> Any:
    import httpx

    from cabal.core.review_engine import GitHubREST

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        start = (page - 1) * 100
        names = [f"docs/{i}.md" for i in range(start, min(start + 100, total))]
        if names and page * 100 >= total and total < 300:
            names[-1] = "src/hidden.py"  # code on the last page only
        return httpx.Response(200, json={"status": status, "files": [{"filename": n} for n in names]})

    return GitHubREST("https://api.example/", None, transport=httpx.MockTransport(handler))


async def test_the_compare_pages_past_a_hundred_files() -> None:
    gh = _compare_client(150)
    try:
        paths, plain = await gh.compare_files("o/r", HEADS[0], HEADS[1])
    finally:
        await gh.aclose()
    assert plain and len(paths) == 150 and "src/hidden.py" in paths
    assert not prose_only(paths, PROSE)


async def test_a_compare_at_githubs_cap_is_not_plain() -> None:
    gh = _compare_client(300)
    try:
        paths, plain = await gh.compare_files("o/r", HEADS[0], HEADS[1])
    finally:
        await gh.aclose()
    assert len(paths) == 300 and plain is False


async def test_a_rebased_compare_is_not_plain() -> None:
    gh = _compare_client(3, status="diverged")
    try:
        _, plain = await gh.compare_files("o/r", HEADS[0], HEADS[1])
    finally:
        await gh.aclose()
    assert plain is False
