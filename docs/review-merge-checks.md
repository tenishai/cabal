# Merge gate: closing keywords and concordance (issue 556)

The merge gate (`ReviewEngine._gate`) merges a run approved by a posted APPROVED review once CI is green, the approval still stands and the base hasn't moved under the PR's files. Just before the merge call it also checks the PR's closing lines and, if a repo asks, a concordance pass. Both are ported from tenishai/agents `scripts/fates-merge.sh`. A refusal ends the run `unmerged` with the reason.

## Closing keywords (`check_closing`, on by default)

GitHub closes an issue on merge only when a closing line binds it: a closing keyword (`Closes`, `Fixes`, `Resolves` and their forms) followed by `#N` or `owner/repo#N`, one keyword per issue. Any other form merges without an error and leaves the issue open; techne PR 934 wrote "Closes 🎫techne#831". The gate reads the PR's body and the issues GitHub binds it to close (`closingIssuesReferences`, one GraphQL query) and refuses:

- a line with a closing keyword whose target GitHub didn't bind;
- a bound issue that is already closed, which usually means the body names the wrong number.

Fenced blocks, inline code and HTML comments are skipped, so a quoted or hidden example isn't a closing line. A markdown link after the keyword, `Closes [#12](https://github.com/o/r/issues/12)`, is read by its issue URL, else by its text, and passes if GitHub bound that issue (issue 564). Not caught: `Closes #12, #13` binds only #12, and the check sees one keyword, which did bind.

If a read fails, the run's reason names it: "the PR's closing issues unreadable" for the GraphQL query, "the PR's earlier review runs unreadable" for the concordance check's database read. Like the gate's other reads, a hard HTTP error ends the run `unmerged` at once and anything else is retried until the gate's timeout.

## Concordance (`concordance_seat`, off by default)

agents REVIEW-PROCESS §4 rule 5 asks for a Constance pass before a PR that reached round 3 merges, because the PR body becomes the squash commit message. With `concordance_seat = "constance"`, from a PR's third round on the gate refuses unless that seat passed in a run of the PR at round 2 or later. A round here is a head whose run didn't end `canceled` or `failed`. That includes a run a pre-pass seat stopped on its findings, which the round cap leaves out (docs/review-rounds.md).

Only a passing step counts, so one that ended `found` (docs/review-rounds.md, issue 577) doesn't. Issue 556 also allowed a step whose dissents were answered; cabal has no record of an answer, so that case is left to an operator merging by hand.

Seat narrowing (docs/review-rounds.md) never skips the concordance seat, after a verdict or after a prose-only fix, so the pass can happen, and a `final` run (`--final`) runs it too (issue 566). The seat must be one of the repo's seats (its `seats`, else `[review] seats_default`); cabal refuses to start with one that isn't (issue 562).

```toml
[review.repos."owner/name"]
merge = true
check_closing = true          # the default
concordance_seat = "constance"
```
