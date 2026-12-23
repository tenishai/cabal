# Merge gate: closing keywords and concordance (issue 556)

The merge gate (`ReviewEngine._gate`) merges an approved run once CI is green, the approval still stands and the base hasn't moved under the PR's files. Just before the merge call it also checks the PR's closing lines and, if a repo asks, a concordance pass. Both are ported from tenishai/agents `scripts/fates-merge.sh`. A refusal ends the run `unmerged` with the reason.

## Closing keywords (`check_closing`, on by default)

GitHub closes an issue on merge only when a closing line binds it: a closing keyword (`Closes`, `Fixes`, `Resolves` and their forms) followed by `#N` or `owner/repo#N`, one keyword per issue. Any other form merges without an error and leaves the issue open; techne PR 934 wrote "Closes 🎫techne#831". The gate reads the PR's body and the issues GitHub binds it to close (`closingIssuesReferences`, one GraphQL query) and refuses:

- a line with a closing keyword whose target GitHub didn't bind;
- a bound issue that is already closed, which usually means the body names the wrong number.

Fenced blocks and inline code are skipped, so a quoted example isn't a closing line. Not caught: `Closes #12, #13` binds only #12, and the check sees one keyword, which did bind.

## Concordance (`concordance_seat`, off by default)

agents REVIEW-PROCESS §4 rule 5 asks for a Constance pass before a PR that reached round 3 merges, because the PR body becomes the squash commit message. With `concordance_seat = "constance"`, from a PR's third round on the gate refuses unless that seat passed in a run of the PR at round 2 or later. Rounds count heads, as the round cap does (docs/review-rounds.md).

Only a passing step counts. Issue 556 also allowed a step whose dissents were answered; cabal has no record of an answer, so that case is left to an operator merging by hand.

Seat narrowing (docs/review-rounds.md) never skips the concordance seat, after a verdict or after a prose-only fix, so the pass can happen. The final round (`--final`) runs review seats only, so a PR whose concordance seat never passed after round 1 is refused at the gate; merge it by hand once it has.

```toml
[review.repos."owner/name"]
merge = true
check_closing = true          # the default
concordance_seat = "constance"
```
