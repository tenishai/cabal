"""Guardrails: composable pre/post-dispatch validators.

A guardrail inspects a target value (input messages, output text, or a
router-level payload) and returns a typed Verdict — PASS, BLOCK, TERMINATE or
REWRITE. Unlike HookRegistry side-effects, verdicts can *abort* dispatch (BLOCK,
TERMINATE) or *replace* the value before it reaches the LLM (REWRITE).

Guardrails are the verdict-returning complement to HookRegistry callbacks.
They do NOT route through HookRegistry — hooks stay side-effect-only.

Usage::

    ctx = GuardrailContext(persona_name="mason", task_id=task.id, phase="input")
    verdict = await run_guardrails(guardrails, messages, ctx)
    if verdict.type is not VerdictType.PASS:
        # a refusal: fail the task (or the call) with verdict.reason
    elif verdict.rewritten is not None:
        messages = verdict.rewritten  # use the rewritten value

**TEST FOR PASS, NEVER ENUMERATE THE REFUSALS** (cabal#152). This snippet used
to read ``== VerdictType.BLOCK``, and the two consumers written from it both
inherited a fail-open the day TERMINATE was added: the ``if`` is False, the
``elif`` is ``None is not None`` → False, control falls off the end, and the
dispatch proceeds on a terminal safety verdict. Enumerating the verdicts that
exist today is an invitation for the next one to be ignored silently, and this
docstring is how the next consumer gets written.

Testing for PASS is safe as a catch-all because ``run_guardrails`` returns only
BLOCK, TERMINATE or PASS — a REWRITE is threaded internally and comes back as
PASS carrying ``rewritten``, so the branch below still sees it.

run_guardrails semantics
------------------------
- Guardrails run in registration order.
- First BLOCK **or TERMINATE** short-circuits and is returned immediately;
  remaining guardrails are skipped. Both are refusals — they differ in what the
  CALLER does with them, not in whether the chain continues.
- A REWRITE threads its ``rewritten`` value into the *next* guardrail's
  target, so guardrails compose cleanly.
- If no guardrail refuses, returns ``Verdict(PASS)`` with:
    ``rewritten=<final target>``  if any rewrite occurred during the run
    ``rewritten=None``             if the target was never rewritten

Callers interpret the final Verdict as::

    verdict.type is not PASS        → a refusal; fail with verdict.reason
    verdict.rewritten is not None   → use verdict.rewritten as the new target
    else                            → proceed with the original target unchanged

BLOCK vs TERMINATE is a question of WHAT THE CALLER DOES, not of whether it
refuses. At a dispatch boundary a BLOCK annotates and a TERMINATE ends the Task;
at the per-call tool boundary both refuse the single call. See ``VerdictType``
and ``Verdict.terminate``.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

from cabal.core.abort import TaskAborted


class VerdictType(StrEnum):
    PASS = "pass"
    BLOCK = "block"
    REWRITE = "rewrite"
    # TERMINATE ends the task. BLOCK advises and lets it continue (cabal#152).
    #
    # THE DISTINCTION IS THE INCIDENT'S LESSON, not a taxonomy exercise. A
    # terminal error closes ONE AFFORDANCE; it does not terminate the task. In
    # the A2A storm behind #146 an agent received BLOCK's advice roughly 270
    # times and each time did the only thing an agent with no terminal state
    # can do: try again. Every affordance needs a matching terminal state -- if
    # it can ask, it must be able to give up.
    #
    # WHICH VERDICT A GUARD RETURNS IS A PROPERTY OF WHAT IT MEASURES:
    #   BLOCK      a SAMENESS counter. "You have asked this three times, try
    #              something else" must not kill a task that may be one
    #              rephrase from succeeding. DoomLoopGuardrail keeps this
    #              contract, deliberately and since #42.
    #   TERMINATE  a refusal that cannot be rephrased past AND cannot be
    #              waited out. An authorization edge (#154) is operator config
    #              -- no wording changes it. A CONVERSATION budget is spent --
    #              no wording refills it, and neither does time.
    #
    # A BUDGET THAT REFILLS IS NOT TERMINAL. DelegationBudgetGuardrail returns
    # TERMINATE on its conversation key only; its caller-keyed fallback is a
    # rolling rate limit whose own refusal message names the refill window, and
    # a refusal that tells the caller when to come back must not end the task.
    # The #152 pre-pass caught the generalization this note used to make.
    #
    # #146 reached terminal behaviour by ACCIDENT, and only on the conversation
    # key: that counter only rises, so once a conversation is over budget every
    # later delegation blocks too -- so long as its key survives, since the LRU
    # can evict it and that is a refill the accident never accounted for. That is a workaround exploiting monotonicity,
    # not a terminal state, and a guard whose semantics were not monotonic would
    # have had no such recourse.
    TERMINATE = "terminate"


@dataclass(frozen=True)
class Verdict:
    """Typed outcome from a guardrail check.

    ``type``      — the decision: pass through, block dispatch, or rewrite.
    ``reason``    — human-readable explanation (required for BLOCK; optional
                   elsewhere).
    ``rewritten`` — replacement value, only meaningful when type=REWRITE or
                   when run_guardrails threads a final rewritten value back
                   as PASS.
    """

    type: VerdictType
    reason: str = ""
    rewritten: Any | None = None

    # Convenience constructors -----------------------------------------------

    @classmethod
    def pass_(cls) -> Verdict:
        """Unconditional pass; no rewrite."""
        return cls(type=VerdictType.PASS)

    @classmethod
    def block(cls, reason: str) -> Verdict:
        """Block dispatch with a human-readable reason."""
        return cls(type=VerdictType.BLOCK, reason=reason)

    @classmethod
    def terminate(cls, reason: str) -> Verdict:
        """A refusal no rephrasing and no waiting can move (cabal#152).

        Use where the outcome cannot change. If the agent could plausibly
        succeed by trying differently — or by waiting, as it can against a
        windowed rate limit — that is a BLOCK.

        WHAT IT COSTS IS SITE-DEPENDENT, deliberately, so this says so rather
        than promising one thing and having a call site quietly do another: at a
        DISPATCH boundary it ends the Task; at the PER-CALL tool boundary it
        refuses the single call and the dispatch continues, because that is what
        BLOCK already means there and escalating from inside the tool loop is a
        larger contract than this verdict is asking for.
        """
        return cls(type=VerdictType.TERMINATE, reason=reason)

    @classmethod
    def rewrite(cls, value: Any, reason: str = "") -> Verdict:
        """Replace the target with ``value`` and continue.

        ``value`` must not be ``None``: run_guardrails uses ``rewritten is
        None`` as the "no rewrite" sentinel, so a rewrite-to-None would be
        silently swallowed. None of the real targets (messages list / output
        str / Task) is meaningfully None, so we reject it loudly instead.
        """
        if value is None:
            raise ValueError(
                "Verdict.rewrite(None) is unsupported — None is the no-rewrite sentinel"
            )
        return cls(type=VerdictType.REWRITE, rewritten=value, reason=reason)


@dataclass
class GuardrailContext:
    """Contextual metadata passed to every guardrail check.

    ``persona_name``   — name of the persona running the guardrail, or the
                         caller identifier at the router level.
    ``task_id``        — A2A task id; None if unavailable (e.g., early router
                         rejection before a Task is resolved).
    ``phase``          — where in the lifecycle the check runs:
                         "input"       — before the LLM sees input messages
                         "output"      — after the LLM emits its final text
                         "router"      — at the dispatch router before the A2A hop
                         "tool_call"   — before mcp_proxy.call_tool (#52)
                         "tool_result" — after call_tool, before the result is
                                         appended to the conversation (#52)
    ``tool_name``      — the name of the tool being called/returning a result;
                         populated for "tool_call" and "tool_result" phases (#43).
                         None in all other phases.
    ``tool_arguments`` — the arguments dict for the current tool call; populated
                         for "tool_call" and "tool_result" phases (#43).
                         None in all other phases.
    ``caller_persona`` — the CALLER's persona name at the router, or None when
                         the token carries no ``cabal_persona`` claim (#154).
                         Distinct from ``persona_name``, which collapses
                         persona and operator into one display string.

                         NONE DOES NOT MEAN OPERATOR. An earlier version of
                         this docstring said it did, on the grounds that
                         ``routes/auth.py`` was the only mint site producing a
                         claim-less token. It is not: ``admin.py``'s
                         ``mint_service_token`` takes an optional ``persona``
                         defaulting to None, so a service token is claim-less
                         too. None means "not identified as a persona", which
                         is a reason to refuse, not to exempt.
    ``caller_agent``   — the caller's raw ``sub``. Carried so a guard can make
                         a POSITIVE identification rather than inferring one
                         from an absence. Populated at the "router" phase only.
    """

    persona_name: str
    task_id: str | None
    phase: str  # "input" | "output" | "router" | "tool_call" | "tool_result"
    tool_name: str | None = None
    tool_arguments: dict[str, Any] | None = None
    caller_persona: str | None = None
    caller_agent: str | None = None
    #: An operator asked for this dispatch: the verified dispatch token's
    #: `cabal_operator` claim (cabal#164). Router phase only.
    caller_is_operator: bool = False


@runtime_checkable
class Guardrail(Protocol):
    """Protocol for verdict-returning validators.

    Implement ``name`` as a plain str attribute and ``check`` as an async
    method.  ``target`` is the value being validated:
      - "input" phase  → list[dict[str, Any]]  (chat messages)
      - "output" phase → str                   (final LLM text)
      - "router" phase → Task                  (the A2A Task envelope)
    """

    name: str

    async def check(self, target: Any, ctx: GuardrailContext) -> Verdict: ...


async def run_guardrails(
    guardrails: list[Guardrail],
    target: Any,
    ctx: GuardrailContext,
) -> Verdict:
    """Run ``guardrails`` in order; return the final Verdict.

    Semantics (documented at the module level):
    - First BLOCK **or TERMINATE** short-circuits — remaining guardrails are
      skipped. Both are refusals; they differ in what the ROUTER does with
      them, not in whether the chain continues (cabal#152).
    - A REWRITE threads its value into the next guardrail's target.
    - A guardrail whose ``check()`` RAISES is treated as a **fail-closed
      BLOCK** naming the guardrail — an unexpected error in a safety check
      must never crash the dispatch it protects (which would leak the
      session). It short-circuits like any other block.
    - All pass → ``Verdict(PASS, rewritten=<final>)`` if any rewrites
      occurred; ``Verdict(PASS)`` (rewritten=None) if the target was never
      rewritten.

    Callers interpret ``rewritten`` as follows:
        not None  → the threaded target after all rewrites; use this value.
        None      → no rewrites; use the original target unchanged.
    """
    current = target
    any_rewrite = False

    for guardrail in guardrails:
        try:
            v = await guardrail.check(current, ctx)
        except TaskAborted:
            # Cooperative cancellation is a first-class propagating signal —
            # the router turns it into a resumable *canceled* Task. Never mask
            # it into a policy BLOCK. (asyncio.CancelledError is BaseException,
            # so the broad except below already lets it through.)
            raise
        except Exception as exc:  # noqa: BLE001
            # Fail closed: convert any unexpected raise into a BLOCK naming the
            # guardrail, rather than letting it propagate out of the persona /
            # router call site and crash the whole Task. Retires the crash class
            # that #57 (malformed rewrite) and #43 (raising validator) each had
            # to defend against per-guardrail (cabal#62).
            name = getattr(guardrail, "name", type(guardrail).__name__)
            return Verdict.block(
                f"guardrail {name!r} raised {type(exc).__name__}: {exc}"
            )
        if v.type in (VerdictType.BLOCK, VerdictType.TERMINATE):
            return v
        if v.type == VerdictType.REWRITE:
            current = v.rewritten
            any_rewrite = True
        # VerdictType.PASS — continue with current target unchanged.

    if any_rewrite:
        return Verdict(type=VerdictType.PASS, rewritten=current)
    return Verdict(type=VerdictType.PASS)
