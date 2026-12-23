"""The review engine (cabal issue 399, step 3)."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import update

from cabal.config.identity import ReviewConfig
from cabal.core import reviews as store
from cabal.core.db import open_session
from cabal.core.models import Conversation, ReviewRun, ReviewStep
from cabal.core.review_engine import (
    Review,
    ReviewEngine,
    _Snapshot,
    parse_prepass,
    parse_reply_review,
    prior_rounds,
    review_at,
)

SHA = "4cc6d008c35e6f21f8fb58140c17350bfa22ca1d"
OTHER = "14347dc0000000000000000000000000000000ab"
REPO = "tenishai/techne-next"


# ---- parsing ------------------------------------------------------------------------


def test_parse_prepass_reads_the_verdict_counts() -> None:
    assert parse_prepass("intro\n## Verdict\n12 verified, 2 risky, 0 wrong\n## RISKY\n9 wrong") == {
        "wrong": 0,
        "risky": 2,
    }
    assert parse_prepass("## Verdict\n1 WRONG, 0 risky") == {"wrong": 1, "risky": 0}


def test_parse_prepass_reads_counts_written_as_a_sentence() -> None:
    # Temperance on the scratch bento, 2026-12-21 (issue 554).
    text = "## Verdict\nI checked 14 assertions. 14 are confirmed, 0 are wrong, 0 are risky and 0 are mechanical."
    assert parse_prepass(text) == {"wrong": 0, "risky": 0}
    assert parse_prepass("## Verdict\n1 is wrong, 2 are risky") == {"wrong": 1, "risky": 2}
    assert parse_prepass("## Verdict\n14 are confirmed") is None


@pytest.mark.parametrize("text", ["", "no verdict here, 0 wrong", "## Verdict\nall good", "## Verdict\n## X\n0 wrong"])
def test_a_missing_verdict_or_count_is_none_never_zero(text: str) -> None:
    assert parse_prepass(text) is None


@pytest.mark.parametrize(
    "text, ruling",
    [
        ("findings\n## Verdict: LGTM\nship it", "LGTM"),
        ("**Verdict: LGTM**: unposted", "LGTM"),
        ("**Verdict: Needs Minor Changes**: one Important finding", "Needs Minor Changes"),
        ("**Verdict:** Needs Major Changes", "Needs Major Changes"),
        ("### Verdict\n\n**LGTM** - the tests cover it\n## Notes\n**Needs Major Changes** in an old round", "LGTM"),
        ("## verdict: needs minor changes", "Needs Minor Changes"),
        # The ruling repeated in two forms is still one ruling.
        ("**Verdict: LGTM**\n\n## Verdict: LGTM", "LGTM"),
    ],
)
def test_parse_reply_review_reads_the_ruling(text: str, ruling: str) -> None:
    assert parse_reply_review(text) == ruling


@pytest.mark.parametrize(
    "text",
    [
        "looks good to me",
        "## Verdict\nI'd merge it",  # no ruling in the vocabulary
        "LGTM",  # a bare word is not a verdict
        "**Verdict: LGTM**\n## Verdict: Needs Major Changes",  # two rulings: unreadable
        "Prudence would say **Verdict: LGTM** here",  # not at the start of a line
    ],
)
def test_a_missing_or_conflicting_ruling_is_none_never_lgtm(text: str) -> None:
    assert parse_reply_review(text) is None


def _r(state: str, sha: str, rid: int, at: str, login: str = "prudence-tenishai") -> Review:
    return Review(login=login, state=state, commit_id=sha, review_id=rid, submitted_at=at)


def test_review_at_takes_her_latest_verdict_at_the_sha() -> None:
    reviews = [
        _r("CHANGES_REQUESTED", SHA, 1, "2026-11-13T10:00:00Z"),
        _r("APPROVED", SHA, 2, "2026-11-13T11:00:00Z"),
        _r("COMMENTED", SHA, 3, "2026-11-13T12:00:00Z"),
        _r("APPROVED", SHA, 4, "2026-11-13T13:00:00Z", login="someone-else"),
        _r("APPROVED", OTHER, 5, "2026-11-13T14:00:00Z"),
    ]
    found = review_at(reviews, "prudence-tenishai", SHA)
    assert found is not None and found.review_id == 2
    assert review_at(reviews, "prudence-tenishai", "f" * 40) is None


def test_prior_rounds_counts_earlier_heads() -> None:
    assert prior_rounds([], "prudence-tenishai", SHA) == (1, None)
    reviews = [
        _r("CHANGES_REQUESTED", "a" * 40, 1, "2026-11-12T10:00:00Z"),
        _r("CHANGES_REQUESTED", "a" * 40, 2, "2026-11-12T11:00:00Z"),
        _r("CHANGES_REQUESTED", OTHER, 3, "2026-11-13T10:00:00Z"),
        _r("APPROVED", SHA, 4, "2026-11-13T12:00:00Z"),
    ]
    round_, prev = prior_rounds(reviews, "prudence-tenishai", SHA)
    assert round_ == 3
    assert prev == {"state": "CHANGES_REQUESTED", "sha": OTHER, "review_id": 3}


# ---- the engine against the test app's echo agent ------------------------------------


class FakeGitHub:
    def __init__(self, head: str = SHA, reviews: list[Review] | None = None) -> None:
        self.head = head
        self.review_list = reviews or []
        self.head_calls = 0

    async def head_sha(self, repo: str, pr: int) -> str:
        self.head_calls += 1
        return self.head

    async def reviews(self, repo: str, pr: int) -> list[Review]:
        return list(self.review_list)


def _prepare(brief: str, workspace: str = "/tmp/ws-1") -> list[str]:
    payload = json.dumps({"workspace": workspace, "brief": brief, "metadata": {"daedalus_workspace": "ws-1"}})
    return [sys.executable, "-c", f"import sys; print('progress'); print({payload!r})"]


def _engine(app: FastAPI, gh: FakeGitHub, **cfg: Any) -> tuple[ReviewEngine, list[list[str]]]:
    calls: list[list[str]] = []
    from cabal.core.review_engine import run_command

    async def recording(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        calls.append(argv)
        return await run_command(argv, **kw)

    cfg.setdefault("seat_kinds", {"echo": "prepass"})
    config = ReviewConfig(enabled=True, **cfg)
    return ReviewEngine(app_state=app.state, config=config, github=gh, commands=recording), calls


async def _queue(app: FastAPI, seats: list[str] | None = None) -> str:
    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(session, repo=REPO, pr=139, sha=SHA, seats=seats or ["echo"])
        return run.id


async def _run(app: FastAPI, run_id: str) -> dict[str, Any]:
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        return store.to_dict(run)


async def _until_task_ends(app: FastAPI, task_id: str) -> None:
    for _ in range(250):
        async with app.state.sessionmaker() as s:
            row = await s.get(Conversation, task_id)
        if row is not None and row.state not in ("submitted", "working"):
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"task {task_id} never ended")


async def _drive(app: FastAPI, engine: ReviewEngine, run_id: str, ticks: int = 6) -> dict[str, Any]:
    """Tick until the run ends, letting each dispatched seat finish in between."""
    body = await _run(app, run_id)
    for _ in range(ticks):
        await engine.tick()
        body = await _run(app, run_id)
        if body["state"] not in ("queued", "running"):
            return body
        for step in body["steps"]:
            if step["state"] == "running" and step["task_id"]:
                await _until_task_ends(app, step["task_id"])
    return body


async def test_a_clean_prepass_approves_a_one_seat_run(app: FastAPI) -> None:
    gh = FakeGitHub()
    engine, calls = _engine(
        app, gh, prepare_command=_prepare("x\n## Verdict\n4 verified, 1 risky, 0 wrong"),
        cleanup_command=["true", "{workspace}"],
    )
    run_id = await _queue(app)
    body = await _drive(app, engine, run_id)
    assert body["state"] == "approved", body
    step = body["steps"][0]
    assert step["state"] == "passed" and step["sha"] == SHA and step["workspace"] == "/tmp/ws-1"
    assert step["outcome"]["wrong"] == 0 and step["outcome"]["risky"] == 1
    assert ["true", "/tmp/ws-1"] in calls  # the checkout was cleaned up
    async with app.state.sessionmaker() as s:
        row = await s.get(Conversation, step["task_id"])
    assert row is not None and row.target_agent == "echo"
    assert (row.result_json or {}).get("metadata", {}).get("daedalus_workspace") == "ws-1"


async def test_a_failed_cleanup_is_recorded_on_the_step(app: FastAPI) -> None:
    # Issue 476: a cleanup that fails leaves the checkout behind; the step says so.
    failing = [sys.executable, "-c", "import sys; sys.stderr.write('rm: busy'); sys.exit(2)", "{workspace}"]
    engine, _ = _engine(
        app, FakeGitHub(), prepare_command=_prepare("x\n## Verdict\n0 wrong", workspace="/tmp/ws-476"),
        cleanup_command=failing,
    )
    run_id = await _queue(app)
    body = await _drive(app, engine, run_id)
    assert body["state"] == "approved", body
    step = body["steps"][0]
    assert step["state"] == "passed" and step["outcome"]["wrong"] == 0
    assert step["outcome"]["cleanup"] == {"ok": False, "rc": 2, "error": "rm: busy", "workspace": "/tmp/ws-476"}


async def test_a_clean_cleanup_records_nothing(app: FastAPI) -> None:
    engine, _ = _engine(
        app, FakeGitHub(), prepare_command=_prepare("x\n## Verdict\n0 wrong"),
        cleanup_command=["true", "{workspace}"],
    )
    body = await _drive(app, engine, await _queue(app))
    assert body["state"] == "approved", body
    assert "cleanup" not in body["steps"][0]["outcome"]


async def test_a_wrong_item_stops_the_run_and_skips_the_rest(app: FastAPI) -> None:
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x\n## Verdict\n2 wrong, 0 risky"))
    run_id = await _queue(app, ["echo", "prudence"])
    body = await _drive(app, engine, run_id)
    assert body["state"] == "stopped" and body["reason"] == "echo found 2 wrong"
    assert [s["state"] for s in body["steps"]] == ["stopped", "skipped"]


async def test_a_moved_head_stops_before_anything_is_dispatched(app: FastAPI) -> None:
    engine, calls = _engine(app, FakeGitHub(head=OTHER), prepare_command=_prepare("x"))
    run_id = await _queue(app)
    body = await _drive(app, engine, run_id)
    assert body["state"] == "stopped" and body["reason"].startswith("head moved to 14347dc")
    assert body["steps"][0]["task_id"] is None
    assert calls == []


async def test_a_reply_without_a_verdict_is_retried_once_then_fails(app: FastAPI) -> None:
    engine, calls = _engine(app, FakeGitHub(), prepare_command=_prepare("looks fine to me"))
    run_id = await _queue(app)
    body = await _drive(app, engine, run_id, ticks=10)
    assert body["state"] == "failed" and body["reason"] == "echo: no verdict"
    assert body["steps"][0]["outcome"]["attempts"] == 2
    assert len(calls) == 2  # prepared twice


async def test_a_github_review_seat_reads_her_review_at_the_sha(app: FastAPI) -> None:
    gh = FakeGitHub(reviews=[_r("APPROVED", SHA, 77, "2026-11-13T14:50:24Z")])
    engine, _ = _engine(
        app, gh, prepare_command=_prepare("review it"),
        seat_kinds={"echo": "github_review"}, review_logins={"echo": "prudence-tenishai"},
    )
    run_id = await _queue(app)
    body = await _drive(app, engine, run_id)
    assert body["state"] == "approved"
    assert body["steps"][0]["outcome"]["verdict"] == "APPROVED"
    assert body["steps"][0]["outcome"]["review_id"] == 77


async def test_changes_requested_ends_the_run_as_changes(app: FastAPI) -> None:
    gh = FakeGitHub(reviews=[_r("CHANGES_REQUESTED", SHA, 78, "2026-11-13T14:50:24Z")])
    engine, _ = _engine(
        app, gh, prepare_command=_prepare("review it"),
        seat_kinds={"echo": "github_review"}, review_logins={"echo": "prudence-tenishai"},
    )
    body = await _drive(app, engine, await _queue(app))
    assert body["state"] == "changes"


async def test_round_two_brief_names_the_previous_verdict(app: FastAPI) -> None:
    gh = FakeGitHub(reviews=[_r("CHANGES_REQUESTED", OTHER, 70, "2026-11-12T10:00:00Z")])
    seen: list[str] = []

    async def capture(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        notes = argv[-1]
        seen.append(Path(notes).read_text() if notes else "")  # noqa: ASYNC240
        return 0, json.dumps({"workspace": "w", "brief": "b"}), ""

    engine = ReviewEngine(
        app_state=app.state,
        config=ReviewConfig(
            enabled=True, prepare_command=["prep", "{notes}"],
            seat_kinds={"echo": "github_review"}, review_logins={"echo": "prudence-tenishai"},
        ),
        github=gh, commands=capture,
    )
    run_id = await _queue(app)
    await engine.tick()
    assert "round 2" in seen[0] and "CHANGES_REQUESTED at 14347dc00000" in seen[0]
    body = await _run(app, run_id)
    assert body["round"] == 2 and body["prev_verdict"]["review_id"] == 70


async def test_the_next_seat_gets_the_prepass_reply(app: FastAPI) -> None:
    """Temperance's report reaches Prudence: the prepass seat's reply is written to
    the file {prepass} names in the next seat's prepare command."""
    gh = FakeGitHub(reviews=[_r("APPROVED", SHA, 9, "2026-11-13T15:00:00Z")])
    seen: dict[str, str] = {}

    dirs: dict[str, list[str]] = {}

    async def prep(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        seat, prepass, pdir = argv[1], argv[2], argv[3]
        seen[seat] = Path(prepass).read_text() if prepass else ""  # noqa: ASYNC240
        dirs[seat] = sorted(p.name for p in Path(pdir).iterdir()) if pdir else []  # noqa: ASYNC240
        brief = "x\n## Verdict\n5 verified, 1 risky, 0 wrong" if seat == "echo" else "review"
        return 0, json.dumps({"workspace": f"/w/{seat}", "brief": brief}), ""

    engine = ReviewEngine(
        app_state=app.state,
        config=ReviewConfig(
            enabled=True, prepare_command=["prep", "{seat}", "{prepass}", "{prepass_dir}"],
            seat_kinds={"echo": "prepass", "ghostly": "github_review"},
            review_logins={"ghostly": "prudence-tenishai"},
        ),
        github=gh, commands=prep,
    )
    run_id = await _queue(app, ["echo", "ghostly"])
    await engine.tick()
    await _until_task_ends(app, (await _run(app, run_id))["steps"][0]["task_id"])
    await engine.tick()  # echo collected and passed
    await engine.tick()  # ghostly prepared
    assert seen["echo"] == ""
    assert "## Verdict" in seen["ghostly"] and "5 verified, 1 risky, 0 wrong" in seen["ghostly"]
    assert dirs == {"echo": [], "ghostly": ["0-echo.md"]}


async def test_a_review_seat_gets_every_prepass_report_in_seat_order(app: FastAPI) -> None:
    """Issue 563: {prepass_dir} holds each passing pre-pass reply under its seat's name,
    whatever the order; {prepass} still holds the last one."""
    got: dict[str, Any] = {}

    async def prep(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        pdir = Path(argv[2])
        got["files"] = {p.name: p.read_text() for p in sorted(pdir.iterdir())}  # noqa: ASYNC240
        got["prepass"] = Path(argv[1]).read_text()  # noqa: ASYNC240
        got["dir"] = pdir
        return 0, json.dumps({"workspace": "/w", "brief": "b"}), ""

    engine = ReviewEngine(
        app_state=app.state,
        config=ReviewConfig(enabled=True, prepare_command=["prep", "{prepass}", "{prepass_dir}"]),
        github=FakeGitHub(), commands=prep,
    )
    snap = _Snapshot(run_id="r", repo=REPO, pr=139, sha=SHA, last_idx=-1, step=None)
    await engine._prepare(snap, "prudence", "", [("temperance", "T report"), ("constance", "C report")])
    assert got["files"] == {"0-temperance.md": "T report", "1-constance.md": "C report"}
    assert got["prepass"] == "C report"
    assert not got["dir"].exists()  # removed when the command exits


async def test_a_reply_review_seat_passes_on_lgtm_without_reading_github(app: FastAPI) -> None:
    gh = FakeGitHub()  # no reviews on the PR: the outcome comes from her reply
    engine, _ = _engine(
        app, gh, prepare_command=_prepare("findings\n**Verdict: LGTM**: unposted"),
        seat_kinds={"echo": "reply_review"},
    )
    body = await _drive(app, engine, await _queue(app))
    assert body["state"] == "approved", body
    outcome = body["steps"][0]["outcome"]
    assert outcome["reply_verdict"] == "LGTM" and "verdict" not in outcome


async def test_a_reply_review_needing_changes_ends_the_run_as_changes(app: FastAPI) -> None:
    engine, _ = _engine(
        app, FakeGitHub(), prepare_command=_prepare("findings\n**Verdict: Needs Minor Changes**: one Important"),
        seat_kinds={"echo": "reply_review"},
    )
    body = await _drive(app, engine, await _queue(app))
    assert body["state"] == "changes"
    outcome = body["steps"][0]["outcome"]
    assert outcome["reply_verdict"] == "Needs Minor Changes" and "verdict" not in outcome


async def test_a_reply_review_without_a_ruling_is_retried_once_then_fails(app: FastAPI) -> None:
    engine, calls = _engine(
        app, FakeGitHub(), prepare_command=_prepare("I looked, it's fine"),
        seat_kinds={"echo": "reply_review"},
    )
    body = await _drive(app, engine, await _queue(app), ticks=10)
    assert body["state"] == "failed" and body["reason"] == "echo: no verdict"
    assert len(calls) == 2


async def test_a_reply_review_seat_is_told_its_unposted_ruling_from_an_earlier_head(app: FastAPI) -> None:
    # Issue 516: with posting off, round notes come from earlier runs' reply_verdict,
    # not GitHub. A head where she gave no ruling isn't a round.
    third = "f" * 40
    async with open_session(app.state.sessionmaker) as session:
        for sha, outcome, when in (
            (OTHER, {"reply_verdict": "Needs Minor Changes", "attempts": 1}, datetime(2026, 11, 30, 10, tzinfo=UTC)),
            (third, {"attempts": 2}, datetime(2026, 11, 30, 11, tzinfo=UTC)),
        ):
            run, _ = await store.create_run(session, repo=REPO, pr=139, sha=sha, seats=["echo"])
            await session.execute(
                update(ReviewStep).where(ReviewStep.run_id == run.id)
                .values(state="passed", outcome=outcome, finished_at=when)
            )
            # Ended, as a real earlier round is, so the engine doesn't claim it.
            await session.execute(update(ReviewRun).where(ReviewRun.id == run.id).values(state="changes"))
        await session.commit()
    seen: list[str] = []

    async def capture(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        notes = argv[-1]
        seen.append(Path(notes).read_text() if notes else "")  # noqa: ASYNC240
        return 0, json.dumps({"workspace": "w", "brief": "b"}), ""

    engine = ReviewEngine(
        app_state=app.state,
        config=ReviewConfig(
            enabled=True, prepare_command=["prep", "{notes}"],
            seat_kinds={"echo": "reply_review"}, review_logins={"echo": "prudence-tenishai"},
        ),
        github=FakeGitHub(reviews=[_r("APPROVED", third, 5, "2026-11-30T12:00:00Z")]), commands=capture,
    )
    run_id = await _queue(app)
    await engine.tick()
    assert "round 2" in seen[0] and "Needs Minor Changes at 14347dc00000" in seen[0]
    body = await _run(app, run_id)
    assert body["round"] == 2 and body["prev_verdict"] == {"state": "Needs Minor Changes", "sha": OTHER}


async def test_a_final_run_tells_the_reviewer_so(app: FastAPI) -> None:
    seen: list[str] = []

    async def capture(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        notes = argv[-1]
        seen.append(Path(notes).read_text() if notes else "")  # noqa: ASYNC240
        return 0, json.dumps({"workspace": "w", "brief": "b"}), ""

    engine = ReviewEngine(
        app_state=app.state,
        config=ReviewConfig(enabled=True, prepare_command=["prep", "{notes}"], seat_kinds={"echo": "reply_review"}),
        github=FakeGitHub(), commands=capture,
    )
    async with open_session(app.state.sessionmaker) as session:
        await store.create_run(session, repo=REPO, pr=139, sha=SHA, seats=["echo"], trigger="final")
    await engine.tick()
    assert "final run past the round cap" in seen[0] and "below Critical" in seen[0]
    assert "final round" not in seen[0]


async def test_a_first_reply_review_gets_no_round_notes(app: FastAPI) -> None:
    seen: list[str] = []

    async def capture(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        seen.append(argv[-1])
        return 0, json.dumps({"workspace": "w", "brief": "b"}), ""

    engine = ReviewEngine(
        app_state=app.state,
        config=ReviewConfig(enabled=True, prepare_command=["prep", "{notes}"], seat_kinds={"echo": "reply_review"}),
        github=FakeGitHub(), commands=capture,
    )
    run_id = await _queue(app)
    await engine.tick()
    assert seen == [""]
    assert (await _run(app, run_id))["round"] == 1


async def test_a_reply_review_seat_gets_the_prepass_reply(app: FastAPI) -> None:
    """Prudence is briefed with Temperance's report whether or not she posts."""
    seen: dict[str, str] = {}

    async def prep(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        seat, prepass = argv[1], argv[2]
        seen[seat] = Path(prepass).read_text() if prepass else ""  # noqa: ASYNC240
        brief = "x\n## Verdict\n5 verified, 1 risky, 0 wrong" if seat == "echo" else "## Verdict: LGTM"
        return 0, json.dumps({"workspace": f"/w/{seat}", "brief": brief}), ""

    engine = ReviewEngine(
        app_state=app.state,
        config=ReviewConfig(
            enabled=True, prepare_command=["prep", "{seat}", "{prepass}"],
            seat_kinds={"echo": "prepass", "ghostly": "reply_review"},
        ),
        github=FakeGitHub(), commands=prep,
    )
    run_id = await _queue(app, ["echo", "ghostly"])
    await engine.tick()
    await _until_task_ends(app, (await _run(app, run_id))["steps"][0]["task_id"])
    await engine.tick()  # echo collected and passed
    await engine.tick()  # ghostly prepared
    assert "5 verified, 1 risky, 0 wrong" in seen["ghostly"]


async def test_no_review_at_the_sha_is_a_failure_not_a_pass(app: FastAPI) -> None:
    gh = FakeGitHub(reviews=[_r("APPROVED", OTHER, 5, "2026-11-12T10:00:00Z")])
    engine, _ = _engine(
        app, gh, prepare_command=_prepare("review it"),
        seat_kinds={"echo": "github_review"}, review_logins={"echo": "prudence-tenishai"},
    )
    body = await _drive(app, engine, await _queue(app), ticks=10)
    assert body["state"] == "failed" and "no review by prudence-tenishai at 4cc6d008c35e" in body["reason"]


async def test_a_prepare_failure_fails_the_run_after_one_retry(app: FastAPI) -> None:
    engine, _ = _engine(app, FakeGitHub(), prepare_command=[sys.executable, "-c", "import sys; sys.exit(3)"])
    body = await _drive(app, engine, await _queue(app))
    assert body["state"] == "failed" and body["reason"].startswith("echo: prepare exited 3")
    assert body["steps"][0]["task_id"] is None


async def test_max_running_holds_the_rest_queued(app: FastAPI) -> None:
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x\n## Verdict\n0 wrong"), max_running=1)
    first = await _queue(app)
    async with open_session(app.state.sessionmaker) as session:
        second, _ = await store.create_run(session, repo=REPO, pr=140, sha=SHA, seats=["echo"])
        second_id = second.id
    await engine.tick()
    states = sorted([(await _run(app, first))["state"], (await _run(app, second_id))["state"]])
    assert states == ["queued", "running"]


async def test_a_cancel_wins_over_the_engine(app: FastAPI) -> None:
    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x\n## Verdict\n0 wrong"))
    run_id = await _queue(app)
    await engine.tick()
    body = await _run(app, run_id)
    await _until_task_ends(app, body["steps"][0]["task_id"])
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        assert await store.cancel_run(session, run, reason="by hand") == [body["steps"][0]["task_id"]]
    await engine.tick()
    after = await _run(app, run_id)
    assert after["state"] == "canceled" and after["steps"][0]["state"] == "stopped"


async def test_a_stuck_seat_times_out(app: FastAPI) -> None:
    from sqlalchemy import update

    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=1)
    run_id = await _queue(app)
    await engine.tick()
    task_id = (await _run(app, run_id))["steps"][0]["task_id"]
    await _until_task_ends(app, task_id)
    async with open_session(app.state.sessionmaker) as session:  # pin it as still working
        await session.execute(update(Conversation).where(Conversation.task_id == task_id).values(state="working"))
    await engine.tick(now=datetime.now(UTC) + timedelta(seconds=5))
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "pending"  # retried once
    assert step["outcome"]["last_error"].startswith("no outcome within 1s")


async def test_the_engine_is_off_unless_enabled(app: FastAPI) -> None:
    assert app.state.review_engine is None


# ---- Prudence, PR 425 round 1: GitHub reads that keep failing ---------------------


class BrokenGitHub(FakeGitHub):
    def __init__(self, status: int, *, on: str = "head", **kw: Any) -> None:
        super().__init__(**kw)
        self.status = status
        self.on = on

    def _raise(self) -> None:
        import httpx

        request = httpx.Request("GET", "https://api.github.com/x")
        raise httpx.HTTPStatusError("boom", request=request, response=httpx.Response(self.status, request=request))

    async def head_sha(self, repo: str, pr: int) -> str:
        if self.on == "head":
            self._raise()
        return await super().head_sha(repo, pr)

    async def reviews(self, repo: str, pr: int) -> list[Review]:
        if self.on == "reviews":
            self._raise()
        return await super().reviews(repo, pr)


async def test_a_404_on_the_head_fails_the_run_and_frees_its_slot(app: FastAPI) -> None:
    engine, calls = _engine(app, BrokenGitHub(404), prepare_command=_prepare("x"), max_running=1)
    first = await _queue(app)
    async with open_session(app.state.sessionmaker) as session:
        second, _ = await store.create_run(session, repo=REPO, pr=140, sha=SHA, seats=["echo"])
        second_id = second.id
    for _ in range(4):
        await engine.tick()
    one, two = await _run(app, first), await _run(app, second_id)
    assert {one["state"], two["state"]} == {"failed"}  # both got their turn, neither stuck
    assert one["reason"] == "echo: GitHub head: HTTP 404"
    assert one["steps"][0]["outcome"]["attempts"] == 2
    assert calls == []  # nothing was prepared


async def test_an_outage_is_waited_out_then_fails_after_step_timeout(app: FastAPI) -> None:
    engine, _ = _engine(app, BrokenGitHub(502), prepare_command=_prepare("x"), step_timeout_s=60)
    run_id = await _queue(app)
    t0 = datetime.now(UTC)
    await engine.tick(now=t0)
    await engine.tick(now=t0 + timedelta(seconds=30))
    body = await _run(app, run_id)
    assert body["state"] == "running" and body["steps"][0]["state"] == "pending"
    assert "github_error_since" in body["steps"][0]["outcome"]
    await engine.tick(now=t0 + timedelta(seconds=61))  # first window over: one retry
    await engine.tick(now=t0 + timedelta(seconds=62))
    await engine.tick(now=t0 + timedelta(seconds=123))  # second window over: fails
    body = await _run(app, run_id)
    assert body["state"] == "failed" and "GitHub head unreadable" in body["reason"]
    assert "github_error_since" not in body["steps"][0]["outcome"]


async def test_a_429_is_an_outage_not_a_failure(app: FastAPI) -> None:
    engine, _ = _engine(app, BrokenGitHub(429), prepare_command=_prepare("x"))
    run_id = await _queue(app)
    await engine.tick()
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "running" and "attempts" not in body["steps"][0]["outcome"]


async def test_a_404_reading_reviews_fails_after_one_retry(app: FastAPI) -> None:
    gh = BrokenGitHub(404, on="reviews")
    engine, _ = _engine(
        app, gh, prepare_command=_prepare("review it"),
        seat_kinds={"echo": "github_review"}, review_logins={"echo": "prudence-tenishai"},
    )
    body = await _drive(app, engine, await _queue(app), ticks=10)
    assert body["state"] == "failed" and body["reason"] == "echo: GitHub reviews: HTTP 404"


async def test_a_timed_out_seat_is_aborted_before_the_retry(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    from sqlalchemy import update

    engine, _ = _engine(app, FakeGitHub(), prepare_command=_prepare("x"), step_timeout_s=1)
    aborted: list[str] = []
    monkeypatch.setattr(
        app.state.dispatch_router.abort_coordinator, "abort",
        lambda task_id, reason: aborted.append(task_id) or 1,
    )
    run_id = await _queue(app)
    await engine.tick()
    task_id = (await _run(app, run_id))["steps"][0]["task_id"]
    await _until_task_ends(app, task_id)
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(Conversation).where(Conversation.task_id == task_id).values(state="working"))
    await engine.tick(now=datetime.now(UTC) + timedelta(seconds=5))
    assert aborted == [task_id]


# ---- Prudence, PR 425 round 2 -----------------------------------------------------


async def test_a_cancel_during_prepare_aborts_the_new_seat_and_cleans_up(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cabal.core.review_engine import run_command

    aborted: list[str] = []
    monkeypatch.setattr(
        app.state.dispatch_router.abort_coordinator, "abort",
        lambda task_id, reason: aborted.append(task_id) or 1,
    )
    run_id = await _queue(app)
    calls: list[list[str]] = []

    async def cancel_while_preparing(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        calls.append(argv)
        if len(calls) == 1:  # the prepare_command: the operator cancels meanwhile
            async with open_session(app.state.sessionmaker) as session:
                run = await store.get_run(session, run_id)
                assert run is not None
                assert await store.cancel_run(session, run, reason="by hand") == []
        return await run_command(argv, **kw)

    config = ReviewConfig(
        enabled=True, seat_kinds={"echo": "prepass"},
        prepare_command=_prepare("x\n## Verdict\n0 wrong", workspace="/tmp/ws-9"),
        cleanup_command=["true", "{workspace}"],
    )
    engine = ReviewEngine(app_state=app.state, config=config, github=FakeGitHub(), commands=cancel_while_preparing)
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "canceled"
    step = body["steps"][0]
    assert step["state"] == "skipped" and step["task_id"] is None  # not overwritten with running
    assert len(aborted) == 1  # the task dispatched after the cancel was stopped
    assert calls[-1] == ["true", "/tmp/ws-9"]  # and its workspace cleaned up


class FlakyGitHub(BrokenGitHub):
    """Fails the read named by `on` until `on` is changed."""


async def test_an_error_timestamp_does_not_outlive_a_good_read(app: FastAPI) -> None:
    gh = FlakyGitHub(502)
    engine, _ = _engine(app, gh, prepare_command=_prepare("x"), step_timeout_s=60)
    run_id = await _queue(app)
    await engine.tick()
    assert "github_error_since" in (await _run(app, run_id))["steps"][0]["outcome"]
    gh.on = "none"  # GitHub is back: the head reads, the seat starts
    await engine.tick()
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "running" and "github_error_since" not in step["outcome"]


async def test_a_retry_forgets_the_outage_that_came_before_it(app: FastAPI) -> None:
    gh = FlakyGitHub(502)
    engine, _ = _engine(app, gh, prepare_command=_prepare("x"), step_timeout_s=60)
    run_id = await _queue(app)
    await engine.tick()
    gh.status = 404  # now a hard failure: retried once
    await engine.tick()
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "pending" and step["outcome"]["attempts"] == 1
    assert "github_error_since" not in step["outcome"]


# ---- Prudence, PR 426 --------------------------------------------------------------


async def test_a_step_that_ends_after_an_outage_keeps_no_error_timestamp(app: FastAPI) -> None:
    gh = BrokenGitHub(502, on="reviews", reviews=[_r("APPROVED", SHA, 9, "2026-11-13T12:00:00Z")])
    engine, _ = _engine(
        app, gh, prepare_command=_prepare("review it"),
        seat_kinds={"echo": "github_review"}, review_logins={"echo": "prudence-tenishai"},
    )
    run_id = await _queue(app)
    await engine.tick()  # the seat starts
    await _until_task_ends(app, (await _run(app, run_id))["steps"][0]["task_id"])
    await engine.tick()  # reading her review fails: an outage
    assert "github_error_since" in (await _run(app, run_id))["steps"][0]["outcome"]
    gh.on = "none"
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "approved" and body["steps"][0]["state"] == "passed"
    assert "github_error_since" not in body["steps"][0]["outcome"]


# ---- issue 500: a timed-out github_review seat reads the review she posted ---------


def _late_engine(
    app: FastAPI, gh: FakeGitHub, kind: str = "github_review"
) -> tuple[ReviewEngine, list[list[str]]]:
    return _engine(
        app, gh, prepare_command=_prepare("review it"), step_timeout_s=1,
        seat_kinds={"echo": kind}, review_logins={"echo": "prudence-tenishai"},
    )


async def _time_out(app: FastAPI, engine: ReviewEngine, run_id: str) -> str:
    """Start the seat, pin its task as still working, and tick past the bound."""
    await engine.tick()
    task_id = (await _run(app, run_id))["steps"][0]["task_id"]
    await _time_out_started(app, engine, task_id)
    return task_id


def _aborts(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    aborted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        app.state.dispatch_router.abort_coordinator, "abort",
        lambda task_id, reason: aborted.append((task_id, reason)) or 1,
    )
    return aborted


async def test_a_timed_out_seat_with_an_approval_at_the_sha_passes(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeGitHub()
    engine, calls = _late_engine(app, gh)
    aborted = _aborts(app, monkeypatch)
    run_id = await _queue(app)
    await engine.tick()
    task_id = (await _run(app, run_id))["steps"][0]["task_id"]
    gh.review_list = [_r("APPROVED", SHA, 81, "2026-11-29T10:00:00Z")]  # posted, task still winding down
    await _time_out_started(app, engine, task_id)
    body = await _run(app, run_id)
    assert body["state"] == "approved", body
    step = body["steps"][0]
    assert step["state"] == "passed" and step["outcome"]["verdict"] == "APPROVED"
    assert step["outcome"]["review_id"] == 81 and step["outcome"]["read_after"] == "timeout"
    assert step["outcome"]["attempts"] == 1 and "last_error" not in step["outcome"]
    assert aborted == [(task_id, "review posted")]  # the still-running task is stopped
    assert len(calls) == 1  # and no second review is prepared


async def _time_out_started(app: FastAPI, engine: ReviewEngine, task_id: str) -> None:
    """Pin an already-started seat's task as working, and tick past the bound."""
    from sqlalchemy import update

    await _until_task_ends(app, task_id)
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(Conversation).where(Conversation.task_id == task_id).values(state="working"))
    await engine.tick(now=datetime.now(UTC) + timedelta(seconds=5))


async def test_a_timed_out_seat_with_changes_requested_ends_as_changes(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeGitHub()
    engine, _ = _late_engine(app, gh)
    _aborts(app, monkeypatch)
    run_id = await _queue(app, ["echo", "prudence"])
    await engine.tick()
    task_id = (await _run(app, run_id))["steps"][0]["task_id"]
    gh.review_list = [_r("CHANGES_REQUESTED", SHA, 82, "2026-11-29T10:00:00Z")]
    await _time_out_started(app, engine, task_id)
    body = await _run(app, run_id)
    assert body["state"] == "changes", body
    assert [s["state"] for s in body["steps"]] == ["passed", "skipped"]
    assert body["steps"][0]["outcome"]["verdict"] == "CHANGES_REQUESTED"


async def test_a_timed_out_seat_with_no_review_retries_as_today(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    engine, _ = _late_engine(app, FakeGitHub())
    aborted = _aborts(app, monkeypatch)
    run_id = await _queue(app)
    task_id = await _time_out(app, engine, run_id)
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "pending" and step["outcome"]["attempts"] == 1
    assert step["outcome"]["last_error"].startswith("no outcome within 1s")
    assert aborted == [(task_id, "review step timed out")]


async def test_a_review_at_another_sha_is_ignored_on_timeout_and_retry(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FakeGitHub(reviews=[_r("APPROVED", OTHER, 83, "2026-11-29T10:00:00Z")])
    engine, calls = _late_engine(app, gh)
    _aborts(app, monkeypatch)
    run_id = await _queue(app)
    await _time_out(app, engine, run_id)
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "pending" and step["outcome"]["last_error"].startswith("no outcome within")
    await engine.tick()  # the retry: her review is at another sha, so she is dispatched again
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "running" and step["outcome"]["attempts"] == 2
    assert len(calls) == 2


async def test_a_retry_takes_a_review_posted_since_the_first_attempt(app: FastAPI) -> None:
    gh = FakeGitHub()
    engine, calls = _late_engine(app, gh)
    run_id = await _queue(app)
    await engine.tick()
    await _until_task_ends(app, (await _run(app, run_id))["steps"][0]["task_id"])
    await engine.tick()  # her task ended with no review visible yet: retried
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "pending" and step["outcome"]["attempts"] == 1
    gh.review_list = [_r("APPROVED", SHA, 84, "2026-11-29T10:00:00Z")]  # it lands late
    await engine.tick()
    body = await _run(app, run_id)
    assert body["state"] == "approved", body
    step = body["steps"][0]
    assert step["outcome"]["review_id"] == 84 and step["outcome"]["read_after"] == "retry"
    assert len(calls) == 1  # no second full review was prepared


async def test_a_first_attempt_dispatches_even_with_a_review_at_the_sha(app: FastAPI) -> None:
    """Only a retry is spared: a run queued for a sha she already reviewed still
    gets a fresh review."""
    gh = FakeGitHub(reviews=[_r("APPROVED", SHA, 85, "2026-11-29T10:00:00Z")])
    engine, calls = _late_engine(app, gh)
    run_id = await _queue(app)
    await engine.tick()
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "running" and step["task_id"] and len(calls) == 1


async def test_an_unreadable_review_list_on_timeout_retries_as_today(
    app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    gh = FlakyGitHub(502, on="none")
    engine, _ = _late_engine(app, gh)
    _aborts(app, monkeypatch)
    run_id = await _queue(app)
    await engine.tick()
    task_id = (await _run(app, run_id))["steps"][0]["task_id"]
    gh.review_list = [_r("APPROVED", SHA, 86, "2026-11-29T10:00:00Z")]
    gh.on = "reviews"  # posted, but GitHub is down when the bound passes
    await _time_out_started(app, engine, task_id)
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "pending" and step["outcome"]["last_error"].startswith("no outcome within")
    assert "github_error_since" not in step["outcome"]


async def test_a_timed_out_prepass_seat_reads_no_review(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    gh = FakeGitHub(reviews=[_r("APPROVED", SHA, 87, "2026-11-29T10:00:00Z")])
    engine, _ = _late_engine(app, gh, kind="prepass")
    _aborts(app, monkeypatch)
    run_id = await _queue(app)
    await _time_out(app, engine, run_id)
    step = (await _run(app, run_id))["steps"][0]
    assert step["state"] == "pending" and step["outcome"]["last_error"].startswith("no outcome within")
