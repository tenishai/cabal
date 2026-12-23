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

For the cap, a run's round is 1 plus the PR's earlier heads whose runs are in any state but `canceled` or `failed`, open runs included. A head has one run, so a head counts once however often it is retried.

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
- **After a verdict.** If the last run ended `changes` or `approved`, the seats in `after_verdict_skip` are skipped. A review seat is never skipped this way, and neither is a repo's `concordance_seat` (docs/review-merge-checks.md).

A `final` run is narrowed by the same two rules as any other run.

A plan that would skip every review seat is dropped, and the run keeps all its seats.

A run stopped by a pre-pass seat counts as a round, so a low cap is used up by pre-pass stops as well as verdicts.
