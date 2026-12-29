"""`[[review.on]]`: rules the review engine applies when a run ends (cabal issue 456).

This module holds the parts that need no database or dispatch: which row matches
a run, the brief template's placeholders, and the stop flags. The engine
(`review_engine.py`) does the firing.

    [[review.on]]
    event = "run.ended"
    when  = { state = "changes", round_lt = 3 }
    do    = { dispatch = "group:wright", template = "briefs/fixup.md", key = "pr" }

The first row, in file order, whose `event` and `when` all match the run wins.
No match: nothing happens beyond `notify_command`. A rule never merges anything.

The template is a text file. `{repo}`, `{pr}`, `{pr_url}`, `{sha}`, `{round}`,
`{state}` and `{run_id}` are replaced from the run. Any other `{name}` is an
error and the rule dispatches nothing, so a half-filled brief never goes out.
Braces that aren't a bare name (a JSON snippet) are left alone.

Stop flags are files. While one exists, no rule dispatches: a rule held by it
is recorded as held and fires on the first tick after the flag is gone, however
long the stop lasted. The
file is JSON: `{"by": "manual" | "auto", "why": ..., "at": ...}`. Automation may
set and clear its own (`auto`) flag and never clears a `manual` one
(`StopRefused`). A flag file that can't be read counts as a manual stop.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from cabal.config.identity import ReviewRule

log = structlog.get_logger(__name__)

#: The states a run ends in that rules look at. `canceled` is left out: a person
#: stopped it.
RULE_STATES = frozenset({"approved", "changes", "stopped", "failed", "merged", "unmerged"})

PLACEHOLDERS = ("repo", "pr", "pr_url", "sha", "round", "state", "run_id")
_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")


class RuleError(Exception):
    """A rule can't fire as written (bad template, unknown group, ...)."""


# ---- matching and templates -----------------------------------------------------


def matches(rule: ReviewRule, run: dict[str, Any]) -> bool:
    """Whether `rule` applies to the ended run (the dict from `reviews.to_dict`)."""
    if rule.event != "run.ended":
        return False
    when = rule.when
    if when.state is not None and run.get("state") != when.state:
        return False
    if when.repo is not None and run.get("repo") != when.repo:
        return False
    round_ = run.get("round") or 1
    if when.round is not None and round_ != when.round:
        return False
    return not (when.round_lt is not None and round_ >= when.round_lt)


def first_match(rules: Sequence[ReviewRule], run: dict[str, Any]) -> int | None:
    """Index of the first row that matches the run, or None."""
    if run.get("state") not in RULE_STATES:
        return None
    for i, rule in enumerate(rules):
        if matches(rule, run):
            return i
    return None


def run_values(run: dict[str, Any]) -> dict[str, str]:
    repo, pr = run["repo"], run["pr"]
    return {
        "repo": str(repo),
        "pr": str(pr),
        "pr_url": f"https://github.com/{repo}/pull/{pr}",
        "sha": str(run["sha"]),
        "round": str(run.get("round") or 1),
        "state": str(run["state"]),
        "run_id": str(run["id"]),
    }


def fill_template(text: str, values: dict[str, str]) -> str:
    """Replace each `{name}`; a name that isn't a known placeholder raises RuleError."""
    unknown = sorted({m for m in _PLACEHOLDER.findall(text) if m not in values})
    if unknown:
        raise RuleError(f"template has unknown placeholder(s): {', '.join('{' + u + '}' for u in unknown)}")
    return _PLACEHOLDER.sub(lambda m: values[m.group(1)], text)


def concurrency_key(key: str | None, run: dict[str, Any]) -> str | None:
    """`key = "pr"` is `<repo>#<pr>`."""
    return f"{run['repo']}#{run['pr']}" if key == "pr" else None


# ---- stop flags -----------------------------------------------------------------


class StopRefused(Exception):
    """Automation tried to clear a stop a person set."""


@dataclass(frozen=True)
class StopFlag:
    path: Path
    by: str  # "manual" or "auto"
    why: str
    at: str

    def as_record(self) -> dict[str, str]:
        return {"path": str(self.path), "by": self.by, "why": self.why, "at": self.at}


def repo_flag_name(repo: str) -> str:
    """One file name for `owner/name`."""
    return re.sub(r"[^A-Za-z0-9._-]", "_", repo.replace("/", "__"))


def stop_paths(stop_file: str, stop_dir: str, data_dir: Path) -> tuple[Path, Path]:
    """`[review] stop_file` and `stop_dir`, relative ones under cabal's data dir;
    unset they are `review-stop` and `review-stop.d` there."""
    f = Path(stop_file).expanduser() if stop_file else Path("review-stop")
    d = Path(stop_dir).expanduser() if stop_dir else Path("review-stop.d")
    return (f if f.is_absolute() else data_dir / f), (d if d.is_absolute() else data_dir / d)


def global_flag(stop_file: Path) -> Path:
    return stop_file


def repo_flag(stop_dir: Path, repo: str) -> Path:
    return stop_dir / repo_flag_name(repo)


def read_flag(path: Path) -> StopFlag | None:
    """The flag at `path`, or None if there is none. An unreadable file is a manual
    stop: a flag nobody can read must not let a rule through."""
    if not path.exists():
        return None
    try:
        body = json.loads(path.read_text())
        by = body["by"]
        if by not in ("manual", "auto"):
            raise ValueError(by)
        return StopFlag(path=path, by=by, why=str(body.get("why", "")), at=str(body.get("at", "")))
    except (OSError, ValueError, KeyError, TypeError):
        log.warning("review.stop_flag_unreadable", path=str(path))
        return StopFlag(path=path, by="manual", why="stop file unreadable", at="")


def active_stop(stop_file: Path, stop_dir: Path, repo: str) -> StopFlag | None:
    """The global flag if set, else the repo's, else None."""
    return read_flag(global_flag(stop_file)) or read_flag(repo_flag(stop_dir, repo))


def set_stop(path: Path, *, by: str, why: str, now: datetime | None = None) -> StopFlag:
    """Write a stop flag. A manual flag is never overwritten by an auto one."""
    if by not in ("manual", "auto"):
        raise ValueError("by must be 'manual' or 'auto'")
    existing = read_flag(path)
    if existing is not None and existing.by == "manual" and by == "auto":
        raise StopRefused(f"{path} was set manually ({existing.why!r}); automation can't replace it")
    stamp = (now or datetime.now(UTC)).isoformat()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".stop-")
    with os.fdopen(fd, "w") as fh:
        json.dump({"by": by, "why": why, "at": stamp}, fh)
    os.replace(tmp, path)
    log.info("review.stop_set", path=str(path), by=by, why=why)
    return StopFlag(path=path, by=by, why=why, at=stamp)


def clear_stop(path: Path, *, by: str) -> bool:
    """Remove a stop flag; True if there was one. `by="auto"` on a manual flag
    raises StopRefused and leaves it."""
    existing = read_flag(path)
    if existing is None:
        return False
    if existing.by == "manual" and by != "manual":
        raise StopRefused(f"{path} was set manually ({existing.why!r}); only a person clears it")
    path.unlink(missing_ok=True)
    log.info("review.stop_cleared", path=str(path), by=by)
    return True
