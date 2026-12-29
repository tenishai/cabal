# Plans that outlive one run

A plan is a goal split into issues. An agent or a person proposes it, a person approves it, and agents
then work through the issues. It is kept in cabal's database, so it is still there after a restart or
after the run that made it has ended (issue 581).

## Propose and approve

```sh
cbl work propose plan.json     # store it; nothing starts
cbl work show <plan> --full    # every word an approval covers
cbl work approve <plan>        # shows it again and asks you to type "approve"
cbl work list                  # plans, newest first
cbl work history <plan>        # everything that happened to it
```

`plan.json`:

```json
{
  "title": "Rate limits",
  "goal": "A caller that sends too much is told to wait.",
  "issues": [
    {
      "key": "limiter",
      "title": "Add the limiter",
      "brief": "What to build, and where.",
      "acceptance": [{"text": "The 11th call in a second gets 429", "verify": "tests/test_limit.py"}],
      "non_goals": ["limits per route"],
      "repo": "owner/name",
      "files": ["src/limit.py"],
      "done_kind": "pr_merged"
    },
    {
      "key": "docs",
      "title": "Document it",
      "brief": "One section in the reference.",
      "acceptance": [{"text": "The page builds", "verify": "make docs"}],
      "done_kind": "check",
      "done_check": "make docs",
      "needs": ["limiter"]
    }
  ]
}
```

- `needs` names keys in the same plan, or ids of issues already stored. A circle is refused.
- `done_kind` is `pr_merged` (the issue's pull request, in `repo`) or `check` (`done_check` exits 0). Only
  that exact command counts.
- Two issues of one plan, in the same repo, that list the same file must run one after the other, through `needs`.
- A field cabal doesn't know is refused.

A plan's text can't be changed. To revise a proposal, propose again with `--replaces <plan>`. For more work
after approval, propose another plan; its issues can need issues in the first one.

An approval names a digest of the text you were shown. If the stored text is different, it is refused.

## Where an issue can go

| State | Means | Next |
|---|---|---|
| `open` | Not being worked on. `ready` when everything it needs is done and the plan is approved and not paused | `claimed`, `blocked`, `done`, `dropped` |
| `claimed` | One task holds it | `in_review`, `open`, `blocked` |
| `in_review` | The task finished; the work isn't accepted yet | `claimed` (a fix), `blocked`, `done`, `dropped` |
| `blocked` | Someone has to act; it says who and why | `open`, `done`, `dropped` |
| `done`, `dropped` | Final | |

```sh
cbl work unblock <issue> --note "the runner is fixed"   # failed tries go back to zero
cbl work drop <issue> --why "not needed"                # what needs it is blocked until you decide
cbl work abandon <plan> --why "changed our minds"
cbl work resume <plan>                                  # after a pause
```

## Start an issue

Send a task with the issue's id in its metadata, using an operator token:

```sh
cbl dispatch wright-1 "Do the issue." --detach --metadata '{"cabal_work_issue": "<issue>"}'
```

Sending the task is what claims the issue. Both are saved in one step, so if two callers try at once, one
gets it and the other is told which task holds it, and nothing is sent. A scheduled task holds its issue from
the moment it is scheduled. A task that stops to wait and is continued later keeps its issue.

The task gives the issue up when it settles, meaning it has ended and so has every task under it:

| The task | The issue becomes | Counts as |
|---|---|---|
| completed | `in_review` | |
| failed, or was rejected | `open`, or `blocked` on the third | a failed try |
| was canceled, or cut off by a cabal restart | `open` | nothing |
| was never sent, or no model answered it | `open` | an outage |

Three outages in a row, across the whole plan, pause it: something is broken that another try won't fix.
A completed or failed task sets that count back to zero. "No model answered" is known only for agents behind
cabal's meter (`[meter.agents]`); for any other agent it counts as a failed try.

A task that is waiting for an answer (`input-required`) keeps its issue.

`cbl work show` lists why each counted try failed, and what the issue's own tasks have spent in input and
output tokens, as far as the meter saw. Tasks they started in turn aren't included.

## When an issue is done

An issue with `done_kind` `pr_merged` is done when its pull request is merged, whoever merges it. Record the
pull request first, with the branch it comes from:

```sh
curl -X POST "$CABAL_URL/work/issues/<issue>/pr" -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" -d '{"pr": 7, "branch": "feat/limiter"}'
```

cabal then asks GitHub about it every minute, with the token named by `[review] github_token_env`
(`CABAL_GITHUB_TOKEN`). Without a token GitHub answers only for public repos, and only 60 times an hour, which
one waiting issue uses up. With more, the calls run out and a merge can go unseen until the next hour starts, so set a
token or raise `[work] poll_seconds`. A
pull request blocks its `in_review` issue, with the reason, when it was closed without a merge, comes from
another branch, was merged before the plan was approved, or isn't there as far as GitHub tells cabal (a wrong
number, or a token that can't read the repo). If GitHub can't be reached, nothing changes and cabal looks again.

An issue with `done_kind` `check` is done when a caller reports that `done_check` exited 0
(`POST /work/issues/<issue>/check`). cabal doesn't run it. The report must carry the exact command from the
plan, the commit it ran at and a digest of its output, and only an operator token may send it.

A plan is done when every issue is done or dropped, and at least one is done.

## Who acts next

`cbl work show` gives each issue a `next` line: who, and why. `lead` is whoever runs the plan, `review` is
whoever decides on the pull request, and `operator` is you. It can also be `nobody`, when the issue waits for
other issues, or a name: the agent working on it, or whoever a blocked issue or a paused task waits for.

To be told when something waits for you, name a command in `identity.toml`:

```toml
[work]
poll_seconds = 60
notify_command = ["/usr/local/bin/tell-me"]
```

It runs once for each plan that waits for approval, each paused plan and each blocked issue, with this on
stdin. If it doesn't exit 0 it runs again at the next look. If cabal stops just after the command ran, it can
run a second time for the same thing.

```json
{"plan": {"id": "...", "title": "Rate limits"}, "issue": {"id": "...", "title": "Add the limiter"},
 "who": "operator", "why": "3 tries failed; the last one: tests hang"}
```

`issue` is null when it is about the whole plan.

## Who may do what

| Caller | May |
|---|---|
| Operator token | Everything here |
| `work-propose` token | Propose, read, and replace a proposal it made, naming the same `agent` (or none) as the first time |
| Any other token | Nothing |

Make a planner's token with `cbl token mint-service --sub service:my-planner --scope work-propose`.

**An approval is as safe as your operator token.** `cbl work approve` needs a terminal, which stops an agent
that runs it by accident. It doesn't stop a program that can read `$CABAL_HOME/token`, because that program
can call the API as you. An agent that runs under your own account, outside a container, can read that file.
`cbl work history` shows who approved each plan.

## The record

`work_events` holds every change with who made it. The database refuses to edit or delete a row there, and
the current state can be rebuilt from it.

Plans live only in cabal's database, so back that up. By default it is the SQLite file `data/cabal.db` in
cabal's home (`$CABAL_HOME`, or `~/.cabal`), or in the directory cabal starts from if its state is there.
`[cabal] data_dir` doesn't move it. `CABAL_DB_URL` does.

```sh
sqlite3 ~/.cabal/data/cabal.db ".backup plans-backup.db"   # safe while cabal runs
```

Check that the path exists first: `sqlite3` makes an empty database at one that doesn't. Copying the file
itself can miss recent writes. With Postgres, use `pg_dump`.
`cbl work show <plan> --json` saves one plan as text.
