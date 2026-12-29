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
- Two issues in one repo that list the same file must run one after the other, through `needs`.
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

After three failed tries an issue is blocked. A task that was stopped, or never reached a working agent,
isn't a failed try. Three of the second kind in a row pause the plan.

## Who may do what

| Caller | May |
|---|---|
| Operator token | Everything here |
| `work-propose` token | Propose, read, and replace its own proposals |
| Any other token | Nothing |

Make a planner's token with `cbl token mint-service --sub service:my-planner --scope work-propose`.

**An approval is as safe as your operator token.** `cbl work approve` needs a terminal, which stops an agent
that runs it by accident. It doesn't stop a program that can read `$CABAL_HOME/token`, because that program
can call the API as you. An agent that runs under your own account, outside a container, can read that file.
`cbl work history` shows who approved each plan.

## The record

`work_events` holds every change with who made it. The database refuses to edit or delete a row there, and
the current state can be rebuilt from it.
