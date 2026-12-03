"""scripts/check_release_migrations.py: an Alembic head change ships with an Upgrading line.

Issue #259. Each test builds a real git repository in a temp directory, with revision
files under src/cabal/migrations/versions/ and an annotated release tag, and runs the
script on it as CI does, by path, reading its exit status and output.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_release_migrations.py"
VERSIONS = Path("src/cabal/migrations/versions")

_spec = importlib.util.spec_from_file_location("check_release_migrations", SCRIPT)
crm = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = crm  # @dataclass looks its module up here
_spec.loader.exec_module(crm)

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


def _rev_source(rev: str, down: str | None, doc: str = "") -> str:
    return textwrap.dedent(f'''\
        """{doc or "rev " + rev}

        Revision ID: {rev}
        Revises: {down}
        """

        from __future__ import annotations

        revision: str = {rev!r}
        down_revision: str | None = {down!r}
        branch_labels = None
        depends_on = None


        def upgrade() -> None:
            pass


        def downgrade() -> None:
            pass
        ''')


class Repo:
    def __init__(self, path: Path):
        self.path = path
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.path), "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
            check=True, capture_output=True, text=True, env={**os.environ, **GIT_ENV},
        ).stdout

    def write(self, rel: str | Path, text: str) -> None:
        p = self.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def rev(self, rev: str, down: str | None, doc: str = "") -> None:
        self.write(VERSIONS / f"{rev}_m.py", _rev_source(rev, down, doc))

    def changelog(self, unreleased_upgrading: str = "", dated_upgrading: str = "") -> None:
        def block(body: str) -> str:
            return f"### Upgrading\n\n{body}\n\n" if body else ""

        self.write("CHANGELOG.md", (
            "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- A thing.\n\n"
            f"{block(unreleased_upgrading)}"
            "## [0.2.0] — 2026-11-29\n\n### Fixed\n\n- Something.\n\n"
            f"{block(dated_upgrading)}"
            "## [0.1.0] — 2026-11-01\n\n### Upgrading\n\n- **No database migrations.**\n"
        ))

    def commit(self, msg: str = "c") -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", msg)

    def tag(self, name: str) -> None:
        self.git("tag", "-a", name, "-m", name)


def run(repo: Repo, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--repo", str(repo.path), *args],
        capture_output=True, text=True, check=False,
    )


@pytest.fixture
def repo(tmp_path) -> Repo:
    """v0.1.0 has head aaa111; the working tree starts the same."""
    r = Repo(tmp_path / "cabal")
    r.rev("aaa111", None)
    r.changelog()
    r.commit("v0.1.0")
    r.tag("v0.1.0")
    return r


@pytest.fixture
def moved(repo) -> Repo:
    """bbb222 on top of v0.1.0's head, committed after the tag."""
    repo.rev("bbb222", "aaa111", "add widgets table")
    repo.commit("bbb222")
    return repo


# ---- the seven cases the brief names -----------------------------------------


def test_head_unchanged_passes(repo):
    repo.commit("no migration")
    out = run(repo)
    assert out.returncode == 0, out.stderr
    assert "aaa111 at v0.1.0 and now" in out.stdout


def test_head_moved_with_an_upgrading_line_naming_it_passes(moved):
    moved.changelog(dated_upgrading="- **Migration `bbb222` adds widgets.** Back up first.")
    out = run(moved)
    assert out.returncode == 0, out.stderr
    assert "naming bbb222" in out.stdout


def test_head_moved_with_no_upgrading_line_fails(moved):
    moved.changelog()
    out = run(moved)
    assert out.returncode == 1
    assert "moved from aaa111 at v0.1.0 to bbb222" in out.stderr
    assert "has no ### Upgrading entries" in out.stderr


def test_head_moved_with_a_line_naming_the_wrong_revision_fails(moved):
    moved.changelog(dated_upgrading="- **Migration `aaa111` applies at startup.**")
    out = run(moved)
    assert out.returncode == 1
    assert "has no Upgrading entry naming bbb222" in out.stderr


def test_emit_prints_a_draft_naming_the_revision(moved):
    out = run(moved, "--emit")
    assert out.returncode == 0, out.stderr
    assert "`bbb222` (add widgets table)" in out.stdout
    assert "from `aaa111` to `bbb222`" in out.stdout
    # The draft is a line the check accepts.
    moved.changelog(dated_upgrading=out.stdout.strip())
    assert run(moved).returncode == 0


def test_a_tag_with_no_migrations_directory_is_handled(tmp_path):
    r = Repo(tmp_path / "cabal")
    r.changelog()
    r.commit("v0.1.0, before migrations existed")
    r.tag("v0.1.0")
    r.rev("aaa111", None)
    r.commit("first migration")
    out = run(r)
    assert out.returncode == 1, out.stderr
    assert "moved from nothing at v0.1.0 to aaa111" in out.stderr
    assert "from an empty database to `aaa111`" in run(r, "--emit").stdout
    r.changelog(dated_upgrading="- Migration aaa111 creates the schema.")
    assert run(r).returncode == 0


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("revision = 'bbb222'\ndown_revision = (\n", "not valid Python"),
        ("down_revision = 'aaa111'\n", "no module-level `revision`"),
        ("revision = 'bbb222'\n", "no module-level `down_revision`"),
        ("revision = make_id()\ndown_revision = 'aaa111'\n", "`revision` is not a literal"),
        ("revision = {[]: 1}\ndown_revision = 'aaa111'\n", "`revision` is not a literal"),
        ("revision = " + "-" * 200000 + "1\ndown_revision = 'aaa111'\n", "not readable Python"),
        ("revision = 7\ndown_revision = 'aaa111'\n", "`revision` is not a non-empty string"),
        ("revision = 'bbb222'\ndown_revision = ('aaa111', 'zzz999')\n", "revises zzz999, which is not there"),
        ("revision = 'aaa111'\ndown_revision = None\n", "revision aaa111 is defined twice"),
        ("revision = 'bbb222'\nrevision = 'ccc333'\ndown_revision = 'aaa111'\n", "assigned more than once"),
    ],
    ids=["syntax", "no-revision", "no-down", "not-literal", "unhashable", "too-deep", "not-str", "dangling", "duplicate", "reassigned"],
)
def test_a_revision_file_the_tag_parser_cant_read_is_an_error_not_a_pass(repo, source, message):
    repo.write(VERSIONS / "bbb222_bad.py", source)
    repo.commit("bad revision")
    repo.tag("v0.2.0")
    # The working tree is back to a good state with the head unchanged, which would
    # pass if the bad file at the tag were skipped.
    (repo.path / VERSIONS / "bbb222_bad.py").unlink()
    out = run(repo, "--since", "v0.2.0")
    assert out.returncode == 2, (out.stdout, out.stderr)
    assert out.stderr.startswith("error: v0.2.0:src/cabal/migrations/versions/") or "which is not there" in out.stderr
    assert message in out.stderr
    assert run(repo, "--since", "v0.2.0", "--emit").returncode == 2


# ---- which section, and what counts as naming --------------------------------


def test_unreleased_checks_the_unreleased_section_only(moved):
    moved.changelog(dated_upgrading="- Migration `bbb222`.")
    assert run(moved).returncode == 0
    assert run(moved, "--unreleased").returncode == 1
    moved.changelog(unreleased_upgrading="- Migration `bbb222`.")
    assert run(moved, "--unreleased").returncode == 0
    assert run(moved).returncode == 1


def test_a_mention_outside_upgrading_does_not_count(moved):
    """[Unreleased] on main today names e8a2c5d71f40 under Added, not Upgrading."""
    moved.write("CHANGELOG.md", (
        "## [Unreleased]\n\n### Added\n\n- Migration `bbb222` adds widgets.\n\n"
        "### Upgrading\n\n- Something else.\n\n### Changed\n\n- bbb222 again.\n\n"
        "## [0.1.0] — 2026-11-01\n"
    ))
    out = run(moved, "--unreleased")
    assert out.returncode == 1
    assert "has no Upgrading entry naming bbb222" in out.stderr


def test_every_upgrading_heading_and_wrapped_lines_count(moved):
    moved.write("CHANGELOG.md", (
        "## [Unreleased]\n\n### Upgrading\n\n- One thing.\n\n### Security\n\n- x\n\n"
        "### Upgrading\n\n- **Back up first.** The schema moves\n  to `bbb222` at startup.\n\n"
        "## [0.1.0] — 2026-11-01\n"
    ))
    assert run(moved, "--unreleased").returncode == 0


@pytest.mark.parametrize("text", ["bbb2222", "xbbb222", "bbb222-x", "bbb22"])
def test_a_longer_or_shorter_id_is_not_a_name(moved, text):
    moved.changelog(dated_upgrading=f"- Migration {text}.")
    assert run(moved).returncode == 1


def test_a_changelog_without_the_section_is_an_error(moved):
    moved.write("CHANGELOG.md", "# Changelog\n\n## [Unreleased]\n\n- x\n")
    assert run(moved).returncode == 2
    moved.write("CHANGELOG.md", "# Changelog\n\n## [0.1.0] — 2026-11-01\n")
    assert run(moved, "--unreleased").returncode == 2


# ---- the previous tag, and the two readers disagreeing -----------------------


def test_the_default_tag_is_the_nearest_one_not_on_head(moved):
    moved.tag("v0.2.0")
    moved.changelog(dated_upgrading="- Migration `bbb222`.")
    moved.commit("tagged commit's changelog")
    # HEAD is past v0.2.0, so v0.2.0 is the previous release and nothing moved.
    assert "at v0.2.0 and now" in run(moved).stdout
    moved.tag("v0.3.0")
    # On a tagged HEAD, the tag on HEAD is skipped.
    assert "at v0.2.0 and now" in run(moved).stdout


def test_a_released_migration_missing_from_the_working_tree_is_an_error(moved):
    moved.tag("v0.2.0")
    (moved.path / VERSIONS / "bbb222_m.py").unlink()
    moved.rev("ccc333", "aaa111")
    moved.commit("rewrite history")
    out = run(moved)
    assert out.returncode == 2
    assert "bbb222 is not in the current history" in out.stderr


def test_two_heads_in_the_working_tree_is_an_error(moved):
    moved.rev("ccc333", "aaa111")
    out = run(moved)
    assert out.returncode == 2
    assert "more than one Alembic head" in out.stderr


def test_a_working_tree_alembic_cant_read_is_an_error(moved):
    moved.write(VERSIONS / "ddd444_bad.py", "revision = (\n")
    assert run(moved).returncode == 2


def test_the_tag_parser_reads_this_repos_revisions_as_alembic_does():
    """Both readers, on cabal's own versions/ directory, find the same graph."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(str(ROOT / "src" / "cabal" / "migrations"))
    parsed = {}
    for path in sorted((ROOT / VERSIONS).glob("*.py")):
        r = crm.parse_revision_file(path.read_text(), str(path))
        parsed[r.revision] = r
    assert set(parsed) == {s.revision for s in script.walk_revisions()}
    for s in script.walk_revisions():
        assert set(parsed[s.revision].down) == set(s._normalized_down_revisions)
    assert crm.heads_of(parsed) == set(script.get_heads())


def test_the_tag_reader_skips_what_alembic_skips(repo):
    """__init__.py, editor lock files, non-.py files and subdirectories of versions/
    are not revisions to Alembic (no recursive_version_locations), so not to the tag
    reader either."""
    repo.write(VERSIONS / "__init__.py", "")
    repo.write(VERSIONS / "README.md", "notes")
    # A directory whose name looks like a revision file: only the blob check skips it.
    repo.write(VERSIONS / "archive.py" / "zzz_m.py", "not a revision")
    repo.commit("extras")
    repo.tag("v0.2.0")
    repo.commit()
    out = run(repo)
    assert out.returncode == 0, out.stderr
    assert "aaa111 at v0.2.0 and now" in out.stdout


def test_an_unknown_tag_is_an_error(repo):
    out = run(repo, "--since", "v9.9.9")
    assert out.returncode == 2
    assert "v9.9.9 is not a commit or tag" in out.stderr
