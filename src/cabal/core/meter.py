"""The token meter for federated agents (cabal issue 394, part 2).

A federated agent (a daedalus worker started by ergon) makes its model calls in
its own process, so cabal never saw what it spent, only what it said it spent.
With `[meter]` on, ergon points the agent's model base URL at
`<cabal>/meter/<key>`, and each call passes through here:

    agent --POST /meter/<key>/v1/messages--> cabal --forward--> upstream
          <------------- response, unchanged but decompressed -----

The key names the agent (identity.toml keeps only its SHA-256). The agent's
running task, from `RunningTasks`, names what the call is charged to. The
task's root is found by walking `conversations.parent_task_id` up from the
task's row (issue 533), cached per task, so a task still finds its root after
the root task has ended. A task with no row, or a row with no parent and no
`root_budget`, falls back to following the verified caller up the running
list, as before. The
usage is read from the response: Anthropic's `message_start` and
`message_delta` stream events or a JSON body's `usage`, and OpenAI's `usage`
block. Only input and output tokens are charged; cache tokens are recorded and
never charged (Rich, 2026-11-16).

A successful call whose response carries no usage the meter can read (no
`usage` block, a body over the cap) is counted in `unmeasured_calls` and, where
a task or root budget applies, charged `[meter] unmeasured_charge` tokens
instead of nothing (issue 474). Anthropic's Messages API always reports usage
(`message_start` and `message_delta` when streaming, the body's `usage`
otherwise), so Claude Code's calls are measured; a stream that ends in an
`error` event, a non-2xx answer and `count_tokens` are not unmeasured calls.

PASS-THROUGH ONLY. The agents run on the operator's own logins, and Anthropic's
terms allow a gateway that forwards `Authorization` and `anthropic-beta`
unchanged. The meter never reads, logs, stores, adds or swaps a credential.

An agent running two tasks at once can't have a call pinned to either, so the
call is forwarded, counted in the agent's `ambiguous` row, and charged to
nothing (Rich, 2026-11-16: no refusal of a second task). A call while the agent
runs nothing is counted as `unattributed`.

A root may carry its own budget for its whole tree (`conversations.root_budget`,
set by an operator's `cabal_root_budget`, issue 533). A call charged to such a
root is refused once the input and output tokens of every `meter_spend` row
charged to it, plus the calls settled since those were read, reach the budget.
The sum is read from the table once per root and kept up to date in memory, so
the budget holds after the root task ends and after a restart, and it applies
with or without `task_budget` (measure-only mode included). The config's
`task_budget` and `root_budget` work as before, on the running-list root.

With `task_budget` set, a task whose budget is spent has its calls refused with
a 400 `invalid_request_error`: measured on Claude Code 2.1.325, a 400 stops it at
once, while 429 and 5xx are retried for about three minutes. The check is made
before a call and the spend settled when its response ends, so it is not a hard
cap: every call in flight when the budget runs out was already admitted, and the
task can overrun by what all of those calls spend. A task that had a call
refused ends `failed` with `cabal_reason_code` 702 (CODE_BUDGET_EXHAUSTED),
whatever the agent reported (issue 444): the Bookkeeper asks `end_reason` as
it writes the task's end.

The key travels in the URL path, so `install_access_log_filter` redacts it from
uvicorn's access log; identity.toml keeps only its SHA-256.

Declared state, in the shape cabal issue 260 asks for:
    what: per-task budgets (an own BudgetGuard, in memory), `meter_spend` rows,
          and caches of each running task's persisted root and each budgeted
          root's budget and spend (in memory, rebuilt from the rows on a miss)
    written by: the /meter route (calls), RunningTasks.on_remove (task end)
    reason: measure what federated workers spend instead of trusting their reports
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import httpx
import structlog
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.requests import Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from cabal.config.identity import MeterConfig
from cabal.core.a2a.codes import CODE_BUDGET_EXHAUSTED, CabalReason
from cabal.core.db import open_session
from cabal.core.llm.budget import BudgetExhaustedError, BudgetGuard
from cabal.core.models import Conversation, MeterSpend
from cabal.core.running import RunningTask, RunningTasks, _subject_agents

log = structlog.get_logger(__name__)

KIND_TASK = "task"
KIND_UNATTRIBUTED = "unattributed"
KIND_AMBIGUOUS = "ambiguous"

#: Not forwarded either way. `accept-encoding` is replaced with `identity` so the
#: upstream answers uncompressed; a compressed body passed on with its header
#: dropped breaks Claude Code ("JSON Parse error: Unrecognized token").
_HOP = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-connection",
        "transfer-encoding",
        "te",
        "trailer",
        "upgrade",
        "content-length",
        "content-encoding",
        "accept-encoding",
    }
)
#: The most of a non-streamed body kept for reading its usage.
_JSON_CAP = 16 * 1024 * 1024
#: How far up the running list, or the persisted parent chain, a root is looked for.
_ROOT_DEPTH = 16


_METER_PATH = re.compile(r"(/meter/)[^/?\s]+")


def redact_meter_key(path: str) -> str:
    """`/meter/<key>/...` with the key replaced, for anything that logs a path."""
    return _METER_PATH.sub(r"\1<key>", path)


class MeterKeyFilter(logging.Filter):
    """Redacts meter keys from uvicorn's access log lines, whose args are
    (client, method, path, http_version, status)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], redact_meter_key(args[2]), *args[3:])
        return True


def install_access_log_filter() -> None:
    """Add MeterKeyFilter to uvicorn's access logger, once."""
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, MeterKeyFilter) for f in access.filters):
        access.addFilter(MeterKeyFilter())


def key_sha256(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


@dataclass
class Usage:
    input: int = 0
    output: int = 0
    cache_write: int = 0
    cache_read: int = 0

    @property
    def charged(self) -> int:
        """What counts against a budget: input and output, never cache."""
        return self.input + self.output

    def take_max(self, other: Usage) -> None:
        """Anthropic's stream repeats counts cumulatively (`message_start`, then
        `message_delta`), so the largest value seen for each field is the total."""
        self.input = max(self.input, other.input)
        self.output = max(self.output, other.output)
        self.cache_write = max(self.cache_write, other.cache_write)
        self.cache_read = max(self.cache_read, other.cache_read)


def _int(value: Any) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def usage_from_block(block: Any) -> Usage | None:
    """A `usage` object in either shape. Anthropic's `input_tokens` already
    excludes cache tokens. OpenAI's `prompt_tokens` includes the cached ones,
    so they are taken out of input and counted as cache reads."""
    if not isinstance(block, dict):
        return None
    if "input_tokens" in block or "output_tokens" in block:
        return Usage(
            input=_int(block.get("input_tokens")),
            output=_int(block.get("output_tokens")),
            cache_write=_int(block.get("cache_creation_input_tokens")),
            cache_read=_int(block.get("cache_read_input_tokens")),
        )
    if "prompt_tokens" in block or "completion_tokens" in block:
        details = block.get("prompt_tokens_details")
        cached = _int(details.get("cached_tokens")) if isinstance(details, dict) else 0
        prompt = _int(block.get("prompt_tokens"))
        return Usage(
            input=max(0, prompt - cached),
            output=_int(block.get("completion_tokens")),
            cache_read=cached,
        )
    return None


def usage_from_event(obj: Any) -> Usage | None:
    """The usage in one parsed JSON body or stream event, if it has any."""
    if not isinstance(obj, dict):
        return None
    if obj.get("type") == "message_start" and isinstance(obj.get("message"), dict):
        return usage_from_block(obj["message"].get("usage"))
    return usage_from_block(obj.get("usage"))


class UsageReader:
    """Reads the usage out of a response as its bytes pass through."""

    def __init__(self, content_type: str) -> None:
        self.stream = "event-stream" in content_type
        self.usage = Usage()
        self.seen = False
        #: An Anthropic `error` event or body was read: the call failed, so
        #: no usage is expected (issue 474).
        self.errored = False
        self._buf = bytearray()
        self._capped = False

    def feed(self, chunk: bytes) -> None:
        if self.stream:
            self._buf.extend(chunk)
            while (nl := self._buf.find(b"\n")) != -1:
                line = bytes(self._buf[:nl]).strip()
                del self._buf[: nl + 1]
                self._line(line)
        elif not self._capped:
            self._buf.extend(chunk)
            if len(self._buf) > _JSON_CAP:
                self._capped = True
                self._buf.clear()

    def _line(self, line: bytes) -> None:
        if not line.startswith(b"data:"):
            return
        data = line[5:].strip()
        if not data or data == b"[DONE]":
            return
        try:
            self._take(json.loads(data))
        except ValueError:
            return

    def _take(self, obj: Any) -> None:
        if isinstance(obj, dict) and obj.get("type") == "error":
            self.errored = True
        found = usage_from_event(obj)
        if found is not None:
            self.seen = True
            self.usage.take_max(found)

    def finish(self) -> Usage | None:
        if self.stream:
            if self._buf:
                self._line(bytes(self._buf).strip())
                self._buf.clear()
        elif self._buf and not self._capped:
            try:
                self._take(json.loads(bytes(self._buf)))
            except ValueError:
                pass
        return self.usage if self.seen else None


@dataclass(frozen=True)
class Charge:
    """Who a call is charged to. `root_id` is the root the spend row is
    charged to: the persisted one when there is one (issue 533).
    `budget_root` is the running-list root, which the config's
    `task_budget`/`root_budget` are kept against, as before issue 533."""

    agent: str
    kind: str
    task_id: str = ""
    root_id: str | None = None
    budget_root: str | None = None


@dataclass(frozen=True)
class TreeRoot:
    """A task's root found from the persisted parent chain (issue 533)."""

    root_id: str
    root_budget: int | None


async def persisted_root(session: AsyncSession, task_id: str) -> TreeRoot | None:
    """Walk `conversations.parent_task_id` up from `task_id`, at most
    _ROOT_DEPTH steps. None when the task has no row, or has no parent and no
    `root_budget` of its own: the persisted chain says nothing about it then.
    A parent with no row (an in-process leg cabal didn't record) is the root."""
    seen = {task_id}
    current = task_id
    budget: int | None = None
    moved = False
    for _ in range(_ROOT_DEPTH):
        found = (
            await session.execute(
                select(Conversation.parent_task_id, Conversation.root_budget).where(
                    Conversation.task_id == current
                )
            )
        ).first()
        if found is None:
            if not moved:
                return None
            budget = None
            break
        parent, budget = found
        if not parent or parent in seen:
            break
        seen.add(parent)
        current = parent
        moved = True
    if not moved and budget is None:
        return None
    return TreeRoot(current, budget)


async def root_spend(session: AsyncSession, root_id: str) -> dict[str, int]:
    """What the `meter_spend` rows charged to `root_id` add up to."""
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(MeterSpend.input_tokens), 0),
                func.coalesce(func.sum(MeterSpend.output_tokens), 0),
                func.coalesce(func.sum(MeterSpend.cache_write_tokens), 0),
                func.coalesce(func.sum(MeterSpend.cache_read_tokens), 0),
                func.coalesce(func.sum(MeterSpend.calls), 0),
                func.coalesce(func.sum(MeterSpend.refused_calls), 0),
                func.coalesce(func.sum(MeterSpend.unmeasured_calls), 0),
            ).where(MeterSpend.root_id == root_id)
        )
    ).one()
    keys = (
        "input_tokens", "output_tokens", "cache_write_tokens", "cache_read_tokens",
        "calls", "refused_calls", "unmeasured_calls",
    )
    return {k: int(v) for k, v in zip(keys, row, strict=True)}


def _is_count_tokens(path: str) -> bool:
    """Anthropic's token-counting call (`/v1/messages/count_tokens`): free, and
    its body has no `usage` block, so it is never an unmeasured model call."""
    return path.split("?", 1)[0].rstrip("/").endswith("count_tokens")


def _error(message: str, status: int = 400) -> JSONResponse:
    """Anthropic's error shape; OpenAI clients read `error.message` from it too."""
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    return JSONResponse(body, status_code=status)


class Meter:
    def __init__(
        self,
        config: MeterConfig,
        running: RunningTasks,
        sessionmaker: async_sessionmaker[AsyncSession],
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.config = config
        self.running = running
        self.sessionmaker = sessionmaker
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(connect=10.0, read=900.0, write=60.0, pool=10.0)
        )
        self._owns_client = client is None
        # Its own guard, so a task id here never meets one of the in-process
        # personas' budgets (app.state.budget_guard).
        self.budget = BudgetGuard()
        self._by_hash = {a.key_sha256: (name, a.upstream) for name, a in config.agents.items()}
        #: task id -> root id, for tasks whose budget is open (root == task: no leg).
        self._open: dict[str, str] = {}
        #: Roots given `root_budget` here, dropped when the root task ends.
        self._roots: set[str] = set()
        #: task id -> its persisted root, or None for a row that names none
        #: (issue 533). Kept while the task runs; a row's parent never changes.
        self._tree_root: dict[str, TreeRoot | None] = {}
        #: root id -> input + output tokens charged to it, for roots with a
        #: persisted budget: the rows' sum when first read, plus every call
        #: settled here since.
        self._root_spent: dict[str, int] = {}
        #: task id -> the last refusal of one of its calls (issue 444), until the task ends.
        self._refused: dict[str, str] = {}
        self._write_lock = asyncio.Lock()
        self._pending: set[asyncio.Task[None]] = set()
        running.on_remove.append(self.task_ended)

    async def aclose(self) -> None:
        if self._pending:
            await asyncio.gather(*self._pending, return_exceptions=True)
        if self._owns_client:
            await self.client.aclose()

    # -- who --------------------------------------------------------------

    def agent_for(self, key: str) -> tuple[str, str] | None:
        """(agent, upstream) for a key, or None."""
        digest = key_sha256(key)
        for known, found in self._by_hash.items():
            if hmac.compare_digest(known, digest):
                return found
        return None

    def _tasks_of(self, sub: str) -> list[RunningTask]:
        """The running tasks of an agent, by name or token subject (`agent:<name>`)."""
        names = _subject_agents(sub)
        return [t for t in self.running.list() if t.target_agent in names]

    def root_of(self, task: RunningTask) -> str:
        """Follow the task up the running list: to the task cabal stamped as its
        parent, else to the one task its verified caller is running. Stops where
        neither is known, or at a caller running several tasks."""
        seen = {task.task_id}
        current = task
        for _ in range(_ROOT_DEPTH):
            parent: RunningTask | None = None
            if current.parent_task:
                parent = self.running.get(current.parent_task)
            elif current.caller_agent:
                callers = self._tasks_of(current.caller_agent)
                if len(callers) == 1:
                    parent = callers[0]
            if parent is None or parent.task_id in seen:
                break
            seen.add(parent.task_id)
            current = parent
        return current.task_id

    def charge_for(self, agent: str) -> Charge:
        tasks = self._tasks_of(agent)
        if not tasks:
            return Charge(agent, KIND_UNATTRIBUTED)
        if len(tasks) > 1:
            return Charge(agent, KIND_AMBIGUOUS)
        task = tasks[0]
        root = self.root_of(task)
        return Charge(agent, KIND_TASK, task.task_id, root, budget_root=root)

    async def _tree_root_of(self, task_id: str) -> TreeRoot | None:
        if task_id in self._tree_root:
            return self._tree_root[task_id]
        async with open_session(self.sessionmaker) as session:
            if await session.get(Conversation, task_id) is None:
                return None  # no row yet: not cached, a later call looks again
            found = await persisted_root(session, task_id)
        if self.running.get(task_id) is not None:  # dropped again in task_ended
            self._tree_root[task_id] = found
        return found

    async def resolve(self, charge: Charge) -> tuple[Charge, int | None]:
        """The charge with its persisted root (issue 533), and that root's
        budget. A task the persisted chain says nothing about keeps its
        running-list root and has no root budget."""
        if charge.kind != KIND_TASK:
            return charge, None
        found = await self._tree_root_of(charge.task_id)
        if found is None:
            return charge, None
        return replace(charge, root_id=found.root_id), found.root_budget

    async def admit_root(self, charge: Charge, budget: int | None) -> str | None:
        """None if the root's own budget (issue 533) lets the call go, else why not."""
        if budget is None or charge.root_id is None:
            return None
        root = charge.root_id
        if root not in self._root_spent:
            async with open_session(self.sessionmaker) as session:
                spend = await root_spend(session, root)
            # Another call may have read it while this one waited. An unmeasured
            # call counts at the configured charge (issue 474).
            charged = (
                spend["input_tokens"] + spend["output_tokens"]
                + spend["unmeasured_calls"] * self.config.unmeasured_charge
            )
            self._root_spent.setdefault(root, charged)
        spent = self._root_spent[root]
        if spent >= budget:
            return (
                f"cabal meter: root task {root!r} has spent its token budget "
                f"({spent} of {budget} input + output tokens)"
            )
        return None

    # -- budget -----------------------------------------------------------

    def admit(self, charge: Charge) -> str | None:
        """None if the call may go, else why it is refused."""
        if charge.kind != KIND_TASK or self.config.task_budget is None:
            return None
        task, root = charge.task_id, charge.budget_root or charge.task_id
        if task not in self._open:
            try:
                self._open_budget(task, root)
            except BudgetExhaustedError as exc:
                return f"cabal meter: {exc}"
        left = self.budget.remaining(task)
        if left <= 0:
            # A metered root draws on root_budget, not a task_budget of its own.
            limit = (
                self.config.root_budget
                if self.config.root_budget is not None and self._open[task] == task
                else self.config.task_budget
            )
            return (
                f"cabal meter: task {task!r} has spent its token budget "
                f"({limit} input + output tokens)"
            )
        return None

    def _open_budget(self, task: str, root: str) -> None:
        allotment = self.config.task_budget
        assert allotment is not None
        if self.config.root_budget is not None:
            # The root's budget is set once, by whichever of its tasks calls first,
            # and kept after: a metered root's own calls draw on it too (part 1's
            # `affordable_legs(keep=)`), never on a task_budget of their own.
            if not self.budget.has_budget(root):
                self.budget.set_budget(root, self.config.root_budget)
                self._roots.add(root)
            if root != task:
                self.budget.open_leg(task, root, allotment)
        else:
            self.budget.set_budget(task, allotment)
        self._open[task] = root
        log.info("meter.budget_opened", task_id=task, root_id=root, allotment=allotment)

    def end_reason(self, task_id: str) -> CabalReason | None:
        """CODE_BUDGET_EXHAUSTED for a task whose calls were refused here (issue
        444), so a metered leg that stopped on a refusal fails as an in-process
        one does (`agents/primus.py`). Asked by the Bookkeeper as the task's end
        is written, which is before `task_ended` forgets it."""
        why = self._refused.get(task_id)
        if why is None:
            return None
        return CabalReason(code=CODE_BUDGET_EXHAUSTED, message=why)

    def task_ended(self, task: RunningTask) -> None:
        self._refused.pop(task.task_id, None)
        self._tree_root.pop(task.task_id, None)
        root = self._open.pop(task.task_id, None)
        if root is not None:
            if root != task.task_id and root in self._roots:
                self.budget.close_leg(task.task_id)
            else:
                self.budget.reset(task.task_id)
        if task.task_id in self._roots:
            self._roots.discard(task.task_id)
            self.budget.reset(task.task_id)
        if task.target_agent in self.config.agents:
            self._spawn(self._close_row(task.target_agent, task.task_id))

    # -- forwarding -------------------------------------------------------

    async def forward(self, agent: str, upstream: str, path: str, request: Request) -> Response:
        url = upstream.rstrip("/") + "/" + path
        if request.url.query:
            url += "?" + request.url.query
        headers = [(k, v) for k, v in request.headers.items() if k.lower() not in _HOP]
        headers.append(("accept-encoding", "identity"))
        body = await request.body()
        # Only POSTs are model calls; Claude Code also probes the base with GET and HEAD.
        metered = request.method == "POST"
        charge = self.charge_for(agent) if metered else None
        if charge is not None:
            charge, root_budget = await self.resolve(charge)
            refusal = await self.admit_root(charge, root_budget) or self.admit(charge)
            if refusal is not None:
                log.warning("meter.refused", agent=agent, task_id=charge.task_id, reason=refusal)
                if charge.kind == KIND_TASK:
                    self._refused[charge.task_id] = refusal
                self._spawn(self._record(charge, None, refused=True))
                return _error(refusal)
        try:
            upstream_req = self.client.build_request(
                request.method, url, headers=headers, content=body
            )
            resp = await self.client.send(upstream_req, stream=True)
        except httpx.HTTPError as exc:
            log.warning("meter.upstream_failed", agent=agent, error=type(exc).__name__)
            return _error(f"cabal meter: upstream unreachable ({type(exc).__name__})", status=502)
        out_headers = {k: v for k, v in resp.headers.items() if k.lower() not in _HOP}
        reader = UsageReader(resp.headers.get("content-type", ""))

        async def relay() -> AsyncIterator[bytes]:
            try:
                async for chunk in resp.aiter_bytes():
                    if charge is not None:
                        reader.feed(chunk)
                    yield chunk
            finally:
                await resp.aclose()
                if charge is not None:
                    usage = reader.finish()
                    log.debug(
                        "meter.call",
                        agent=agent,
                        kind=charge.kind,
                        task_id=charge.task_id,
                        status=resp.status_code,
                        usage=None if usage is None else usage.__dict__,
                    )
                    unmeasured = (
                        usage is None
                        and 200 <= resp.status_code < 300
                        and not reader.errored
                        and not _is_count_tokens(path)
                    )
                    charged = usage.charged if usage is not None else 0
                    if unmeasured:
                        # Issue 474: not free. Charged only where a budget reads it.
                        charged = self.config.unmeasured_charge
                        log.warning(
                            "meter.unmeasured", agent=agent, task_id=charge.task_id,
                            status=resp.status_code, charged=charged,
                        )
                    if (usage is not None or unmeasured) and charge.kind == KIND_TASK:
                        if charge.task_id in self._open:
                            self.budget.refund(charge.task_id, charged, reserved=0)
                        if charge.root_id is not None and charge.root_id in self._root_spent:
                            self._root_spent[charge.root_id] += charged
                    self._spawn(self._record(charge, usage, unmeasured=unmeasured))

        return StreamingResponse(relay(), status_code=resp.status_code, headers=out_headers)

    # -- the record -------------------------------------------------------

    def _spawn(self, coro: Any) -> None:
        """Writes run as their own tasks, so a client that hangs up mid-stream
        doesn't cancel the record of what the call spent."""
        task = asyncio.ensure_future(coro)
        self._pending.add(task)
        task.add_done_callback(self._pending.discard)

    async def _row(self, session: AsyncSession, charge: Charge) -> MeterSpend:
        row = (
            await session.execute(
                select(MeterSpend).where(
                    MeterSpend.agent == charge.agent,
                    MeterSpend.kind == charge.kind,
                    MeterSpend.task_id == charge.task_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = MeterSpend(
                id=uuid.uuid4().hex,
                agent=charge.agent,
                kind=charge.kind,
                task_id=charge.task_id,
                root_id=charge.root_id,
                calls=0,
                refused_calls=0,
                unmeasured_calls=0,
                input_tokens=0,
                output_tokens=0,
                cache_write_tokens=0,
                cache_read_tokens=0,
            )
            session.add(row)
        return row

    async def _record(
        self, charge: Charge, usage: Usage | None, *, refused: bool = False, unmeasured: bool = False
    ) -> None:
        try:
            async with self._write_lock, open_session(self.sessionmaker) as session:
                row = await self._row(session, charge)
                if refused:
                    row.refused_calls += 1
                else:
                    row.calls += 1
                if unmeasured:
                    row.unmeasured_calls += 1
                if usage is not None:
                    row.input_tokens += usage.input
                    row.output_tokens += usage.output
                    row.cache_write_tokens += usage.cache_write
                    row.cache_read_tokens += usage.cache_read
                row.updated_at = datetime.now(UTC)
        except Exception:
            log.exception("meter.record_failed", agent=charge.agent, task_id=charge.task_id)

    async def _close_row(self, agent: str, task_id: str) -> None:
        try:
            async with self._write_lock, open_session(self.sessionmaker) as session:
                row = (
                    await session.execute(
                        select(MeterSpend).where(
                            MeterSpend.agent == agent,
                            MeterSpend.kind == KIND_TASK,
                            MeterSpend.task_id == task_id,
                        )
                    )
                ).scalar_one_or_none()
                if row is not None:
                    now = datetime.now(UTC)
                    row.closed_at = now
                    row.updated_at = now
                    log.info(
                        "meter.task_spend",
                        agent=agent,
                        task_id=task_id,
                        root_id=row.root_id,
                        calls=row.calls,
                        refused=row.refused_calls,
                        input=row.input_tokens,
                        output=row.output_tokens,
                        cache_write=row.cache_write_tokens,
                        cache_read=row.cache_read_tokens,
                    )
        except Exception:
            log.exception("meter.close_failed", agent=agent, task_id=task_id)

    async def report(self, agent: str, task_id: str, reported: dict[str, Any]) -> None:
        """Keep the agent's own usage report next to the measured numbers."""
        charge = Charge(agent, KIND_TASK, task_id)
        async with self._write_lock, open_session(self.sessionmaker) as session:
            row = await self._row(session, charge)
            row.reported = reported
            row.updated_at = datetime.now(UTC)
