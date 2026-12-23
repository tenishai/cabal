# Review rules: `[[review.on]]` (issue 456)

When a review run ends, the review engine looks the run up in a table of rules. The first row that matches turns the end into a dispatch, so a fix round, or the step around one, is configuration and not engine code. A run that matches no row does what it did before: `notify_command` runs, and a person looks.

```toml
[[review.on]]
event = "run.ended"                                   # the only event in v1
when  = { state = "changes", round_lt = 3 }           # all conditions must hold; every one is optional
do    = { dispatch = "group:wright", template = "briefs/fixup.md", key = "pr" }
```

- **`when`**: `state` is the run's final state (`changes`, `approved`, `merged`, `unmerged`, `stopped`, `failed`; a `canceled` run is never matched), `round` an exact round, `round_lt` rounds below a number (not together with `round`), `repo` an `owner/name`. An unknown key anywhere in a row is a config error, so a typo can't turn a narrow row into one that matches every run.
- **`do.dispatch`**: `group:<name>` (a group in `[groups]`; the task waits for an idle member) or a persona name.
- **`do.template`**: a text file, relative to cabal's data dir unless absolute. `{repo}`, `{pr}`, `{pr_url}`, `{sha}`, `{round}`, `{state}` and `{run_id}` are filled from the run. Any other `{name}` fails the rule and nothing is dispatched. Braces that aren't a bare name (a JSON snippet) are left alone.
- **`do.key = "pr"`**: sets the dispatch's `cabal_concurrency_key` (issue 535) to `<repo>#<pr>`, so one PR never has two of these tasks live; a second waits for the first.
- **First match wins**, in file order. Put the narrow rows above the broad ones.
- **A rule never merges anything.** The merge gate still decides that, on CI and the reviewed sha.

## When it fires, and at most once

```mermaid
flowchart TD
    ended["run ends (_finish / _end_merge)"] --> notify["notify_command"]
    notify --> fire["_fire_rules"]
    tick["every tick: reconcile ended runs\n(no record: within rules_window_s;\nany record: however old)"] --> fire
    fire --> match{"row matches?"}
    match -- no --> done["nothing"]
    match -- yes --> stop{"stop flag?"}
    stop -- yes --> held["record held; fires on a later tick"]
    stop -- no --> rec["write rule_state: row, planned task id, attempts"]
    rec --> disp["fill template, queue through the Scheduler"]
    disp -- ok --> ok["rule_state.dispatched = true"]
    disp -- error --> retry{"attempts < rules_max_attempts?"}
    retry -- yes --> tick
    retry -- no --> gave["gave_up; notify_command gets event rule_failed"]
```

What the rule did is kept on the run, in `review_runs.rule_state` (shown by `cbl review show` as JSON from the API): the row, the task id it planned, the attempt count, and a `held`, `dispatched` or `gave_up` mark. It is written before the dispatch, with the task id the dispatch will use. A restart between the run's end and the dispatch leaves a record with no task; the next tick fires the rule again, with the same id. If the task already exists (the process died after the dispatch, before it wrote `dispatched`), the tick marks it dispatched and sends nothing. So a run's rule fires at most once.

The tick looks at runs with no record only if they ended within `rules_window_s` (default 3600): turning rules on does not reach back through old runs. A run with a record (held by a stop, or with an attempt that failed or was cut short) is looked at however long ago it ended, so clearing a stop of any length fires it, and a failure after that still gets its attempts and its report.

After `rules_max_attempts` (default 3) failed attempts for one run, the engine stops and calls `notify_command` with the run's JSON plus `event: "rule_failed"` and a `note`. A bad template or an unknown group fails the same way, three times, then reports.

## Stop flags

A file stops every rule from dispatching: `[review] stop_file` for all repos (default `review-stop` in cabal's data dir), and one file per repo in `stop_dir` (default `review-stop.d`, named `owner__name`). A run held by a stop is marked `held` with the flag's path, who set it and why, and fires on the first tick after the flag is gone, however long the stop lasted. Stops hold rules only; runs and the merge gate carry on.

The file is JSON: `{"by": "manual" | "auto", "why": "...", "at": "..."}`. A person sets and clears one with:

```
cbl review stop --why "reading the fixes" [--repo owner/name]
cbl review resume [--repo owner/name]
```

Automation (a spend or repeat-failure watchdog) may set and clear its own `auto` flag through `review_rules.set_stop` and `clear_stop`, and both refuse to replace or clear a `manual` one (`StopRefused`). A flag file that can't be parsed counts as a manual stop. Nothing in cabal sets an `auto` stop yet.

## Not in version 1

- Conditions on findings (few, minor, new): they need issue 548's per-finding matching.
- `then = "merge"`.
- A fresh worker, or a stronger model, on later rounds.
- Carrying a passed review across a mechanical rebase.
- Events other than `run.ended`.
