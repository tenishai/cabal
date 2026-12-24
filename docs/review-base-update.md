# The merge gate's base update (issue 499)

The review engine's merge gate (`ReviewEngine._gate` in `src/cabal/core/review_engine.py`) merges a run approved by a posted APPROVED review once CI is green at the approved head, pinned to that head. It refuses when the base branch has changed, since the merge-base, a file the PR changes (`base_overlap`), because the merged tree is then one nobody reviewed.

Without the base update, that refusal ends the run `unmerged`. Someone then merges the base in, pushes, waits for CI, labels the PR again, and sits through a full review of a head whose own change didn't move. The base update does those steps in the gate, and skips the review when the PR's own diff is unchanged.

## The setting

```toml
[review.repos."owner/name"]
merge = true
update_branch = true   # default false
```

`update_branch` needs `merge`. Config with `update_branch` on and `merge` off fails to load. With the setting off, the gate behaves as before.

## The flow

The run keeps the sha it was approved at, `A`. Its last approving step records the update under `outcome.base_update`: `from` (A), `ref` (the base branch), `base` (the base tip the update was asked against), `requested_at`, `refused` (the refusal text), then `to` (M) and `diff`.

1. **Update.** `base_overlap` refuses `A`. `ReviewEngine._update_branch` reads the base tip (`branch_head`), claims the run (`_claim`), so a cancel during its reads wins, then calls `PUT /repos/{repo}/pulls/{n}/update-branch` with `expected_head_sha: A`. A 422 means a conflict, or a head that is no longer `A`. That, or any other 4xx, ends the run `unmerged` with a comment that says GitHub refused the update. The gate never resolves a conflict. An outage (5xx, 429 or network) is tried again on the next tick, up to `ci_timeout_s`. An outage past that ends the run with its own reason: the call failed for so many seconds, and cabal can't tell whether GitHub updated the branch. When the call succeeds, the gate writes the record and restarts its clock, so the new head gets a full `ci_timeout_s`.
2. **Find M.** GitHub answers 202 and makes the merge commit afterwards. While the head is still `A`, the gate waits. In `ReviewEngine._gate_updated`, the first new head must be a merge commit (`commit_parents`) whose first parent is `A` and whose second parent is the base. The second parent passes if it is the recorded base tip. If it isn't, because the base moved between the tip read and GitHub's merge, it must be reachable from the base branch (`on_branch`: the compare from it to the branch is `ahead` or `identical`). Anything else means someone else pushed, and the run stops with a comment. Once `M` is recorded, a head other than `M` stops the run too.
3. **Does the approval cover M?** `diff_change` compares the PR's own diff at `A` with its diff at `M`. The comparison runs once and is recorded. If the diffs differ, `ReviewEngine._requeue` claims the run and queues an ordinary review of `M` (trigger `base_update`, the same seats) in one transaction, then ends this run `unmerged`, naming the new run. A cancel that landed during the two diff reads wins, and nothing is queued.
4. **CI on M.** This is the same check the gate applies before any merge (`_ci_green`). A red run, or one not finished within `ci_timeout_s` of the update, ends the run.
5. **Reviews.** A change request at `A` or at `M` stops the run. A dismissed approval doesn't: see below.
6. **One update per approval.** `base_overlap` runs again at `M`. If the base moved again under `M`, the run stops; there is no second update.
7. **Merge `M`,** pinned to `M`. The reason reads `merged as <sha> after a base update to <M>, approval at <A>`.

Every stop after step 1 starts leaves the reason as a comment on the PR. The gate's other stops don't comment, as before.

```mermaid
flowchart TD
    R[base_overlap refuses A] -->|update_branch off| U1[unmerged, as before]
    R -->|on| P[PUT update-branch, expected_head_sha A]
    P -->|422 or other 4xx| C1[unmerged + comment]
    P -->|outage past ci_timeout_s| C0[unmerged + comment: outcome unknown]
    P -->|202| W{head?}
    W -->|still A| W
    W -->|merge of the base into A| D{diff at M == diff at A?}
    W -->|anything else| C2[unmerged + comment]
    D -->|no| Q[queue a review of M; unmerged + comment]
    D -->|yes| CI{CI at M}
    CI -->|red or late| C3[unmerged + comment]
    CI -->|green| B{base moved again?}
    B -->|yes| C4[unmerged + comment: one update per approval]
    B -->|no| M[merge M, pinned to M]
```

## Why the diff check is enough

The approval covers the PR's change. "The diff at a head" is GitHub's three-dot compare from the base branch to that head: the diff from their merge-base to the head, which is the PR's Files tab. At `A`, the merge-base is the old one. At `M`, it is the base tip that was merged in. So the two diffs are what the PR changes before the merge and after it.

`diff_change` calls them equal when they have the same files, and each file has the same status, the same old path on a rename, and the same hunk bodies (added, removed and context lines). It doesn't compare hunk headers at all (line numbers, counts or the function context after the closing `@@`), because a base change above a hunk moves the hunk without changing it, and the counts follow from the body. A base change next to a hunk changes its context lines, and the diff then differs.

A file GitHub sent no patch for is compared by its blob sha instead (the compare's `sha` for the file, kept by `pr_diff` as `FileDiff.blob`), along with its status and old path. GitHub sends a binary file with `changes: 0` and no patch, the same shape as a pure rename or a mode change, so the patch fields can't tell them apart. The blob can: a rename or a mode change keeps its blob and stays equal, and a binary whose content differs has a different blob and is a change. The same holds for a text file too large to show, and for a file with a patch on one side only.

What can't be compared counts as a difference, which re-queues a review instead of merging. That covers a file list GitHub cut at 300 files, and a file without a patch whose blob sha GitHub didn't send.

This takes two compare calls and two pull reads per update. It is the cheapest sound check here. Comparing file lists alone isn't enough, since the base touched the PR's files (that is why the gate refused). Comparing blob shas for every file isn't enough either, since a merge that brings base edits into a PR file changes the blob without changing the PR's diff. That is why blobs are compared only where there is no patch to compare. The diff check doesn't catch a merged tree that breaks in a way neither diff shows, such as a new struct field and a test that builds the struct by hand. CI on `M` catches that.

## Known limits

- **Dismissed approvals.** If branch protection dismisses stale approvals, GitHub dismisses the approval at `A` when the update lands. The gate relies on its own record: the approval at `A` was checked just before the update. After the update, only a change request at `A` or `M` stops it. If the branch rule also requires an approving review, GitHub refuses the merge, and the run ends `unmerged` with GitHub's reason.
- **A lost reply on the update call.** If the update landed but its reply was lost, the next tick takes the normal path at `A`. It then stops on the dismissed approval or on the 422 for a moved head. It never merges, and someone labels the PR again.
- **The token.** The update uses the watcher's token, the same one that merges, so it needs no new scope. The merge already needs contents write on the repo, and fork PRs are never merged. The token must not be an Actions `GITHUB_TOKEN`: GitHub doesn't run workflows for commits that token makes, so CI on `M` would never start, and the run would time out.
- **A hand-made merge of the real base.** The parent check refuses a merge into `A` of anything that isn't on the base branch. It can't tell GitHub's merge from one someone made by hand of the same base commit and pushed before the gate's next tick. Such a merge passes only if its diff from the new merge-base equals the PR's diff at `A` file by file (hunk bodies, or blobs where there is no patch). What it can still hide is a hunk moved to an identical context elsewhere in its file, since hunk headers aren't compared. Checking the committer (GitHub's `web-flow`) wouldn't close this, because a merge made in GitHub's web editor has the same committer.
- **Mode changes.** The compare doesn't report a file's mode, and a mode change keeps the blob. A merge that changes only a file's mode is seen only if it changes the file's status in the compare.
- **Docs that cite code by line number** can go stale after the merge even when the diff holds. The gate doesn't run a doc check after the update.
