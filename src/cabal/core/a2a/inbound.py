"""The `cabal_` metadata prefix is cabal's own on a task that arrives from the wire (#401).

Callers' metadata reaches personas verbatim, so a caller could set keys cabal acts on:
`cabal_token_budget` raised its own token budget, `cabal_parent_task` placed its task under
any task in the AbortGraph, and `cabal_session_started` skipped the session hooks. Where a
task enters (POST /a2a/tasks, JSON-RPC message/send and message/stream, v1 SendMessage),
every `cabal_*` key a caller may not declare is dropped. cabal stamps its own keys after
this point. `_public_metadata` already reserves the prefix on the way back out.

The operator is the one exception (issue 533). An operator-scope token (`is_operator_token`)
may also declare OPERATOR_DECLARED: `cabal_parent_task`, to put its task under any task
cabal has a `conversations` row for, and `cabal_root_budget`, a token budget for a root
task's whole tree that the meter enforces. `operator_tree` checks them, and every door
refuses a dispatch whose keys don't pass rather than dropping them: an operator who names
a parent or a budget is relying on it. From any other caller both are still dropped.

`cabal_concurrency_key` (issue 535) is operator-only on the same terms: a string naming a
piece of work (ergon sets the PR, `techne-next#241`) of which at most one task may be live.
It is written to `conversations.concurrency_key`; while another task with the same key is
`submitted`, `working` or `input-required`, a detached dispatch waits as a `scheduled` row
and a blocking one is refused (`router.ConcurrencyKeyHeld`). From any other caller it is
dropped, so a non-operator task never waits on a key.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

log = logging.getLogger(__name__)

PREFIX = "cabal_"

#: The `cabal_*` keys a caller may declare. Depth only ever tightens the bound a chain gets
#: (an unreadable value counts as the top, guardrails_builtin.delegation_depth), and an
#: external chain is bounded only if the caller declares it. A trace id is continuity.
#: A not-before time (issue 406) only ever delays the caller's own task; A2A v1
#: SendMessage acts on it, and the router refuses it on every other path.
CALLER_DECLARED = frozenset({"cabal_delegation_depth", "cabal_trace_id", "cabal_not_before"})

#: The `cabal_*` keys only an operator-scope token may declare (issue 533). A run's
#: dispatcher (`ergon run`, ergon's ledger) holds an operator token and uses them to keep
#: every task of a run in one tree with one budget.
#: `cabal_concurrency_key` (issue 535) lets one run hold one live task per piece of work.
#: `cabal_work_issue` (issue 581) claims that plan issue for the task.
OPERATOR_DECLARED = frozenset(
    {"cabal_parent_task", "cabal_root_budget", "cabal_concurrency_key", "cabal_work_issue"}
)

#: Longest `cabal_concurrency_key` accepted: a repo and PR number fit many times over.
CONCURRENCY_KEY_MAX = 200


def inbound_metadata(metadata: dict[str, Any] | None, *, operator: bool = False) -> dict[str, Any]:
    """`metadata` as cabal accepts it from a caller: other keys unchanged, and every
    `cabal_*` key outside CALLER_DECLARED dropped, with one log line naming them. For an
    operator-scope token (`operator=True`), OPERATOR_DECLARED is kept too; the door
    checks it with `operator_tree` before dispatching."""
    if not metadata:
        return {}
    allowed = CALLER_DECLARED | OPERATOR_DECLARED if operator else CALLER_DECLARED
    kept: dict[str, Any] = {}
    dropped: list[str] = []
    for key, value in metadata.items():
        if isinstance(key, str) and key.startswith(PREFIX) and key not in allowed:
            dropped.append(key)
            continue
        kept[key] = value
    if dropped:
        log.info("dropped caller-supplied metadata keys reserved for cabal: %s", ", ".join(sorted(dropped)))
    return kept


class TreeRefused(ValueError):
    """An operator's `cabal_parent_task`, `cabal_root_budget`, `cabal_concurrency_key` or
    `cabal_work_issue` can't be honoured. The door answers it as a bad request, in its own wire form."""


@dataclass(frozen=True)
class Tree:
    """Where an operator's dispatch goes in the task tree (issue 533): the task it is
    recorded under (`conversations.parent_task_id`), and the budget it gets as a root
    (`conversations.root_budget`). `concurrency_key` (issue 535) is checked here with
    them; it stays in the task's metadata, which is where the router and the
    Bookkeeper read it, so it needs no staging. `work_issue` (issue 581) is only checked
    for shape here: whether it can be claimed is decided as the task's row is written."""

    parent: str | None = None
    root_budget: int | None = None
    concurrency_key: str | None = None
    work_issue: str | None = None

    @property
    def empty(self) -> bool:
        """Nothing to stage on the task's row (`Bookkeeper.stage`)."""
        return self.parent is None and self.root_budget is None and self.work_issue is None


async def operator_tree(
    sessionmaker: async_sessionmaker[AsyncSession], metadata: dict[str, Any], *, operator: bool
) -> Tree:
    """The tree placement an operator's (already filtered) `metadata` asks for, or
    TreeRefused. For anyone else it is always empty: their keys were dropped.

    `cabal_parent_task` must name a task with a `conversations` row: a parent cabal never
    recorded would put the task in a tree no read can find. `cabal_root_budget` must be a
    positive integer, and only on a root: the meter reads a budget from the root's row
    alone, so one on a task with a parent would be ignored. `cabal_concurrency_key` must
    be a non-empty string of at most CONCURRENCY_KEY_MAX characters."""
    if not operator:
        return Tree()
    from cabal.core.db import open_session
    from cabal.core.models import Conversation

    parent = metadata.get("cabal_parent_task")
    budget = metadata.get("cabal_root_budget")
    key = metadata.get("cabal_concurrency_key")
    if key is not None and (not isinstance(key, str) or not key.strip() or len(key) > CONCURRENCY_KEY_MAX):
        raise TreeRefused(
            f"cabal_concurrency_key must be a non-empty string of at most {CONCURRENCY_KEY_MAX} characters"
        )
    if parent is not None:
        if not isinstance(parent, str) or not parent:
            raise TreeRefused("cabal_parent_task must be a task id")
        async with open_session(sessionmaker) as session:
            if await session.get(Conversation, parent) is None:
                raise TreeRefused(f"cabal_parent_task {parent!r} is not a task cabal has recorded")
    if budget is not None:
        if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
            raise TreeRefused("cabal_root_budget must be a positive integer (input + output tokens)")
        if parent is not None:
            raise TreeRefused("cabal_root_budget is for a root task; this one has cabal_parent_task")
    issue = metadata.get("cabal_work_issue")
    if issue is not None and (not isinstance(issue, str) or not issue.strip()):
        raise TreeRefused("cabal_work_issue must be the id of a plan's issue")
    return Tree(parent=parent, root_budget=budget, concurrency_key=key, work_issue=issue)
