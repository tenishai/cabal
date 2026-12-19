"""`[[review.on]]`: rules applied when a review run ends (cabal issue 456)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from pydantic import ValidationError
from sqlalchemy import select, update

from cabal.config.identity import IdentityConfig, ReviewConfig, ReviewRule
from cabal.core import review_rules as rules
from cabal.core import reviews as store
from cabal.core.db import open_session
from cabal.core.models import Conversation, ReviewRun
from cabal.core.review_engine import ReviewEngine
from tests.test_review_engine import FakeGitHub, _drive, _prepare

SHA = "4cc6d008c35e6f21f8fb58140c17350bfa22ca1d"
REPO = "tenishai/techne-next"
TEMPLATE = "Fix PR {pr_url} ({repo}#{pr}) at {sha}, round {round}, run {run_id}, state {state}. {\"json\": 1}"


def _rule(**when: Any) -> dict[str, Any]:
    return {"event": "run.ended", "when": when, "do": {"dispatch": "echo", "template": "t.md", "key": "pr"}}


def _cfg(tmp_path: Path, *on: dict[str, Any], **extra: Any) -> ReviewConfig:
    return ReviewConfig(
        enabled=True, seat_kinds={"echo": "prepass"}, on=list(on),
        stop_file=str(tmp_path / "stop"), stop_dir=str(tmp_path / "stop.d"), **extra,
    )


def _run_dict(**kw: Any) -> dict[str, Any]:
    return {"id": "r1", "repo": REPO, "pr": 7, "sha": SHA, "round": 1, "state": "changes", **kw}


# ---- matching ----------------------------------------------------------------------


def test_a_row_matches_on_every_condition_it_sets() -> None:
    rule = ReviewRule.model_validate(_rule(state="changes", round_lt=3, repo=REPO))
    assert rules.matches(rule, _run_dict())
    assert rules.matches(rule, _run_dict(round=2))
    assert not rules.matches(rule, _run_dict(round=3))
    assert not rules.matches(rule, _run_dict(state="approved"))
    assert not rules.matches(rule, _run_dict(repo="tenishai/cabal"))
    assert rules.matches(ReviewRule.model_validate(_rule(round=3)), _run_dict(round=3))
    assert not rules.matches(ReviewRule.model_validate(_rule(round=3)), _run_dict(round=2))


def test_the_first_matching_row_wins_and_a_run_that_did_not_end_matches_nothing() -> None:
    on = [ReviewRule.model_validate(r) for r in (_rule(state="approved"), _rule(state="changes"), _rule())]
    assert rules.first_match(on, _run_dict()) == 1
    assert rules.first_match(on, _run_dict(state="stopped")) == 2
    assert rules.first_match(on, _run_dict(state="running")) is None
    assert rules.first_match(on, _run_dict(state="canceled")) is None
    assert rules.first_match([], _run_dict()) is None


# ---- templates ---------------------------------------------------------------------


def test_a_template_is_filled_from_the_run_and_leaves_other_braces_alone() -> None:
    out = rules.fill_template(TEMPLATE, rules.run_values(_run_dict(round=2)))
    assert out == (
        f"Fix PR https://github.com/{REPO}/pull/7 ({REPO}#7) at {SHA}, round 2, run r1, "
        'state changes. {"json": 1}'
    )


def test_an_unknown_placeholder_fails_rather_than_leaving_a_hole() -> None:
    with pytest.raises(rules.RuleError, match=r"\{findings\}"):
        rules.fill_template("see {findings} and {pr}", rules.run_values(_run_dict()))


# ---- config ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "row",
    [
        {**_rule(), "event": "run.started"},
        {**_rule(), "extra": 1},
        _rule(stat="changes"),  # a typo'd condition must not match everything
        {"event": "run.ended", "when": {}, "do": {"dispatch": "echo", "template": "t", "kee": "pr"}},
        {"event": "run.ended", "when": {}, "do": {"dispatch": "echo", "template": "t", "key": "sha"}},
        {"event": "run.ended", "when": {}, "do": {"dispatch": "echo"}},
        _rule(round=2, round_lt=3),
    ],
)
def test_a_bad_row_is_a_config_error(row: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ReviewConfig(on=[row])


def test_rows_load_from_toml_shape_with_defaults() -> None:
    cfg = ReviewConfig(on=[{"event": "run.ended", "do": {"dispatch": "group:wright", "template": "t.md"}}])
    assert cfg.rules_max_attempts == 3 and cfg.on[0].when.state is None and cfg.on[0].do.key is None


# ---- stop flags --------------------------------------------------------------------


def test_automation_cannot_clear_or_replace_a_manual_stop(tmp_path: Path) -> None:
    flag = tmp_path / "stop"
    rules.set_stop(flag, by="manual", why="rich is looking")
    with pytest.raises(rules.StopRefused):
        rules.clear_stop(flag, by="auto")
    with pytest.raises(rules.StopRefused):
        rules.set_stop(flag, by="auto", why="spend")
    got = rules.read_flag(flag)
    assert got is not None and (got.by, got.why) == ("manual", "rich is looking")
    assert rules.clear_stop(flag, by="manual") is True
    assert rules.read_flag(flag) is None


def test_automation_clears_its_own_stop_and_a_garbled_flag_counts_as_manual(tmp_path: Path) -> None:
    flag = tmp_path / "stop"
    rules.set_stop(flag, by="auto", why="3 failures")
    assert rules.clear_stop(flag, by="auto") is True
    assert rules.clear_stop(flag, by="auto") is False
    flag.write_text("not json")
    got = rules.read_flag(flag)
    assert got is not None and got.by == "manual"
    with pytest.raises(rules.StopRefused):
        rules.clear_stop(flag, by="auto")


def test_a_repo_flag_is_its_own_file(tmp_path: Path) -> None:
    stop_file, stop_dir = tmp_path / "stop", tmp_path / "stop.d"
    rules.set_stop(rules.repo_flag(stop_dir, REPO), by="manual", why="x")
    assert rules.active_stop(stop_file, stop_dir, REPO) is not None
    assert rules.active_stop(stop_file, stop_dir, "tenishai/cabal") is None


# ---- the engine --------------------------------------------------------------------


class _Gh:
    async def head_sha(self, repo: str, pr: int) -> str:
        return SHA

    async def reviews(self, repo: str, pr: int) -> list[Any]:
        return []


def _engine(app: FastAPI, cfg: ReviewConfig) -> ReviewEngine:
    return ReviewEngine(app_state=app.state, config=cfg, github=_Gh())


async def _ended(app: FastAPI, state: str = "changes", round_: int = 1, age_s: float = 0) -> str:
    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(session, repo=REPO, pr=7, sha=SHA, seats=["echo"])
        run_id = run.id
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(
            update(ReviewRun).where(ReviewRun.id == run_id).values(
                state=state, round=round_, updated_at=datetime.now(UTC) - timedelta(seconds=age_s)
            )
        )
    return run_id


async def _tasks_for(app: FastAPI, run_id: str) -> list[Conversation]:
    async with open_session(app.state.sessionmaker) as session:
        rows = (await session.execute(select(Conversation))).scalars().all()
    return [r for r in rows if (r.result_json or {}).get("metadata", {}).get("review_run") == run_id]


async def _state(app: FastAPI, run_id: str) -> dict[str, Any]:
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        return dict(run.rule_state or {})


@pytest.fixture
def template(tmp_path: Path) -> Path:
    path = tmp_path / "t.md"
    path.write_text(TEMPLATE)
    return path


def _with_template(row: dict[str, Any], template: Path) -> dict[str, Any]:
    return {**row, "do": {**row["do"], "template": str(template)}}


async def test_a_matching_row_dispatches_the_filled_brief_with_the_pr_key(
    app: FastAPI, tmp_path: Path, template: Path
) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template))
    run_id = await _ended(app, round_=2)
    await _engine(app, cfg)._fire_rules(run_id)
    (task,) = await _tasks_for(app, run_id)
    brief = task.result_json["metadata"]["cabal_brief"]
    assert f"({REPO}#7) at {SHA}, round 2, run {run_id}" in brief
    assert task.concurrency_key == f"{REPO}#7"
    assert task.target_agent == "echo"
    st = await _state(app, run_id)
    assert st["dispatched"] is True and st["task_id"] == task.task_id and st["row"] == 0 and st["attempts"] == 1


async def test_a_group_target_queues_for_the_group(app: FastAPI, tmp_path: Path, template: Path) -> None:
    app.state.identity = IdentityConfig(groups={"wright": ["echo"]})
    row = _with_template(_rule(state="changes"), template)
    row["do"]["dispatch"] = "group:wright"
    del row["do"]["key"]
    run_id = await _ended(app)
    await _engine(app, _cfg(tmp_path, row))._fire_rules(run_id)
    (task,) = await _tasks_for(app, run_id)
    assert task.target_group == "wright" and task.concurrency_key is None
    assert task.result_json["metadata"]["cabal_group"] == "wright"


async def test_no_matching_row_leaves_the_run_alone(app: FastAPI, tmp_path: Path, template: Path) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="approved"), template))
    run_id = await _ended(app, "changes")
    engine = _engine(app, cfg)
    await engine._fire_rules(run_id)
    await engine.tick()
    assert await _tasks_for(app, run_id) == [] and await _state(app, run_id) == {}


async def test_a_rule_fires_at_most_once_per_run(app: FastAPI, tmp_path: Path, template: Path) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template))
    run_id = await _ended(app)
    engine = _engine(app, cfg)
    for _ in range(3):
        await engine._fire_rules(run_id)
        await engine.tick()
    assert len(await _tasks_for(app, run_id)) == 1


async def test_a_crash_between_the_record_and_the_dispatch_is_finished_by_the_tick(
    app: FastAPI, tmp_path: Path, template: Path
) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template))
    run_id = await _ended(app)
    # What the engine wrote just before it died: the planned id, no task, not dispatched.
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(
            update(ReviewRun).where(ReviewRun.id == run_id).values(
                rule_state={"row": 0, "task_id": "planned-1", "attempts": 1, "dispatched": False}
            )
        )
    await _engine(app, cfg).tick()
    (task,) = await _tasks_for(app, run_id)
    assert task.task_id == "planned-1"
    st = await _state(app, run_id)
    assert st["dispatched"] is True and st["attempts"] == 2


async def test_a_crash_after_the_dispatch_does_not_dispatch_twice(
    app: FastAPI, tmp_path: Path, template: Path
) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template))
    run_id = await _ended(app)
    engine = _engine(app, cfg)
    await engine._fire_rules(run_id)
    (task,) = await _tasks_for(app, run_id)
    # The process died before it wrote `dispatched`.
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(
            update(ReviewRun).where(ReviewRun.id == run_id).values(
                rule_state={"row": 0, "task_id": task.task_id, "attempts": 1, "dispatched": False}
            )
        )
    await engine.tick()
    assert len(await _tasks_for(app, run_id)) == 1
    assert (await _state(app, run_id))["dispatched"] is True


async def test_the_tick_does_not_reach_back_past_the_window(app: FastAPI, tmp_path: Path, template: Path) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template), rules_window_s=600)
    old = await _ended(app, age_s=3600)
    await _engine(app, cfg).tick()
    assert await _tasks_for(app, old) == [] and await _state(app, old) == {}


async def test_a_failing_dispatch_is_tried_max_attempts_times_then_notify_is_told(
    app: FastAPI, tmp_path: Path
) -> None:
    out = tmp_path / "notices.jsonl"
    script = f"import sys; open({str(out)!r}, 'a').write(sys.stdin.read() + '\\n')"
    missing = tmp_path / "missing.md"
    cfg = _cfg(
        tmp_path, _with_template(_rule(state="changes"), missing),
        notify_command=[sys.executable, "-c", script], rules_max_attempts=3,
    )
    run_id = await _ended(app)
    engine = _engine(app, cfg)
    for _ in range(6):
        await engine.tick()
    st = await _state(app, run_id)
    assert st["attempts"] == 3 and st["gave_up"] is True and "unreadable" in st["last_error"]
    assert await _tasks_for(app, run_id) == []
    notices = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
    failed = [n for n in notices if n.get("event") == "rule_failed"]
    assert len(failed) == 1 and failed[0]["id"] == run_id


async def test_an_unknown_placeholder_dispatches_nothing(app: FastAPI, tmp_path: Path) -> None:
    bad = tmp_path / "bad.md"
    bad.write_text("fix {pr} with {findings}")
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), bad))
    run_id = await _ended(app)
    await _engine(app, cfg)._fire_rules(run_id)
    assert await _tasks_for(app, run_id) == []
    assert "findings" in (await _state(app, run_id))["last_error"]


async def test_a_stop_holds_the_rule_and_clearing_it_lets_the_next_tick_fire(
    app: FastAPI, tmp_path: Path, template: Path
) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template))
    run_id = await _ended(app)
    engine = _engine(app, cfg)
    rules.set_stop(Path(cfg.stop_file), by="manual", why="looking")
    await engine._fire_rules(run_id)
    await engine.tick()
    assert await _tasks_for(app, run_id) == []
    held = (await _state(app, run_id))["held"]
    assert held["by"] == "manual" and held["why"] == "looking"
    rules.clear_stop(Path(cfg.stop_file), by="manual")
    await engine.tick()
    assert len(await _tasks_for(app, run_id)) == 1
    st = await _state(app, run_id)
    assert st["dispatched"] is True and st["held"] is None


async def test_a_repo_stop_holds_only_that_repo(app: FastAPI, tmp_path: Path, template: Path) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template))
    run_id = await _ended(app)
    rules.set_stop(rules.repo_flag(Path(cfg.stop_dir), "tenishai/cabal"), by="auto", why="x")
    await _engine(app, cfg)._fire_rules(run_id)
    assert len(await _tasks_for(app, run_id)) == 1
    other = await _ended_other(app)
    rules.set_stop(rules.repo_flag(Path(cfg.stop_dir), "tenishai/cabal"), by="auto", why="x")
    await _engine(app, cfg)._fire_rules(other)
    assert await _tasks_for(app, other) == []


async def _ended_other(app: FastAPI) -> str:
    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(session, repo="tenishai/cabal", pr=9, sha=SHA, seats=["echo"])
        run_id = run.id
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(ReviewRun).where(ReviewRun.id == run_id).values(state="changes"))
    return run_id


async def test_a_run_ending_through_the_engine_fires_its_rule(app: FastAPI, tmp_path: Path, template: Path) -> None:
    """The real path: the pre-pass seat finds a WRONG, the run ends `stopped`, and `_finish` fires the rule."""
    cfg = _cfg(
        tmp_path, _with_template(_rule(state="stopped"), template),
        prepare_command=_prepare("x\n## Verdict\n1 verified, 0 risky, 1 wrong"),
    )
    run_id = await _queue_plain(app)
    engine = ReviewEngine(app_state=app.state, config=cfg, github=FakeGitHub())
    body = await _drive(app, engine, run_id)
    assert body["state"] == "stopped", body
    assert len(await _tasks_for(app, run_id)) == 1
    assert (await _state(app, run_id))["dispatched"] is True


async def _queue_plain(app: FastAPI) -> str:
    async with open_session(app.state.sessionmaker) as session:
        run, _ = await store.create_run(session, repo=REPO, pr=7, sha=SHA, seats=["echo"])
        return run.id


async def test_the_record_is_written_before_the_dispatch(app: FastAPI, tmp_path: Path, template: Path) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template))
    run_id = await _ended(app)
    engine = _engine(app, cfg)
    seen: list[dict[str, Any]] = []

    async def spy(rule: Any, row: int, run: dict[str, Any], task_id: str) -> None:
        seen.append(await _state(app, run_id) | {"planned": task_id})
        raise rules.RuleError("stop here")

    engine._dispatch_rule = spy  # type: ignore[method-assign]
    await engine._fire_rules(run_id)
    (before,) = seen
    assert before["task_id"] == before["planned"] and before["attempts"] == 1 and before["dispatched"] is False


async def test_a_run_whose_attempts_ran_out_in_a_crash_is_given_up_not_retried(
    app: FastAPI, tmp_path: Path, template: Path
) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template), rules_max_attempts=3)
    run_id = await _ended(app)
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(
            update(ReviewRun).where(ReviewRun.id == run_id).values(
                rule_state={"row": 0, "task_id": "p", "attempts": 3, "dispatched": False}
            )
        )
    await _engine(app, cfg).tick()
    assert await _tasks_for(app, run_id) == []
    assert (await _state(app, run_id))["gave_up"] is True


async def test_a_dispatched_or_given_up_run_is_never_fired_again(app: FastAPI, tmp_path: Path, template: Path) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template))
    for mark in ({"dispatched": True}, {"gave_up": True}):
        run_id = await _ended(app)
        async with open_session(app.state.sessionmaker) as session:
            await session.execute(update(ReviewRun).where(ReviewRun.id == run_id).values(rule_state={"row": 0, **mark}))
        await _engine(app, cfg)._fire_rules(run_id)
        assert await _tasks_for(app, run_id) == []


def test_cli_stop_and_resume_write_and_clear_the_manual_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from typer.testing import CliRunner

    from cabal.cli.main import app as cli

    ident = tmp_path / "identity.toml"
    ident.write_text(f'[review]\nstop_file = "{tmp_path}/stop"\nstop_dir = "{tmp_path}/stop.d"\n')
    run = CliRunner()
    out = run.invoke(cli, ["review", "stop", "--why", "looking", "--config", str(ident)])
    assert out.exit_code == 0, out.output
    flag = rules.read_flag(tmp_path / "stop")
    assert flag is not None and (flag.by, flag.why) == ("manual", "looking")
    out = run.invoke(cli, ["review", "stop", "--repo", REPO, "--why", "r", "--config", str(ident)])
    assert out.exit_code == 0 and rules.read_flag(rules.repo_flag(tmp_path / "stop.d", REPO)) is not None
    assert run.invoke(cli, ["review", "resume", "--config", str(ident)]).exit_code == 0
    assert rules.read_flag(tmp_path / "stop") is None


# ---- review round 1 ----------------------------------------------------------------


async def test_a_run_held_past_the_window_fires_when_the_stop_clears(
    app: FastAPI, tmp_path: Path, template: Path
) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template), rules_window_s=600)
    run_id = await _ended(app, age_s=1200)  # ended 20 minutes ago, window 10
    engine = _engine(app, cfg)
    rules.set_stop(Path(cfg.stop_file), by="manual", why="overnight")
    await engine._fire_rules(run_id)  # held at its end
    assert (await _state(app, run_id))["held"]["why"] == "overnight"
    await engine.tick()
    assert await _tasks_for(app, run_id) == []
    rules.clear_stop(Path(cfg.stop_file), by="manual")
    await engine.tick()
    assert len(await _tasks_for(app, run_id)) == 1


async def test_a_held_run_past_the_window_still_gets_its_attempts_after_the_stop_clears(
    app: FastAPI, tmp_path: Path
) -> None:
    out = tmp_path / "notices.jsonl"
    script = f"import sys; open({str(out)!r}, 'a').write(sys.stdin.read() + '\\n')"
    cfg = _cfg(
        tmp_path, _with_template(_rule(state="changes"), tmp_path / "missing.md"),
        notify_command=[sys.executable, "-c", script], rules_max_attempts=3, rules_window_s=600,
    )
    run_id = await _ended(app, age_s=1200)  # ended 20 minutes ago, window 10
    engine = _engine(app, cfg)
    rules.set_stop(Path(cfg.stop_file), by="manual", why="overnight")
    await engine._fire_rules(run_id)  # held at its end
    rules.clear_stop(Path(cfg.stop_file), by="manual")
    for _ in range(6):
        await engine.tick()
    st = await _state(app, run_id)
    assert st["attempts"] == 3 and st["gave_up"] is True
    notices = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
    assert [n["id"] for n in notices if n.get("event") == "rule_failed"] == [run_id]


async def test_a_queued_rule_task_carries_iat_so_a_revocation_cutoff_refuses_it(
    app: FastAPI, tmp_path: Path, template: Path
) -> None:
    from cabal.core.auth.revocations import RevocationList

    cfg = _cfg(tmp_path, _with_template(_rule(state="changes"), template))
    run_id = await _ended(app)
    before = int(datetime.now(UTC).timestamp())
    await _engine(app, cfg)._fire_rules(run_id)
    (task,) = await _tasks_for(app, run_id)
    claims = task.schedule_json
    assert claims["sub"] == cfg.dispatch_sub and claims["iat"] >= before
    assert RevocationList({claims["sub"]: claims["iat"] + 10}).refuses(claims) is not None
    assert RevocationList({claims["sub"]: claims["iat"] - 10}).refuses(claims) is None


async def test_a_rule_error_never_fails_the_run_that_ended(app: FastAPI, tmp_path: Path, template: Path) -> None:
    cfg = _cfg(
        tmp_path, _with_template(_rule(state="stopped"), template),
        prepare_command=_prepare("x\n## Verdict\n1 verified, 0 risky, 1 wrong"),
    )
    run_id = await _queue_plain(app)
    engine = ReviewEngine(app_state=app.state, config=cfg, github=FakeGitHub())

    async def boom(*_a: Any, **_k: Any) -> None:
        raise KeyError("rule bug")

    engine._fire_rules_inner = boom  # type: ignore[method-assign]
    body = await _drive(app, engine, run_id)
    assert body["state"] == "stopped"


async def test_the_end_of_a_run_fires_its_rule_before_any_tick_reconciles(
    app: FastAPI, tmp_path: Path, template: Path
) -> None:
    cfg = _cfg(
        tmp_path, _with_template(_rule(), template),
        prepare_command=_prepare("x\n## Verdict\n1 verified, 0 risky, 1 wrong"),
    )
    run_id = await _queue_plain(app)
    engine = ReviewEngine(app_state=app.state, config=cfg, github=FakeGitHub())

    async def no_reconcile(_now: datetime) -> None:
        return None

    engine._reconcile_rules = no_reconcile  # type: ignore[method-assign]
    body = await _drive(app, engine, run_id)
    assert body["state"] == "stopped"  # `_finish`
    assert len(await _tasks_for(app, run_id)) == 1

    merging = await _ended_other(app)  # `_end_merge`
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(ReviewRun).where(ReviewRun.id == merging).values(state="merging"))
    await engine._end_merge(merging, "unmerged", "base moved")
    assert len(await _tasks_for(app, merging)) == 1


async def test_a_retried_round_fires_its_rule_again(app: FastAPI, tmp_path: Path, template: Path) -> None:
    cfg = _cfg(tmp_path, _with_template(_rule(state="failed"), template))
    run_id = await _ended(app, "failed")
    engine = _engine(app, cfg)
    await engine._fire_rules(run_id)
    assert len(await _tasks_for(app, run_id)) == 1
    async with open_session(app.state.sessionmaker) as session:
        run = await store.get_run(session, run_id)
        assert run is not None
        await store.retry_run(session, run)
    assert (await _state(app, run_id)) == {}
    async with open_session(app.state.sessionmaker) as session:
        await session.execute(update(ReviewRun).where(ReviewRun.id == run_id).values(state="failed"))
    await engine._fire_rules(run_id)
    assert len(await _tasks_for(app, run_id)) == 2
