"""The "waiting" outcome: an agent stops until a condition holds (cabal issue 406, part 2).

A worker that reaches a step it may not run yet (a build before its build window)
commits, ends its turn with reason code 705 and

    metadata.cabal_waiting = {"condition": "<what it waits for>", "until": "<ISO 8601>"?,
                              "on_tasks": {"ids": [...], "event": ..., "mode": ...}?}

and stops, instead of sleeping on the clock.

- With `until`, cabal continues it itself: a new task in the same contextId, from
  the same caller, scheduled for `until` (core/scheduler.py), carrying the
  conversation so far. The waiting task reads `completed` with 705 and
  `cabal_continued_by`, so the caller has nothing to do.
- Without `until`, or when cabal can't continue it, the task reads
  `input-required` with 705, and the dispatcher re-dispatches when the condition
  holds. cabal can't continue a task when `until` isn't a usable time (ISO 8601
  with a UTC offset), when it doesn't hold the caller's own claims (a dispatch
  through a door that doesn't pass them), when `until` is after the caller's
  token expires, after `cabal.max_wait_continuations` continuations in a row, or
  when scheduling the continuation fails. In each of those cases the reason is in
  `cabal_reason_message`. A reply with neither `until` nor `on_tasks` gives no
  reason: it is the plain "re-dispatch me" pause.
- With `on_tasks` as well (cabal issue 483), the wait is booked through
  `core/waits.py` (`waits.book`): the continuation is still scheduled at
  `until`, which is the wait's ceiling, and it starts early when the awaited
  tasks' outcome matches. An awaited task that has already settled is no
  reason to refuse: the wait fires as soon as it is booked. cabal refuses the
  wait, and the task reads `input-required` with a reason starting "cabal
  can't book this wait: ", for `on_tasks` without `until`, a malformed
  `on_tasks`, an awaited task GetTask wouldn't show the agent
  (`scheduler.task_visible`) or that is the waiting task itself, or a waiting
  task that had already ended.
- The continuation keeps the caller-declared keys (`cabal_delegation_depth`,
  `cabal_trace_id`): it is the same piece of work, so it runs at the same
  delegation depth and on the same trace. It keeps an operator's
  `cabal_concurrency_key` too (issue 535), so it waits for the key like any
  keyed scheduled row and one live task per key holds across the wait.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import structlog

from cabal.core import waits
from cabal.core.a2a.codes import CODE_WAITING
from cabal.core.a2a.inbound import CALLER_DECLARED
from cabal.core.a2a.types import Message, Task, TaskStatus, TextPart

if TYPE_CHECKING:
    from cabal.core.broker.router import DispatchRouter, _Started

log = structlog.get_logger(__name__)

#: Longest condition text kept on the continuation's message.
CONDITION_MAX = 500


def _paused(response: Task, why: str | None) -> Task:
    metadata = dict(response.metadata)
    if why:
        metadata["cabal_reason_message"] = why
    status = response.status.model_copy(update={"state": "input-required"})
    return response.model_copy(update={"status": status, "metadata": metadata})


def _waiting(response: Task) -> dict[str, Any] | None:
    try:
        code = int(response.metadata.get("cabal_reason_code"))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if code != CODE_WAITING:
        return None
    waiting = response.metadata.get("cabal_waiting")
    return waiting if isinstance(waiting, dict) else {}


async def handle_waiting(
    router: DispatchRouter, started: _Started, task: Task, response: Task, *, max_continuations: int
) -> Task:
    """`response` as it is stored: unchanged unless it is a 705 reply."""
    from cabal.core.scheduler import parse_not_before

    waiting = _waiting(response)
    if waiting is None:
        return response
    condition = str(waiting.get("condition") or "the condition you named")[:CONDITION_MAX]
    count = int(task.metadata.get("cabal_wait_count") or 0)
    try:
        on = waits.parse_on_tasks(waiting)
    except waits.Refused as exc:
        return _paused(response, f"cabal can't book this wait: {exc}")
    raw_until = waiting.get("until")
    if raw_until is None:
        return _paused(response, None)
    try:
        until = parse_not_before(raw_until)
    except ValueError as exc:
        # parse_not_before names its own field; the agent sent `until`.
        why = str(exc).replace("cabal_not_before", "cabal_waiting.until")
        return _paused(response, f"cabal can't continue this task: {why}")
    claims = started.caller_claims
    if not claims:
        return _paused(response, "cabal can't continue this task: it doesn't hold the caller's claims")
    if count >= max_continuations:
        return _paused(
            response,
            f"cabal continued this task {count} times already (cabal.max_wait_continuations); "
            "the caller decides now",
        )
    exp = claims.get("exp")
    if isinstance(exp, (int, float)) and until.timestamp() >= exp:
        return _paused(response, "cabal can't continue this task: `until` is after the caller's token expires")

    now = datetime.now(UTC)
    history = [*response.history, *([response.status.message] if response.status.message else [])]
    continuation = Task(
        id=str(uuid.uuid4()),
        contextId=response.context_id or task.context_id,
        status=TaskStatus(
            state="submitted",
            message=Message(
                role="user",
                parts=[
                    TextPart(
                        text=(
                            f"It is now {max(until, now).isoformat()}. You stopped to wait for: "
                            f"{condition}. If that holds, continue where you left off; if it "
                            "doesn't, say so and stop."
                        )
                    )
                ],
            ),
        ),
        history=history,
        metadata={
            **{k: task.metadata[k] for k in CALLER_DECLARED - {"cabal_not_before"} if k in task.metadata},
            # One live task per key (issue 535) holds across the wait: the
            # continuation waits for the key like any keyed scheduled row.
            **{k: task.metadata[k] for k in ("cabal_concurrency_key",) if k in task.metadata},
            "cabal_continues": task.id,
            "cabal_wait_count": count + 1,
            "cabal_not_before": until.isoformat(),
        },
    )
    metadata = {**response.metadata, "cabal_continued_by": continuation.id}
    status = response.status.model_copy(update={"state": "completed"})
    continued = response.model_copy(update={"status": status, "metadata": metadata})
    try:
        if on is not None:
            # The wait, the waiting task's end and the continuation are
            # written in one transaction (core/waits.py).
            wait_id = await waits.book(
                router._sessionmaker,
                task=task,
                response=continued,
                continuation=continuation,
                target=started.ctx.target,
                caller_agent=started.ctx.caller_agent,
                until=until,
                claims=claims,
                on=on,
                condition=condition,
                members=router.group_members,
            )
            log.info("waiting.booked", task_id=task.id, wait_id=wait_id, on_tasks=list(on.ids))
        else:
            # Not router.schedule: its _prepare would re-verify the run's dispatch
            # token, which lasts 5 minutes and is long gone after an hours-long
            # turn. The caller was verified when this run started, and the
            # continuation's start re-checks everything from the stored claims.
            await router._bookkeeper.on_dispatch_scheduled(
                continuation, started.ctx.target, started.ctx.caller_agent, not_before=until, claims=claims
            )
    except waits.Refused as exc:
        log.info("waiting.refused", task_id=task.id, reason=str(exc))
        return _paused(response, f"cabal can't book this wait: {exc}")
    except Exception as exc:  # noqa: BLE001 -- the reply still has to be stored
        log.warning("waiting.continue_failed", task_id=task.id, error=repr(exc))
        return _paused(response, f"cabal couldn't schedule the continuation: {exc}")
    log.info("waiting.continued", task_id=task.id, continuation=continuation.id, until=until.isoformat())
    return continued
