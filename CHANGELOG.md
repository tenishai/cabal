# Changelog

All notable changes to cabal are documented here. Format loosely follows
[Keep a Changelog](https://keepachangelog.com/); the project uses semantic versioning.
Pull requests and issues are in tenishai/cabal.

## [Unreleased]

### Upgrading

- **litellm moves from 1.104.2 to 1.108.33, in the Python pin and in the LiteLLM Proxy image** (issue 481). Reinstall
  to pick it up. **If you run the proxy, update it now**: LiteLLM's advisories of 2026-12-18 say versions before
  1.108.21 let someone without a key become the proxy's admin (GHSA-pr9m-xfj5-j534), and versions before 1.108.33 let
  anyone with a key read the proxy's secrets (GHSA-6g5v-v6mm-qqfv). The image is pinned by digest, and
  `scripts/check-litellm-release.sh` checks that a release's files and image come from LiteLLM's own release workflow.

### Added

- **Tables for a plan that outlives one run** (issue 581, first part): `work_plans`, `work_issues`,
  `work_issue_links` and `work_events`, with the rules for proposing, approving, claiming, releasing and
  closing in `core/work.py`.
- **`cbl work` and `/work`: propose, approve and follow a plan** (issue 581): an operator can do everything; a token
  with the new `work-propose` scope can propose and read. See `docs/work-plans.md`.
- **Sending a task can claim a plan's issue** (issue 581): an operator sets `cabal_work_issue` in the dispatch's
  metadata. The claim and the task are saved together, so two dispatches can't both get the issue, and a refused claim
  sends nothing. The issue is let go when the task settles.
- **A merged pull request finishes its issue, and you are told once what waits for you** (issue 581): cabal asks GitHub
  about each issue's pull request every minute. `cbl work show` says who acts next on each issue. A new `[work]` section
  has `poll_seconds` and `notify_command`.
- **Database migration: the schema moves from `a5c09e7d3f12` to `f3a8d1c6b742`, in two steps.** cabal applies them when it
  starts, so back up the database first. They add those four tables, the triggers that keep `work_events` append-only, and
  an empty column, `conversations.work_issue_id` (issue 581); no existing value changes.
- **`[review] prepass_findings = "collect"` runs every seat even when a pre-pass seat finds something wrong**
  (issue 577), so an author gets every finding in one run. The run ends `changes` if a finding is about
  behaviour, whatever the reviewer ruled; wording findings are named in its reason and don't block. A seat
  says which is which in its counts line, `2 wrong (1 behaviour, 1 wording)`, and without that every wrong
  item blocks. The default, `"stop"`, still ends the run at the first one. See `docs/review-rounds.md`.

### Changed

- **A run stopped by a pre-pass seat's findings no longer uses up a round** of `[review.rounds] max` or a
  repo's `max_rounds` (issue 577). This applies with either setting, so nothing caps repeated pre-pass stops.

### Fixed

- **Tasks waiting for a down or busy agent no longer stop other agents' tasks from starting** (issue 583). The
  Scheduler looked only at the 200 earliest due tasks, so 200 that couldn't start hid every later one.

## [0.9.0] — 2026-12-24

### Added

- `cbl persona reach <name>` prints what a persona can reach by delegating: every persona its
  `may_delegate_to` edges lead to, with the path and their handlers. A persona that takes the
  work runs under its own policy, so a persona's reach includes all of theirs. Startup logs
  `guardrails.delegation_edges_off` when edges are off and there is more than one persona,
  since a persona with a dispatch route can then reach every handler any persona holds
  (issue 155).

### Changed

- **The README is short, and its detail moved to `docs/reference.md`.** The text moved word for word;
  "How this was built" is in `CONTRIBUTING.md`. A link to a README section needs repointing.
- **`cbl guide welcome` tells an agent how to install cabal from PyPI**, step by step. It used to say the
  install came from private git repositories.
- `docs/reference.md` describes `{prepass_dir}` and `left_out` (issue 563).
- **A `final` run runs every seat** (issue 566). `cbl review start --final` used to skip the pre-pass seats, a repo's `concordance_seat` included; it now runs the seats any other run gets.
- **The built-in seats are `constance, temperance, prudence`** (issue 563), in `[review] seats_default`, `create_run` and `seat_kinds` (`constance = "prepass"`). They were `temperance, prudence`, defined twice. A set that names no seats and has no Constance agent now fails its first step on the missing seat; name its seats in `seats_default`.
- **`POST /reviews` and `cbl review start` use the repo's `seats` when none are named** (issue 566), then
  `seats_default`. The repo's own were skipped before.
- **A review seat gets every passing pre-pass report** (issue 563): `prepare_command` may use `{prepass_dir}`, a directory with one `<n>-<seat>.md` per passing pre-pass seat. `{prepass}` still holds the last one, so which report a reader of `{prepass}` gets still depends on seat order.
- A run's JSON (`POST`/`GET /reviews`) carries `left_out`, the seats the repo runs by default that the run doesn't have, read from the current config; `cbl review start`, `show` and `list` print it (issue 563).

### Fixed

- **A review of a PR opened by the seat's own login ends properly.** GitHub won't let a login approve a pull
  request it opened, so a `github_review` seat whose `review_logins` account also opens the PRs, as one person
  working alone does, leaves her verdict as a COMMENTED review. cabal saw no review, ran her again and failed the
  run with "no review by" while her review sat on the PR. Now, on a PR its own login opened, her COMMENTED review at
  the run's sha with exactly one ruling is her outcome: LGTM passes and Needs Minor or Major Changes ends the run as
  `changes`. It is recorded as `reply_verdict` with `own_pr`, as a `reply_review` seat's is, so the merge gate never
  counts it as an approval. The timeout and retry paths read it too, so she isn't run twice. A comment with no
  ruling, or one on someone else's PR, still fails as before. On such a PR the run's `round` stays 1, so a
  `[[review.on]]` rule on `round` or `round_lt` matches it as round 1; the round cap counts runs and still holds.
- **A seat that was never reached no longer uses up a review's attempts** (issue 569). After a restart cabal starts
  before its agents listen, so a seat's dispatch could be refused before it left cabal, and a stop could kill a
  `prepare_command` mid-run. Each counted as one of the seat's two attempts, so a review could fail without a reviewer
  seeing it. Now a dispatch that never connected, a seat's task a restart cut off before it was sent, and a
  `prepare_command` ended by SIGTERM, SIGINT or SIGHUP (directly or through a shell) or while cabal stops, put the seat
  back to pending without counting. It is tried again 10 seconds later, and the run fails once `step_timeout_s` has
  passed since cabal first saw the seat not reached, so an agent that never comes up still ends the run; a restart
  starts that clock again. A seat whose task failed has the error in the run's reason, not just "task failed".
- `cbl review stop` and `cbl review resume` say so when there is no `identity.toml`, instead of printing a traceback.
- `concordance_seat` must be one of the repo's seats; cabal refuses to start otherwise, instead of every PR at round 3 or later ending `unmerged` (issue 562).
- The merge gate's closing check skips HTML comments and reads a markdown link after the keyword (issue 564). A failed read in the merge checks is named for what failed: the closing issues or the earlier review runs.
- A final run's brief no longer calls it the final round (issue 561).
- **A PR's rounds are its own** (issue 570). Review runs were matched by `repo#pr`, so after a repository was deleted and made again, a new PR inherited the old PR's runs under the same number. The round cap refused its first review ("round 12, past the cap of 6"), and seat narrowing, the concordance check, a `reply_review` seat's round notes and `POST /reviews/retry` read the old PR's runs. Each run now records when GitHub says its PR was opened (`pr_opened_at`, in the run's JSON too), and only runs of that PR count. The label watcher takes it from the open-PR list; `POST /reviews` and `POST /reviews/retry` read it from GitHub, and if that read fails it counts every run under the number, as before, and logs `review.opened_at_unreadable`. Runs from before this version have none and count when they were made after the PR was opened.

### Upgrading

- **With `[review]` on, check your seats before you restart.** `seats_default` now starts with `constance`. If you
  don't set it and have no Constance agent, a review of any repo without its own `seats` fails at its first step:
  add `seats_default = ["temperance", "prudence"]` to keep what you had, or add her.
- **`cbl review start` without `--seats` now runs a repo's own `seats`**, as the label already did. It used to run
  `seats_default` whatever the repo said. The same goes for `POST /reviews`.
- **A `concordance_seat` that isn't one of the repo's seats now stops cabal from starting.** The error names the
  repo and its seats.
- **`cbl review start --final` runs the pre-pass seats too**, unless `[review.rounds]` skips them, so it takes longer
  and a pre-pass finding can stop it. Pass `--seats prudence` for the old behaviour.
- **To give Prudence every pre-pass report**, add `"--prepass-dir", "{prepass_dir}"` to `prepare_command`. That needs
  `fates-dispatch.sh` from tenishai/agents v0.1.5; an older one refuses the flag.
- **A `guardrails.delegation_edges_off` warning at startup is new, and nothing has changed behind it.** It appears
  when more than one persona is declared and `delegation_edges` is off.
- **Database migration: the schema moves from `d4a8f1c6b2e9` to `a5c09e7d3f12`.** cabal applies it when it starts, so back up the database first. It adds a nullable `review_runs.pr_opened_at` column (issue 570); no existing value changes.

## [0.8.0] — 2026-12-23

### Added

- **Merge gate: closing keywords and concordance** (issue 556, docs/review-merge-checks.md). Before merging, the gate refuses a closing keyword that binds no issue and a bound issue that is already closed (`check_closing`, on by default for a repo with `merge = true`; one GraphQL query per merge). With `concordance_seat`, a PR at round 3 or later merges only if that seat passed at round 2 or later, and seat narrowing never skips it. Only a passing step counts.
- **Review rounds: `[review.rounds]`** (issue 555, docs/review-rounds.md). `max` caps the rounds a PR gets (a per-repo `max_rounds` overrides it): `create_run` refuses a new head past the cap unless the trigger is `final` (`cbl review start --final`, review seats only) or `base_update`. The route answers 409, and the label watcher removes the label with a comment. When a run is claimed, the engine skips the pre-pass seats after a pre-pass seat stopped the last run on its findings, if every file changed since matches `prose_paths`, and skips `after_verdict_skip` seats after a verdict. Neither skips a repo's `concordance_seat` (issue 556). A review seat is never skipped. Off by default.
- **Review rules: `[[review.on]]`** (issue 456, docs/review-rules.md). When a review run ends, the first row whose `when` (`state`, `round`, `round_lt`, `repo`) matches dispatches its `template` (filled from the run: repo, pr, pr_url, sha, round, state, run_id) to `group:<name>` or a persona, queued through the Scheduler, with `key = "pr"` setting `cabal_concurrency_key` to `<repo>#<pr>`. No matching row leaves `notify_command` as it was. A rule never merges, and an unknown key or placeholder is an error. Each run records what its rule did in `review_runs.rule_state`, before the dispatch, so a rule fires at most once; the tick re-fires rules for runs with none dispatched: a run with no record if it ended within `[review] rules_window_s`, a run with any record (held, or after a failed or interrupted attempt) however long ago, and after `rules_max_attempts` failures `notify_command` gets `event: "rule_failed"`. Stop flags (`[review] stop_file`, `stop_dir`; `cbl review stop` and `resume`) hold every rule; automation can't clear a manual one. Not in this version: conditions on findings (issue 548), `then = "merge"`, a fresh worker or stronger model on later rounds, carrying a review across a rebase, events other than `run.ended`.

### Upgrading

- **Database migration: the schema moves from `c7f2a9e4b318` to `d4a8f1c6b2e9`.** cabal applies it when it starts, so back up the database first. It adds a nullable `review_runs.rule_state` JSON column (#456); no existing value changes.
- **New `[review]` keys, all optional:** `on` (the rules, none by default), `rules_window_s` (3600), `rules_max_attempts` (3), `stop_file`, `stop_dir`, and the `[review.rounds]` table (`max`, `prose_paths`, `after_verdict_skip`; off by default).
- **New `[review.repos."o/r"]` keys:** `max_rounds`, `concordance_seat` (both off by default) and `check_closing`.
- **`check_closing` is on by default.** Every repo with `merge = true` now has its closing lines checked before a merge, with one GraphQL call per merge on the same token. A PR whose body has a closing keyword GitHub didn't bind, or that closes an issue already closed, now ends `unmerged` instead of merging. Set `check_closing = false` for the old behaviour.
- **`cbl review start --final`** needs this cabal's server: an older server refuses the `final` trigger.

### Fixed

- A pre-pass reply that writes its counts as a sentence ("0 are wrong") is read, instead of being retried as "no verdict" (#554).
- Cancelling a recovery call or closing its stream early no longer blocks later LLM calls. Results from calls made before the circuit opened no longer affect recovery (#547).

## [0.7.1] — 2026-12-12

### Added

- **`GET /admin/tasks/{id}/tree?all=true` lists every task in the tree** (ergon issue 109). The answer adds `descendants`: every task under the root at any depth and in any state, completed, failed and canceled ones included, each with `task_id`, `agent`, `state`, `parent_task_id` (its direct parent) and `updated_at`. `cbl tasks --tree <id> --all` prints them. Without the flag the answer and the output are unchanged. Operator-only, like the route.

### Changed

- **A booked task whose agent is down now waits instead of failing** (issue #531). Before it starts a due `scheduled` row (a `cabal_not_before` booking, an answered task, a wait's follow-up, a queued serial or keyed task), the Scheduler sends the agent's remote endpoint one GET. Any HTTP answer counts as up; a failure to connect counts as down, and the row stays `scheduled` until a later tick finds the agent up. A group task starts on a member that answers. Once a row is more than `[cabal] schedule_agent_wait_seconds` past its start time and its agent is still down, it fails with a reason naming the agent and the wait. A down agent's row keeps its place for its concurrency key. `GET /admin/tasks/scheduled` (`agents_down`) and `cbl tasks --scheduled` show a task waiting on a down agent and when that agent was first found down. In-process (`local://`) agents aren't probed. An agent that stops between the probe and the dispatch still fails the task, as before.

### Upgrading

- **No database migrations.** The Alembic head stays `c7f2a9e4b318`.
- **`[cabal] schedule_agent_wait_seconds` (default 604800, 7 days; 0 means no limit) and `[cabal] schedule_probe_timeout_seconds` (default 2.0) are new keys** (#531). The first is how long past its start time a scheduled task waits for a down agent before it fails; the second is the timeout of the Scheduler's reachability GET. A booked task whose agent is down at its start time used to fail at once; it now waits up to the first.
- No dependency changes: techne 0.20.0 and liminal 0.12.0, as in 0.7.0.

## [0.7.0] — 2026-12-12

### Added

- A run is one task tree (issue #533). An operator-scope token may send `cabal_parent_task` to put a dispatch under any task cabal has recorded, and `cabal_root_budget` (a positive int) to give a root a token budget for its whole tree, on every dispatch door (POST /a2a/tasks, JSON-RPC message/send and message/stream, A2A v1.0 SendMessage). A parent cabal has no row for, or a bad budget, is refused, not dropped. From any other caller both keys are still dropped (#401).
- A push notice task is recorded under the parent of the task it reports on (#533), so a run's later wakes stay in its tree.
- The meter finds a task's root from the persisted `conversations.parent_task_id` chain, and refuses a call once the spend charged to a root reaches its `root_budget`, with or without `task_budget`, after the root task has ended and across a restart (#533). The config's `task_budget` and `root_budget` are unchanged.
- A task whose model calls the meter refused ends `failed` with `cabal_reason_code` 702 (CODE_BUDGET_EXHAUSTED), whatever the agent reported, as an in-process leg does (issue #444).
- `meter_spend.unmeasured_calls` counts successful metered calls whose response carried no usage the meter could read, and `[meter] unmeasured_charge` (default 4096 tokens) is charged for each against a task or root budget, so such calls are no longer free (issue #474). A non-2xx answer, a stream that ends in an `error` event, and `count_tokens` are not counted.
- `GET /admin/tasks/{id}/tree` and `cbl tasks --tree <id>` (operator only) show a task's root, its `root_budget`, the metered spend charged to it and its open descendants (#533).
- A dispatch concurrency key (issue #535). An operator-scope token may send `metadata.cabal_concurrency_key` (a string of at most 200 characters, such as `techne-next#241`) on any dispatch door; from any other caller it is dropped. At most one task with a given key is live: while another task with the key is `submitted`, `working` or `input-required`, a v1 SendMessage with returnImmediately (`cbl dispatch --detach`) is stored `scheduled` and the Scheduler starts it once the key is free, in the order the tasks were first submitted. A blocking or streaming dispatch is refused instead: 409 on POST /a2a/tasks, -32005 (`ERROR_CONCURRENCY_KEY_HELD`) on JSON-RPC message/send and message/stream, UnsupportedOperation on v1. A task asking a question (`input-required`) keeps its key until it is answered or cancelled, and once answered it starts before any task that queued behind it, including a new dispatch that arrives while its agent is busy (a due `scheduled` row with the key holds it against a new dispatch; one booked for later doesn't); completing, failing or cancelling releases it and wakes the Scheduler. A 705 continuation keeps the key. `GET /admin/tasks/scheduled` and `cbl tasks --scheduled` show each waiting task's key. Tasks without a key behave as before.

### Fixed

- **A concurrency key freed while the Scheduler is checking keys wakes it** (#535 follow-up). A holder that ended while a tick was reading which keys are held didn't ask for another tick, so the task queued behind it waited for the next poll (`schedule_poll_seconds`, 15 s by default). It now starts at once. The race showed as an intermittent failure of `test_a_holder_that_fails_or_is_canceled_releases_the_key[canceled]`.
- **A remote dispatch that fails after the request may have reached the agent tells the agent to stop** (#532). On a transport error other than one raised before the request left cabal (a read timeout at `CABAL_DISPATCH_TIMEOUT_S`, a dropped connection), cabal sends the agent the cancel the abort path uses (#508) before the task fails, and the error names the cancel's outcome. Before, the task failed and the agent's run went on. A refused connection or connect timeout sends no cancel; an HTTP error status from the agent is unchanged.

### Upgrading

- **Database migration: the schema moves from `b4d7e2a9c615` to `c7f2a9e4b318`.** cabal applies it when it starts, so back up the database first. `a5c3e9d17b42` adds a nullable `conversations.root_budget` column (#533) and a `meter_spend.unmeasured_calls` column defaulting to 0 (#474). `c7f2a9e4b318` adds a nullable, indexed `conversations.concurrency_key` column (#535). Neither changes an existing value.
- **`[meter] unmeasured_charge` is a new key, default 4096** (#474). It only matters with `task_budget` set or a root carrying `cabal_root_budget`; a measure-only meter charges nothing.
- No dependency changes: `requirements-sources.txt` and the Dockerfile still pin techne 0.20.0 and liminal 0.12.0.

## [0.6.1] — 2026-12-03

### Added

- `cbl dispatch --detach --notify <agent>|command:<name>` subscribes one push notification in the SendMessage that creates the task, so a fast task cannot settle before the subscription exists (tenishai/ergon#57). A second subscriber goes through `CreateTaskPushNotificationConfig`.
- Groundwork for running cabal on Postgres (issue #523, the first of seven PRs). The code that assumed SQLite now takes the backend from `CABAL_DB_URL`, and a `postgres` extra (`asyncpg`, `psycopg[binary]`) supplies the drivers. Postgres is not supported yet: the rest of issue #523 is still to come, so don't point a real install at it. SQLite stays the default and behaves as before.
- A release tag publishes the sdist and wheel to pypi.org as `tenish-cabal` by Trusted Publishing, from `release.yml` (PR #525). It needs a trusted publisher on pypi.org for this repository, `release.yml` and the `pypi` environment (RELEASING.md).

### Security

- The release workflow builds the PyPI package in a `pypi-build` job with no upload token and publishes it from a `pypi` job that only downloads those files. Before, `uv build` and `twine` (unpinned packages from PyPI) ran in the job holding `id-token: write`, where they could have minted the `tenish-cabal` upload token. No release had published through that job yet.

### Upgrading

- **No database migrations.** Migrations `167ac846783f` and `e8a2c5d71f40` gained Postgres arguments for their partial indexes; SQLite ignores them, so an existing database is not touched and the Alembic head doesn't move.
- No config changes. `--notify` is a `cbl` option: the push subscriptions it sends are a 0.6.0 server feature, so a 0.6.1 `cbl` works against a 0.6.0 daemon.

## [0.6.0] — 2026-12-03

### Upgrading

- **Database migrations: the schema moves from `c6e1f4a8b2d9` to `b4d7e2a9c615`.** cabal applies them when it starts, so back up the database before you start this version. `e8a2c5d71f40` adds the `task_subscriptions` table and a nullable, indexed `conversations.parent_task_id` column (push notifications, #482). `b4d7e2a9c615` adds the `task_waits` table (task waits, #483). Both only add a table, a column and indexes, and change no existing row.
- **`[notify.commands]` is a new `identity.toml` table** (#482). It maps a name to an argv, and a push subscription names one as `cabal:command/<name>`; a subscription can never pass an argv of its own. Each element may use `{task_id}`, `{state}` and `{subscriber}`. A notice counts as delivered only when the command exits 0, and one that doesn't is run again after the next restart, so a command should be safe to run twice. Without the table, a subscription naming a command is refused (-32602) and nothing else changes.
- **A review `notify_command` now also runs when the watch loop ignores a label** (#505): a `ready-for-review` label on a head whose run already ended other than `failed`. Its JSON on stdin then carries `event: "label_ignored"` and a `note`; an ordinary notice has no `event` key. A script that writes a line from `state` alone will write a second line for the same run, so check `event` first.
- **`[review].prepare_command` without `cleanup_command` now logs `identity.review_cleanup_unset`** (#476), at startup and on every reload. `prepare_command` makes a new workspace for every step and only `cleanup_command` removes it, so that config leaves a checkout behind per step. Set `cleanup_command`, or expect the warning. A cleanup that fails is now also recorded on the step's outcome (`cleanup: {ok: false, ...}`).
- **Dispatch with operator or colleague scope needs a token aimed at `cabal-core`** (#472, PR #493). A colleague-scoped token minted for another audience, such as `cbl token mint-service --scope colleague --aud liminal`, now gets 403 (`check="audience"`) at every dispatch door. A task scheduled on such a token before the upgrade is refused when it starts, since the start re-checks the stored claims. Tokens from bootstrap and `/auth/renew` already carry `cabal-core`. liminal's `cabal` tool is unaffected: it sends each persona the dispatch token stored for that persona, which is aimed at the persona and passes as before.
- **With `[guardrails] delegation_edges` on, the operator exemption needs the new `cabal_operator` claim** (#164, PR #494). It used to exempt any caller whose `sub` started with `operator:`. A dispatch token minted by an older cabal, or by a federated peer that has not upgraded, has no such claim, so an operator dispatch carried on one is refused until it is re-minted here. Dispatch tokens live five minutes. The review engine's dispatches (as `cabal:reviews`), which the guard used to refuse, now pass it. With edges off (the default) nothing changes.
- **`GET /admin/secrets` takes a gateway-audience token only with `secrets-fetch` scope** (#453, PR #495). A liminal whose `LIMINAL_CABAL_TOKEN` was minted as liminal documents it (`cbl token mint-service --scope secrets-fetch`) is unaffected, whatever its version, and so is an operator token aimed at `cabal-core`. A gateway-audience token holding `operator` scope instead, which only `mint-service` before 0.5.0rc1 (#403) could mint, for up to 365 days, now gets 403. liminal gives its tools empty credentials on a failed fetch rather than an error, so the symptom is tools that lose their credentials; mint a `secrets-fetch` token for liminal before you upgrade. The new `cbl token liminal-operator` (#453) needs no liminal change: liminal from 0.3.0 reads operator from the token's `cabal_scope` when it trusts one cabal. A sovereign liminal ignores the token's scope and goes by its own grant, so there the token adds nothing.
- **The legacy JSON-RPC `tasks/get` reads a task only on the path of the agent it ran on** (#519, PR #520). A caller reading its own task through `POST /agents/{name}` must name that agent in the path, with a token that may read there: one aimed at that agent's dispatch audience, or an operator or colleague token aimed at `cabal-core`. On another agent's path the task now answers "not found", and a token that may not read on the path gets UNAUTHORIZED. A2A v1.0 `GetTask` has worked this way since 0.5.1.
- **CancelTask and a review abort reach a task on a remote agent only if the agent serves a cancel route** (#508, PR #521): `POST <endpoint>/a2a/tasks/<id>/cancel`. daedalus has one from 0.11.0 (this release's downstream set pins daedalus 0.11.1); a cabal peer has none. An agent without one is no worse off than before: cabal logs `dispatch.remote_cancel_unconfirmed`, the task runs on, and the review engine marks the abort `took: false`. CancelTask on such a task now returns it as it stands, after waiting up to 8 s, where it used to refuse with "the task runs outside this process".
- **`[cabal] serial_agents` is new, opt-in and empty by default** (#507, PR #518), so nothing changes unless you set it. An agent listed there takes one task at a time: a detached SendMessage to a busy one is stored as `scheduled` and started when it is free, and a blocking one is refused (-32004 on A2A v1.0, 409 on `POST /a2a/tasks`).
- **The image pins are unchanged**: techne 0.20.0 and liminal 0.12.0, in the Dockerfile and in `requirements-sources.txt`. Neither has a newer release.
- **`k8s/` names `ghcr.io/tenishai/cabal:v0.6.0`.**

### Added

- **An agent can be marked to run one task at a time** (#507). A named dispatch to an agent that was already running a task started a second one at once, which for a coder with one fixed worktree means two runs on one branch. Agents listed in `[cabal] serial_agents` (empty by default) now take one task at a time. A detached A2A v1 SendMessage (`cbl dispatch --detach`) to one is stored as `scheduled` and started by the Scheduler once the agent has nothing running; the Scheduler is woken when one is queued and when one of their tasks ends. A blocking SendMessage to a busy one is refused with UnsupportedOperationError (-32004), and POST /a2a/tasks (a blocking `cbl dispatch`) with 409; both name the running task. The legacy JSON-RPC route, streaming, `resume_local`, the review engine and the Notifier don't check the list. A task paused in `input-required` or waiting (reason 705) isn't running, so another may start meanwhile.
- **A waiting agent can wake on other tasks' outcomes** (#483). A reason 705 reply's `cabal_waiting` may carry `on_tasks = {ids, event, mode}`: `event` is `completed`, `failed` (failed, canceled or rejected) or `settled` (the default), and `mode` is `all` (the default) or `any`. `until` is required with it, as a ceiling: a wait without one is refused, and so is a malformed `on_tasks`, or a wait on a task that GetTask on the agent's own path, with its own `agent:<name>` token, wouldn't show it (the waiting task itself included), or a wait whose waiting task had already ended. An awaited task that has already settled is accepted, and the wait fires as soon as it is booked. The visibility check is the GetTask rule itself, shared with the route: the task must be on the agent's persona, or a group task of a group it is in, and the agent must have sent it. A refused wait leaves the task `input-required`, with the reason in `cabal_reason_message`. The waiting task ends, its follow-up is scheduled at `until`, and the wait is written to a new `task_waits` table, all in one transaction. Each wait is looked at again whenever a task settles and at startup. When its tasks' outcomes are in (or can no longer be), it fires once, by a conditional update, and the follow-up starts at once. At the ceiling it fires whatever those tasks' state. The follow-up is a new task in the same context from the same caller. It says why it woke and where each awaited task stands, and it counts against `cabal.max_wait_continuations`. A push notice for an awaited task's settle is not sent to a subscriber the follow-up already tells, once the wait has fired on that settle or with it in view. While the wait is still pending, the notice goes as usual, so an awaited task that pauses `input-required` under `event = completed` is told to its dispatcher at once, not at the ceiling. Migration `b4d7e2a9c615` adds the table.
- **Push notifications: a dispatcher can be told when its task settles, without polling `GetTask`** (#482). A v1.0 `SendMessage` may carry `configuration.taskPushNotificationConfig`, and `CreateTaskPushNotificationConfig` subscribes to a task that has not settled yet; Create on a settled task gets UnsupportedOperationError (-32004). Get, List and Delete are implemented, and the agent card says `pushNotifications: true`. Subscriptions are stored in a new `task_subscriptions` table, written in the same transaction as the task's row, so they survive a restart, and a startup sweep delivers what a restart cut off. A task counts as settled when it reaches an end state or `input-required` and every task under it has ended. The target is a cabal agent (`cabal:agent/<name>`), which gets a new task in its context once it has nothing running, or a command the operator names under `[notify.commands]` in `identity.toml` (`cabal:command/<name>`), run with `{task_id}`, `{state}` and `{subscriber}` filled in. An outside webhook is refused (-32003). To find a task's children, `conversations` gains a nullable, indexed `parent_task_id` column, which the v1 route fills for a dispatch sent from inside a running task. Migration `e8a2c5d71f40` adds the table and the column.
- **The merge gate can update an approved branch that is behind its base** (#499). Before, when the base had changed a file the PR changes, the gate ended an approved run `unmerged`. With `update_branch = true` under `[review.repos."owner/name"]` (off by default; it needs `merge`), it instead asks GitHub once to merge the base into the PR branch, pinned to the approved head. It then checks that the PR's own diff is unchanged at the new head, waits for CI there, and merges that head, pinned to it. If the diff changed, it queues an ordinary review of the new head. A conflict, red CI, a moved head, or a base that moves again ends the run with a comment on the PR. See `docs/review-base-update.md`.
- **A way to reach liminal's operator-only tools** (#453). `documents.refresh`, `code.refresh` and `patterns.record` need a token holding `operator` and `dispatch` scope aimed at liminal, and no cabal route minted one. `POST /auth/liminal-operator-token` (and `cbl token liminal-operator`) exchanges the operator's own token for a fifteen-minute gateway token of that shape; it can't be renewed, and `mint-service` still refuses operator scope (#403). It is aimed at the configured gateway audience (`[liminal] jwt_aud`).
- **A release check that a migration ships with an Upgrading entry** (#259). `scripts/check_release_migrations.py` compares the Alembic head at the previous release tag with the head now. It fails when the head moved and the section being released (the topmost dated one, or `[Unreleased]` with `--unreleased`) has no `### Upgrading` entry naming the new head. `--emit` prints a draft entry. The tag's head is parsed from `git show` and the current one is read by Alembic, so one parser bug can't pass a release twice; anything either can't read is an error (exit 2), not a pass. CI runs it on PRs titled `release: cabal ...` (`.github/workflows/release-pr.yml`), and RELEASING.md describes it.
- **A review seat kind for a reviewer that writes her review and doesn't post it** (#514, #516). A `github_review` seat's outcome is the review `review_logins[seat]` posted at the run's sha, so with posting off the seat failed, was retried (a second full review) and failed the run. A `reply_review` seat (`seat_kinds`) reads the ruling from the seat's reply instead, in the forms `## Verdict: LGTM`, `**Verdict: LGTM**`, `**Verdict:** LGTM`, or a `## Verdict` heading whose section holds `**LGTM**`. LGTM passes the seat, Needs Minor Changes or Needs Major Changes ends the run as `changes`, and no ruling, or two different ones, is a failure retried once. The outcome is stored as `reply_verdict`, not `verdict`, so the merge gate, which merges only on `verdict == "APPROVED"`, never merges on an unposted LGTM. Its round notes come from the seat's rulings on the PR's earlier heads, since there is no posted review to count. The default `seat_kinds` are unchanged.

### Fixed

- **CancelTask, and an abort, reach a task sent to a remote agent** (#508). CancelTask used to refuse a task dispatched over HTTP ("the task runs outside this process; cancel it there"), and the remote POST was not under the abort graph, so a cancel, or a review run letting go of a seat, left the agent running it. The POST now runs under the abort guard. When an abort fires, cabal stops waiting, POSTs `<endpoint>/a2a/tasks/<id>/cancel` with a token minted then for the same caller (the hop token lasts five minutes), and, once the agent answers that the task is `canceled`, drops the POST and ends the task `canceled` here. Any other answer (a 404 from an agent with no cancel route, an error, a task still running) is logged as `dispatch.remote_cancel_unconfirmed`, and cabal goes on waiting for the agent's own answer: the task stays live, so CancelTask returns it as it stands and the review engine still marks the abort `took: false` (#503). The agent has 4 s to answer the cancel, connect included, and CancelTask waits up to 8 s. Only an agent with a cancel route can confirm: daedalus has one from 0.11.0 (tenishai/daedalus PR 301); a cabal peer has none. A dispatch that is itself cancelled, for example by a drain, now drops its POST rather than leaving it running.
- **A push config naming an unknown agent is refused when it is made** (#483). `cabal:agent/<name>` was accepted for any name, and a notice to an agent that isn't registered could never be sent. It is now checked against the registered agents, as the router resolves a target, and refused with -32602, as an unknown `cabal:command/<name>` already was.
- **A relabel on a head whose review failed queues it again** (#505). The watch loop used to log `review.watch_known`, remove the label and start nothing for any head that already had a run, so a run that failed because of the review set (a seat cut off, wedged, or handed a brief it couldn't read) could be retried only by pushing an empty commit. Now a `ready-for-review` label on a head whose run ended `failed` queues that run again at the next round: it goes back to `queued` with `round` one higher and its steps `pending`, and each step keeps what it did in the failed round under `outcome.earlier`. (repo, pr, sha) is still unique, so a retry is the same run row, not a second one. A label on a head whose run ended any other way (`approved`, `changes`, `stopped`, `merged`, ...) still queues nothing. It now logs `review.watch_final` and, once the label is off, runs `notify_command` with the run's JSON plus `event: "label_ignored"` and a `note` saying why. A run still open logs `review.watch_known` as before. Two relabels of one head in one poll queue it once. `cbl review retry <repo> <pr>` (`POST /reviews/retry`, operator only) does the same for the PR's newest run without the label: 404 if the PR has no run, 409 if that run is still open, got a verdict, or moved while being retried. A `notify_command` script that writes a line from `state` alone will now write a second line for a `label_ignored` notice, so check `event` first.
- **A timed-out `github_review` seat reads the review she already posted** (#500). Her outcome was read only once her task ended, so a seat that posted her review and then ran past `step_timeout_s` was retried and, on a second timeout, failed the run although her approval was on GitHub. Before such a seat times out, and before its retry dispatches, the engine now reads the PR's reviews once: a review by `review_logins[seat]` at the run's sha is her outcome (APPROVED passes, CHANGES_REQUESTED ends the run as `changes`), and the step's outcome records `read_after: timeout` or `retry`. The still-running task is aborted. A review at another sha, or a GitHub error on this read, leaves today's retry and failure path unchanged. A first attempt still dispatches when a review at the sha already exists.
- **The review engine aborts a seat task it has let go of, checks that the abort took, and flags a task that runs far past `step_timeout_s`** (#503). A prepass task whose step timed out, or whose run stopped (head moved) or was canceled, kept running, and every later task on that seat queued behind it. Each tick, the engine now aborts a live task (`submitted`, `working` or `scheduled`) named by a step that isn't running or whose run has ended, and a timed-out attempt it aborted earlier and still holds in memory whose run has since ended. It records the abort in the step's outcome (`aborts`). A task still live a minute after its abort is logged (`review.abort_not_taken`) and marked `took: false`. A task the engine dispatched that is still live twice `step_timeout_s` after its dispatch is logged (`review.task_overdue`) and, if a step names it, listed in that step's `outcome.overdue`. The engine holds the attempts it aborted in memory only, so after an engine restart a live task that no step names, such as a timed-out attempt, is flagged overdue but not aborted. `cbl review list` and `cbl review show` print both marks under the step. The abort is the abort-graph signal. Since #508 it also reaches a seat cabal dispatches to over HTTP, such as a daedalus daemon, which is sent a cancel; a task whose agent does not confirm it stopped stays live, and the marks report it.
- **A review config that makes checkouts and never removes them now says so** (#476). `[review].prepare_command` makes a new workspace for every step, and only `cleanup_command` removes it. If the first is set and the second isn't, loading `identity.toml` (at startup and on reload) logs `identity.review_cleanup_unset`. When a cleanup command fails, the engine still logs `review.cleanup_failed`, and now also records `cleanup: {ok: false, rc, error, workspace}` on the outcome of the step that holds the workspace, so `cbl review show` shows the leaked checkout. A failure while a step is being retried or failed is still only logged.

### Changed

- **The README is written for the PyPI page** (#513). It has an Install section for the `tenish-cabal` package, and its relative links and images are absolute GitHub URLs, which PyPI can resolve. PyPI takes the page from the uploaded package, so it changes only when a release carrying this README is uploaded there.

### Security

- **The legacy JSON-RPC `tasks/get` follows the A2A v1 read rule** (#519). On `POST /agents/{name}` it accepted a cabal-signed token of any audience and checked only that the token's `sub` sent the task, wherever the task ran. A dispatch token cabal minted for a federated peer, which carries the caller's `sub` and goes to that peer, could therefore read that caller's tasks on every other agent here, given an id. It now goes through `task_reader` (the #296 rule: the agent's dispatch audience, or operator or colleague scope on a `cabal-core` token), and the task must be on the agent in the path, as for v1 `GetTask`. A token that may not read on the path gets UNAUTHORIZED; a task that isn't the caller's, or isn't on that agent, now answers "not found" rather than "access denied", so the answer never says it exists.
- **Operator and colleague scope count for dispatch only on a token with aud `cabal-core`** (#472). A colleague-scoped token minted for another service, such as `cbl token mint-service --scope colleague --aud liminal`, could start a task on any persona's path. It now gets a 403 (`check="audience"`) at every door and on a scheduled start, matching the read rule from #296. Tokens from bootstrap, `/auth/renew` and kobo's colleague passes already carry `cabal-core` and are unaffected.
- **The delegation-edge guard exempts an operator by a claim, not by a `sub` prefix** (#164). It exempted any caller whose `sub` started with `operator:`, a string, not the scope that grants operator authority. A re-minted dispatch token now keeps `scope=["dispatch"]` and gains `cabal_operator: true` when the caller held operator scope (the REST, JSON-RPC and v1.0 doors, scheduled starts, the review engine, and the TUI's in-process client). The router passes it to guardrails as `caller_is_operator`, and the delegation-edge guard exempts on it instead of the `operator:` sub prefix. It is not a scope, so no scope check treats the token as an operator token.
- **`GET /admin/secrets` pairs scope with audience** (#453). It accepted any token whose audience was `cabal-core` or the gateway's and whose scope held `operator` or `secrets-fetch`, each checked on its own, so a gateway-audience token with operator scope could read every persona's secrets. Operator scope now counts only on a `cabal-core` token; a gateway-audience token needs `secrets-fetch`. The same pairing (`is_operator_token`) now decides who counts as the operator in the legacy `tasks/get`, the v1.0 owner filter and the TUI's in-process client.

## [0.5.2] — 2026-11-28

### Upgrading

- **No database migrations.**
- **The published image carries liminal 0.12.0.** An identity that sets `[liminal] url` now starts on `ghcr.io/tenishai/cabal:v0.5.2`; on 0.5.1's image it failed with "the liminal package is not installed". An identity with no `[liminal]` block is unaffected: cabal never imports liminal for it.
- **liminal 0.12.0 changes its tools' behaviour** for agents reaching them through cabal: `web` and `notify` ignore environment proxy and CA settings, and `files.write` refuses more developer-tool config paths. See liminal's 0.12.0 Upgrading notes.
- **`k8s/` names `ghcr.io/tenishai/cabal:v0.5.2`.**

### Changed

- **liminal moves to 0.12.0** in the image and `requirements-sources.txt`: `LIMINAL_VERSION=0.12.0`, with `LIMINAL_WHEEL_SHA256` the reproducible build of the v0.12.0 tag (`537dee06...`, the wheel on the index and on the GitHub release). liminal 0.11.0 pinned techne 0.18.2; 0.12.0 pins techne 0.20.0, the version this image carries. See liminal's 0.12.0 Upgrading notes: `web` and `notify` ignore environment proxy and CA settings, and `files.write` refuses more dev-tool config paths.
- **The release image carries liminal**, so an identity that sets `[liminal] url` starts on the published `ghcr.io/tenishai/cabal` image instead of failing with "the liminal package is not installed". `release.yml` checks out tenishai/liminal at the Dockerfile's `LIMINAL_VERSION` tag and passes it as the `liminal` build context, as it does techne; both the arm64 job and the release job check that the image reports that liminal version. An identity with no `[liminal]` block never imports it. Before this, tools through liminal needed a local build with `--build-context liminal=…` or `WITH_MCP=1` and a private index.
- **`release.yml` builds and runs the arm64 image on a native arm64 runner, dry runs included** (issue #485). A new `arm64` job on `ubuntu-24.04-arm` builds the image for linux/arm64 without pushing and runs it: it must report `aarch64`, the checkout's version, and a working `cbl --help`. The `release` job needs it, so nothing is published until arm64 is proved, and a dry run from a branch now proves arm64 before a tag. Before this, arm64 was first built on the tag, under QEMU, where a failure could only be fixed by a new version. The multi-arch publish still builds both platforms under QEMU. The runner is free only while the repository is public.

## [0.5.1] — 2026-11-27

The first release with a published image: `ghcr.io/tenishai/cabal:v0.5.1`, for amd64 and
arm64, built and scanned by `release.yml`. It also carries the go-public fixes merged since
0.5.0.

### Upgrading

- **No database migrations.**
- **A2A v1.0 task reads now check the token's audience** (issue 296). GetTask, ListTasks,
  CancelTask, and SendMessage with a `taskId`, need a token aimed at the persona in the path,
  or an operator or colleague token aimed at `cabal-core`. A caller that used one persona's
  token on another persona's path now gets 403. Operator and colleague passes are unchanged,
  and so is the legacy `tasks/get`.
- **`code.refresh` is operator-only** (issue 246). A persona token that called it gets a
  refusal from liminal.
- **The image pins techne 0.20.0 and liminal 0.11.0** (0.5.0's pinned techne 0.18.2 and
  liminal 0.5.0). A sibling-checkout build (`make build`, `make up`) needs `../techne` at
  `v0.20.0`.
- **`k8s/` names the published image** `ghcr.io/tenishai/cabal:v0.5.1` in place of the
  never-published `:latest`. 0.5.0 and earlier have no published image; to deploy one of them
  from `k8s/`, build the image and set the `image:` line.

### Changed

- **The release scan skips one filelock advisory, by version** (`.grype.yaml`). GHSA-v4x8-3wr5-3wq8 (high) is in filelock's SQLite `ReadWriteLock`, which nothing in the image uses, and needs a second local user; the image runs as one. filelock is held at 3.32.7 by the pinned litellm 1.104.2 (`<4.0`; the fix is 4.2.1). The entry names that version, so any filelock change brings the finding back, and it goes when the litellm pin moves. Found by the first dry run of `release.yml`.
- **A release publishes the image** (`release.yml`, copied from tenishai/sero's). A pushed `vX.Y.Z` tag runs the whole of `test.yml` on the tagged commit, checks the tag against `pyproject.toml`, builds the image with techne at the Dockerfile's pinned tag, checks it reports that version and has no fixable high or critical vulnerability, and publishes it for amd64 and arm64 to `ghcr.io/tenishai/cabal` under the tag and the short sha, with an SBOM and provenance. `k8s/cabal-core.yaml` named `ghcr.io/tenishai/cabal:latest`, which was never published, so applying `k8s/` as written failed to pull. It now names the release's tag, and `tests/test_release_image.py` keeps that equal to `pyproject.toml`'s version. 0.5.0 has no published image; the first is the next release.
- **`release.yml` has a dry run and never re-pushes a tag.** Run from a branch (`gh workflow run release.yml --ref main`), it builds, checks and scans the image and publishes nothing, so the workflow can be proved before a tag. A re-run from a tag whose image is already on ghcr neither rebuilds nor pushes it, since a rebuild would put a second digest under the same tag: it checks, scans (reporting only) and makes the SBOM of the published image, and finishes the release with its digest. The existence check fails the run on anything but "found" or "not found" from ghcr.
- **CI: the `integration` and `docker` jobs run on every push and pull request, and `ci` requires both** (issue 236). They clone their siblings without a token (integration clones techne and liminal, docker clones techne), so they were dispatch-only while those repos were private. Nobody dispatched them, so the integration tests and the image build proof had not run in 200 CI runs. The test that pins `ci` now checks it fails when any of the three jobs does not succeed.
- **Docs:** SECURITY.md has a "Known limits" section: write access to the database is operator-equivalent, since checkpoints are replayed with no integrity check (issue 346); tool policy is not inherited on delegation (issue 155); the dispatch re-mint drops the caller's scope (issue 164) and names the caller, not the acting agent (issue 184). The README and `identity.toml.example` say that a Vertex model name (`vertex_ai/...` or a bare `gemini-...`) skips the LiteLLM proxy and fails without the `google` package, which the image lacks, (issues 257, 335), and that a `gemini/` name reaches the proxy in Google's own format, a path untested with cabal, so a Gemini model should be named `openai/<proxy model_name>`.
- **`code.refresh` is operator-only**, like `documents.refresh` (issue 246). Its card entry sets `requires_operator`, so liminal refuses the re-index to a persona token; until issue 453 lands no cabal-minted token can reach it.
- **The image pins techne 0.20.0 and liminal 0.11.0** (were 0.18.2 and 0.5.0). `TECHNE_VERSION`, `LIMINAL_VERSION` and both `*_WHEEL_SHA256` args in the Dockerfile move together, to the hashes in each release's SHA256SUMS asset; CI's integration and docker jobs, and `scripts/check-techne-sibling.sh`, read the techne tag from there. A sibling-checkout build (`make build`, `make up`) now needs `../techne` at `v0.20.0`.

### Fixed

- **A database password in the URL's query string is masked in log lines** (issue 374). `_hide_password` hid only the URL's password component, so `postgresql://db/c?password=pw` was logged as written; a `password` query key (any case) is now shown as `***` too.

### Security

- **A2A v1.0 task reads are bound to the token's audience** (issue 296). GetTask, ListTasks, CancelTask and an answer to a task (SendMessage with a `taskId`) used to accept any validly signed, unrevoked token on any persona's path. They now need a token aimed at the persona in the path, or an operator or colleague token aimed at `cabal-core`; any other token gets 403. (A new SendMessage still takes operator or colleague scope with any audience; issue 472.) An outside agent's per-persona token now reaches one persona for every method. Operators and colleague passes are unchanged. The legacy `tasks/get` is not changed.

## [0.5.0] — 2026-11-24

0.5.0 carries everything in 0.5.0rc1 (the next section) and the changes below. Upgrading from
0.4.0, read this Upgrading section and rc1's.

### Changed

- **CI:** the Gojira-generated `.github/workflows/gojira-ci.yaml` is removed. It deployed to the old dogfood install's cluster, which no longer exists, and it was the last workflow allowed a runner variable. `tests/test_ci_workflow.py` drops that exception. Adds `.github/CODEOWNERS`; since #459 and #461, Prudence (the project's AI code reviewer) owns everything except docs Markdown, so code changes need her review.
- **CI runs on GitHub-hosted runners.** `unit` and `integration` moved off the self-hosted runner, fork PRs run the unit suite (the `fork-pr` job is gone), and a `ci` summary job fails unless `unit` succeeded, so a skipped job cannot pass. A branch ruleset requires `ci` and `dco`.
- **Security: the LiteLLM Proxy image is pinned by digest** (issue 383, #465). `docker-compose.yml` and `k8s/litellm.yaml` pulled the floating `ghcr.io/berriai/litellm:main-stable`; they now pull `v1.104.2@sha256:3d88bd75…`, the same version as the Python pin, built before the 2026-10-21 compromise. A bump is a reviewed change to that line.
- **The working tree no longer names the maintainers' machines** (#449): test fixtures, a comment in `hooks/cabal-session-presence.sh` and one `cbl` message.
- **Docs:** README and docs corrected against the code (JWT enforcement, CLI list, operator-tools note, `dispatch.refused` scope, connect timeout, layout, persona substrate, signing-key rotation). A docs audit and a pre-release pass checked the README, the bundled guides and the agent-facing docs against the code (#458, #463); RELEASING.md records how a release is cut (#462); the k8s README names `--build-arg EXTRA_INDEX_URL` for the techne wheel (#464).
- **Licence: MIT.** The project moves from AGPL-3.0-or-later to MIT, with the agreement of every contributor (tenishai/agora discussion 69). Releases already published keep the licence they shipped under.

### Upgrading

- **Database migrations apply at startup, and every one only adds.** From 0.5.0rc1, three, in
  order: `a9d3e5f7c1b2` adds the `review_runs` and `review_steps` tables, `b4c8e2a6d1f3` adds
  `conversations.target_group` (issue 423), and `c6e1f4a8b2d9` adds the `meter_spend` table for
  the token meter. From 0.4.0, four: rc1's `f3b6c1d2e4a5` (scheduled tasks) first, then those
  three. Opening an upgraded database with an older server was checked only for the archivist
  file (see rc1); for cabal's own database it was not checked.
- **Sibling versions.** `requirements-sources.txt`, the non-dev install, now pins techne v0.20.0
  and liminal v0.11.0 (it pinned v0.19.0 and v0.7.1). The Dockerfile's wheel pins stay where they
  were (techne 0.18.2, liminal 0.5.0, each by sha256). Revocation checking against
  `GET /auth/revocations` needs liminal 0.11.0 or later.
- **The licence is MIT**, not AGPL-3.0-or-later. Releases already published keep theirs.
- The review engine, the watch loop, the merge gate, groups and the token meter are all off until
  `[review] enabled`, `[groups]` and `[meter] enabled` are set in identity.toml; nothing changes
  for an identity.toml that doesn't name them. Each is documented in `identity.toml.example`.
- A primus's fan-out now has a token ceiling and each worker an allotment. Unset, they are the most
  the old code could spend (200,000 per worker; one default budget plus one allotment per worker),
  so a primus's fan-out gets the same budget it had before.
- **Every LLM persona's task budget now counts each call's full token use** (input and output).
  Before, a call cost at most its 50,000-token reservation and anything past that was free. A
  persona whose calls run past 50,000 tokens now gets fewer calls from the same budget: at
  100,000 tokens a call, the 200,000 default allows two calls where it used to allow four, and
  the next one fails with `budget exhausted`. A primus whose plan call uses more than 150,000
  tokens now refuses the fan-out. The 200,000 default has no identity.toml setting (the token
  meter's `task_budget` is a separate budget), so expect shorter runs from personas that make
  large calls.
- `cbl task <id> --wait` now looks up the persona inside its retry, and `--timeout` ends on the
  deadline instead of a poll after it (a poll already in flight can overrun it by up to 30 s). No flag changed.
- `GET /auth/revocations` is new; a liminal that fetches it needs the same token it uses for
  `GET /admin/secrets/{persona}/{handler}`.

### Fixed

- The archivist `search` tool description gave a wrong tokenizer example: it said `host-a.local` matches the phrase `host-a local`, but the hyphen splits too. It now uses `buildhost.local` and the phrase `buildhost local`. Search behaviour is unchanged.
- `cbl task <id> --wait` retries a persona lookup that fails because the daemon is down, as it
  already did for later polls; a 401 or 403 from the lookup (a service or colleague token cannot
  read the operator's conversation view) now says to pass `--target <persona>`; the last poll
  lands on the `--timeout` deadline, and a poll already in flight can still overrun it by up to
  the client's 30 s ceiling (issue 393).
- A spent metered root's refusal quotes `root_budget`, the budget the task drew on, not `task_budget`.
- ListTasks lists a group task on every member's path, as GetTask and CancelTask already read
  it (issue 314). Before, a group task showed only on the path of the member that ran it, so a
  caller holding one member's token could read the task by id but never find it in a list: an
  inbox missed a question another member stopped with.

### Added

- Token budgets for a primus's fan-out (issue 394, part 1). The root task's budget is the ceiling
  for the whole fan-out; each worker, the reviewer included, gets an allotment carved out of it when
  it starts and returns what it didn't spend. The primus refuses a fan-out before any worker starts
  when the root can't cover every worker plus one aggregate call. New persona settings
  `leg_token_budget_override` and `fanout_token_budget_override`; an allotment below 50,000 (what
  each model call reserves up front) is refused when the config loads. Spend is logged as
  `primus.leg_spend` and `primus.fanout_spend`.
- The token meter for federated agents (issue 394, part 2), off unless `[meter] enabled`. An
  agent listed under `[meter.agents.<name>]` (`key_sha256`, `upstream`) sets its model base URL to
  `<cabal>/meter/<key>`; cabal forwards each call to the upstream, reads the usage from the
  response and charges input plus output tokens to the task the agent is running. Cache tokens are
  recorded and never charged. `task_budget` and `root_budget` refuse a call over the limit with a
  400. An agent running two tasks at once has its calls counted as `ambiguous`, one running none as
  `unattributed`; neither is refused. Rows are in `meter_spend`. cabal never reads, stores or
  swaps the caller's credential.
- The merge gate refuses to merge when the base branch has changed a file the PR changes since
  its merge-base (a renamed file's old path counts, and so does a compare GitHub capped at 300
  files), ending the run `unmerged` (agents issue 167). A base change to a file the PR only depends
  on passes.
- `GET /auth/revocations` lists every revoked subject with its cutoff,
  `{"revocations": {"<sub>": <not_before>}, "generated_at": <epoch>}`, so liminal 0.11.0 and later
  can refuse revoked tokens it verifies itself (tenishai/liminal issue 228). It takes the same token and
  check as the secrets fetch, `GET /admin/secrets/{persona}/{handler}`.
- Dispatch to a group (issue 423, part 1). `[groups]` in identity.toml names each group's
  members in order. `cbl dispatch --detach group:<name> "<brief>"` sends the task through the
  group's first member with metadata `cabal_group`; the server checks the group exists and the
  member is in it. The task waits as a `scheduled` row with `target_group` set, from now (or from
  `cabal_not_before`), and the Scheduler starts it on the first member that has an active agent
  and nothing running, moving the row's target to that member. While every member is busy it
  waits and later rows still start. Any member's A2A route can read or cancel a group task.
  `GET /admin/groups` lists the groups; `cbl tasks --scheduled` shows `group:<name>`. A group
  removed from the config fails its waiting tasks with the reason. The migration is under
  Upgrading.
- A group task that ends with questions goes back to the group (issue 423, part 2). When a
  member ends a group task `input-required`, `cbl task <id> --answer "<text>"` (a v1
  `SendMessage` naming the task) puts it back in the queue under the same id and contextId, for
  the next idle member, preferring the one that asked. That member gets one message carrying the
  original brief, the asker's hand-off and the answer; the continuation runs under the
  answerer's claims, and the task stays its caller's.
- Any task that ends with questions takes an answer (issue 145). The answer path above now
  serves every task in `input-required`, not only a group's: a task sent straight to an agent
  goes back to that agent, with the brief (recorded at send time in `cabal_brief`; for an older
  row, its own message, the last user message in its history), the hand-off and the answer,
  counting rounds in `cabal_answer_round` and recording `dispatch_answered`. Nothing is held while
  the question waits, since the asking agent's turn has ended. The task's own caller or the
  operator may answer. This replaces the issue's first design, a pause held at a checkpoint.
  A task in any other unfinished state is refused with "only a task in input-required takes an
  answer".
- Review runs, the record for issue 399's review workflow: one run per pull-request head,
  `(repo, pr, sha)` unique, with one step per seat in order (default Temperance, then Prudence).
  Operator-only `POST /reviews`, `GET /reviews`, `GET /reviews/{id}` and
  `POST /reviews/{id}/cancel`, and `cbl review start|list|show|cancel`. Queuing a head that
  already has a run returns that run.
- The review engine (issue 399, step 3), off unless `[review] enabled`. It claims queued runs
  (at most `max_running`), checks the PR head before each seat and stops a run whose head
  moved, prepares the seat's checkout with `prepare_command`, and dispatches detached as
  `dispatch_sub`. A `prepass` seat's reply must carry `## Verdict` with an "N wrong" count, and
  any WRONG stops the run; a `github_review` seat's outcome is the review its login posted at
  the run's sha. No verdict is a failure, retried once. `cleanup_command` and
  `notify_command` run when a step or run ends. Round 2 and later briefs name the previous
  verdict. A cancel that lands while a seat is being prepared stops the seat dispatched after
  it and cleans up its checkout.
- The review watch loop (issue 399, step 4), part of the engine's tick, every
  `watch_poll_seconds` (300). In each repo under `[review.repos."owner/name"]`, an open, non-draft
  PR carrying `[review] label` (`ready-for-review`) gets a run at its head, with that repo's
  `seats` or `seats_default`, and the label is removed. A head that already has a run gets no
  second one; its label still comes off. A repo not listed is never watched.
- The merge gate (issue 399, step 5), off unless a repo sets `merge = true` under
  `[review.repos."owner/name"]`. A run that ends approved there, with an APPROVED review among
  its steps, goes to `merging` instead; once CI is green at its sha (`ci = "github"`: every
  check run and commit status), it is merged pinned to that sha (`merge_method`, default
  squash) and ends `merged`. CI failing, CI not green within `ci_timeout_s` (3600) of the
  approval, or GitHub refusing the merge ends it `unmerged` with the reason. Just before merging,
  the gate reads the reviews again: an approval dismissed since, or a CHANGES_REQUESTED from
  anyone at the sha, ends the run `unmerged`. A refused merge, or a failed merge call past
  `ci_timeout_s`, whose PR turns out merged at the sha (a call whose reply was lost) is recorded
  `merged`. A `merging` run can be
  canceled until the merge call starts. New run states: `merging`, `unmerged`.
- The watch loop checks a label before it acts on it (issue 431). It reads the PR's timeline
  for the last `labeled` event: the labeller needs `[review] label_min_role` (default `write`;
  always at least `write` in a repo with `merge = true`), the head must have been committed no
  later than the label, and no force-push may follow it. A PR from a fork is refused unless its
  repo sets `allow_forks = true`, which can't be combined with `merge = true`. A refused label is
  removed with a PR comment giving the reason. A run's `requested_by` is now `label:<login>`.
  The commit check reads the committer date, which the committer sets, so it catches a commit
  made after the label but not a backdated one, nor one made before the label and pushed after
  it; either takes push access to the branch.

## [0.5.0rc1] — 2026-11-11

A release candidate: the wright set runs it before `0.5.0` is tagged.

### Upgrading

- One database migration, applied at startup like the others: `f3b6c1d2e4a5` adds
  `conversations.not_before` and `conversations.schedule_json` for scheduled tasks. An archivist
  database gains its origin columns and two new tables (`memory_lineage`, `memory_erasures`) when it is
  opened; the change only adds, and an older server still works against the upgraded file (checked 2026-11-23: v0.4.0's store
  published to, searched and read an upgraded file).
- An archivist shared across cabals: set `$CABAL_ARCHIVIST_NAME` on its server (unset, new entries
  record `origin_archivist` as `''`), then run `cbl archivist backfill-origin --archivist <name> --apply` once to
  fill in entries written before the upgrade (a dry run without `--apply`). See the issue #410 entry.
- ergon pins `tenish-cabal[full]` exactly; a set needs an ergon whose pin names this release to get
  running tasks, drain and scheduling.

### Security

- `POST /admin/token/mint-service` no longer mints operator tokens (issue #403). It minted any `sub`,
  `aud` and `scope` for up to 365 days, so an operator could mint `operator:<x>` / `cabal-core` /
  `operator`, which passes `POST /auth/renew` and so never had to expire. It now refuses `400` for a
  scope holding `operator` or a `sub` of `operator` or `operator:<x>`, on any audience. Operator tokens
  come over HTTP from bootstrap and `/auth/renew` only.
- `[cabal] service_token_max_ttl_days` caps how long a mint-service token lasts (default 365, the old
  fixed cap; 1 to 365). A longer request is cut to the cap, as before; the response's `expires_at` shows it
  (issue #403).
- The `cabal_` metadata prefix is cabal's on a task that arrives from the wire (issue #401). A caller's
  `cabal_token_budget` set the persona's token budget to any value, `cabal_parent_task` placed its task
  under any task in the AbortGraph, and `cabal_session_started` skipped the SESSION_START hook. Every door
  (`POST /a2a/tasks`, JSON-RPC `message/send` and `message/stream`, v1 `SendMessage`) now drops every
  `cabal_*` key a caller sends except `cabal_delegation_depth`, `cabal_trace_id` and `cabal_not_before`
  (which only delays the caller's own task, and is honoured only on v1 `SendMessage`; issue #406), with
  one INFO log line naming them (`core/a2a/inbound.py`). A non-numeric `cabal_token_budget` from an in-process caller
  no longer raises. Other caller metadata is unchanged.

### Added

- Running tasks and a drain (issue #405). The router keeps an in-process list of the dispatches
  running now, on every path (sync, detached, streaming, a local resume), from the moment a task is
  admitted until its result is written. `GET /admin/tasks/running` and `cbl tasks --running` show
  it; `/healthz` reports `draining`. `POST /admin/drain` (`cbl drain [--deadline S] [--wait]`) stops
  cabal starting new top-level work while running tasks finish, and aborts nothing; a dispatch from
  an agent that is itself running a task is still let through, judged by its token subject.
  `POST /admin/drain/cancel` ends it. While draining, a new dispatch is refused as "retry later": 503
  with `Retry-After` on `/a2a/tasks`, `-32004` on JSON-RPC, `UnsupportedOperation` on v1. A task id
  that is already running is refused (`409` on `/a2a/tasks` and on `POST /admin/tasks/{id}/resume`).
  The restart sweep marks the tasks it fails with `cabal_interrupted`. ergon's busy-aware `down`
  and `status` (ergon issue 35) read this list.
- Scheduled tasks (issue #406). A v1 `SendMessage` with `returnImmediately` and metadata
  `cabal_not_before` (ISO 8601 with an offset) is stored as a `scheduled` task with the caller's
  claims and no token, and started by cabal's scheduler when due, with a freshly minted token after
  re-checking the claims' expiry and revocation. It survives restarts, records how late it started
  (`cabal_started_late_s`), waits while draining or at the detached cap, and can be cancelled with
  `CancelTask`. `GET /admin/tasks/scheduled`, `cbl dispatch --detach --not-before`, `cbl tasks
  --scheduled` and `cbl task --cancel`. Other doors refuse `cabal_not_before` rather than start at
  once. `[cabal] schedule_poll_seconds` sets the scheduler's tick.
- A "waiting" outcome, reason code 705 (issue #406). An agent that stops to wait for a condition
  ends its turn with 705 and `cabal_waiting = {condition, until?}`. With `until` and the caller's
  claims, cabal schedules a continuation in the same context, keeping the delegation depth and
  trace, and marks the first task completed with `cabal_continued_by`; otherwise the task pauses as
  `input-required` with the reason. `[cabal] max_wait_continuations` (default 5) caps the chain.
- The archivist records where each entry came from and what it was made from, for an archivist shared
  across cabals (issue #410). Each entry has an origin: `origin_archivist`, set by the server from
  `$CABAL_ARCHIVIST_NAME`, plus `origin_cabal`, `origin_agent` and `origin_role`, declared by the caller
  in `publish`'s `origin` object. Each entry also has an `access` label, `internal` (the default) or
  `public`. `cabal` and `role` are refused, because the archivist can't verify callers while liminal auth
  is off, so those labels would hide nothing. `search` takes an optional `caller` (`cabal`, `role`). It
  ranks the caller's cabal first, then the same role in other cabals, then the rest, and hides nothing.
  Existing databases gain the columns on open. Run `cbl archivist backfill-origin --archivist <name>` (a dry run
  unless `--apply`) to fill in entries written before the upgrade.
- Lineage and erasure (issue #410). `publish` records each of an entry's `refs`, and the sources in a new
  `derived_from` list, in `memory_lineage`. `cbl archivist erase <entry-id|source-ref>` walks that
  lineage and erases every entry derived from the ref, at every depth. It's a dry run unless `--apply`.
  An erased entry keeps its id and hashes with status `erased` and loses its text. Its content hash, its
  text hash and the ref are recorded in `memory_erasures`. A later `publish` of that content, that text
  or a source derived from the ref returns outcome `refused_erased`. The git corpus writes
  `erasures/<hash>.json` in place of the entry file. That marker holds hashes and identifiers (the erased
  entry ids and sources), never text. Materialize skips any entry file a marker covers and records the
  marker's ids and sources, so a replica refuses the same publishes. Export skips entries already covered
  by a marker in the tree, so a teammate's stale store can't write the text back, and `push` removes any
  covered entry file left after its merge. A merged entry is erased, not re-derived: the command lists its
  other sources, and the newer entries that superseded it, which it leaves alone. Erase doesn't reach git
  history, so `git log -p` on the corpus repo still shows the text until that history is rewritten.

- `cbl dispatch --metadata '<json object>'` sends the object as the task's metadata, on both the
  waiting path and `--detach` (where it goes in `SendMessage`'s request metadata, which becomes
  the task's). It reaches the agent unchanged, so a caller can name per-task values such as a
  daedalus bundle's `daedalus_workspace` and its bound review target (tenishai/agents#171,
  tenishai/daedalus#247). Anything but a JSON object exits 2 before a request is sent.
- `cbl dispatch --detach <target> <message>` sends with A2A `returnImmediately` and prints the
  task id and state. `cbl task <id>` prints a task's state and message (`--raw` for the JSON);
  `--wait [--interval S] [--timeout S]` polls until it ends, exits 1 unless it completed, and
  exits 3 on `--timeout` (issue #391).
- `cbl token mint-service --allowed-handler NAME` (repeatable; `allowed_handlers` on
  `POST /admin/token/mint-service`) limits a service token to those liminal handlers. It is
  carried as `cabal_tool_extras["liminal.allowed_handlers"]`, as a persona's dispatch token
  carries it. Without the flag the claim is absent and liminal allows every handler, as before
  (issue #390).
- An operator token can be renewed (issue #395). `POST /auth/renew` swaps a valid, unexpired,
  unrevoked operator token for a fresh one; `cbl` renews a saved operator token by itself when it
  has under ten minutes left, and `cbl token renew` does it now. `cbl task --wait` reloads the
  token on every poll, so a wait longer than the token's life keeps going. Before, a session
  ended an hour after `cbl login`, and the only way to a new bootstrap code was a restart.
- `[cabal] operator_token_ttl_seconds` sets the operator token's lifetime (default 3600, at
  least 60), for `cbl login` and renewal alike.

### Changed

- The token file is written to an owner-only temp file and renamed into place, so `cbl`
  processes renewing at once never read a half-written token.

## [0.4.0] — 2026-10-26

### Upgrading

- `requirements-sources.txt` now installs techne v0.19.0 and liminal v0.7.1 (it named
  v0.18.2 and v0.5.0). A non-dev install from that file picks them up; each has its own
  Upgrading notes (techne: restart the MCP server, re-run `techne init` on a uv tool
  install). The Docker image still pins techne 0.18.2 and liminal 0.5.0 from its package
  index, unchanged in this release.
- No database migration since 0.3.2, for cabal's database or the archivist's.
- litellm is pinned exactly to 1.104.2 (it was `>=1.92`). litellm 1.107.0 shipped a
  credential stealer on PyPI on 2026-10-21, and an open lower bound let any rebuild take
  whatever was newest. A litellm bump is now a reviewed line in `pyproject.toml`.
  This covers the Python package only. The LiteLLM Proxy image in `docker-compose.yml` and
  `k8s/litellm.yaml` still uses the floating tag `main-stable` (issue #383).
- Archivist search treats every token as a plain word. `AND`, `OR` and `NOT` used to reach
  FTS5 as operators when the query held no punctuation, and now match literally; a bare
  `{...}`, which raised an FTS5 syntax error then, is now plain words too. Tokens are still
  AND-ed.
- The archivist handler refuses wrong-typed fields instead of coercing them. `importance`
  must be a number from 0 to 1, search's `top_k` an integer, `source_thread` a string, and
  `tags`, `commands` and `refs` lists of strings; only `tags` still takes a comma-separated
  string. A client that sent a numeric string for `importance` or `top_k` (`"0.5"`, `"5"`),
  a comma-separated `commands` or `refs`, or an integer `source_thread` now gets a failed
  call naming the field. `top_k: 0` now returns 1 result; 0.3.2 fell back to 10.

### Added

- **`cbl guide [name]`** lists or prints the guides that ship in the package. The first is
  `welcome`: what cabal is, where it fits beside techne, liminal, daedalus and kobo, what it
  can do for you, and every option with why you'd want it. The guides are package data under
  `src/cabal/guides/`, so they work from an installed wheel and the Docker image. An unknown
  name exits 2 and lists the valid ones.

- The archivist's `archivist.publish` tool takes an optional boolean `supersede`, default
  false (tenishai/cabal#348). `ArchivistStore.publish` could already retire the entries a
  new one replaces, but the tool never passed the flag, so over MCP a revised fact stayed
  active beside the one it replaced. A non-boolean value is refused.
- **`cbl archivist purge <resource_name>`** (tenishai/cabal#351) hard-deletes every
  version of an archivist entry, its full-text index rows and its relations, then runs
  FTS5 `optimize` and `VACUUM` so the text leaves the file. It does a dry run unless
  given `--apply`. It's for personal data and leaked secrets, and it runs only on the
  host that holds the database: no MCP tool or route reaches it. To retire an entry
  that is merely no longer true, supersede it with a tombstone instead.
- The archivist's publish takes an optional `supersede_scope` (tenishai/cabal#350).
  `"type"`, the default, keeps today's behavior: a supersede retires active entries with
  the same `resource_name` and `entry_type`. `"resource"` retires every active entry with
  the same `resource_name` whatever its type, for writers that use one name per fact and
  may revise its type (the techne publish lane). Available on `ArchivistStore.publish` and
  on the `archivist.publish` tool; an unknown value is refused.

### Fixed

- The `cabal.master_key_mismatch` and `cabal.encrypted_row_damaged` startup lines logged
  `db_url` with any password in it. They now redact it as the other startup lines do.
- The archivist tool descriptions say what the handler does: search matches plain words,
  all of them, over active entries only; every tag must match and a comma-separated string
  is accepted; `top_k` is clamped to 1..50. publish lists all five outcomes, `superseded`
  included, and what `related_ids` holds for each.
- The README's Modes section said `cbl daemon up --agent` picks which personas register
  locally. Nothing reads that flag yet; it now says so, and that scale today is federation.

- **The archivist, documents, patterns and code handlers say when they are unconfigured**
  (tenishai/liminal#191). Each refuses every call when it has no corpus, yet liminal's
  `/healthz` showed them "ready". Each now defines liminal's optional `status()`, which
  answers e.g. `unconfigured: CABAL_ARCHIVIST_DB is unset, so only a per-caller
  archivist.db_path can name a corpus`, and `/healthz` shows that instead. The code handler
  reads no environment variable, so as served by liminal it always reports unconfigured.
  liminal 0.6.0 is the first release that reads `status()`; it is optional there, so older
  liminal still loads the handlers and shows them ready, and the `tenish-liminal>=0.4` floor
  is unchanged.
- **A re-asserted archivist fact stays active through a gitsync round trip**
  (tenishai/cabal#367). Publishing A, superseding it with B and re-publishing A with
  `supersede=True` leaves A active in SQLite, but after `export_corpus` and
  `materialize_corpus` both came back superseded, because identity is the content hash
  and the markers point both ways. Materialize now follows the latest marker for each
  hash. gitsync has no caller in `src/` yet, so this was latent.
- **Concurrent identical archivist publishes no longer store duplicates**
  (tenishai/cabal#358). The dedup check, the insert and any supersede ran on separate
  connections, so identical publishes from two writers both saw no duplicate and both
  inserted; with `supersede_scope="type"`, simultaneous first publishes left two active
  rows. A publish now runs on one connection inside `BEGIN IMMEDIATE`, from the check
  through the insert, the supersede and any RELATED edges, so a second writer waits and
  then sees the first one's row. One process (today's liminal) was never affected.
- **Logged exceptions no longer carry frame locals, and logged database URLs hide the
  password** (tenishai/cabal#370). Neither cabal nor liminal configures structlog, so where
  rich is installed (the archivist image has it) `log.exception` rendered every
  frame's local variables: an archivist failure logged up to 80 characters of each
  payload string and the context's credentials. The four structlog `log.exception` calls
  now log the plain traceback text instead (`cabal.core.observability.failures.log_failure`).
  The `cabal.identity_path` and `cabal.migrations_failed` lines print the database URL with
  its password replaced by `***`.
- **Archivist search with `tags` no longer drops matching rows** (tenishai/cabal#362). The
  tag filter ran in Python after an FTS query limited to `top_k*4`, so with 50 `staging`
  rows and 1 `production` row matching "cache", `tags=["production"]` returned nothing. Each
  tag is now a SQL condition, so the limit applies after filtering.
- **A NUL or a lone surrogate in an archivist search no longer raises** (tenishai/cabal#365).
  Control characters become spaces and a lone surrogate becomes U+FFFD before the query is
  quoted; a surrogate pair sent as two code points is joined.
- **The dedup cache no longer reports a retired entry as the duplicate** (tenishai/cabal#353).
  After a supersede, re-publishing the retired content in the same process answered
  `duplicate_l0` with the retired id and stored nothing, so no active entry held it. An L0
  hit now counts only while its entry is active. With `supersede=True` such a publish
  re-asserts the content: it becomes a new active entry and retires the current one, as it
  already did after a restart.
- Unit CI now runs the archivist handler tests (tenishai/cabal#359). `tests/test_archivist.py`
  and four other handler test files skipped without liminal, which the unit job can't
  install, so handler changes merged with their tests never run in CI. A copy of liminal's
  `protocol` package in `tests/_vendor/` is put on the path when liminal is absent, and
  `tests/test_vendored_liminal_protocol.py` fails when an installed liminal's protocol
  differs from the copy. Test files that need liminal's server now skip on `liminal.server`.
- An archivist supersede that exactly matches an active entry still retires the other
  active entries in scope (tenishai/cabal#363). It returned `duplicate_l1` before any
  supersede ran, so when the techne publish lane re-sent an unchanged row with
  `supersede_scope="resource"`, an entry another writer had added under the same resource
  stayed active. The matched entry stays active, the outcome is still `duplicate_l0` or
  `duplicate_l1`, and `related_ids` now lists the entries it retired. `supersede_scope`
  applies as for any supersede. A match on an entry that is itself retired retires nothing.
- The archivist handler refuses a wrong-typed field instead of raising (tenishai/cabal#360).
  `importance: "high"`, `details: 5`, `top_k: "abc"` and similar payloads raised out of
  `dispatch`, and `source_thread: 7` was stored as an integer. Every optional field of
  publish and search, and the `archivist.db_path` override, is now type-checked, and the
  failed call names the field. `importance` must be a number from 0 to 1. `tags`, `commands`
  and `refs` must be lists of strings (`tags` still takes a comma-separated string);
  non-string items used to be coerced or dropped. Any other unexpected error is logged and
  returned as a failed call that names only the exception type. Each call logs one debug line `archivist.call` with the tool,
  outcome, entry id, resource, `written_by`, error and duration.
- An archivist publish with `importance: 0` stores 0 (tenishai/cabal#361). The handler
  read it with `or 1.0`, so 0 became 1.0, the highest importance.
- Archivist `get` says when an entry is retired (tenishai/cabal#357). The entry now carries
  `status` (`active` or `superseded`), and the result carries `superseded_by`, the ids of the
  entries that replaced it. Before, a session that fetched an old id got the retired fact with no
  sign it had been replaced. `ArchivistStore.superseded_by()` is new.
- Archivist search no longer fails on ordinary questions (tenishai/cabal#356). The query
  sanitiser quoted tokens only when the query held one of `"-^*():`, so
  `what's the build host?`, `host-a.local` or `docker/compose` reached FTS5 as raw syntax
  and raised `sqlite3.OperationalError`. Every token is now quoted. Tokens are still
  AND-ed, but `AND`, `OR`, `NOT`, `*`, `^`, `:` and `{}` are now plain words, not
  operators. The archivist handler also turns any database error into a failed tool
  call instead of raising.

## [0.3.2] — 2026-10-13

### Upgrading

- No database migration since 0.3.1, so rolling back to 0.3.1 is safe for the database.
- A missing-pair refusal carries a new `remedy` field (in `error.data` on the legacy
  JSON-RPC doors), and its message text changes. A client matching the old sentence needs
  updating. Status codes, error codes and the type of `detail` don't change.

### Changed

- A refused ask for a missing colleague pair says how to fix it (tenishai/cabal#330, closes tenishai/cabal#329). The
  message now reads "agent:A is not a colleague of B yet: agent:A's owner can invite B as
  a colleague, and B's owner accepts." in place of "... Ask in the room.", and the body
  carries `"remedy": "colleague_invite"` so a runtime can act on it without parsing the
  sentence: beside `detail` on `POST /a2a/tasks` and the A2A v1.0 route, and in the error's
  `data` on both legacy JSON-RPC doors (`POST /agents/{name}` and its `/stream` SSE error
  event). Status codes and error codes are unchanged, and `detail` is still a string.
  Refusals of every other kind carry no `remedy`.

## [0.3.1] — 2026-10-13

### Upgrading

- No database migration: the Alembic head is the same as 0.3.0's, so 0.3.0 and 0.3.1 run
  on the same database and you can move between them.
- Nothing changes unless you set `bootstrap_code`. The default, `log`, keeps writing the
  code to the log as 0.3.0 does. Rolling back to 0.3.0 ignores `bootstrap_code` and
  `$CABAL_BOOTSTRAP_CODE` and logs the code again.

### Changed

- The image's optional liminal (`WITH_MCP=1`) is now liminal 0.5.0 instead of 0.4.0, and
  `requirements-sources.txt` pins `v0.5.0` (tenishai/cabal#327). The handler API that cabal's handlers build on is
  unchanged in 0.5.0, and cabal's tests pass against it.

### Added

- `cabal.bootstrap_code` (or `$CABAL_BOOTSTRAP_CODE`) sets where the operator bootstrap code
  minted at each start goes (tenishai/cabal#326, closes tenishai/cabal#325). `log` is the default and today's behaviour.
  `file` writes it to `$CABAL_HOME/bootstrap_code` with mode 0600 and logs only the path.
  `off` mints no code. The code is a login for five minutes, and logs get copied and
  shipped, so a cabal that already has its operator can keep it out of them.

## [0.3.0] — 2026-10-12

### Upgrading

- **This release migrates the database. Back it up before you upgrade.** Alembic revision
  `d7e1f3a9b2c4_add_token_revocations` adds the `token_revocations` table
  (tenishai/cabal#221); it is the only revision added since 0.2.0. cabal runs
  `alembic upgrade head` at startup, so the first 0.3.0 start changes the database before
  it serves anything, and a failed migration stops the start (the 0.2.0 upgrade on
  2026-09-14 crash-looped on an Alembic problem). Stop cabal, then copy the SQLite file
  with any `-wal` and `-shm` files beside it: the path in `CABAL_DB_URL` when it is set
  (`/data/cabal.db` in the image), otherwise `data/cabal.db` under the state root.
  **0.2.0 will not start on a database 0.3.0 has migrated**: its startup `alembic upgrade
  head` cannot find revision `d7e1f3a9b2c4` and stops. To roll back, restore the backup,
  or run `alembic downgrade c4f0a2b18e77` with 0.3.0 still installed before switching
  back; the migration's `downgrade()` drops the table.
- **The distribution is now `tenish-cabal`** (tenishai/cabal#324). 0.2.0 was published as
  `cabal`, and main between the two releases called it `tenishai-cabal`
  (tenishai/cabal#241), a name no release used. The import package and the `cbl` and
  `cabal` commands are unchanged. Run `pip uninstall tenishai-cabal cabal` before
  installing 0.3.0 (pip skips a name that is not installed): pip treats the names as
  unrelated projects and would leave two distributions owning the `cabal` package. A
  dependency on `cabal[...]` or `tenishai-cabal[...]` becomes `tenish-cabal[...]`. An
  editable checkout must be reinstalled (`pip install -e ".[dev]"`); until then
  `cbl version` reports `0.0.0+unknown`, because `cabal.__version__` looks up only the new
  name. `v0.3.0` is the first tag that builds `tenish-cabal`.
- **liminal 0.4.0 as `tenish-liminal`, and techne 0.18.2 as `tenish-techne`**
  (tenishai/cabal#305, tenishai/cabal#324). The `mcp` and `full` extras need
  `tenish-liminal>=0.4`, the `memory` and `full` extras need `tenish-techne>=0.18.2`, and
  `requirements-sources.txt` pins liminal `v0.4.0` and techne `v0.18.2`. Run
  `pip uninstall tenishai-liminal liminal techne` first, for the same reason as above.
  A sibling-checkout build wants `../techne` at `v0.18.2`. The Dockerfile's `WITH_MCP=1`
  package-index path downloads `tenish-liminal==0.4.0` and checks the sha256 of the wheel
  built from the `v0.4.0` tag with `SOURCE_DATE_EPOCH` set to the tag commit's time (that
  build is reproducible). Until that wheel and `tenish-techne` 0.18.2 are uploaded to the
  index, an index-path image build fails; a sibling-checkout build does not.
- **Image builds that use the package index pass the token as a BuildKit secret**
  (tenishai/cabal#322): export `AR_TOKEN` and pass `--secret id=ar_token,env=AR_TOKEN`,
  not `--build-arg AR_TOKEN=...`. The Dockerfile no longer declares `ARG AR_TOKEN`, so a
  build that still passes the arg sends no token and a download from a private index
  fails.

### Added

- **Every refused dispatch is logged and audited** (tenishai/cabal#316, closes
  tenishai/cabal#315). The shared dispatch policy that the REST, legacy JSON-RPC and A2A
  v1.0 routes call logs a `dispatch.refused` warning with the caller, target, kind, reason
  and the check that refused (`token`, `revoked`, `audience`, `scope`, `sub`, `pair` or
  `signing_key`), never the token. A refusal after the token verifies also writes a
  `dispatch_refused` row to the `events` table; one before it is logged only, so an
  unauthenticated request makes no durable write. `PUT /admin/dispatch-pairs` logs
  `dispatch_pairs.replaced_empty` as a warning when it empties the table, because an empty
  table means open.
- **`--build-arg WITH_MCP=1` puts liminal in an image built from the package index**
  (tenishai/cabal#306). With `EXTRA_INDEX_URL` it downloads the pinned liminal wheel from
  the index alone, checks `LIMINAL_WHEEL_SHA256` and installs it, as the techne path does.
  A sibling `--build-context liminal=...` still wins; `WITH_MCP=1` with neither stops the
  build. `gojira.yaml` passes it.
- **Gojira deploy config**: `gojira.yaml`, the `/data` PVC and the generated Deployment,
  Service, PodMonitoring and rules under `k8s/base`, a `dev` overlay, and the generated
  `.github/workflows/gojira-ci.yaml` (tenishai/cabal#240, tenishai/cabal#256,
  tenishai/cabal#304, tenishai/cabal#312).
- **Architecture cards**: `ARCHITECTURE.md`, seam cards under `docs/arch/`, and
  `scripts/check_arch_cards.py`, which CI runs so a seam that changes without its card
  fails the build (tenishai/cabal#232).
- **A2A reason code 703, `CODE_TOOL_BLOCKED`**, mapped to the `failed` state, with the
  same name and meaning as daedalus's (tenishai/cabal#243, part of tenishai/cabal#237).
  Nothing emits it yet.

- **The A2A compatibility kit in CI** (tenishai/cabal#299, issue tenishai/cabal#261, epic tenishai/cabal#272). A new
  workflow, `a2a-tck`, runs a2aproject/a2a-tck at a pinned commit on a GitHub-hosted runner
  against a test-only `tck` persona, which acts out the kit's scenarios and exists only when
  `$CABAL_TCK_PERSONA` is `1`. A proxy adds the token the kit cannot send (tenishai/cabal#271).
  The job fails on any requirement the kit fails that `scripts/a2a_tck/baseline.json` does not
  list with a reason. Fixes the first run found: v1.0 agent cards now carry `Cache-Control`
  and `ETag`; CancelTask cancels a task paused in `input-required` or `auth-required`; and
  v1.0 task metadata no longer carries cabal's internal `cabal_*` keys, with the reason keys
  renamed `cabalReasonCode`, `cabalReasonMessage` and `cabalEscalatedFrom`.
- **A2A v1.0 returnImmediately** (tenishai/cabal#298, issue tenishai/cabal#277, epic tenishai/cabal#272).
  A SendMessage that starts a new task with `configuration.returnImmediately: true` answers at once with the task in
  `TASK_STATE_SUBMITTED`; the dispatch runs detached and the client polls GetTask, which shows
  `TASK_STATE_WORKING` and then the end state. CancelTask reaches it. At most
  `cabal.detached_task_limit` (16) run at once; more are refused with `-32004`. On shutdown each
  gets `cabal.detached_drain_seconds` (10) to stop before it is cancelled.
  At startup, every task still `submitted` or `working` is marked failed, "interrupted by a
  restart", which also clears the tasks a crash used to leave stuck; this assumes one cabal
  process per database, as today. A dispatch, blocking through `router.dispatch` or detached
  through `start_detached`, now records `working` before the persona is called;
  the streaming path and operator resume do not yet.
- **A2A v1.0 conversations by contextId** (tenishai/cabal#297, issue tenishai/cabal#276, epic tenishai/cabal#272).
  SendMessage without a `contextId` now gets one generated and returned on the task. One with
  a `contextId` starts a new task in that conversation, and the persona sees the conversation
  so far as the task's history: the caller's latest earlier task in that context on that
  persona with a stored result, its history plus its reply, newest `cabal.context_replay_messages` messages (40 by
  default, 0 for none). Only the caller's own tasks are replayed. A turn cabal ended without
  raising (a cooperative cancel, a router guardrail block on the blocking path, a persona's
  own budget or policy refusal) is replayed with the caller's message and the reason as the reply.
  A turn that raised (a guardrail termination such as the router's delegation budget, a block
  on the streaming path, an error) stores no result and is not replayed. A SendMessage naming a
  `taskId` now gets `-32001` for an unknown task, `-32602` for a `contextId` that differs from the one stored on the task, and
  `-32004` for a finished task or, until tenishai/cabal#145, an unfinished one.
  The router now restores a dispatched task's `contextId` when the persona's reply drops it,
  on every dispatch path, so the stored task keeps its conversation key, and stores a reply
  whose history is no longer than its input (cabal's own cancel and block replies) with the
  input history and the incoming message; the streaming path now stores them too.
- **How to admit an outside A2A agent** (tenishai/cabal#295, issue tenishai/cabal#271). `docs/outside-agents.md`
  is the operator procedure #271 decided: one `cbl token mint-service` token per persona the
  outsider may call (`--sub agent:ext-<name> --scope dispatch --aud <agent>`, the persona's bulletin name), handed over with
  the persona's card URL, and revoked per subject. `tests/test_a2a_v1_outside_agent.py`
  checks that path end to end.
- **A2A v1.0 cards declare bearer-JWT auth** (tenishai/cabal#294, issue tenishai/cabal#271, epic tenishai/cabal#272).
  Every persona card, and so the front-door card, declares one security scheme, `bearer`
  (`httpAuthSecurityScheme`, `scheme: "Bearer"`, `bearerFormat: "JWT"`), and a security
  requirement naming it. Outside agents get that JWT from the cabal's operator, as #271
  decided. Default-value removal for signing now reaches into these fields, including map
  values, so a verifier that fills an empty scope list or description back in still gets the
  signed content.
- **A2A v1.0 content types on SendMessage** (tenishai/cabal#291, issue tenishai/cabal#274, epic tenishai/cabal#272).
  A message part whose media type is not in the persona card's `defaultInputModes`
  (`text/plain`, `application/json`) gets `ContentTypeNotSupportedError` (`-32005`). A part's
  media type is its `mediaType` when set, compared without parameters and case, and otherwise
  the type its kind implies. `historyLength` on SendMessage and GetTask, the issue's other half,
  shipped with tenishai/cabal#267 and now has tests for an omitted value, 0, and values smaller
  and larger than the history.
- **A2A v1.0 agent cards for each persona** (tenishai/cabal#288,
  tenishai/cabal#292, issue tenishai/cabal#270, epic tenishai/cabal#272).
  `GET /agents/{name}/.well-known/agent-card.json` serves the agent's v1.0 AgentCard with
  one embedded signature: `typ: JOSE`, RS256, by cabal's active signing key, over the card
  with default values and `signatures` removed and the rest in RFC 8785 form (spec 8.4).
  The card's one interface is `{public_url}/agents/{name}/a2a` (JSON-RPC, A2A 1.0); its
  capabilities (streaming, push notifications, extended card) are all off; its input and
  output modes are `text/plain` and `application/json`. It is built from the agent's legacy
  card, which is unchanged at `/agents/{name}/.well-known/agent-card`.
  The card needs the new `cabal.public_url` setting (or `$CABAL_PUBLIC_URL`), the URL
  clients reach cabal at: without a valid one the route answers 503 rather than publish a
  wrong interface URL. A federated peer has no card here.
  `/directory` lists each agent's card URL as `agent_card_url` (null without a public URL,
  and for a federated peer).
  `cabal.core.a2a.v1_card` holds the card model, the RFC 8785 serializer (checked against
  the RFC's own number samples), signing, and verification for v1.0 cards.
  `/.well-known/agent-card.json`, the host's discovery card, serves the card of the persona
  named by the new `cabal.front_door` setting (or `$CABAL_FRONT_DOOR`), with a line in its
  description pointing at `/directory`. With no front door it answers 404; with a front door
  that names an agent without a card here, or without a public URL, 503. cabal-core has no
  endpoint of its own to name, and a well-known card must name one. The legacy stub at
  `/.well-known/agent-card` is unchanged.
- **A2A v1.0 ListTasks and CancelTask** (tenishai/cabal#286, issue tenishai/cabal#268, epic tenishai/cabal#272).
  `ListTasks` on `POST /agents/{name}/a2a` returns the caller's own tasks on that persona
  (every task on it, for the operator), newest status first, with cursor pagination
  (`pageSize` 1 to 100, default 50; `nextPageToken` is `""` on the last page) and the
  `status`, `statusTimestampAfter`, `contextId` and `historyLength` options. Artifacts are
  left out unless `includeArtifacts` is true. A task still in flight has no stored Task, so
  a `contextId` filter does not match it.
  `CancelTask` cancels a task running in this process through the `AbortCoordinator`, waits
  up to 5 seconds for its dispatch to record the end, and returns the task. A finished task,
  one dispatched outside this process (a federated peer, say), and one with nothing running behind it get
  `TaskNotCancelableError` (`-32002`); a task the caller may not see gets `-32001`.
  The four push notification config methods now get `-32003` and `GetExtendedAgentCard`
  `-32004`, matching what the cards will declare (tenishai/cabal#270).
  A non-operator token with no `sub` now owns no task on this path, so it cannot see a task
  whose caller was not recorded.
- **A2A v1.0 SendMessage and GetTask** (tenishai/cabal#282, issue tenishai/cabal#267, epic tenishai/cabal#272).
  `POST /agents/{name}/a2a` now serves `SendMessage` and `GetTask` in the v1.0 dialect.
  Both need a bearer token; a request without one gets HTTP 401 with `WWW-Authenticate: Bearer`.
  `SendMessage` dispatches to the persona in the path with the same token policy as the
  legacy `message/send`, and returns the task the persona returns. A `tenant` must name that persona.
  Push notification config gets `-32003`; `returnImmediately` (tenishai/cabal#277) and a
  `message.taskId` (tenishai/cabal#276) get `-32004`; `raw` and `url` parts get `-32005`.
  `GetTask` answers a missing task, another caller's task, and another persona's task with
  the same `TaskNotFoundError` (`-32001`), so it never reveals that a task exists.
  `SendStreamingMessage` and `SubscribeToTask` get `-32004`; other methods get `-32601`.
  The token policy moved to `routes/_dispatch_auth.py`, shared by both dialects; the legacy
  routes keep their error codes.
- **A2A v1.0 version gate** (tenishai/cabal#281, issue tenishai/cabal#265, epic tenishai/cabal#272). A new
  per-persona path, `POST /agents/{name}/a2a`, accepts `A2A-Version: 1.0` (header or
  `A2A-Version` query parameter; a patch number is ignored) and answers any other version,
  including none, with `VersionNotSupportedError` (`-32009`) once the body parses as a JSON-RPC request. Behind the gate are
  `SendMessage` and `GetTask` (tenishai/cabal#267, above). The
  legacy routes still accept requests with no `A2A-Version`, which is every current client;
  a well-formed request with a non-empty `A2A-Version` now gets `-32009` on `/agents/{name}`
  and `/agents/{name}/stream`, and HTTP 400 on `/a2a/tasks`. A malformed body still gets its
  parse or validation error first.
- **A2A v1.0 wire types** (tenishai/cabal#278, issue tenishai/cabal#266, epic tenishai/cabal#272).
  `cabal.core.a2a.v1` holds the v1.0 data model, the SendMessage and GetTask request models
  and the SendMessage response, serialized per v1.0 (camelCase, ProtoJSON enums such as
  `TASK_STATE_COMPLETED` and `ROLE_USER`, ISO-8601 UTC timestamps). It converts cabal's
  internal Task to v1.0, including tasks still in flight, and inbound v1.0 messages to the
  internal form. Nothing serves them yet; the v1.0 endpoint is tenishai/cabal#267, and the
  legacy dialect is unchanged.
- **A2A v1.0 errors** (tenishai/cabal#280, issue tenishai/cabal#269, epic tenishai/cabal#272).
  `cabal.core.a2a.v1_errors` defines the nine A2A v1.0 errors with their codes (`-32001` to
  `-32009`) and the `google.rpc.ErrorInfo` that spec 9.5 requires in the error's `data`, plus
  helpers for answering authentication and authorization with HTTP 401 (with
  `WWW-Authenticate: Bearer`) and 403. The v1.0 interface (tenishai/cabal#267) will use them;
  nothing serves them yet. cabal's legacy codes reuse `-32001` to `-32003` for other
  meanings, so they stay on the legacy routes only.
- **Revoke every token a subject holds** (tenishai/cabal#221). `POST /admin/token/revoke`
  (operator scope) records that tokens for a subject issued before a cutoff are refused.
  Every verification site on the dispatch path (REST, JSON-RPC, the broker router) and
  the scope gate check it, and the cutoffs persist in the new `token_revocations` table,
  so a restart remembers them. The cutoff only moves forward. The follow-up
  tenishai/cabal#224 closed two holes: the liminal-token exchange now refuses a revoked
  colleague pass, and a revoke takes effect at the start of the next second, so a token
  minted in the same second as the revoke no longer survives it.
- **`CABAL_DATA_DIR` overrides `cabal.data_dir`** (tenishai/cabal#217, issue
  tenishai/cabal#214). The container image sets it to `/data`.
- **`SECURITY.md`**: how to report a vulnerability privately, what is in scope
  (tenishai/cabal#225, follow-ups in tenishai/cabal#227).
- **Community files for the public release**: `CONTRIBUTING.md` (including the Developer
  Certificate of Origin), `CODE_OF_CONDUCT.md` (Contributor Covenant 3.0), `SUPPORT.md`,
  issue and pull request templates, and a Dependabot config for pip and GitHub Actions.
  CI gains a DCO sign-off check on pull requests (tenishai/cabal#241).
- **`AGENTS.md`**, a copyright notice in the README, and a Docker quickstart that works
  from a clean clone (tenishai/cabal#207, issues tenishai/cabal#201, tenishai/cabal#203,
  tenishai/cabal#204).

### Changed

- **The distribution is named `tenish-cabal`**: every released tenish Python distribution
  is `tenish-<project>`, as techne is `tenish-techne` and liminal `tenish-liminal`.
  pyproject's `name`, `cabal.__version__`'s lookup, the install hints in error messages,
  the README and the architecture cards change; the import package, the `cbl` and `cabal`
  commands and the GitHub URL do not (tenishai/cabal#324). See Upgrading.
- **liminal 0.4.0, under its new distribution name `tenish-liminal`.** The `mcp` and
  `full` extras need `tenish-liminal>=0.4`, and `requirements-sources.txt` pins the
  `v0.4.0` tag (tenishai/cabal#324). The Dockerfile's index path pins `tenish-liminal`
  0.4.0; see Upgrading.
- **directory lists only the targets a colleague may dispatch to** (tenishai/cabal#323,
  closes tenishai/cabal#321). `GET /directory` filters a non-operator caller's roster
  through the dispatch-pairs table, keyed by the token's `sub`, so it no longer lists
  agents the dispatch would refuse. An empty table is still open, and an operator still
  sees every agent.
- **`pyproject.toml` declares `joserfc`**, which the code imports, instead of `authlib`,
  which nothing imported; `TechneMemoryStore` degrades without techne instead of raising
  `ImportError`; the unused `mcp_proxy.build_token_provider` is removed
  (tenishai/cabal#243, part of tenishai/cabal#235).
- **The copyright holder is "tenish and the cabal contributors"** in NOTICE and the
  README, and pyproject's `authors` is `tenish`. The licence (AGPL-3.0-or-later) is
  unchanged (tenishai/cabal#279).
- **The README says how cabal was built, and CONTRIBUTING.md gives the policy for
  AI-assisted contributions** (tenishai/cabal#308).
- **techne 0.18.2, under its new distribution name `tenish-techne`** (tenishai/cabal#305). The `memory` and
  `full` extras need `tenish-techne>=0.18.2`, `requirements-sources.txt` pins the `v0.18.2`
  tag, and the Dockerfile's index path downloads `tenish-techne==0.18.2` and checks its
  wheel hash. The import package and the `techne` command are unchanged. Run
  `pip uninstall techne` before reinstalling: pip treats the two names as unrelated
  projects and would leave the old one installed beside the new one. A sibling build wants
  `../techne` at `v0.18.2`.
- **README says which handlers the shipped stacks leave unconfigured** (tenishai/cabal#247, part of
  tenishai/cabal#129). `archivist`, `documents`, `patterns` and `code` need corpus paths
  that no compose or k8s file sets; the README now names the env vars and the gap.
- **Operator state defaults to `~/.cabal`, not the checkout** (tenishai/cabal#212, issue
  tenishai/cabal#211). Resolution order: an explicit `--config`; then
  `<state root>/identity.toml`, where the working directory is the state root if it holds
  any of `identity.toml`, `data/cabal.db` or `data/.master_key` (existing installs keep working
  in place), and `<CABAL_HOME or ~/.cabal>` otherwise (corrected in 0.5.0, issue 334; this
  entry first said only `./identity.toml` kept the working directory). The CLI token follows `CABAL_HOME` too
  (tenishai/cabal#228, issue tenishai/cabal#216).
- **The image can build without a sibling techne checkout** (tenishai/cabal#239). Pass
  `--build-context techne=...` as before, or `--build-arg EXTRA_INDEX_URL` (and
  `AR_TOKEN` for a private index) and techne installs from that index alone. With
  neither, the build says so and stops.
- **techne is pinned by version and wheel hash** (tenishai/cabal#249, tenishai/cabal#251).
  The index path downloads `TECHNE_VERSION` as a wheel only and stops the build when its
  sha256 differs from `TECHNE_WHEEL_SHA256`. On the sibling path,
  `scripts/check-techne-sibling.sh` (run by `make build`, `make rebuild` and `make up`)
  compares `../techne`'s HEAD with the `v$TECHNE_VERSION` tag, and the Dockerfile refuses a
  sibling whose version differs. `TECHNE_ANY=1` skips both checks, for developing techne
  and cabal together.
- **The distribution was renamed `tenishai-cabal`** (tenishai/cabal#241), because the PyPI
  name `cabal` belongs to an unrelated project; 0.3.0 ships it as `tenish-cabal`, above. The import package (`cabal`) and the commands (`cbl`, `cabal`)
  are unchanged. Anything that looks cabal up by distribution name must change
  (`pip show tenishai-cabal`, `pip install 'tenishai-cabal[mcp]'`,
  `importlib.metadata.version("tenishai-cabal")`), and existing environments should
  `pip uninstall cabal` before installing, so two distributions do not own one package.
- **techne floor and source pin move to 0.17.0** (tenishai/cabal#195, issue
  tenishai/cabal#194).
- **liminal 0.3.0 and techne 0.18.0** (tenishai/cabal#253). liminal 0.3.0 is published as
  `tenishai-liminal`, so the `mcp` and `full` extras name `tenishai-liminal>=0.3`, and an
  environment that has the old `liminal` distribution should `pip uninstall liminal` first.
  The techne floor is 0.18.0, and `requirements-sources.txt` pins techne v0.18.0 and
  liminal v0.3.0. With `TECHNE_ANY=1`, compose now builds the liminal image against any
  `../techne` too.
- **Pinned and bounded CI**: every third-party Action is pinned to a commit SHA, `unit`
  runs on a self-hosted pool behind techne's fork guard with fork PRs routed to a hosted
  twin (tenishai/cabal#219), and the dispatch-only jobs clone techne and liminal without
  a token (tenishai/cabal#223). A test pins the fork guard on every self-hosted job
  (tenishai/cabal#227, issue tenishai/cabal#220).
- **`identity.mtplx.toml` is removed** (tenishai/cabal#210, issue tenishai/cabal#206). It
  was one operator's personal profile; what it taught is in `identity.toml.example`.
- **Docs no longer cite a design document this repo lacks** (tenishai/cabal#208, issue
  tenishai/cabal#202); the proposals README says which proposals are stale. Remaining
  mentions of that document now say it is not in this repo, and no longer give a path.
- **TUI and CLI error messages** are honest and clean at boot, and the delegation-budget
  block message no longer says "conversation" on the caller path (tenishai/cabal#228,
  issues tenishai/cabal#36, tenishai/cabal#91, tenishai/cabal#161).

### Fixed

- **The delegation-edge guardrail judges `agent:<name>` callers** (tenishai/cabal#301,
  closes tenishai/cabal#189). With `[guardrails] delegation_edges = true` it refused every
  room colleague and outside agent, whose tokens carry no persona claim. The new
  `[guardrails] caller_edges` table, keyed by the full `agent:<name>` sub, says which
  personas such a caller may reach; a key without the `agent:` prefix fails config load.
- **The TUI starts without a token file** (tenishai/cabal#302, closes tenishai/cabal#90).
  `cabal --persona X` boots cabal in-process and printed no bootstrap code, so a first run
  could not log in. With no token passed and no token file it now mints a one-hour operator
  token from the signing key for each message and writes nothing to disk. A token that is
  present but fails verification is still reported.
- **The heartbeat scheduler survives a failed ping** instead of stopping silently at the
  first one (tenishai/cabal#243, closes tenishai/cabal#230).
- **`make up` gives a healthy cabal-dev on a clean clone** (tenishai/cabal#242). The
  Dockerfile takes an optional `liminal` build context, and both compose files pass
  `../liminal`, so the `[liminal] url` check from tenishai/cabal#126 finds the package. The
  README quickstarts run as written.
- **Dispatch to a federated target through JSON-RPC or the TUI** (tenishai/cabal#285, closes tenishai/cabal#234). The
  legacy JSON-RPC route, the A2A v1.0 route and the TUI's in-process client minted a federated
  target's dispatch token for its bare name, and the router refused that token. They now mint
  the target's `federation_audience`, as `POST /a2a/tasks` always did. The REST route now
  calls the same policy as the JSON-RPC routes (`routes/_dispatch_auth.py`), so the network
  routes share one copy of it; the REST route's answers are unchanged. A federated target with no `federation_audience` is
  refused as a server-side error on every network route, and with a `BrokerError` in the TUI.
- **cabal no longer claims A2A v1.0** (tenishai/cabal#263, refs tenishai/cabal#261). Its
  code and docs said "A2A v1.0". The A2A JSON-RPC route each agent serves uses A2A's
  pre-1.0 method names (`message/send`, `tasks/get`, as in A2A 0.3.0), not v1.0's
  `SendMessage` and `GetTask`, and every JSON-RPC and stream call needs a cabal-issued
  token. Its agent card matches no A2A version: for the personas it signs, cabal serves
  `{"jws": ..., "card": ...}` at `/agents/{name}/.well-known/agent-card`, where A2A 0.3.0
  and v1.0 serve the AgentCard at `/.well-known/agent-card.json` with a `signatures` array
  inside it, so an A2A client cannot discover a cabal agent. cabal's own dispatch between
  processes does not use this route; it posts Tasks to `/a2a/tasks` (see
  tenishai/cabal#264). Whether to move to v1.0 is open in tenishai/agora discussion 50.

- **`make bootstrap` explains an expired code and waits for liminal** (tenishai/cabal#248).
  Exchanging an expired or used bootstrap code used to end in a bare `JSONDecodeError`;
  it now says the code expired and how to get a new one. The script also waits for
  liminal's `/healthz` after restarting it, so `make demo` can run straight after. The
  README says to bootstrap within 5 minutes of `make up` and adds `sudo apt update`
  before the apt installs. Found by the 2026-10-02 clean-machine run (tenishai/agora#47).
- **Persona sync is generation-safe** (tenishai/cabal#229, issue tenishai/cabal#149):
  `sync_personas` no longer registers at a hardcoded generation 1, so the documented
  recovery from absorb works. The same PR adds a shared honesty rule for personas
  (issue tenishai/cabal#138), configurable archivist and librarian stores, and
  regression tests for the primus class-mismatch guard and the caller-window knob
  (issues tenishai/cabal#68, tenishai/cabal#160).
- **The `[liminal]` availability check now runs whenever `[liminal] url` is set**, including in a config with no personas
  (tenishai/cabal#229, issue tenishai/cabal#126), and `k8s/README.md` documents rolling
  config and image together so a persona rename does not degrade silently (issue
  tenishai/cabal#114).
- **A missed primus lookup names the real agent**: `--persona mason` fails with "no agent
  registered", and the message now says the agent registers as `mason-primus`
  (tenishai/cabal#228, issue tenishai/cabal#95).
- **techne and librarian state survive container recreation**: they were written to the
  container's writable layer instead of the `/data` volume (tenishai/cabal#217, issue
  tenishai/cabal#214).
- **The migration default URL follows the app's database default**, through one function
  that a test pins (tenishai/cabal#218, issue tenishai/cabal#215).

### Security

- **The package-index token is a BuildKit secret, not a build arg** (tenishai/cabal#322,
  part of tenishai/cabal#250 with tenishai/gojira#109). Docker prints build args in the
  build log and keeps them in the stage's metadata and cache. The dependency `RUN` now
  mounts `ar_token` and reads it only on the index branch, and `gojira-ci.yaml` passes
  `--secret id=ar_token,env=AR_TOKEN`. See Upgrading.
- **`documents.refresh` and `patterns.record` are operator-only** (tenishai/cabal#245,
  closes tenishai/cabal#233). Both claimed an operator check and had none; their card
  entries now set `requires_operator: true`, which liminal enforces from v0.3.0
  (tenishai/liminal#122).
- **Dispatch re-mint refuses a token with no `sub`** instead of minting it as `operator`:
  REST answers 401, JSON-RPC `ERROR_UNAUTHORIZED`, and the in-process client raises
  `BrokerError` (tenishai/cabal#243, part of tenishai/cabal#184).
- **Secret lookups match the persona and handler exactly** (tenishai/cabal#258, issue
  tenishai/cabal#252). They used SQL `LIKE`, where `_` and `%` are wildcards and SQLite
  ignores ASCII case, so a request for persona `_lice` or `ALICE` returned alice's secrets
  and a purge for that name deleted them. Fetching, listing and purging now compare names
  exactly and case-sensitively. The `CABAL_SECRET_*` env override still matches
  case-insensitively.
- **A wrong audience on `/auth/liminal-token` returns 403, not 401** (tenishai/cabal#227,
  issue tenishai/cabal#191), and the test that covers it now fails when the gate is
  removed.
- **A revoked colleague pass can no longer buy liminal tokens** (tenishai/cabal#224); see
  Added above.
- **`.env` is untracked** (tenishai/cabal#209). The master key it carried has been
  rotated and is dead. The old (dead) value is still in this repository's history, in
  the commits from tenishai/cabal#11 up to tenishai/cabal#209. There is no re-encryption path, so changing the master key means `cbl reset-auth` and
  re-minting `LIMINAL_CABAL_TOKEN`.
- **The Docker runtime stage runs `apt-get upgrade`**, refreshable with `APT_REFRESH`, so
  base packages reach current Debian security revisions even from a cached base layer;
  CI builds with `--pull` (tenishai/cabal#192).
- **A placeholder host replaced a private LAN address** in a tracked example identity
  (tenishai/cabal#199, since superseded by tenishai/cabal#210).

## [0.2.0] — 2026-09-14

- **Dispatch pairs**: the switchboard checks who may call whom (tenishai/cabal#127), plus
  a `colleague` scope and a directory for agents (tenishai/cabal#124), and a gateway
  token exchange that swaps a standing identity without dialing (tenishai/cabal#143).
- **Guardrails**: delegation depth, breadth and budget limits (tenishai/cabal#170,
  tenishai/cabal#169, tenishai/cabal#150), persisted budgets that survive a restart
  (tenishai/cabal#175), delegation allowed only along declared edges
  (tenishai/cabal#163), and a refusal that cannot be rephrased past ends the task
  (tenishai/cabal#167).
- **Operator controls**: an operator-settable breadth ceiling (tenishai/cabal#178), a
  conversations filter by caller (tenishai/cabal#128), task metadata on published events
  (tenishai/cabal#190), and the gateway audience read from config (tenishai/cabal#188).
- **Visibility**: live agent sessions in `cbl status` (tenishai/cabal#148); provider
  kwargs from `identity.toml` reach the LLM call (tenishai/cabal#131).
- **Fixes**: a truncated LLM response is a failure, not a completed task
  (tenishai/cabal#135, tenishai/cabal#137); a clean install can migrate and dispatch
  (tenishai/cabal#165); stale build artifacts in the Docker image (tenishai/cabal#123);
  a master-key mismatch is diagnosable (tenishai/cabal#130); the archivist stops writing
  its own answers into the store it searches (tenishai/cabal#166).
- **Renames**: limenal to liminal (tenishai/cabal#116); the primus personas rook to
  mason and jackdaw to wright (tenishai/cabal#113).

## [0.1.0] — 2026-07-10

First tagged release. A FastAPI broker that dispatches work between agents over A2A,
with JWT-scoped auth and SQLite underneath, plus:

- capability-based dispatch, durable checkpointed execution with task resume, and
  cooperative cancellation across nested dispatch (AbortGraph);
- composable guardrails: validators, a doom-loop detector, and fail-closed behaviour
  (tenishai/cabal#56, tenishai/cabal#58, tenishai/cabal#64);
- personas: Librarian, Codex, Archivist (with git-backed team memory sync), and the
  primus base with a general-engineering primus (tenishai/cabal#67);
- a Textual chat console (tenishai/cabal#34), activity-log observability with token and
  cost on LLM calls, and a patterns handler over techne's Architect store;
- optional techne and liminal extras with pinned git sources for clean-machine installs
  (tenishai/cabal#80); the licence changed to AGPL-3.0-or-later.
