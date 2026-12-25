# Review rounds: the cap and fewer seats (issue 555)

A PR that keeps going back for review costs a full run of every seat each time, and the later rounds mostly find wording. `[review.rounds]` caps the rounds a PR gets, and skips seats that a fix can't need. Everything here is off until it is set.

## The settings

```toml
[review.rounds]
max = 3                                   # 0 (the default): no cap
prose_paths = ["docs/**", "**/*.md", "tests/**", "CHANGELOG*"]
after_verdict_skip = ["constance"]

[review.repos."owner/name"]
max_rounds = 4                            # this repo's own cap; unset: [review.rounds] max
```

A pattern is an `fnmatch` glob over the path from the repo root. `*` crosses `/`, and a pattern that starts with `**/` also matches at the root, so `**/*.md` matches `README.md`.

## What counts as a round

For the cap, a run's round is 1 plus the PR's earlier heads whose runs are in any state but `canceled` or `failed`, open runs included. A run that a pre-pass seat stopped on its findings doesn't count either (issue 577): it gave no verdict. So `max` puts no limit on how often a pre-pass seat can stop a PR. A head has one run, so a head counts once however often it is retried.

"The PR" means one pull request, not one number. A repository deleted and made again reuses PR numbers, so each run records when GitHub says its PR was opened (`pr_opened_at`), and only runs with the same opening time count (issue 570). A run from before cabal recorded it counts if it was made after the PR was opened. If `POST /reviews` can't read the opening time from GitHub, it counts every run under the number and logs `review.opened_at_unreadable`. A label-watcher run whose PR GitHub lists without a `created_at` counts every run the same way. Seat narrowing, the concordance check, a `reply_review` seat's round notes (and the run's `round` and `prev_verdict` they set) and `POST /reviews/retry` read earlier runs the same way.

This is not the run's own `round` field, which `[[review.on]]` `round` and `round_lt` and the `{round}` placeholder read (docs/review-rules.md): a retry raises that one on the same head. So `max = 3` and `round_lt = 3` count different things.

## The cap

`create_run` refuses a new head from round `max + 1` on, so it holds for every way a run starts: `cbl review start`, the label watcher and `POST /reviews`. Two triggers pass it:

- `final`, which runs the same seats as any other run: the ones named, else the repo's `seats`, else `[review] seats_default` (issue 566). It is an operator override, not a one-time round: every later head is past the cap too, and each may be queued as `final`. A pre-pass seat can stop it as usual; the fix is then queued as `final` again. Its reviewer's brief says it is a final run past the round cap and asks for every finding; anything below Critical becomes an issue, not another head. Start it with `cbl review start --final`.
- `base_update`, the merge gate's own run after it merges the base in (docs/review-base-update.md). That run isn't the author's rework.

`POST /reviews` answers a refusal with 409. The label watcher removes the label and comments on the PR with the reason.

## Fewer seats

When the engine claims a run, before its first seat starts, it reads the PR's newest earlier run and marks seats `skipped`, each with `outcome.skipped` saying why:

- **A prose fix after a pre-pass stop.** If a `prepass` seat stopped the last run on its findings, and every file changed since that head matches `prose_paths`, the pre-pass seats are skipped, except a repo's `concordance_seat`. A run stopped because its head moved doesn't count: its seats never finished. The changed files come from GitHub's compare of the two heads. A compare that isn't a plain fast-forward (a rebase, say), lists GitHub's maximum of files or can't be read counts as code, so the run keeps every seat.
- **After a verdict.** If the last run ended `changes` or `approved`, the seats in `after_verdict_skip` are skipped. A review seat is never skipped this way, and neither is a repo's `concordance_seat` (docs/review-merge-checks.md) or a seat whose findings the last run collected (below): it checks the fix itself.

A `final` run is narrowed by the same two rules as any other run.

A plan that would skip every review seat is dropped, and the run keeps all its seats.

## Every finding in one run (issue 577)

By default a WRONG from a `prepass` seat ends the run, so the seats after it never see that head. This makes them run anyway:

```toml
[review]
prepass_findings = "collect"              # "stop" (the default) ends the run at the first WRONG
```

```mermaid
flowchart TD
  C[Pre-pass seat reports] --> W{Any wrong?}
  W -- no --> P[step: passed]
  W -- yes --> S{prepass_findings}
  S -- stop --> E[run: stopped]
  S -- collect --> F[step: found]
  P --> N[next seat]
  F --> N
  N --> V{Reviewer's verdict}
  V -- changes --> X[run: changes]
  V -- approves --> B{Any behaviour finding?}
  B -- yes --> X
  B -- no --> A[run: approved, wording in its reason]
```

A seat with findings ends `found`, and the next one starts. The reviewer gets every report through `{prepass}` and `{prepass_dir}`, and `{notes}` names the seats that found something.

An approval doesn't clear a finding about behaviour. The run then ends `changes`, never reaches the merge gate, and its reason names the seat. A finding about wording doesn't block; it is only named in the reason. The seat says which is which in its counts line:

```
## Verdict
5 claims audited: 3 consistent, 1 wrong (0 behaviour, 1 wording), 1 risky
```

If the brackets are missing, given twice, or don't add up to the wrong count, every wrong item counts as behaviour. A `found` step isn't a passing one, so it doesn't satisfy a repo's `concordance_seat`.

The reviewer can still post an approval on GitHub while a behaviour finding is open. cabal won't merge on it, but a person merging by hand should read the run's reason first.
