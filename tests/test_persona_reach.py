"""cabal#155: what a persona can reach by delegating, and the warning when edges are off."""

from __future__ import annotations

import pytest
import structlog
from typer.testing import CliRunner

from cabal.cli.main import app as cli_app
from cabal.config.identity import IdentityConfig
from cabal.config.reach import EVERY, reach, render
from cabal.core.app import build_router_input_guardrails


def _identity(edges_on: bool = True) -> IdentityConfig:
    return IdentityConfig.model_validate({
        "guardrails": {"delegation_edges": edges_on},
        "personas": {
            "scout": {"role": "singleton", "may_delegate_to": ["archivist"],
                      "mcp": {"enabled": True, "allowed_handlers": ["web"]}},
            "archivist": {"role": "singleton", "may_delegate_to": ["mason", "peer-x"],
                          "mcp": {"enabled": True, "allowed_handlers": ["memory", "notify"]}},
            "mason": {"role": "singleton", "may_delegate_to": ["scout"],
                      "mcp": {"enabled": True}},
            "quiet": {"role": "singleton"},
        },
    })


def test_reach_follows_edges_transitively_nearest_first():
    r = reach(_identity(), "scout")
    assert [(x.persona, x.path) for x in r.reached] == [
        ("scout", ["scout"]),
        ("archivist", ["scout", "archivist"]),
        ("mason", ["scout", "archivist", "mason"]),
        ("peer-x", ["scout", "archivist", "peer-x"]),
    ]
    assert r.reached[2].handlers == [EVERY]  # tools on, allowed_handlers unset
    assert r.handlers == [EVERY]
    assert r.outside == ["peer-x"]


def test_a_persona_with_no_edges_reaches_only_itself():
    r = reach(_identity(), "quiet")
    assert [x.persona for x in r.reached] == ["quiet"]
    assert r.reached[0].handlers == []  # tools off
    assert r.handlers == []


def test_with_edges_off_every_persona_reaches_every_other():
    r = reach(_identity(edges_on=False), "quiet")
    assert sorted(x.persona for x in r.reached) == ["archivist", "mason", "quiet", "scout"]
    assert r.handlers == [EVERY]


def test_render_names_each_path_and_the_union():
    text = render(reach(_identity(), "scout"))
    assert "scout can reach 3 other persona(s), through its may_delegate_to edges:" in text
    assert "  archivist  (scout -> archivist): memory, notify" in text
    assert "peer-x  (scout -> archivist -> peer-x): outside this cabal" in text
    assert "Handlers in reach: every handler" in text


def test_cli_prints_reach_and_refuses_an_unknown_persona(tmp_path):
    cfg = tmp_path / "identity.toml"
    cfg.write_text(
        '[guardrails]\ndelegation_edges = true\n'
        '[personas.a]\nrole = "singleton"\nmay_delegate_to = ["b"]\n'
        '[personas.a.mcp]\nenabled = true\nallowed_handlers = ["files"]\n'
        '[personas.b]\nrole = "singleton"\n[personas.b.mcp]\nenabled = true\nallowed_handlers = ["web"]\n'
    )
    ok = CliRunner().invoke(cli_app, ["persona", "reach", "a", "--config", str(cfg)])
    assert ok.exit_code == 0, ok.output
    assert "Handlers in reach: files, web" in ok.output
    bad = CliRunner().invoke(cli_app, ["persona", "reach", "zz", "--config", str(cfg)])
    assert bad.exit_code == 2
    assert "no persona 'zz'" in bad.output and "declared: a, b" in bad.output


@pytest.mark.parametrize("command", [["persona", "reach", "a"], ["review", "stop", "--why", "x"], ["review", "resume"]])
def test_cli_says_when_there_is_no_identity_file(tmp_path, command):
    r = CliRunner().invoke(cli_app, [*command, "--config", str(tmp_path / "identity.toml")])
    assert r.exit_code == 2, r.exception  # an uncaught FileNotFoundError exits 1
    assert "no identity.toml at" in r.output


def test_startup_warns_when_edges_are_off_and_not_when_on():
    with structlog.testing.capture_logs() as logs:
        build_router_input_guardrails(_identity(edges_on=False))
    assert any(e["event"] == "guardrails.delegation_edges_off" for e in logs)
    with structlog.testing.capture_logs() as logs:
        build_router_input_guardrails(_identity(edges_on=True))
    assert not any(e["event"] == "guardrails.delegation_edges_off" for e in logs)
