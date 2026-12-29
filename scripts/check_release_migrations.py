#!/usr/bin/env python3
"""Release check: an Alembic head change ships with a CHANGELOG Upgrading line (issue #259).

cabal applies its migrations at startup (`src/cabal/core/app.py`, `_run_migrations`), so
an operator learns that a release migrates the database only from the CHANGELOG, and
only if someone remembered to write it. This check ties the two together. It compares
the Alembic head at the previous release tag with the head now, and fails when the head
moved while the CHANGELOG section being released has no Upgrading entry naming it.

    python scripts/check_release_migrations.py               # the topmost dated section
    python scripts/check_release_migrations.py --unreleased  # the [Unreleased] section
    python scripts/check_release_migrations.py --emit        # print a draft Upgrading line

THE TWO HEADS ARE READ BY DIFFERENT MEANS. The current head comes from Alembic's own
`ScriptDirectory`, reading the working tree, which is what `alembic upgrade head` will
run. The tag's head comes from this file's own parser, which reads each revision file
with `git show <tag>:<path>` and takes `revision` and `down_revision` from its syntax
tree without running it. With one parser for both, a parser bug could read the same
wrong head twice and pass a release without its warning.

Anything either reader can't read is an error (exit 2), never a pass: a revision file
with no literal `revision`, a `down_revision` naming a revision that isn't there, more
than one head, or a tag head that the current history doesn't contain.

An entry "names" the migration when the new head's revision id appears in it as a whole
word. An entry is a list item (with its wrapped lines) or a paragraph under any
`### Upgrading` heading in the section.

Exit status: 0 the check passed (or --emit printed its draft), 1 the head moved with no
Upgrading entry naming it, 2 the check could not be run.

Written for cabal from the idea in simonholliday/subroutine's
scripts/check_release_notes.py (FSL-1.1-ALv2); no code is taken from it.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

MIGRATIONS = "src/cabal/migrations"
VERSIONS = f"{MIGRATIONS}/versions"
TAG_PATTERN = "v[0-9]*"

# Alembic reads a file in versions/ as a revision when its name matches this, and skips
# the rest (alembic/script/base.py, `_only_source_rev_file`). Matching it keeps the tag
# reader from reading a file Alembic would skip, or skipping one Alembic would read.
REV_FILE = re.compile(r"(?!\.\#|__init__)(.*\.py)$")

SECTION = re.compile(r"^## \[(?P<name>[^\]]+)\](?P<rest>.*)$")
DATED = re.compile(r"^\s*[-–—]\s*\d{4}-\d{2}-\d{2}\b")
SUBSECTION = re.compile(r"^### (?P<title>.+?)\s*$")
BULLET = re.compile(r"^\s{0,3}[-*+]\s")


class CheckError(Exception):
    """The check could not be run. Exit 2, never a pass."""


@dataclass(frozen=True)
class Revision:
    revision: str
    down: tuple[str, ...]
    doc: str


# ---- git ---------------------------------------------------------------------


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )
    if proc.returncode != 0:
        raise CheckError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def repo_root(start: Path) -> Path:
    return Path(_git(start, "rev-parse", "--show-toplevel").strip())


def previous_tag(repo: Path) -> str:
    """The nearest release tag reachable from HEAD, not counting a tag on HEAD itself.

    On a release PR the new tag doesn't exist yet, so this is the last release. Run on
    the tagged commit by hand, it skips that tag and finds the one before.
    """
    head = _git(repo, "rev-parse", "HEAD").strip()
    ref = "HEAD"
    tag = _git(repo, "describe", "--tags", "--abbrev=0", "--match", TAG_PATTERN, ref).strip()
    if _git(repo, "rev-parse", f"{tag}^{{commit}}").strip() == head:
        ref = "HEAD^1"
        tag = _git(repo, "describe", "--tags", "--abbrev=0", "--match", TAG_PATTERN, ref).strip()
    return tag


# ---- the tag's head: parsed from git, never run ------------------------------


# What ast.parse and ast.literal_eval raise on a file they can't read. literal_eval raises
# TypeError on an unhashable key (`{[]: 1}`), and both raise MemoryError or RecursionError
# on deep nesting; any of them escaping would exit 1 with a traceback, which reads as a
# missing Upgrading entry, not as a check that couldn't run.
_UNREADABLE = (ValueError, TypeError, SyntaxError, MemoryError, RecursionError)


def _literal(node: ast.expr, name: str, path: str):
    try:
        return ast.literal_eval(node)
    except _UNREADABLE as exc:
        raise CheckError(f"{path}: `{name}` is not a literal") from exc


def parse_revision_file(source: str, path: str) -> Revision:
    """`revision` and `down_revision` from a revision file's module-level assignments."""
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        raise CheckError(f"{path}: not valid Python ({exc.msg}, line {exc.lineno})") from exc
    except _UNREADABLE as exc:
        raise CheckError(f"{path}: not readable Python ({type(exc).__name__})") from exc
    found: dict[str, object] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            targets, value = stmt.targets, stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets, value = [stmt.target], stmt.value
        else:
            continue
        for target in targets:
            if isinstance(target, ast.Name) and target.id in ("revision", "down_revision"):
                if target.id in found:
                    raise CheckError(f"{path}: `{target.id}` is assigned more than once")
                found[target.id] = _literal(value, target.id, path)
    if "revision" not in found:
        raise CheckError(f"{path}: no module-level `revision`")
    if "down_revision" not in found:
        raise CheckError(f"{path}: no module-level `down_revision`")
    rev, down = found["revision"], found["down_revision"]
    if not isinstance(rev, str) or not rev:
        raise CheckError(f"{path}: `revision` is not a non-empty string")
    if down is None:
        downs: tuple[str, ...] = ()
    elif isinstance(down, str):
        downs = (down,)
    elif isinstance(down, (tuple, list)) and down and all(isinstance(d, str) for d in down):
        downs = tuple(down)
    else:
        raise CheckError(f"{path}: `down_revision` is not None, a string or a list of strings")
    doc = (ast.get_docstring(tree) or "").strip().splitlines()
    return Revision(rev, downs, doc[0] if doc else "")


def heads_of(revisions: dict[str, Revision]) -> set[str]:
    """The revisions nothing revises, after checking every `down_revision` exists."""
    for r in revisions.values():
        for d in r.down:
            if d not in revisions:
                raise CheckError(f"revision {r.revision} revises {d}, which is not there")
    pointed_at = {d for r in revisions.values() for d in r.down}
    return set(revisions) - pointed_at


def tag_revisions(repo: Path, tag: str) -> dict[str, Revision]:
    """Every revision in the tag's versions/ directory. Empty if it has none."""
    try:
        _git(repo, "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}")
    except CheckError as exc:
        raise CheckError(f"{tag} is not a commit or tag in this repository") from exc
    listing = _git(repo, "ls-tree", "-z", tag, "--", f"{VERSIONS}/")
    revisions: dict[str, Revision] = {}
    for entry in filter(None, listing.split("\0")):
        meta, path = entry.split("\t", 1)
        kind = meta.split()[1]
        name = path.rsplit("/", 1)[-1]
        # Alembic reads only the top level of versions/ (no recursive_version_locations).
        if kind != "blob" or not REV_FILE.match(name):
            continue
        rev = parse_revision_file(_git(repo, "show", f"{tag}:{path}"), f"{tag}:{path}")
        if rev.revision in revisions:
            raise CheckError(f"{tag}:{path}: revision {rev.revision} is defined twice")
        revisions[rev.revision] = rev
    return revisions


def tag_head(repo: Path, tag: str) -> str | None:
    heads = heads_of(tag_revisions(repo, tag))
    if len(heads) > 1:
        raise CheckError(f"{tag} has more than one Alembic head: {', '.join(sorted(heads))}")
    return next(iter(heads), None)


# ---- the current head: Alembic's own reader ----------------------------------


def _script_directory(repo: Path):
    try:
        from alembic.script import ScriptDirectory
    except ImportError as exc:
        raise CheckError("alembic is not installed (pip install -e .)") from exc
    location = repo / MIGRATIONS
    if not location.is_dir():
        raise CheckError(f"{location} is not a directory")
    try:
        return ScriptDirectory(str(location))
    except Exception as exc:  # noqa: BLE001 — any failure to read is an error, not a pass
        raise CheckError(f"alembic could not read {location}: {exc}") from exc


def current_head(script) -> str | None:
    try:
        heads = script.get_heads()
    except Exception as exc:  # noqa: BLE001
        raise CheckError(f"alembic could not read the revisions: {exc}") from exc
    if len(heads) > 1:
        raise CheckError(f"the working tree has more than one Alembic head: {', '.join(sorted(heads))}")
    return heads[0] if heads else None


def added_since(script, new: str, old: str | None) -> list[tuple[str, str]]:
    """(revision, first docstring line) for each revision after `old` up to `new`,
    oldest first, read by Alembic. Fails if `old` isn't an ancestor of `new`."""
    try:
        if old is not None and old not in {
            s.revision for s in script.iterate_revisions(new, "base")
        }:
            raise CheckError(
                f"the tag's head {old} is not in the current history of {new}; "
                "a released migration was deleted or rewritten"
            )
        scripts = list(script.iterate_revisions(new, old or "base"))
    except CheckError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CheckError(f"alembic could not walk {old or 'base'}..{new}: {exc}") from exc
    out = []
    for s in reversed(scripts):
        if s.revision == old:
            continue
        doc = (s.doc or "").strip().splitlines()
        out.append((s.revision, doc[0] if doc else ""))
    return out


# ---- the CHANGELOG -----------------------------------------------------------


def release_section(text: str, unreleased: bool) -> tuple[str, list[str]]:
    """(heading, lines) of [Unreleased], or of the topmost dated section."""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        m = SECTION.match(line)
        if not m:
            continue
        if unreleased and m["name"].strip().lower() == "unreleased":
            start = i
            break
        if not unreleased and DATED.match(m["rest"]):
            start = i
            break
    if start is None:
        want = "an [Unreleased] section" if unreleased else "a dated section (## [X.Y.Z] — YYYY-MM-DD)"
        raise CheckError(f"the CHANGELOG has no {want}")
    end = next((j for j in range(start + 1, len(lines)) if lines[j].startswith("## ")), len(lines))
    return lines[start], lines[start + 1 : end]


def upgrading_entries(section: list[str]) -> list[str]:
    """Each list item or paragraph under any `### Upgrading` heading of the section."""
    entries: list[str] = []
    current: list[str] = []
    inside = False

    def flush() -> None:
        if current:
            entries.append(" ".join(s.strip() for s in current))
            current.clear()

    for line in section:
        m = SUBSECTION.match(line)
        if m:
            flush()
            inside = m["title"].strip().lower() == "upgrading"
            continue
        if not inside:
            continue
        if not line.strip():
            flush()
        elif BULLET.match(line):
            flush()
            current.append(line)
        else:
            current.append(line)
    flush()
    return entries


def names(entry: str, revision: str) -> bool:
    return re.search(rf"(?<![\w-]){re.escape(revision)}(?![\w-])", entry) is not None


# ---- the draft line ----------------------------------------------------------


def draft(old: str | None, new: str | None, added: list[tuple[str, str]]) -> str:
    if old == new:
        return "- **No database migrations.**"
    listed = "; ".join(f"`{rev}` ({doc})" if doc else f"`{rev}`" for rev, doc in added)
    start = f"`{old}`" if old else "an empty database"
    them = "it" if len(added) == 1 else "them"
    return (
        f"- **Database migrations: the schema moves from {start} to `{new}`.** cabal applies "
        f"{them} when it starts, so back up the database before you start this version. "
        f"Added: {listed}."
    )


# ---- main --------------------------------------------------------------------


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fail when the Alembic head moved since the last release tag and the "
        "CHANGELOG section being released has no Upgrading entry naming it."
    )
    parser.add_argument("--since", metavar="TAG", help="the previous release tag (default: "
                        "the nearest v* tag reachable from HEAD, not one on HEAD)")
    parser.add_argument("--unreleased", action="store_true",
                        help="check [Unreleased] instead of the topmost dated section")
    parser.add_argument("--emit", action="store_true",
                        help="print a draft Upgrading line and exit; checks no CHANGELOG")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="the cabal checkout (default: cwd)")
    parser.add_argument("--changelog", type=Path, help="default: CHANGELOG.md at the repo root")
    args = parser.parse_args(argv)

    repo = repo_root(args.repo)
    tag = args.since or previous_tag(repo)
    old = tag_head(repo, tag)
    script = _script_directory(repo)
    new = current_head(script)
    if new is None and old is not None:
        raise CheckError(f"{tag} has head {old} but the working tree has no migrations")
    added = added_since(script, new, old) if new is not None and new != old else []

    if args.emit:
        print(draft(old, new, added))
        return 0

    moved = f"the Alembic head moved from {old or 'nothing'} at {tag} to {new}"
    if old == new:
        print(f"ok: the Alembic head is {new or 'empty'} at {tag} and now; no Upgrading entry needed")
        return 0

    changelog = args.changelog or repo / "CHANGELOG.md"
    try:
        text = changelog.read_text(encoding="utf-8")
    except OSError as exc:
        raise CheckError(f"cannot read {changelog}: {exc}") from exc
    heading, section = release_section(text, args.unreleased)
    entries = upgrading_entries(section)
    if any(names(e, new) for e in entries):
        print(f"ok: {moved}, and {heading!r} has an Upgrading entry naming {new}")
        return 0

    why = "has no ### Upgrading entries" if not entries else f"has no Upgrading entry naming {new}"
    print(f"FAIL: {moved}, but {heading!r} {why}.", file=sys.stderr)
    print("Added since the tag: " + ", ".join(r for r, _ in added), file=sys.stderr)
    print("A draft line (--emit):", file=sys.stderr)
    print(draft(old, new, added), file=sys.stderr)
    return 1


def main(argv: list[str] | None = None) -> int:
    try:
        return run(argv)
    except CheckError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
