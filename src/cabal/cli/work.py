"""`cbl work`: plans that outlive one run, and a person's decisions on them (cabal issue 581)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import typer

from cabal.cli import client as api

work_app = typer.Typer(help="Plans: a goal split into issues that agents work through once you approve it (issue 581).")

_JSON = typer.Option(False, "--json", help="Print the raw JSON body.")


def _call(fn: Any, **kwargs: Any) -> dict[str, Any]:
    from cabal.cli.main import _call_admin, _operator_token  # main imports this module

    return _call_admin(fn, token=_operator_token(), **kwargs)


def _clean(text: str) -> str:
    """Agents write plans, so control characters are shown, never sent to the terminal:
    an escape sequence could hide part of what a person is about to approve."""
    return "".join(c if c in "\n\t" or c.isprintable() else f"\\x{ord(c):02x}" for c in text)


def _say(text: str) -> None:
    typer.echo(_clean(text))


def _indent(text: str) -> str:
    return "\n".join(f"      {line}" for line in text.splitlines())


def _print_plan(plan: dict[str, Any], *, full: bool) -> None:
    """`full` prints every word an approval covers."""
    _say(f"{plan['id']}  {plan['state']}  {plan['title']}")
    _say(f"  proposed by {plan['proposed_by']}" + (f", approved by {plan['approved_by']}" if plan["approved_by"] else ""))
    if plan["paused_reason"]:
        _say(f"  ! paused: {plan['paused_reason']}")
    if full:
        _say(f"  goal:\n{_indent(plan['goal'])}")
    number = {i["id"]: str(i["position"]) for i in plan["issues"]}
    for i in plan["issues"]:
        state = "ready" if i["ready"] else i["state"]
        _say(f"\n  {i['position']}. {i['title']}  [{state}]  {i['id']}")
        if i["needs"]:
            _say(f"    needs: {', '.join(number.get(n, n) for n in i['needs'])}")
        if i["task_id"]:
            _say(f"    task {i['task_id']} ({i['owner']})")
        if i["pr"]:
            _say(f"    pull request {i['repo']}#{i['pr']}")
        if i["failed_tries"]:
            _say(f"    failed tries: {i['failed_tries']}")
            for why in i["failures"]:
                _say(f"      - {why.splitlines()[0][:200]}")
        if i["tokens"]:
            _say(f"    spent: {i['tokens']:,} tokens")
        if i["blocked_on"]:
            _say(f"    ! waiting for {i['blocked_on']}: {i['blocked_reason']}")
        if not full:
            continue
        _say(f"    brief:\n{_indent(i['brief'])}")
        for c in i["acceptance"]:
            _say(f"    {c['id']}: {c['text']}\n      checked by: {c['verify']}")
        for text in i["non_goals"]:
            _say(f"    not included: {text}")
        if i["repo"]:
            _say(f"    repo: {i['repo']}")
        if i["files"]:
            _say(f"    files: {', '.join(i['files'])}")
        done = "its pull request is merged" if i["done_kind"] == "pr_merged" else f"this passes: {i['done_check']}"
        _say(f"    done when {done}")


def _show(body: dict[str, Any], as_json: bool, *, full: bool = False) -> None:
    if as_json:
        typer.echo(json.dumps(body, indent=2))
    else:
        _print_plan(body["plan"], full=full)


@work_app.command("propose")
def work_propose_cmd(
    file: Path = typer.Argument(..., exists=True, dir_okay=False, help="The plan as JSON (docs/work-plans.md)."),
    replaces: str = typer.Option("", "--replaces", help="A proposed plan this one replaces."),
    as_json: bool = _JSON,
) -> None:
    """Store a plan as proposed. Nothing in it starts until `cbl work approve`."""
    try:
        plan = json.loads(file.read_text(encoding="utf-8"))
    except ValueError as exc:
        typer.echo(f"{file} is not JSON: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if not isinstance(plan, dict):
        typer.echo(f"{file} must hold one JSON object", err=True)
        raise typer.Exit(code=2)
    if replaces:
        plan["replaces"] = replaces
    _show(_call(api.work_propose, plan=plan), as_json)


@work_app.command("list")
def work_list_cmd(
    state: str = typer.Option("", "--state", help="proposed, approved, done or abandoned."),
    limit: int = typer.Option(50, "--limit", help="At most this many, newest first."),
    as_json: bool = _JSON,
) -> None:
    """Plans, newest first."""
    body = _call(api.work_plans, state=state or None, limit=limit)
    if as_json:
        typer.echo(json.dumps(body, indent=2))
        return
    if not body["plans"]:
        typer.echo("(no plans)")
    for plan in body["plans"]:
        paused = "  ! paused" if plan["paused_reason"] else ""
        _say(f"{plan['id']}  {plan['state']:<9}  {plan['title']}{paused}")


@work_app.command("show")
def work_show_cmd(
    plan_id: str = typer.Argument(...),
    full: bool = typer.Option(False, "--full", help="Every word an approval covers."),
    as_json: bool = _JSON,
) -> None:
    """One plan and where each issue stands."""
    _show(_call(api.work_plan, plan_id=plan_id), as_json, full=full)


@work_app.command("history")
def work_history_cmd(plan_id: str = typer.Argument(...), as_json: bool = _JSON) -> None:
    """Everything that happened to a plan, oldest first."""
    body = _call(api.work_history, plan_id=plan_id)
    if as_json:
        typer.echo(json.dumps(body, indent=2))
        return
    for e in body["events"]:
        detail = f"  {json.dumps(e['detail'])}" if e["detail"] else ""
        _say(f"{e['created_at'][:19]}  {e['event_type']:<12} {e['issue_id'] or 'plan':<36}  {e['actor']}{detail}")


@work_app.command("approve")
def work_approve_cmd(plan_id: str = typer.Argument(...)) -> None:
    """Show the whole plan and ask you to approve it. It must be you: this needs a
    terminal, and approves only the text it has just shown."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        typer.echo("approving a plan needs a person at a terminal", err=True)
        raise typer.Exit(code=2)
    plan = _call(api.work_plan, plan_id=plan_id)["plan"]
    _print_plan(plan, full=True)
    if plan["state"] != "proposed":
        typer.echo(f"\nthe plan is {plan['state']}; only a proposed plan can be approved", err=True)
        raise typer.Exit(code=1)
    if typer.prompt("\nType approve to let agents start on this", default="", show_default=False).strip() != "approve":
        typer.echo("not approved")
        raise typer.Exit(code=1)
    _call(api.work_act, kind="plans", id=plan_id, action="approve", body={"digest": plan["digest"]})
    typer.echo("approved")


@work_app.command("abandon")
def work_abandon_cmd(
    plan_id: str = typer.Argument(...), why: str = typer.Option(..., "--why", help="Recorded with it.")
) -> None:
    """Give up on a plan and drop every issue that isn't finished."""
    _show(_call(api.work_act, kind="plans", id=plan_id, action="abandon", body={"reason": why}), False)


@work_app.command("resume")
def work_resume_cmd(plan_id: str = typer.Argument(...)) -> None:
    """Let a paused plan's issues be started again."""
    _show(_call(api.work_act, kind="plans", id=plan_id, action="resume", body={}), False)


@work_app.command("drop")
def work_drop_cmd(
    issue_id: str = typer.Argument(...), why: str = typer.Option(..., "--why", help="Recorded with it.")
) -> None:
    """Decide not to do an issue. Issues that need it are blocked until you decide on them."""
    _show(_call(api.work_act, kind="issues", id=issue_id, action="drop", body={"reason": why}), False)


@work_app.command("unblock")
def work_unblock_cmd(
    issue_id: str = typer.Argument(...),
    note: str = typer.Option(..., "--note", help="What changed; recorded with it."),
) -> None:
    """Let a blocked issue be tried again, with its failed tries back at zero."""
    _show(_call(api.work_act, kind="issues", id=issue_id, action="unblock", body={"note": note}), False)
