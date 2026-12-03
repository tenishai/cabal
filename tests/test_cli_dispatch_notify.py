"""`cbl dispatch --notify` (tenishai/ergon#57): the push subscription travels in the
SendMessage that creates the task, so a fast task cannot settle before it exists."""

from __future__ import annotations

import re

import pytest
from typer.testing import CliRunner

import cabal.cli.client as api
from cabal.cli.main import app as cli_app
from cabal.core.a2a.v1 import SendMessageConfigurationV1

runner = CliRunner()


def _plain(output: str) -> str:
    """Typer boxes and colours usage errors on CI's terminal; keep the words."""
    text = re.sub(r"\x1b\[[0-9;]*m", "", output)
    return " ".join(re.sub(r"[│╭╮╰╯─]", " ", text).split())


@pytest.fixture
def token(monkeypatch, tmp_path):
    path = tmp_path / "token"
    path.write_text("tok")
    monkeypatch.setattr(api, "DEFAULT_TOKEN_PATH", path)


@pytest.fixture
def wire(monkeypatch, token) -> list[dict]:
    """Every `_a2a_v1` call the CLI makes; any other request fails the test."""
    sent: list[dict] = []

    def fake(*, token, target, method, params):
        sent.append({"target": target, "method": method, "params": params})
        return {"task": {"id": "t-1", "status": {"state": "TASK_STATE_SUBMITTED"}}}

    def never(*a, **kw):
        raise AssertionError("no other request may be made")

    monkeypatch.setattr(api, "_a2a_v1", fake)
    monkeypatch.setattr(api, "dispatch", never)
    monkeypatch.setattr(api, "groups", lambda **kw: {"crew": ["alice", "bob"]})
    return sent


def test_notify_agent_sends_the_agent_url(wire) -> None:
    result = runner.invoke(cli_app, ["dispatch", "--detach", "--notify", "alice", "echo", "hi"])
    assert result.exit_code == 0, result.output
    config = wire[0]["params"]["configuration"]
    assert config == {"returnImmediately": True, "taskPushNotificationConfig": {"url": "cabal:agent/alice"}}
    assert result.output.strip() == "t-1 [submitted, notifies alice]"


def test_the_config_is_one_the_server_model_accepts(wire) -> None:
    runner.invoke(cli_app, ["dispatch", "--detach", "--notify", "command:pager", "echo", "hi"])
    parsed = SendMessageConfigurationV1.model_validate(wire[0]["params"]["configuration"])
    assert parsed.task_push_notification_config is not None
    assert parsed.task_push_notification_config.url == "cabal:command/pager"


def test_notify_command_sends_the_command_url(wire) -> None:
    result = runner.invoke(cli_app, ["dispatch", "--detach", "--notify", "command:pager", "echo", "hi"])
    assert result.exit_code == 0, result.output
    cfg = wire[0]["params"]["configuration"]["taskPushNotificationConfig"]
    assert cfg == {"url": "cabal:command/pager"}
    assert result.output.strip().endswith(", notifies command:pager]")


def test_raw_prints_the_task_json_only(wire) -> None:
    result = runner.invoke(cli_app, ["dispatch", "--detach", "--raw", "--notify", "alice", "echo", "hi"])
    assert result.exit_code == 0, result.output
    assert "notifies" not in result.output


def test_not_before_and_notify_both_arrive(wire) -> None:
    args = ["dispatch", "--detach", "--not-before", "2099-01-01T09:00:00+00:00", "--notify", "alice", "echo", "hi"]
    result = runner.invoke(cli_app, args)
    assert result.exit_code == 0, result.output
    params = wire[0]["params"]
    assert params["metadata"] == {"cabal_not_before": "2099-01-01T09:00:00+00:00"}
    assert params["configuration"]["taskPushNotificationConfig"] == {"url": "cabal:agent/alice"}


def test_group_target_sends_the_config_to_the_resolved_member(wire) -> None:
    result = runner.invoke(cli_app, ["dispatch", "--detach", "--notify", "carol", "group:crew", "hi"])
    assert result.exit_code == 0, result.output
    assert wire[0]["target"] == "alice"
    assert wire[0]["params"]["metadata"] == {"cabal_group": "crew"}
    assert wire[0]["params"]["configuration"]["taskPushNotificationConfig"] == {"url": "cabal:agent/carol"}
    assert result.output.strip().endswith(", for the next idle member of crew, notifies carol]")


def test_notify_without_detach_is_refused_with_no_request(wire) -> None:
    result = runner.invoke(cli_app, ["dispatch", "--notify", "alice", "echo", "hi"])
    assert result.exit_code == 2
    assert "--notify" in _plain(result.output) and "needs --detach" in _plain(result.output)
    assert wire == []


@pytest.mark.parametrize("bad", ["", "command:", "foo:bar", "a/b", "command:a/b", "a b", "command:a b", "command:a:b", "alice\t"])
def test_malformed_target_is_refused_with_no_request(wire, bad) -> None:
    result = runner.invoke(cli_app, ["dispatch", "--detach", "--notify", bad, "echo", "hi"])
    assert result.exit_code == 2, result.output
    assert "--notify" in _plain(result.output)
    assert wire == []


@pytest.mark.parametrize("prefix", ["", "command:"])
def test_name_over_the_server_limit_is_refused_with_no_request(wire, prefix) -> None:
    result = runner.invoke(cli_app, ["dispatch", "--detach", "--notify", prefix + "a" * 65, "echo", "hi"])
    assert result.exit_code == 2, result.output
    assert "--notify" in _plain(result.output)
    assert wire == []


@pytest.mark.parametrize("prefix,kind", [("", "agent"), ("command:", "command")])
def test_name_at_the_server_limit_is_accepted(wire, prefix, kind) -> None:
    result = runner.invoke(cli_app, ["dispatch", "--detach", "--notify", prefix + "a" * 64, "echo", "hi"])
    assert result.exit_code == 0, result.output
    assert wire[0]["params"]["configuration"]["taskPushNotificationConfig"]["url"] == f"cabal:{kind}/" + "a" * 64


def test_no_notify_leaves_the_params_as_they_were(wire) -> None:
    result = runner.invoke(cli_app, ["dispatch", "--detach", "echo", "hi"])
    assert result.exit_code == 0, result.output
    assert wire[0]["params"]["configuration"] == {"returnImmediately": True}
    assert "notifies" not in result.output
