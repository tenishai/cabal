"""`/work` and `cbl work` (cabal issue 581): who may do what, and what a person is shown."""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import AsyncClient
from sqlalchemy import select
from typer.testing import CliRunner

from cabal.cli import client as api
from cabal.cli import work as cli
from cabal.cli.main import app as cbl
from cabal.core import work as store
from cabal.core.db import open_session
from cabal.core.models import BootstrapCode
from cabal.core.routes import work as routes

SHA = "a" * 40
PLAN: dict[str, Any] = {
    "title": "Rate limits",
    "goal": "Callers wait.",
    "issues": [
        {
            "key": "limiter", "title": "Add the limiter", "brief": "Build it.", "repo": "o/r", "done_kind": "pr_merged",
            "acceptance": [{"text": "429 on the 11th", "verify": "tests/test_limit.py"}],
            "non_goals": ["per route"], "files": ["src/limit.py"],
        },
        {
            "key": "docs", "title": "Document it", "brief": "Write it.", "done_kind": "check", "done_check": "make docs",
            "acceptance": [{"text": "It builds", "verify": "make docs"}], "needs": ["limiter"],
        },
    ],
}


async def _operator(app: FastAPI, client: AsyncClient) -> dict[str, str]:
    async with app.state.sessionmaker() as s:
        row = (await s.execute(select(BootstrapCode).where(BootstrapCode.used_at.is_(None)))).scalar_one()
    r = await client.post("/auth/bootstrap", json={"code": row.code})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _service(client: AsyncClient, auth: dict[str, str], sub: str, scope: str) -> dict[str, str]:
    r = await client.post(
        "/admin/token/mint-service", json={"sub": sub, "scope": [scope], "aud": "cabal-core", "ttl_days": 1}, headers=auth
    )
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _propose(client: AsyncClient, auth: dict[str, str], **over: Any) -> dict[str, Any]:
    r = await client.post("/work/plans", json={**PLAN, **over}, headers=auth)
    assert r.status_code == 200, r.text
    return r.json()["plan"]


async def test_a_plan_from_proposal_to_done(app: FastAPI, client: AsyncClient) -> None:
    auth = await _operator(app, client)
    plan = await _propose(client, auth, agent="primus")
    assert plan["state"] == "proposed"
    assert plan["proposed_by"].startswith("primus (for operator")
    limiter, docs = plan["issues"]
    assert docs["needs"] == docs["waiting_on"] == [limiter["id"]]
    assert not limiter["ready"]

    async def post(path: str, body: dict[str, Any]) -> Any:
        return await client.post(f"/work/{path}", json=body, headers=auth)

    stale = await post(f"plans/{plan['id']}/approve", {"digest": "0" * 64})
    assert stale.status_code == 409 and "read it again" in stale.json()["detail"]
    approved = (await post(f"plans/{plan['id']}/approve", {"digest": plan["digest"]})).json()["plan"]
    assert [i["ready"] for i in approved["issues"]] == [True, False]

    noted = (await post(f"issues/{limiter['id']}/pr", {"pr": 7, "branch": "b", "agent": "primus"})).json()["plan"]
    assert noted["issues"][0]["pr"] == 7
    async with open_session(app.state.sessionmaker) as s:
        await store.close_merged(s, limiter["id"], pr=7, merge_sha=SHA, by="cabal")
    shown = (await client.get(f"/work/plans/{plan['id']}", headers=auth)).json()["plan"]
    assert (shown["issues"][1]["ready"], shown["issues"][1]["waiting_on"]) == (True, [])

    check = {"command": "make docs", "exit_code": 0, "sha": SHA, "output_sha256": "b" * 64}
    done = (await post(f"issues/{docs['id']}/check", check)).json()["plan"]
    assert done["state"] == "done"
    events = (await client.get(f"/work/plans/{plan['id']}/events", headers=auth)).json()["events"]
    assert [e["event_type"] for e in events] == [
        "proposed", "created", "created", "approved", "pr_recorded", "done", "done", "done",
    ]


async def test_a_persons_decisions(app: FastAPI, client: AsyncClient) -> None:
    auth = await _operator(app, client)
    plan = await _propose(client, auth)
    first, second = (i["id"] for i in plan["issues"])
    dropped = await client.post(f"/work/issues/{first}/drop", json={"reason": "no"}, headers=auth)
    assert [i["state"] for i in dropped.json()["plan"]["issues"]] == ["dropped", "blocked"]
    freed = await client.post(f"/work/issues/{second}/unblock", json={"note": "alone is fine"}, headers=auth)
    assert (freed.json()["plan"]["issues"][1]["state"], freed.json()["plan"]["issues"][1]["waiting_on"]) == ("open", [])
    held = await client.post(f"/work/issues/{second}/block", json={"reason": "wait", "on": "kyle", "agent": "primus"}, headers=auth)
    events = (await client.get(f"/work/plans/{plan['id']}/events", headers=auth)).json()["events"]
    assert events[-1]["actor"].startswith("primus (for operator")
    assert held.json()["plan"]["issues"][1]["blocked_on"] == "kyle"
    assert (await client.post(f"/work/plans/{plan['id']}/resume", json={}, headers=auth)).status_code == 409
    gone = await client.post(f"/work/plans/{plan['id']}/abandon", json={"reason": "no"}, headers=auth)
    assert gone.json()["plan"]["state"] == "abandoned"
    listed = (await client.get("/work/plans?state=abandoned", headers=auth)).json()["plans"]
    assert [p["id"] for p in listed] == [plan["id"]]
    assert (await client.get("/work/plans?state=nope", headers=auth)).status_code == 422


async def test_a_planners_token_proposes_and_reads_and_no_more(app: FastAPI, client: AsyncClient) -> None:
    auth = await _operator(app, client)
    planner = await _service(client, auth, "service:planner", "work-propose")
    plan = await _propose(client, planner)
    assert plan["proposed_by"] == "service:planner"
    pid, iid = plan["id"], plan["issues"][0]["id"]
    for path in ("plans", f"plans/{pid}", f"plans/{pid}/events"):
        assert (await client.get(f"/work/{path}", headers=planner)).status_code == 200
    decisions = {
        f"plans/{pid}/approve": {"digest": plan["digest"]}, f"plans/{pid}/abandon": {"reason": "r"},
        f"plans/{pid}/resume": {}, f"issues/{iid}/drop": {"reason": "r"}, f"issues/{iid}/unblock": {"note": "n"},
        f"issues/{iid}/block": {"reason": "r"}, f"issues/{iid}/pr": {"pr": 1},
        f"issues/{iid}/check": {"command": "c", "exit_code": 0, "sha": SHA, "output_sha256": "b" * 64},
    }
    # Every POST under /work but the proposal itself, so a new one can't be left out here.
    served = {r.path for r in routes.router.routes if "POST" in r.methods}
    assert {"/work/" + p.replace(pid, "{plan_id}").replace(iid, "{issue_id}") for p in decisions} == served - {"/work/plans"}
    for path, body in decisions.items():
        assert (await client.post(f"/work/{path}", json=body, headers=planner)).status_code == 403, path

    assert (await _propose(client, planner, replaces=pid))["state"] == "proposed"
    theirs = await _propose(client, auth)
    r = await client.post("/work/plans", json={**PLAN, "replaces": theirs["id"]}, headers=planner)
    assert r.status_code == 403
    # Naming another planner's agent doesn't make the plan theirs.
    other = await _service(client, auth, "service:other", "work-propose")
    mine = await _propose(client, planner)
    r = await client.post("/work/plans", json={**PLAN, "replaces": mine["id"], "agent": "service:planner"}, headers=other)
    assert r.status_code == 403


async def test_no_other_token_gets_in(app: FastAPI, client: AsyncClient) -> None:
    auth = await _operator(app, client)
    colleague = await _service(client, auth, "agent:wright-1", "colleague")
    assert (await client.get("/work/plans", headers=colleague)).status_code == 403
    assert (await client.post("/work/plans", json=PLAN, headers=colleague)).status_code == 403
    assert (await client.get("/work/plans")).status_code == 401


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda p: p["issues"][1].update(need=["limiter"]), "Extra inputs"),
        (lambda p: p["issues"][0].update(repo=None), "needs the repo"),
        (lambda p: p["issues"][0].update(needs=["docs"]), "in a circle"),
    ],
)
async def test_a_plan_that_makes_no_sense_is_refused(app: FastAPI, client: AsyncClient, change, message) -> None:
    auth = await _operator(app, client)
    plan = copy.deepcopy(PLAN)
    change(plan)
    r = await client.post("/work/plans", json=plan, headers=auth)
    assert r.status_code == 422 and message in r.text
    assert (await client.get("/work/plans", headers=auth)).json()["plans"] == []


async def test_an_unknown_id_is_404(app: FastAPI, client: AsyncClient) -> None:
    auth = await _operator(app, client)
    assert (await client.get("/work/plans/ghost", headers=auth)).status_code == 404
    assert (await client.get("/work/plans/ghost/events", headers=auth)).status_code == 404
    assert (await client.post("/work/issues/ghost/drop", json={"reason": "r"}, headers=auth)).status_code == 404


# ---- the commands ---------------------------------------------------------------


@pytest.fixture
def shown(monkeypatch) -> dict[str, Any]:
    """A proposed plan as the API returns it, and what the command then posts."""
    issue = {
        "id": "i-1", "position": 1, "title": "Add it", "state": "open", "ready": False, "needs": [], "task_id": None,
        "owner": None, "pr": None, "repo": "o/r", "failed_tries": 1, "failures": ["it hung\nlong trace"], "tokens": 1200,
        "next": {"who": "operator", "why": "approve the plan"}, "blocked_on": None, "blocked_reason": None,
        "brief": "Build it.\x1b[2K hidden", "acceptance": [{"id": "AC-1", "text": "works", "verify": "a test"}],
        "non_goals": ["per route"], "files": ["src/x.py"], "done_kind": "check", "done_check": "make docs",
    }
    plan = {
        "id": "p-1", "title": "T", "goal": "G", "state": "proposed", "digest": "d" * 64, "proposed_by": "primus",
        "approved_by": None, "paused_reason": None, "issues": [issue],
    }
    seen: dict[str, Any] = {"plan": plan, "posted": []}
    monkeypatch.setattr(api.TokenStore, "load", lambda self, **kw: "token")
    monkeypatch.setattr(api, "work_plan", lambda **kw: {"plan": plan})
    monkeypatch.setattr(api, "work_act", lambda **kw: seen["posted"].append(kw) or {"plan": plan})
    return seen


def test_approve_needs_a_terminal(shown) -> None:
    result = CliRunner().invoke(cbl, ["work", "approve", "p-1"], input="approve\n")
    assert result.exit_code == 2 and not shown["posted"]


@pytest.mark.parametrize(("typed", "approved"), [("approve\n", True), ("yes\n", False), ("\n", False)])
def test_approve_shows_every_word_and_posts_that_text(shown, monkeypatch, typed, approved) -> None:
    class Terminal:
        """`sys` as the command sees it, with both ends a terminal."""

        class stdin:
            isatty = staticmethod(lambda: True)

        stdout = stdin

    monkeypatch.setattr(cli, "sys", Terminal)
    result = CliRunner().invoke(cbl, ["work", "approve", "p-1"], input=typed)
    for text in ("G", "Build it.", "works", "checked by: a test", "not included: per route", "src/x.py", "make docs", "- it hung", "1,200", "! next: operator"):
        assert text in result.output
    # An escape sequence that would blank the line is shown as text.
    assert "\x1b" not in result.output and "\\x1b[2K hidden" in result.output
    assert bool(shown["posted"]) is approved and (result.exit_code == 0) is approved
    if approved:
        assert shown["posted"][0]["body"] == {"digest": "d" * 64}


def test_a_plan_file_that_is_not_json_is_refused(shown, tmp_path) -> None:
    path = tmp_path / "plan.json"
    path.write_text("[]")
    assert CliRunner().invoke(cbl, ["work", "propose", str(path)]).exit_code == 2
    path.write_text("{")
    assert CliRunner().invoke(cbl, ["work", "propose", str(path)]).exit_code == 2


async def test_the_plan_in_the_docs_is_one_cabal_takes(app: FastAPI, client: AsyncClient) -> None:
    from pathlib import Path

    page = (Path(__file__).parents[1] / "docs" / "work-plans.md").read_text()
    plan = json.loads(page.split("```json\n", 1)[1].split("```", 1)[0])
    r = await client.post("/work/plans", json=plan, headers=await _operator(app, client))
    assert r.status_code == 200, r.text
