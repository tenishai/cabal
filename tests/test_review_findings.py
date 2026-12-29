"""A pre-pass finding doesn't stop the other seats (cabal issue 577)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from sqlalchemy import update

from cabal.config.identity import ReviewConfig, ReviewRepoConfig, ReviewRoundsConfig
from cabal.core import reviews as store
from cabal.core.db import open_session
from cabal.core.models import ReviewRun, ReviewStep
from cabal.core.review_engine import (
    PriorRun,
    Review,
    ReviewEngine,
    blocking,
    parse_prepass,
    plan_skips,
)

REPO = "tenishai/techne-next"
PR = 577
HEADS = [c * 40 for c in "abcdef"]
LOGIN = "prudence-tenishai"
SEATS = ["echo", "prudence"]
WORDING = "x\n## Verdict\n5 claims audited: 3 consistent, 1 wrong (0 behaviour, 1 wording), 1 risky"
BEHAVIOUR = "x\n## Verdict\n3 confirmed, 2 wrong (1 behaviour, 1 wording), 0 risky"
UNSPLIT = "x\n## Verdict\n3 confirmed, 1 wrong, 0 risky"


# ---- the counts --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, counts, blocks",
    [
        (WORDING, {"wrong": 1, "risky": 1, "behaviour": 0}, 0),
        (BEHAVIOUR, {"wrong": 2, "risky": 0, "behaviour": 1}, 1),
        ("## Verdict\n2 are wrong (2 behavior, 0 wording), 0 are risky", {"wrong": 2, "risky": 0, "behaviour": 2}, 2),
        (UNSPLIT, {"wrong": 1, "risky": 0}, 1),
        # A split that doesn't add up, or is given twice, or sits beside another wrong count, isn't believed.
        ("## Verdict\n3 wrong (0 behaviour, 1 wording), 0 risky", {"wrong": 3, "risky": 0}, 3),
        ("## Verdict\n1 wrong (0 behaviour, 1 wording)\n1 wrong (1 behaviour, 0 wording)", {"wrong": 1, "risky": 0}, 1),
        ("## Verdict\n1 wrong (0 behaviour, 1 wording)\n2 wrong", {"wrong": 2, "risky": 0}, 2),
        # Only the verdict section counts.
        ("1 wrong (0 behaviour, 1 wording)\n## Verdict\n1 wrong", {"wrong": 1, "risky": 0}, 1),
    ],
)
def test_the_split_is_read_only_when_it_is_sure(text: str, counts: dict[str, int], blocks: int) -> None:
    parsed = parse_prepass(text)
    assert parsed == counts
    assert blocking(parsed) == blocks


# ---- a run ---------------------------------------------------------------------------------


class GitHub:
    def __init__(self, state: str | None) -> None:
        self.state = state

    async def head_sha(self, repo: str, pr: int) -> str:
        return HEADS[0]

    async def reviews(self, repo: str, pr: int) -> list[Review]:
        if self.state is None:
            return []
        return [Review(login=LOGIN, commit_id=HEADS[0], state=self.state, review_id=7,
                       submitted_at="2026-12-25T12:00:00Z")]


async def _state(app: FastAPI, run_id: str) -> dict[str, Any]:
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        return store.to_dict(run)


async def _collected(
    app: FastAPI, outcome: dict[str, Any], verdict: str, **cfg: Any
) -> dict[str, Any]:
    """A run whose first seat ended `found` with `outcome`, taken through Prudence's `verdict`."""
    config = ReviewConfig(enabled=True, prepass_findings="collect", review_logins={"prudence": LOGIN},
                          seat_kinds={"echo": "prepass", "prudence": "github_review"}, **cfg)
    engine = ReviewEngine(app_state=app.state, config=config, github=GitHub(verdict))  # type: ignore[arg-type]
    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(session, repo=REPO, pr=PR, sha=HEADS[0], seats=list(SEATS))
        await session.execute(update(ReviewRun).where(ReviewRun.id == run.id).values(state="running"))
        for seat, values in (("echo", {"state": "found", "outcome": outcome}), ("prudence", {"state": "running"})):
            await session.execute(
                update(ReviewStep).where(ReviewStep.run_id == run.id, ReviewStep.seat == seat).values(**values)
            )
        run_id = run.id
    await engine._advance(run_id, datetime.now(UTC))
    return await _state(app, run_id)


async def test_collect_goes_on_to_the_reviewer_with_the_report_and_a_note(app: FastAPI) -> None:
    import asyncio

    seen: dict[str, tuple[str, str]] = {}

    async def prep(argv: list[str], **kw: Any) -> tuple[int, str, str]:
        seat, notes, prepass = argv[1:]
        read = [Path(p).read_text() if p else "" for p in (notes, prepass)]  # noqa: ASYNC240
        seen[seat] = (read[0], read[1])
        return 0, json.dumps({"workspace": f"/w/{seat}", "brief": BEHAVIOUR}), ""

    engine = ReviewEngine(
        app_state=app.state,
        config=ReviewConfig(
            enabled=True, prepass_findings="collect", prepare_command=["prep", "{seat}", "{notes}", "{prepass}"],
            seat_kinds={"echo": "prepass", "prudence": "github_review"}, review_logins={"prudence": LOGIN},
        ),
        github=GitHub(None), commands=prep,  # type: ignore[arg-type]
    )
    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(session, repo=REPO, pr=PR, sha=HEADS[0], seats=list(SEATS))
        run_id = run.id
    for _ in range(100):
        await engine.tick()
        if "prudence" in seen:
            break
        await asyncio.sleep(0.02)
    steps = {s["seat"]: s for s in (await _state(app, run_id))["steps"]}
    assert steps["echo"]["state"] == "found"
    assert steps["echo"]["outcome"]["behaviour"] == 1
    assert seen["echo"] == ("", "")
    notes, report = seen["prudence"]
    assert "echo found 2 wrong (1 behaviour, 1 wording)" in notes
    assert "2 wrong (1 behaviour, 1 wording)" in report


@pytest.mark.parametrize(
    "outcome, verdict, state",
    [
        ({"wrong": 1, "risky": 0, "behaviour": 0}, "APPROVED", "approved"),
        ({"wrong": 2, "risky": 0, "behaviour": 1}, "APPROVED", "changes"),
        ({"wrong": 1, "risky": 0}, "APPROVED", "changes"),  # an unsplit count blocks
        ({"wrong": 1, "risky": 0, "behaviour": 0}, "CHANGES_REQUESTED", "changes"),
    ],
)
async def test_only_a_behaviour_finding_turns_an_approval_into_changes(
    app: FastAPI, outcome: dict[str, Any], verdict: str, state: str
) -> None:
    body = await _collected(app, outcome, verdict)
    assert body["state"] == state
    assert body["reason"].startswith(f"echo found {outcome['wrong']} wrong")


@pytest.mark.parametrize("behaviour, state", [(1, "changes"), (0, "merging")])
async def test_an_open_behaviour_finding_never_reaches_the_merge_gate(
    app: FastAPI, behaviour: int, state: str
) -> None:
    body = await _collected(app, {"wrong": 1, "risky": 0, "behaviour": behaviour}, "APPROVED",
                            repos={REPO: ReviewRepoConfig(merge=True)})
    assert body["state"] == state


# ---- the next round -----------------------------------------------------------------------


def _kind(seat: str) -> str:
    return "github_review" if seat == "prudence" else "prepass"


def test_a_seat_with_findings_is_never_skipped_after_the_verdict() -> None:
    rounds = ReviewRoundsConfig(after_verdict_skip=["constance", "temperance"])
    prior = PriorRun(HEADS[0], "changes", None, frozenset({"constance"}))
    skips = plan_skips(["constance", "temperance", "prudence"], _kind, prior, False, rounds)
    assert sorted(skips) == ["temperance"]


async def test_narrowing_reads_the_seats_with_findings(app: FastAPI) -> None:
    config = ReviewConfig(enabled=True, seat_kinds={"echo": "prepass", "prudence": "github_review"},
                          rounds=ReviewRoundsConfig(after_verdict_skip=["echo"]))
    engine = ReviewEngine(app_state=app.state, config=config, github=GitHub(None))  # type: ignore[arg-type]
    await _collected(app, {"wrong": 1, "risky": 0, "behaviour": 1}, "APPROVED")
    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(session, repo=REPO, pr=PR, sha=HEADS[1], seats=list(SEATS))
        await session.execute(update(ReviewRun).where(ReviewRun.id == run.id).values(state="running"))
        run_id = run.id
    await engine._narrow(run_id)
    assert [s["state"] for s in (await _state(app, run_id))["steps"]] == ["pending", "pending"]


@pytest.mark.parametrize(
    "outcome, refused",
    [({"attempts": 1, "wrong": 1, "risky": 0}, False), ({"attempts": 1, "head": HEADS[5]}, True)],
    ids=["findings", "head-moved"],
)
async def test_only_a_prepass_stop_is_left_out_of_the_cap(app: FastAPI, outcome: dict[str, Any], refused: bool) -> None:
    async with open_session(app.state.sessionmaker) as session:
        for sha in HEADS[:3]:
            run, _ = await store.create_run(session, repo=REPO, pr=PR, sha=sha, seats=list(SEATS))
            await session.execute(update(ReviewRun).where(ReviewRun.id == run.id).values(state="stopped"))
            await session.execute(
                update(ReviewStep).where(ReviewStep.run_id == run.id, ReviewStep.seat == "echo")
                .values(state="stopped", outcome=outcome)
            )
    async with open_session(app.state.sessionmaker) as session:
        if refused:
            with pytest.raises(store.RoundCapped, match="round 4"):
                await store.create_run(session, repo=REPO, pr=PR, sha=HEADS[3], seats=list(SEATS), max_rounds=3)
        else:
            run, created = await store.create_run(
                session, repo=REPO, pr=PR, sha=HEADS[3], seats=list(SEATS), max_rounds=3
            )
            assert created and run.state == "queued"
