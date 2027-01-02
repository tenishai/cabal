# cabal

**One place on your own machine that connects your AI agents, decides who may call whom, and keeps their keys.**

[![CI](https://github.com/tenishai/cabal/actions/workflows/test.yml/badge.svg)](https://github.com/tenishai/cabal/actions/workflows/test.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/tenishai/cabal/blob/main/LICENSE)
[![PyPI](https://img.shields.io/pypi/v/tenish-cabal)](https://pypi.org/project/tenish-cabal/)

> **Status: early.** Settings and routes still change between releases, and the
> [changelog](https://github.com/tenishai/cabal/blob/main/CHANGELOG.md) says what to do when you upgrade.

![You or another agent sends a task to cabal. cabal checks who may call whom, logs it and holds the keys, then passes it to a persona running inside it or to another agent over A2A.](https://raw.githubusercontent.com/tenishai/cabal/main/docs/images/cabal.svg)

cabal is a daemon you host yourself. Agents reach each other through it over
[A2A](https://a2a-protocol.org/), an open protocol for agents, so no agent needs another's address or password.

> **Part of [Tenish](https://tenish.ai).** cabal runs on its own. To run agents with every piece wired
> together, install [bento](https://github.com/tenishai/bento) (one container, on your computer) or
> [stack](https://github.com/tenishai/stack) (your cluster).

## What it does

- **Passes work between agents.** Send a task from the command line or over HTTP. It goes to a persona inside
  cabal or to an agent running elsewhere, now or at a set time.
- **Decides who may call whom.** cabal issues the tokens your agents call with, checks one on every hop, and
  logs the hop.
- **Keeps the keys.** Credentials for your agents' tools are stored encrypted, and the tool
  gateway fetches one when a tool needs it.
- **Runs pull request reviews.** It takes a pull request through your review agents in order, and can merge
  it once they approve and CI is green. Off until you turn it on.
- **Shows what's happening.** `cbl status`, `cbl tasks` and `cbl tail` list the agents, the running work and
  events as they happen.

## Install

You need Python 3.12 or later.

```sh
pip install tenish-cabal
```

## Quick start

```sh
export CABAL_MASTER_KEY=$(python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")
export CABAL_OPERATOR_ID=alice     # your name; keep the key above, stored secrets can't be read without it
cbl daemon up                      # listens on 127.0.0.1:7400 and logs a login code

# in a second terminal, within 5 minutes
cbl login --code <CODE>
cbl dispatch echo "hello cabal"
```

You should see `[completed] echo: hello cabal`. The echo agent needs no model. Next, add a
[persona](https://github.com/tenishai/cabal/blob/main/docs/reference.md#configuration-identitytoml) that uses one, or
[connect an agent you already run](https://github.com/tenishai/cabal/blob/main/docs/outside-agents.md).

Working with an AI agent? Have it run `cbl guide welcome`, which explains cabal, every option and how to install it.

## Works with

Each of these is optional.

| Project | What it adds |
|---|---|
| [liminal](https://github.com/tenishai/liminal) | Tools for your personas, through one gateway |
| [techne](https://github.com/tenishai/techne) | Memory, and search over your documents and code |
| [daedalus](https://github.com/tenishai/daedalus) | Agents you build, which cabal sends work to |
| [ergon](https://github.com/tenishai/ergon) | A ready-made team that writes and reviews code, run on cabal |

## Documentation

| | |
|---|---|
| [Reference](https://github.com/tenishai/cabal/blob/main/docs/reference.md) | What works, Docker Compose, configuration, recovery, operator tools |
| [Outside agents](https://github.com/tenishai/cabal/blob/main/docs/outside-agents.md) | Let an agent cabal doesn't own call yours |
| [Review rules](https://github.com/tenishai/cabal/blob/main/docs/review-rules.md), [rounds](https://github.com/tenishai/cabal/blob/main/docs/review-rounds.md), [merge checks](https://github.com/tenishai/cabal/blob/main/docs/review-merge-checks.md) | How pull request reviews run and merge |
| [Plans](https://github.com/tenishai/cabal/blob/main/docs/work-plans.md) | Work that outlives one run: propose, approve, follow |
| [Architecture](https://github.com/tenishai/cabal/blob/main/docs/architecture.md) | The design, in one diagram |
| [Security](https://github.com/tenishai/cabal/blob/main/SECURITY.md) | What cabal protects, what it doesn't, and how to report a problem |
| [Contributing](https://github.com/tenishai/cabal/blob/main/CONTRIBUTING.md) | Tests, pull requests, the DCO, and how this was built |

Questions and feedback: [open an issue](https://github.com/tenishai/cabal/issues).

## License

MIT. Copyright (c) 2026 tenish and the cabal contributors. See [LICENSE](https://github.com/tenishai/cabal/blob/main/LICENSE).
