"""A relabel on a head whose run failed queues it again (cabal issue 505)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import update
from typer.testing import CliRunner

from cabal.config.identity import ReviewConfig, ReviewRepoConfig
from cabal.core import reviews as store
from cabal.core.db import open_session
from cabal.core.models import ReviewRun, ReviewStep
from cabal.core.review_engine import ReviewEngine, _Snapshot
from tests.test_review_watch import LABEL, REPO, SHA, SHA2, WatchGitHub, _pull, _runs
from tests.test_reviews import _operator


class Notified:
    """A `commands` stand-in that records each notify_command call's stdin."""

    def __init__(self) -> None:
        self.bodies: list[dict[str, Any]] = []

    async def __call__(self, argv: list[str], *, stdin: bytes | None = None, limit_s: float = 0) -> tuple[int, str, str]:
        if argv == ["notify"]:
            self.bodies.append(json.loads(stdin or b"{}"))
        return 0, "", ""


def _engine(app: FastAPI, gh: WatchGitHub, notified: Notified | None = None) -> ReviewEngine:
    config = ReviewConfig(enabled=True, repos={REPO: ReviewRepoConfig()}, notify_command=["notify"])
    return ReviewEngine(app_state=app.state, config=config, github=gh, commands=notified or Notified())


async def _end(app: FastAPI, run_id: str, state: str, reason: str | None = None) -> None:
    """End a run as the engine would: its first step done, the run in `state`.
    The step's outcome is merged into what it had, as the engine merges it."""
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        had = dict(run.steps[0].outcome or {})
        await session.execute(
            update(ReviewStep)
            .where(ReviewStep.run_id == run_id, ReviewStep.idx == 0)
            .values(state="failed" if state == "failed" else "passed", task_id="task-1",
                    outcome={**had, "attempts": 2, "error": "timed out"})
        )
        await store.set_state(session, run_id, expected_version=run.version, state=state, reason=reason)


async def _labelled_and_ended(app: FastAPI, gh: WatchGitHub, engine: ReviewEngine, state: str) -> str:
    assert await engine.watch() == 1
    [run] = await _runs(app)
    await _end(app, run["id"], state, reason="prudence: timed out" if state == "failed" else None)
    gh.pulls[REPO] = [_pull(139)]  # the operator puts the label back on the same head
    return str(run["id"])


async def test_watch_known_a_failed_head_relabelled_is_queued_at_round_n_plus_1(app: FastAPI) -> None:
    gh = WatchGitHub({REPO: [_pull(139)]})
    notified = Notified()
    engine = _engine(app, gh, notified)
    run_id = await _labelled_and_ended(app, gh, engine, "failed")
    assert await engine.watch() == 1
    [run] = await _runs(app)
    assert run["id"] == run_id and run["sha"] == SHA
    assert (run["state"], run["round"], run["reason"], run["trigger"]) == ("queued", 2, None, "label")
    first, second, third = run["steps"]
    assert (first["state"], first["task_id"], second["state"], third["state"]) == ("pending", None, "pending", "pending")
    # What the failed round did is kept on the step, and the untouched seat has no history.
    assert first["outcome"] == {"earlier": [
        {"round": 1, "state": "failed", "task_id": "task-1", "outcome": {"attempts": 2, "error": "timed out"}}
    ]}
    assert second["outcome"] is None and third["outcome"] is None
    assert gh.removed == [(REPO, 139, LABEL), (REPO, 139, LABEL)]
    assert notified.bodies == []  # a retry is not a refusal


async def test_watch_known_a_second_failure_is_queued_at_round_3(app: FastAPI) -> None:
    gh = WatchGitHub({REPO: [_pull(139)]})
    engine = _engine(app, gh)
    run_id = await _labelled_and_ended(app, gh, engine, "failed")
    assert await engine.watch() == 1
    await _end(app, run_id, "failed", reason="temperance: no verdict")
    gh.pulls[REPO] = [_pull(139)]
    assert await engine.watch() == 1
    [run] = await _runs(app)
    assert (run["state"], run["round"]) == ("queued", 3)
    assert [e["round"] for e in run["steps"][0]["outcome"]["earlier"]] == [1, 2]


@pytest.mark.parametrize("state", ["approved", "changes"])
async def test_watch_known_a_verdict_head_relabelled_runs_nothing_but_notifies(app: FastAPI, state: str) -> None:
    gh = WatchGitHub({REPO: [_pull(139)]})
    notified = Notified()
    engine = _engine(app, gh, notified)
    run_id = await _labelled_and_ended(app, gh, engine, state)
    assert await engine.watch() == 0
    [run] = await _runs(app)
    assert (run["state"], run["round"]) == (state, 1)
    assert gh.removed == [(REPO, 139, LABEL), (REPO, 139, LABEL)]
    [body] = notified.bodies
    assert body["id"] == run_id and body["state"] == state and body["event"] == "label_ignored"
    assert f"ended {state}" in body["note"] and "verdict is final" in body["note"] and SHA[:12] in body["note"]


async def test_watch_known_an_open_run_relabelled_is_neither_queued_nor_notified(app: FastAPI) -> None:
    gh = WatchGitHub({REPO: [_pull(139)]})
    notified = Notified()
    engine = _engine(app, gh, notified)
    assert await engine.watch() == 1
    gh.pulls[REPO] = [_pull(139)]
    assert await engine.watch() == 0
    assert [r["state"] for r in await _runs(app)] == ["queued"]
    assert notified.bodies == []


async def test_watch_known_a_merging_head_relabelled_is_neither_queued_nor_notified(app: FastAPI) -> None:
    # `merging` is open (reviews.OPEN_STATES): the merge is in progress, so the label is known.
    gh = WatchGitHub({REPO: [_pull(139)]})
    notified = Notified()
    engine = _engine(app, gh, notified)
    run_id = await _labelled_and_ended(app, gh, engine, "merging")
    assert await engine.watch() == 0
    [run] = await _runs(app)
    assert (run["id"], run["state"], run["round"]) == (run_id, "merging", 1)
    assert gh.removed == [(REPO, 139, LABEL), (REPO, 139, LABEL)]
    assert notified.bodies == []


async def test_watch_known_a_label_that_wont_come_off_is_notified_once_it_does(app: FastAPI) -> None:
    gh = WatchGitHub({REPO: [_pull(139)]})
    notified = Notified()
    engine = _engine(app, gh, notified)
    await _labelled_and_ended(app, gh, engine, "approved")
    gh.remove_error = RuntimeError("no")
    assert await engine.watch() == 0
    assert notified.bodies == []  # the label is still on; the next poll says it
    gh.remove_error = None
    assert await engine.watch() == 0
    assert len(notified.bodies) == 1


async def test_watch_known_two_relabels_in_one_poll_queue_one_run(app: FastAPI) -> None:
    gh = WatchGitHub({REPO: [_pull(139)]})
    engine = _engine(app, gh)
    await _labelled_and_ended(app, gh, engine, "failed")
    # The same labelled PR listed twice in one poll (a page boundary shifting).
    gh.pulls[REPO] = [_pull(139), _pull(139)]
    assert await engine.watch() == 1
    [run] = await _runs(app)
    assert (run["state"], run["round"]) == ("queued", 2)


async def test_watch_known_losing_the_retry_race_queues_nothing_more(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = WatchGitHub({REPO: [_pull(139)]})
    notified = Notified()
    engine = _engine(app, gh, notified)
    await _labelled_and_ended(app, gh, engine, "failed")
    real = store.retry_run

    async def beaten(session: Any, run: Any, **kw: Any) -> Any:
        # Another watcher retries the head between this one's read and its update.
        async with open_session(app.state.sessionmaker) as theirs:
            fresh = await store.get_run(theirs, run.id)
            await real(theirs, fresh, trigger="label")
        raise store.StaleRun("moved")

    monkeypatch.setattr(store, "retry_run", beaten)
    assert await engine.watch() == 0
    [run] = await _runs(app)
    assert (run["state"], run["round"]) == ("queued", 2)
    assert notified.bodies == []  # the run is open again: known, not ignored


async def test_watch_known_a_failed_run_read_before_a_racing_retry_is_known(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    import cabal.core.review_engine as engine_module

    gh = WatchGitHub({REPO: [_pull(139)]})
    notified = Notified()
    engine = _engine(app, gh, notified)
    await _labelled_and_ended(app, gh, engine, "failed")
    real = engine_module.create_run

    async def stale_read(session: Any, **kw: Any) -> Any:
        run, _ = await real(session, **{**kw, "retry_failed": False})
        return run, False  # the run as read before another writer's retry landed

    monkeypatch.setattr(engine_module, "create_run", stale_read)
    assert await engine.watch() == 0
    assert notified.bodies == []  # not told "nothing ran": the other writer's retry did


async def test_watch_known_a_new_head_after_a_failure_is_a_new_run_at_round_1(app: FastAPI) -> None:
    gh = WatchGitHub({REPO: [_pull(139)]})
    engine = _engine(app, gh)
    await _labelled_and_ended(app, gh, engine, "failed")
    gh.pulls[REPO] = [_pull(139, SHA2)]
    assert await engine.watch() == 1
    runs = {r["sha"]: (r["state"], r["round"]) for r in await _runs(app)}
    assert runs == {SHA: ("failed", 1), SHA2: ("queued", 1)}


# ---- the store: what `cabal review retry <repo> <pr>` calls -----------------------------


async def _queue(app: FastAPI, sha: str = SHA) -> str:
    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(session, repo=REPO, pr=139, sha=sha, seats=["echo"])
        return run.id


async def test_retry_run_queues_a_failed_head_once(app: FastAPI) -> None:
    run_id = await _queue(app)
    await _end(app, run_id, "failed", reason="echo: no verdict")
    async with open_session(app.state.sessionmaker) as session:
        latest = await store.latest_run(session, REPO, 139)
        assert latest is not None and latest.id == run_id
        again = await store.retry_run(session, latest, requested_by="operator", trigger="cli")
        assert (again.state, again.round, again.requested_by, again.trigger) == ("queued", 2, "operator", "cli")
        # Retrying it again is refused while it is queued: one retry, one run.
        with pytest.raises(store.InvalidRun, match="still queued"):
            await store.retry_run(session, again)
    async with open_session(app.state.sessionmaker) as session:
        latest = await store.latest_run(session, REPO, 139)
        assert latest is not None and (latest.state, latest.round) == ("queued", 2)


async def test_retry_run_from_a_stale_read_is_refused(app: FastAPI) -> None:
    run_id = await _queue(app)
    await _end(app, run_id, "failed")
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        # What a caller that read the run before the retry below still holds.
        stale = SimpleNamespace(
            id=run.id, repo=run.repo, pr=run.pr, sha=run.sha, state=run.state,
            version=run.version, round=run.round, reason=run.reason, steps=[],
        )
        await store.retry_run(session, run)
    async with open_session(app.state.sessionmaker) as session:
        with pytest.raises(store.StaleRun):
            await store.retry_run(session, stale)  # type: ignore[arg-type]
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None and (run.state, run.round) == ("queued", 2)


@pytest.mark.parametrize("state", ["approved", "changes"])
async def test_retry_run_refuses_a_head_with_a_verdict(app: FastAPI, state: str) -> None:
    run_id = await _queue(app)
    await _end(app, run_id, state)
    async with open_session(app.state.sessionmaker) as session:
        run = await store.latest_run(session, REPO, 139)
        assert run is not None
        with pytest.raises(store.InvalidRun, match=f"ended {state}, which is final"):
            await store.retry_run(session, run)
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None and (run.state, run.round) == (state, 1)


async def test_retry_create_run_without_retry_failed_still_returns_the_failed_run(app: FastAPI) -> None:
    run_id = await _queue(app)
    await _end(app, run_id, "failed")
    async with open_session(app.state.sessionmaker) as session:
        run, created = await store.create_run(session, repo=REPO, pr=139, sha=SHA, seats=["echo"])
        assert (run.id, run.state, created) == (run_id, "failed", False)


async def test_retry_latest_run_is_the_newest_head(app: FastAPI) -> None:
    await _queue(app, SHA)
    newer = await _queue(app, SHA2)
    async with open_session(app.state.sessionmaker) as session:
        latest = await store.latest_run(session, REPO, 139)
        assert latest is not None and latest.id == newer
        assert await store.latest_run(session, REPO, 140) is None


# ---- the round survives the seat start ----------------------------------------------


class _NoReviews:
    async def reviews(self, repo: str, pr: int) -> list[Any]:
        return []


async def test_retry_round_survives_the_seat_reading_prior_rounds(app: FastAPI) -> None:
    run_id = await _queue(app)
    await _end(app, run_id, "failed")
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        run = await store.retry_run(session, run)
        snap = _Snapshot.of(run, None)
    config = ReviewConfig(enabled=True, review_logins={"echo": "prudence-tenishai"})
    engine = ReviewEngine(app_state=app.state, config=config, github=_NoReviews())  # type: ignore[arg-type]
    # No earlier verdicts on GitHub: prior_rounds says round 1, but this is the retry's round 2.
    assert await engine._round_notes(snap, "echo") == ""
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None and run.round == 2


# ---- POST /reviews/retry and cbl review retry ----------------------------------------


async def test_retry_route_queues_a_failed_run_at_its_next_round(app: FastAPI, client: AsyncClient) -> None:
    auth = await _operator(app, client)
    run_id = await _queue(app)
    await _end(app, run_id, "failed", reason="echo: timed out")
    r = await client.post("/reviews/retry", json={"repo": REPO, "pr": 139}, headers=auth)
    assert r.status_code == 200, r.text
    run = r.json()["run"]
    assert (run["id"], run["state"], run["round"], run["reason"], run["trigger"]) == (
        run_id, "queued", 2, None, "cli"
    )
    assert run["requested_by"]
    assert [s["state"] for s in run["steps"]] == ["pending"]
    assert run["steps"][0]["outcome"]["earlier"][0]["round"] == 1


async def test_retry_route_is_404_for_a_pr_with_no_run(app: FastAPI, client: AsyncClient) -> None:
    auth = await _operator(app, client)
    await _queue(app)
    r = await client.post("/reviews/retry", json={"repo": REPO, "pr": 140}, headers=auth)
    assert r.status_code == 404
    assert "no review run" in r.json()["detail"]


async def test_retry_route_is_409_for_an_open_run(app: FastAPI, client: AsyncClient) -> None:
    auth = await _operator(app, client)
    run_id = await _queue(app)
    r = await client.post("/reviews/retry", json={"repo": REPO, "pr": 139}, headers=auth)
    assert r.status_code == 409
    assert "still queued" in r.json()["detail"]
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None and (run.state, run.round) == ("queued", 1)


@pytest.mark.parametrize("state", ["approved", "changes"])
async def test_retry_route_is_409_for_a_run_with_a_verdict(app: FastAPI, client: AsyncClient, state: str) -> None:
    auth = await _operator(app, client)
    run_id = await _queue(app)
    await _end(app, run_id, state)
    r = await client.post("/reviews/retry", json={"repo": REPO, "pr": 139}, headers=auth)
    assert r.status_code == 409
    assert f"ended {state}, which is final" in r.json()["detail"]
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None and (run.state, run.round) == (state, 1)


async def test_retry_route_is_409_when_the_run_moved_underneath(
    app: FastAPI, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth = await _operator(app, client)
    run_id = await _queue(app)
    await _end(app, run_id, "failed")
    real_latest = store.latest_run

    async def latest_then_moved(session: Any, repo: str, pr: int, opened_at: Any = None) -> Any:
        run = await real_latest(session, repo, pr, opened_at)
        # Another writer bumps the run after the route read it.
        await session.execute(
            update(ReviewRun).where(ReviewRun.id == run.id).values(version=run.version + 1)
            .execution_options(synchronize_session=False)
        )
        return run

    monkeypatch.setattr(store, "latest_run", latest_then_moved)
    r = await client.post("/reviews/retry", json={"repo": REPO, "pr": 139}, headers=auth)
    assert r.status_code == 409
    assert "moved since version" in r.json()["detail"]
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None and (run.state, run.round) == ("failed", 1)


async def test_retry_route_needs_the_operator(app: FastAPI, client: AsyncClient) -> None:
    run_id = await _queue(app)
    await _end(app, run_id, "failed")
    r = await client.post("/reviews/retry", json={"repo": REPO, "pr": 139})
    assert r.status_code == 401
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None and run.state == "failed"


_RETRIED = {
    "run": {
        "id": "run-1", "repo": REPO, "pr": 139, "sha": SHA, "round": 2, "state": "queued", "reason": None,
        "steps": [{"idx": 0, "seat": "prudence", "state": "pending", "task_id": None, "outcome": None}],
    }
}


def test_cbl_review_retry_prints_the_run_as_start_does(monkeypatch: pytest.MonkeyPatch) -> None:
    from cabal.cli.main import app as cbl

    calls: list[dict[str, Any]] = []

    def retry(**kw: Any) -> dict[str, Any]:
        calls.append(kw)
        return _RETRIED

    monkeypatch.setattr("cabal.cli.main.api.TokenStore.load", lambda self: "tok")
    monkeypatch.setattr("cabal.cli.main.api.review_retry", retry)
    out = CliRunner().invoke(cbl, ["review", "retry", REPO, "139"])
    assert out.exit_code == 0, out.output
    assert calls == [{"token": "tok", "repo": REPO, "pr": 139}]
    assert out.output.splitlines() == [
        f"run-1  {REPO}#139 at {SHA[:12]}  round 2  queued",
        "  0. prudence       pending",
    ]


def test_cbl_review_retry_reports_a_refusal(monkeypatch: pytest.MonkeyPatch) -> None:
    from cabal.cli.main import app as cbl

    def refused(**kw: Any) -> dict[str, Any]:
        request = httpx.Request("POST", "http://cabal/reviews/retry")
        response = httpx.Response(409, json={"detail": "ended approved, which is final"}, request=request)
        raise httpx.HTTPStatusError("409", request=request, response=response)

    monkeypatch.setattr("cabal.cli.main.api.TokenStore.load", lambda self: "tok")
    monkeypatch.setattr("cabal.cli.main.api.review_retry", refused)
    out = CliRunner().invoke(cbl, ["review", "retry", REPO, "139"])
    assert out.exit_code == 1
    assert "failed: 409" in out.output and "which is final" in out.output
