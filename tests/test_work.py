"""Plans and their issues (cabal issue 581): the rules in `core/work.py`."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker

from cabal.core import work
from cabal.core.app import _migrations_dir
from cabal.core.db import make_engine, make_sessionmaker, open_session
from cabal.core.db_pragmas import install_sqlite_pragmas
from cabal.core.models import Base

SHA = "a" * 40


@pytest_asyncio.fixture
async def db(tmp_path: Path) -> AsyncIterator[async_sessionmaker]:
    # A file, not :memory:, so two sessions are two connections that can race.
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path / 'work.db'}")
    install_sqlite_pragmas(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield make_sessionmaker(engine)
    await engine.dispose()


def issue(key: str, **over: Any) -> work.NewIssue:
    base = work.NewIssue(
        key=key, title=f"Issue {key}", brief=f"Do {key}.", done_kind="pr_merged", repo="o/r",
        acceptance=[{"text": f"{key} works", "verify": f"test_{key}"}],
    )
    return replace(base, **over)


async def make(db: async_sessionmaker, *issues: work.NewIssue, approve: bool = True) -> tuple[str, dict[str, str]]:
    """A plan and its issue ids by key."""
    async with open_session(db) as s:
        plan = await work.propose(s, title="Plan", goal="A goal", issues=issues, by="primus")
        ids = {n.key: i.id for n, i in zip(issues, await work.plan_issues(s, plan.id), strict=True)}
        if approve:
            await work.approve(s, plan.id, digest=plan.digest, by="rich")
    return plan.id, ids


async def claim(db: async_sessionmaker, issue_id: str, task: str) -> None:
    async with open_session(db) as s:
        await work.claim(s, issue_id, task_id=task, owner="wright-1", by="primus")


async def release(db: async_sessionmaker, task: str, outcome: str, reason: str = "why") -> str | None:
    async with open_session(db) as s:
        released = await work.release(s, task, outcome=outcome, reason=reason, by="cabal")
        return released.state if released else None


async def finish(db: async_sessionmaker, issue_id: str, task: str, pr: int = 1) -> None:
    await claim(db, issue_id, task)
    await release(db, task, work.COMPLETED)
    async with open_session(db) as s:
        await work.record_pr(s, issue_id, pr=pr, branch="b", by="primus")
        await work.close_merged(s, issue_id, pr=pr, merge_sha=SHA, by="cabal")


async def read(db: async_sessionmaker, issue_id: str) -> dict[str, Any]:
    async with open_session(db) as s:
        return work.to_dict(await work.get_issue(s, issue_id))


async def read_plan(db: async_sessionmaker, plan_id: str) -> dict[str, Any]:
    async with open_session(db) as s:
        return work.to_dict(await work.get_plan(s, plan_id))


# ---- proposing ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("issues", "message"),
    [
        ([], "at least one issue"),
        ([issue("a"), issue("a")], "two issues have the key 'a'"),
        ([issue("a", acceptance=[])], "no acceptance criteria"),
        ([issue("a", acceptance=[{"text": "works"}])], "how criterion 1 is checked is empty"),
        ([issue("a", repo=None)], "needs the repo"),
        ([issue("a", repo="nope")], "owner/name"),
        ([issue("a", done_kind="vibes")], "done_kind must be"),
        ([issue("a", done_kind="check")], "done_check is empty"),
        ([issue("a", done_check="make test")], "only goes with done_kind check"),
        ([issue("a", needs=["ghost"])], "neither a key in this plan nor an issue"),
        ([issue("a", needs="b"), issue("b")], "needs must be a list"),
        ([issue("a", files=["../x"])], "not a path inside the repository"),
        ([issue("a", files=["/etc/x"])], "not a path inside the repository"),
        ([issue("a", needs=["a"])], "in a circle: a"),
        ([issue("a", needs=["b"]), issue("b", needs=["c"]), issue("c", needs=["a"]), issue("d")], "in a circle: a, b, c"),
        ([issue("a", files=["src/x.py"]), issue("b", files=["./src/x.py"])], "'a' and 'b' both own src/x.py"),
    ],
)
async def test_a_plan_that_makes_no_sense_is_refused_and_leaves_nothing(db, issues, message) -> None:
    with pytest.raises(work.InvalidPlan, match=message):
        await make(db, *issues)
    async with open_session(db) as s:
        assert (await s.execute(text("SELECT count(*) FROM work_plans"))).scalar_one() == 0


async def test_issues_may_share_a_file_if_one_runs_after_the_other(db) -> None:
    # c waits for a through b, and another repo's file of the same name is another file.
    await make(
        db, issue("a", files=["x.py"]), issue("b", needs=["a"]), issue("c", needs=["b"], files=["x.py"]),
        issue("d", repo="o/other", files=["x.py"]),
    )


async def test_a_revised_proposal_abandons_the_old_one(db) -> None:
    old, ids = await make(db, issue("a"), issue("b", needs=["a"]), approve=False)
    async with open_session(db) as s:
        new = await work.propose(s, title="Better", goal="g", issues=[issue("a")], by="primus", replaces=old)
    assert (await read_plan(db, old))["state"] == "abandoned"
    assert {(await read(db, i))["state"] for i in ids.values()} == {"dropped"}
    async with open_session(db) as s:
        assert "blocked" not in {e.event_type for e in await work.history(s, old)}
        await work.approve(s, new.id, digest=new.digest, by="rich")
        with pytest.raises(work.Refused, match="only a proposed plan can be replaced"):
            await work.propose(s, title="t", goal="g", issues=[issue("a")], by="primus", replaces=new.id)


# ---- approving ------------------------------------------------------------------


async def test_nothing_starts_until_the_plan_is_approved(db) -> None:
    _, ids = await make(db, issue("a"), approve=False)
    with pytest.raises(work.Refused, match="only once a person has approved"):
        await claim(db, ids["a"], "t1")
    assert (await read(db, ids["a"]))["state"] == "open"


async def test_approval_is_for_the_text_that_was_read(db) -> None:
    plan, ids = await make(db, issue("a"), approve=False)
    digest = (await read_plan(db, plan))["digest"]
    async with open_session(db) as s:
        with pytest.raises(work.Refused, match="not the text that was read"):
            await work.approve(s, plan, digest="0" * 64, by="rich")
    # The digest is worked out again from the rows, so an edit behind cabal's back shows too.
    async with open_session(db) as s:
        await s.execute(text("UPDATE work_issues SET brief = 'Do something else.'"))
    async with open_session(db) as s:
        with pytest.raises(work.Refused, match="not the text that was read"):
            await work.approve(s, plan, digest=digest, by="rich")
    assert (await read_plan(db, plan))["approved_by"] is None


async def test_a_plan_is_approved_once(db) -> None:
    plan, _ = await make(db, issue("a"))
    row = await read_plan(db, plan)
    assert (row["state"], row["approved_by"]) == ("approved", "rich")
    async with open_session(db) as s:
        with pytest.raises(work.Refused, match="approved is not allowed from approved; it needs proposed"):
            await work.approve(s, plan, digest=row["digest"], by="other")


# ---- claiming -------------------------------------------------------------------


async def test_two_claims_at_once_give_one_winner(db) -> None:
    _, ids = await make(db, issue("a"))
    results = await asyncio.gather(*(claim(db, ids["a"], f"t{n}") for n in range(5)), return_exceptions=True)
    assert [r for r in results if r is None] == [None]
    winner = (await read(db, ids["a"]))["task_id"]
    assert all(f"task {winner} (wright-1) already holds" in str(r) for r in results if r is not None)


async def test_an_issue_waits_for_what_it_needs(db) -> None:
    _, ids = await make(db, issue("a"), issue("b", needs=["a"]))
    with pytest.raises(work.Refused, match=r"until these are done: 'Issue a' \(open\)"):
        await claim(db, ids["b"], "t1")
    await claim(db, ids["a"], "t2")
    await release(db, "t2", work.COMPLETED)
    with pytest.raises(work.Refused, match="in_review"):  # work under review is not done
        await claim(db, ids["b"], "t1")
    async with open_session(db) as s:
        await work.record_pr(s, ids["a"], pr=7, branch="b", by="primus")
        await work.close_merged(s, ids["a"], pr=7, merge_sha=SHA, by="cabal")
    await claim(db, ids["b"], "t1")


async def test_a_later_plan_can_need_an_issue_of_an_earlier_one(db) -> None:
    _, first = await make(db, issue("a"))
    _, second = await make(db, issue("b", needs=[first["a"]]))
    with pytest.raises(work.Refused, match="Issue a"):
        await claim(db, second["b"], "t1")
    async with open_session(db) as s:
        await work.drop(s, first["a"], by="rich", reason="not needed")
    blocked = await read(db, second["b"])
    assert (blocked["state"], blocked["blocked_on"]) == ("blocked", "operator")
    with pytest.raises(work.InvalidPlan, match="which was dropped"):
        await make(db, issue("c", needs=[first["a"]]))


async def test_an_issue_in_review_can_be_claimed_for_a_fix(db) -> None:
    _, ids = await make(db, issue("a"))
    await claim(db, ids["a"], "t1")
    assert await release(db, "t1", work.COMPLETED) == "in_review"
    await claim(db, ids["a"], "t2")
    assert (await read(db, ids["a"]))["task_id"] == "t2"


# ---- releasing ------------------------------------------------------------------


async def test_only_the_task_that_holds_the_claim_ends_it(db) -> None:
    _, ids = await make(db, issue("a"))
    await claim(db, ids["a"], "old")
    assert await release(db, "old", work.STOPPED) == "open"
    await claim(db, ids["a"], "new")
    assert await release(db, "old", work.FAILED) is None
    row = await read(db, ids["a"])
    assert (row["state"], row["task_id"], row["failed_tries"]) == ("claimed", "new", 0)


async def test_the_third_failure_blocks_the_issue_and_asks_a_person(db) -> None:
    _, ids = await make(db, issue("a"))
    for n in (1, 2):
        await claim(db, ids["a"], f"t{n}")
        assert await release(db, f"t{n}", work.FAILED) == "open"
    await claim(db, ids["a"], "stopped")
    await release(db, "stopped", work.STOPPED)  # not a try
    await claim(db, ids["a"], "t3")
    assert await release(db, "t3", work.FAILED, "tests hang") == "blocked"
    row = await read(db, ids["a"])
    assert row["blocked_on"] == "operator"
    assert row["blocked_reason"] == "3 tries failed; the last one: tests hang"
    with pytest.raises(work.Refused, match="until operator unblocks it: 3 tries failed"):
        await claim(db, ids["a"], "t4")
    async with open_session(db) as s:
        await work.unblock(s, ids["a"], by="rich", note="fixed the runner")
    row = await read(db, ids["a"])
    assert (row["state"], row["failed_tries"], row["blocked_on"]) == ("open", 0, None)


async def test_an_outage_pauses_the_plan_and_uses_up_no_tries(db) -> None:
    plan, ids = await make(db, issue("a"), issue("b"), issue("c"), issue("d"))
    for key in "abc":
        assert (await read_plan(db, plan))["paused_reason"] is None
        await claim(db, ids[key], f"t-{key}")
        assert await release(db, f"t-{key}", work.OUTAGE, "connection refused") == "open"
    assert "3 tasks in a row" in (await read_plan(db, plan))["paused_reason"]
    assert {(await read(db, i))["failed_tries"] for i in ids.values()} == {0}
    with pytest.raises(work.Refused, match="the plan is paused.*connection refused"):
        await claim(db, ids["d"], "t-d")
    async with open_session(db) as s:
        await work.resume(s, plan, by="rich")
    await claim(db, ids["d"], "t-d")


async def test_a_task_that_reached_an_agent_ends_the_outage_count(db) -> None:
    plan, ids = await make(db, issue("a"))
    for n, outcome in enumerate([work.OUTAGE, work.OUTAGE, work.FAILED, work.OUTAGE, work.OUTAGE]):
        await claim(db, ids["a"], f"t{n}")
        await release(db, f"t{n}", outcome)
    row = await read_plan(db, plan)
    assert (row["paused_reason"], row["outage_streak"]) == (None, 2)


# ---- done, dropped --------------------------------------------------------------


async def test_done_needs_the_proof_the_issue_names(db) -> None:
    plan, ids = await make(db, issue("pr"), issue("check", done_kind="check", done_check="make  test", repo=None))
    result = {"exit_code": 0, "sha": SHA, "output_sha256": "x", "by": "ergon"}
    async with open_session(db) as s:
        await work.record_pr(s, ids["pr"], pr=7, branch="b", by="primus")
        with pytest.raises(work.Refused, match="pull request is 7, not 8"):
            await work.close_merged(s, ids["pr"], pr=8, merge_sha=SHA, by="cabal")
        with pytest.raises(work.Refused, match="when its pull request merges"):
            await work.record_check(s, ids["pr"], command="true", **result)
        with pytest.raises(work.Refused, match="when its check passes"):
            await work.close_merged(s, ids["check"], pr=7, merge_sha=SHA, by="cabal")
        with pytest.raises(work.Refused, match="names no repo"):
            await work.record_pr(s, ids["check"], pr=7, branch=None, by="primus")
        with pytest.raises(work.Refused, match="not the check the plan was approved with"):
            await work.record_check(s, ids["check"], command="make test", **result)  # one space, not two
        failed = await work.record_check(s, ids["check"], command="make  test", **{**result, "exit_code": 1})
        assert failed.state == "open"
        done = await work.record_check(s, ids["check"], command="make  test", **result)
        assert done.state == "done"
        assert (await work.get_plan(s, plan)).state == "approved"
        await work.close_merged(s, ids["pr"], pr=7, merge_sha=SHA, by="cabal")
        assert (await work.get_plan(s, plan)).state == "done"


async def test_a_finished_issue_never_changes_again(db) -> None:
    _, ids = await make(db, issue("a"), issue("b"))
    await finish(db, ids["a"], "t1")
    async with open_session(db) as s:
        await work.drop(s, ids["b"], by="rich", reason="no")
    for key in "ab":
        with pytest.raises(work.Refused):
            await claim(db, ids[key], "t2")
        for change in (
            lambda s, i: work.drop(s, i, by="rich", reason="r"),
            lambda s, i: work.unblock(s, i, by="rich", note="n"),
            lambda s, i: work.block(s, i, by="rich", reason="r"),
            lambda s, i: work.record_pr(s, i, pr=9, branch=None, by="primus"),
            lambda s, i: work.close_merged(s, i, pr=1, merge_sha=SHA, by="cabal"),
        ):
            with pytest.raises(work.Refused):
                async with open_session(db) as s:
                    await change(s, ids[key])


async def test_dropping_an_issue_blocks_what_needs_it_until_a_person_decides(db) -> None:
    plan, ids = await make(db, issue("a"), issue("b", needs=["a"]), issue("c", needs=["b"]))
    async with open_session(db) as s:
        await work.drop(s, ids["a"], by="rich", reason="too slow")
    row = await read(db, ids["b"])
    assert row["state"] == "blocked"
    assert "'Issue a', which was dropped: too slow" in row["blocked_reason"]
    assert (await read(db, ids["c"]))["state"] == "open"  # it still waits for b
    async with open_session(db) as s:
        await work.unblock(s, ids["b"], by="rich", note="b makes sense alone")
    await finish(db, ids["b"], "t1")
    await finish(db, ids["c"], "t2")
    assert (await read_plan(db, plan))["state"] == "done"


@pytest.mark.parametrize("how", ["drop", "abandon", "replace"])
async def test_plans_are_taken_oldest_first_whatever_order_their_issues_have(db, monkeypatch, how) -> None:
    # On Postgres two writers that take two plans in opposite orders wait for each other for ever.
    first, a = await make(db, issue("x"), issue("y"), approve=False)
    other, o = await make(db, issue("z"))
    old, _ = await make(db, issue("p"), issue("q"), issue("w", needs=[a["x"]]))
    new, _ = await make(db, issue("w", needs=[a["x"]]), issue("v", needs=[a["y"]]))
    taken: list[str] = []
    lock = work._lock

    async def noted(session, plan_id):
        taken.append(plan_id)
        return await lock(session, plan_id)

    monkeypatch.setattr(work, "_lock", noted)
    async with open_session(db) as s:
        if how == "drop":
            await work.drop(s, a["x"], by="rich", reason="r")
        elif how == "abandon":
            await work.abandon(s, first, by="rich", reason="r")
        else:
            await work.propose(
                s, title="P", goal="g", issues=[issue("n", needs=[o["z"]])], by="primus", replaces=first
            )
    want = [first, other, old, new] if how == "replace" else [first, old, new]
    assert list(dict.fromkeys(taken)) == want  # taking one again while it is held waits for no one
    async with open_session(db) as s:
        assert [i.state for i in await work.plan_issues(s, old)] == ["open", "open", "blocked"]


async def test_work_in_hand_must_be_canceled_before_it_is_dropped(db) -> None:
    plan, ids = await make(db, issue("a"), issue("b"))
    await claim(db, ids["a"], "t1")
    async with open_session(db) as s:
        with pytest.raises(work.Refused, match="task t1 is still working"):
            await work.drop(s, ids["a"], by="rich", reason="r")
        with pytest.raises(work.Refused, match="task t1 is still working"):
            await work.abandon(s, plan, by="rich", reason="r")
    await release(db, "t1", work.STOPPED)
    async with open_session(db) as s:
        await work.abandon(s, plan, by="rich", reason="r")
        with pytest.raises(work.Refused, match="already abandoned"):
            await work.abandon(s, plan, by="rich", reason="r")


async def test_a_plan_with_every_issue_dropped_is_abandoned_not_done(db) -> None:
    plan, ids = await make(db, issue("a"))
    async with open_session(db) as s:
        await work.drop(s, ids["a"], by="rich", reason="r")
    assert (await read_plan(db, plan))["state"] == "abandoned"


async def test_an_unknown_id_is_not_found(db) -> None:
    async with open_session(db) as s:
        with pytest.raises(work.NotFound):
            await work.abandon(s, "ghost", by="rich", reason="r")
        with pytest.raises(work.NotFound):
            await work.claim(s, "ghost", task_id="t", owner="w", by="primus")


# ---- the record -----------------------------------------------------------------


async def test_the_rows_can_be_rebuilt_from_the_events(db) -> None:
    plan, ids = await make(db, issue("a"), issue("b", needs=["a"]), issue("c"), issue("d", needs=["c"]))
    for n, outcome in enumerate([work.OUTAGE] * 3):
        await claim(db, ids["c"], f"o{n}")
        await release(db, f"o{n}", outcome)
    async with open_session(db) as s:
        await work.resume(s, plan, by="rich")
        await work.drop(s, ids["a"], by="rich", reason="r")
        await work.unblock(s, ids["b"], by="rich", note="n")
    for n in range(3):
        await claim(db, ids["b"], f"f{n}")
        await release(db, f"f{n}", work.FAILED)
    await finish(db, ids["c"], "t1")
    await claim(db, ids["d"], "t2")
    async with open_session(db) as s:
        rebuilt = work.replay(await work.history(s, plan))
        assert rebuilt.plan == work.to_dict(await work.get_plan(s, plan))
        assert rebuilt.issues == {i.id: work.to_dict(i) for i in await work.plan_issues(s, plan)}
        assert rebuilt.links == [work.to_dict(link) for link in await work.plan_links(s, plan)]
        assert {i["state"] for i in rebuilt.issues.values()} == {"dropped", "blocked", "done", "claimed"}
        assert [link["waived"] for link in rebuilt.links].count(True) == 1


@pytest.mark.parametrize("change", ["UPDATE work_events SET actor = 'x'", "DELETE FROM work_events"])
async def test_the_record_cannot_be_edited(db, change) -> None:
    await make(db, issue("a"))
    with pytest.raises(DBAPIError, match="append-only"):
        async with open_session(db) as s:
            await s.execute(text(change))


async def test_a_write_that_fails_part_way_leaves_nothing(db, monkeypatch) -> None:
    plan, ids = await make(db, issue("a"))

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("the disk went away")

    monkeypatch.setattr(work, "_event", broken)
    with pytest.raises(RuntimeError):
        await claim(db, ids["a"], "t1")
    monkeypatch.undo()
    assert (await read(db, ids["a"]))["state"] == "open"
    await claim(db, ids["a"], "t2")


def test_the_migration_builds_the_same_tables_and_can_be_undone(tmp_path: Path, monkeypatch) -> None:
    def shape(engine: Any) -> dict[str, Any]:
        look = inspect(engine)
        with engine.connect() as conn:
            triggers = conn.execute(text("SELECT name, sql FROM sqlite_master WHERE type = 'trigger' ORDER BY name"))
            found: dict[str, Any] = {"triggers": [tuple(t) for t in triggers]}
        for table in ("work_plans", "work_issues", "work_issue_links", "work_events"):
            found[table] = {
                "columns": [(c["name"], str(c["type"]), c["nullable"], c["primary_key"]) for c in look.get_columns(table)],
                "indexes": sorted((i["name"], tuple(i["column_names"]), i["unique"]) for i in look.get_indexes(table)),
                "unique": look.get_unique_constraints(table),
                "foreign": sorted((tuple(f["constrained_columns"]), f["referred_table"]) for f in look.get_foreign_keys(table)),
            }
        return found

    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    monkeypatch.setenv("CABAL_DB_URL", url)
    cfg = Config()
    cfg.set_main_option("script_location", str(_migrations_dir()))
    command.upgrade(cfg, "head")
    fresh = create_engine(f"sqlite:///{tmp_path / 'fresh.db'}")
    Base.metadata.create_all(fresh)
    migrated = create_engine(url)
    assert shape(migrated) == shape(fresh)
    assert len(shape(fresh)["triggers"]) == 2

    command.downgrade(cfg, "a5c09e7d3f12")
    assert not [t for t in inspect(create_engine(url)).get_table_names() if t.startswith("work_")]


def test_the_postgres_guard_is_the_same_in_the_migration() -> None:
    import importlib.util

    from cabal.core.models import WORK_EVENTS_GUARD

    path = _migrations_dir() / "versions" / "e2b7c4d9a631_add_work_plans.py"
    spec = importlib.util.spec_from_file_location("work_plans_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module._GUARD == WORK_EVENTS_GUARD
