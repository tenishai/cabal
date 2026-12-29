# Releasing cabal

A cabal release is a version bump in a pull request, a tag on the merge commit, the image
on ghcr, a GitHub release carrying the wheel, and the wheel on the tenish package index and
on pypi.org. The tag starts `.github/workflows/release.yml`, which builds and publishes the
image, creates the GitHub release, and publishes the sdist and wheel to pypi.org as
`tenish-cabal` by Trusted Publishing (its `pypi` job). The wheel on the GitHub release and on
the tenish index is still done by hand. This file records what 0.4.0 and
0.5.0rc1 actually did, plus the image workflow added after 0.5.0.

Release order across the suite: techne first, then liminal, then cabal. cabal's `mcp`,
`memory` and `full` extras depend on liminal and techne, so both must be released (and
published) before the cabal release that needs them.

## When to cut a release

Cut one when it has a reason to exist: name who will install it and how. Don't cut one
because a fix just merged; a fix on main waits for the next release with a reason. A release candidate (`X.Y.ZrcN`, as 0.5.0rc1 was) comes first when the code
should run somewhere real before the final tag.

Before you tag, make sure the release will not need a patch the same session has to cut.
Resolve the downstream version set against the index, with every extra, using the candidate
version:

```
echo 'tenish-cabal[<every extra in pyproject.toml>]==X.Y.Z' > release.in   # plus the downstream set's other pins
uv pip compile --index tenish=https://pypi.tenish.ai/simple release.in
```

It must resolve with no conflict. Then install the
result where it is going and run it. The index asks for a token during the limited release.

Then list the work waiting on this release: every issue, PR or brief held "until a cabal
release carrying X" (search open issues and PRs in tenishai/ergon and tenishai/agents for
the previous version, and ask the primus for held briefs). For each one, show it can be
built on the candidate the way its downstream calls it, not only that the version set
installs. cabal 0.6.0 shipped push subscriptions in the server while `cbl dispatch` had no
option to send one, and ergon only reaches cabal through `cbl`; ergon issue 57, which was
waiting on that release, couldn't be built, and 0.6.1 followed the same day. Put the list,
with what you ran for each, in the release PR body.

## The release PR

One pull request, titled `release: cabal X.Y.Z`, as #388 (0.4.0) and #415 (0.5.0rc1) were. It
carries:

- `version` in `pyproject.toml` (setuptools backend; `cabal.__version__` reads the installed
  metadata, so this is the only place the number lives). The rc is written `0.5.0rc1`.
- `CHANGELOG.md`: rename `## [Unreleased]` to `## [X.Y.Z] — YYYY-MM-DD` and put a fresh empty
  `## [Unreleased]` above it. Add an `### Upgrading` section: migrations (they apply at
  startup), config changes, and what an operator must run. When the release adds a
  migration, an Upgrading entry must name the new Alembic head; the release check below
  fails without one.
- `requirements-sources.txt`: the techne and liminal tags a non-dev install picks up. The
  0.4.0 PR moved them (techne v0.18.2 to v0.19.0, liminal v0.5.0 to v0.7.1) and said so in
  Upgrading. The Dockerfile pins liminal and techne wheels by version and sha256
  (`LIMINAL_VERSION`, `LIMINAL_WHEEL_SHA256`); 0.4.0 left them as they were and said that too.
- `k8s/cabal-core.yaml`: the `image:` tag moves to `vX.Y.Z`. `tests/test_release_image.py`
  fails until it equals the new `version`.
- Docs that name the version: the `STATE:` line in `ARCHITECTURE.md`, and any other file that
  names the previous one (grep for it).
- Architecture-card anchors. `ARCHITECTURE.md` and `docs/arch/liminal-boundary.md` anchor
  `pyproject.toml` by blob sha, so the bump makes them stale. Run
  `python3 scripts/check_arch_cards.py`, fix each anchor, and expect
  `all architecture cards fresh`.

Check `git log --oneline v<previous>..HEAD` against `[Unreleased]`
and add whatever is missing.

### The migration check

`scripts/check_release_migrations.py` (issue #259) compares the Alembic head at the
previous release tag with the head now. If the head moved, the section being released must
have an entry under `### Upgrading` that names the new head's revision id. Otherwise the
script exits 1. It reads the two heads by different means: the current head comes from
Alembic's own `ScriptDirectory` on the working tree, and the tag's head comes from parsing
the revision files out of `git show <tag>:src/cabal/migrations/versions/...` without
running them. That way, one parser bug can't give the same wrong answer twice. A revision
file either side can't read, or a released migration that has since gone missing, exits 2.
That is never a pass.

```
python scripts/check_release_migrations.py --unreleased --emit   # a draft Upgrading line
python scripts/check_release_migrations.py --unreleased          # before the rename
python scripts/check_release_migrations.py                       # after it: the topmost dated section
```

The previous tag is the nearest `v*` tag reachable from HEAD, skipping one on HEAD itself;
`--since vX.Y.Z` names another. The draft names every revision added since the tag; edit
its wording, but keep the head's id in it. A release with no migration says
`- **No database migrations.**`, as before, and the check passes it without reading the
CHANGELOG.

In CI, `.github/workflows/release-pr.yml` runs the check on a PR whose title starts
`release: cabal ` (with the trailing space), against the topmost dated section. That is the section the PR is releasing,
since it has already renamed `[Unreleased]`. On every other PR to main, the same job only
writes the draft line to its summary. The job is not one of the checks the ruleset
requires, so read it before you merge a release PR. A red `release-migrations` has one of
two causes, and the log says which. Exit 1 (`FAIL:`) means the head moved and the section
has no Upgrading entry naming it. Exit 2 (`error:`) means the check couldn't run: it
couldn't read a head or the tag, or couldn't find the section in the CHANGELOG. That
needs fixing either way. The draft step can exit 2 too, on any PR, when it can't read a
head or the tag.

Run the full suite before you open the PR. The PR needs the `ci` and `dco` checks, one
review, and a squash merge. `pyproject.toml` is code, so Prudence reviews it through the
code-owner rule, and the Fates review a release PR as they do any other (#415 took a round of
review fixes).
Prudence is the project's AI code reviewer, the code owner for everything but docs. The Fates
are its review pipeline: Constance checks that a claim agrees everywhere it appears, Temperance
checks the assertions a change adds, then Prudence reviews correctness and approves or asks for
changes.

## Tag the merge commit

A maintainer tags the squash commit of that PR on main, annotated:

```
git checkout main && git pull
git tag -a vX.Y.Z -m "cabal X.Y.Z"
git push origin vX.Y.Z
```

The rulesets allow only maintainers to create `v*` tags and forbid moving or deleting one. A
bad release is followed by a new version, never a retag. v0.4.0 points at the release commit
(`a5cf11d`). v0.5.0rc1 points at `09c5139`, two commits after the release commit `b969b05`;
do not repeat that, because the tag should name the commit whose `pyproject.toml` says the
version.

## Publish

The tag starts `release.yml`. It runs the whole of `test.yml` on the tagged commit and,
on a GitHub arm64 runner (`ubuntu-24.04-arm`), builds the arm64 image and runs it: it must
report `aarch64`, the version, and a working `cbl --help`. Nothing is pushed until both pass.
That runner is free only while the repository is public. Then it checks
the tag against `pyproject.toml`, builds the image (techne from its pinned tag), checks the
image reports the version and has no fixable high or critical vulnerability (apart from what `.grype.yaml` lists), and publishes it
to `ghcr.io/tenishai/cabal` under `vX.Y.Z` and the short sha, for amd64 and arm64, with an
SBOM and provenance. It then creates the GitHub release from the CHANGELOG section if none
exists, attaches the image SBOM and its checksum, and writes the image digest into the text.
Last, its `pypi-build` job builds the sdist and wheel at the tag and checks them with
`twine check --strict`, with no upload token, and its `pypi` job uploads those files to
pypi.org as `tenish-cabal` by Trusted Publishing, in the `pypi` environment, with no token
stored in the repository. The publishing job runs nothing of its own: the build fetches
unpinned packages from PyPI, so it is kept away from the upload token. That needs a
trusted publisher on pypi.org for `tenish-cabal` (owner `tenishai`, repository `cabal`,
workflow `release.yml`, environment `pypi`), set up once by a PyPI owner of the project;
without it the upload fails and the image and GitHub release stand. A re-run skips files PyPI already has.
A failed run is re-run from the tag with `gh workflow run release.yml --ref vX.Y.Z`. If
the image for that tag is already on ghcr, the re-run does not build or push it again (a
rebuild would get a new digest under the same tag). It checks the published image, scans it
(reporting, not failing, since nothing would be pushed), makes its SBOM, and finishes the
GitHub release with its digest. The existence check fails the run on any answer from ghcr but
"found" or "not found", so a registry error can't pass for a missing tag.

Before the tag, dry-run the workflow from main: `gh workflow run release.yml --ref main`. It
runs `test.yml` and the arm64 job, builds the image, checks the version inside it, scans it, makes the SBOM, and
runs the existence check against `v<version>` with the release's token, builds and checks
the sdist and wheel (the `pypi-build` job), and publishes nothing. The scan depends on that day's vulnerability feed, so do this the same
day as the tag; a failure found on the tag means a new version, since a tag is never moved.
A scan failure has two answers: move the package to a fixed version, or, when the vulnerable
code can't be reached in the image, add an entry to `.grype.yaml` that names the advisory, the
package and its exact version, with the reason and when to remove it (grype drops an ignored
match from its table, so that file is the only record).

The first time the workflow publishes, the package is private: an org owner sets
`ghcr.io/tenishai/cabal` to public in the package settings, or `k8s/` cannot pull it.

Then, by hand:

1. **The GitHub release.** Rename it `cabal X.Y.Z`, mark a candidate as a pre-release, and
   attach the wheel and its `SHA256SUMS` (v0.4.0 and v0.5.0rc1 have both). Keep the image
   line the workflow wrote.
2. **The wheel on `https://pypi.tenish.ai/simple`.** A maintainer builds the wheel from the tag twice, with
   `SOURCE_DATE_EPOCH` set to the tag commit's time and checks that the hashes match; publishes it with the
   index's publish script (maintainers only); checks the sha256 in the
   index metadata. The index is immutable, so a mistake is fixed by a new version, and an
   rc costs only an rc number.

Whether cabal 0.5.0rc1 is on the index is not recorded in this repo; check before you tell
anyone to install it.

## Moving the LiteLLM pin

litellm is pinned exactly in `pyproject.toml`, and the LiteLLM Proxy image by digest in
`docker-compose.yml` and `k8s/litellm.yaml`, all at one version (`tests/test_litellm_pin.py`).
LiteLLM shipped a credential stealer in 1.107.0 (2026-10-21), so a move is a supply-chain
review, in its own PR:

- Use a release from LiteLLM's post-incident workflow that has been out for a few days.
- Run `scripts/check-litellm-release.sh <v>` (it needs curl, jq and cosign), and put its output
  in the PR body. It fails unless all of these hold:
  - Every file PyPI lists for `<v>`, each wheel and the sdist, has a PyPI attestation whose
    publisher is `BerriAI/project-releaser`'s `release.yml`, and whose subject is that file's
    name and sha256. Each is fetched from
    `https://pypi.org/integrity/litellm/<v>/<file>/provenance` with `curl -fsS`, so a 404
    fails. Plain `curl -s` exits 0 on a 404, so don't check by hand with it.
  - The digest is read from the registry for `ghcr.io/berriai/litellm:v<v>`. Once
    `docker-compose.yml` and `k8s/litellm.yaml` name `v<v>`, both must pin that digest.
  - `cosign verify` passes on the digest itself (`ghcr.io/berriai/litellm@sha256:…`), not the
    tag, with certificate identity
    `https://github.com/BerriAI/project-releaser/.github/workflows/release.yml@refs/heads/main`
    and issuer `https://token.actions.githubusercontent.com`.
- Run it once before you edit anything, to get the digest it prints. Then move all three lines
  together, and run it again, so that it checks the pins.

## After

- `[Unreleased]` is already fresh from the PR.
- Version sets that pin exact component versions move in their own pull requests, after the
  wheel is on the index.
- Bump the Dockerfile's liminal and techne wheel pins only when the image needs a newer
  library, in their own PR, with the sha256 of the wheel on the index.

## Not yet

The wheel on the GitHub release and on the tenish index is built and published by hand;
only pypi.org gets it from the workflow. The image carries liminal at the tag the
Dockerfile's `LIMINAL_VERSION` names, checked out from tenishai/liminal like techne, so a
liminal release that cabal should ship needs a `LIMINAL_VERSION` bump here before the tag.
