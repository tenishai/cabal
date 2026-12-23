"""What a persona can reach by delegating (cabal#155).

A subordinate runs under its own tool policy, not its delegator's. So a persona's reach is
its own handlers plus the handlers of every persona it can delegate to, transitively. With
``[guardrails] delegation_edges = true`` that set follows each persona's ``may_delegate_to``.
With it off, nothing in the identity limits who asks whom, so a persona with a dispatch route
to the others (a token aimed at them, or a colleague pass; SECURITY.md) reaches every handler
any persona has. The report assumes that route.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field

from cabal.config.identity import IdentityConfig

#: Stands for "every handler liminal serves": a persona with tools on and no allowed_handlers.
EVERY = "*"


@dataclass
class Reached:
    persona: str
    path: list[str]  # from the asking persona to this one, both ends included
    handlers: list[str] | None  # None: outside this cabal, so not known here


@dataclass
class Reach:
    persona: str
    edges_on: bool
    reached: list[Reached] = field(default_factory=list)

    @property
    def handlers(self) -> list[str]:
        """Every handler reachable, sorted; [EVERY] when one persona is unrestricted."""
        found: set[str] = set()
        for r in self.reached:
            found.update(r.handlers or ())
        return [EVERY] if EVERY in found else sorted(found)

    @property
    def outside(self) -> list[str]:
        return [r.persona for r in self.reached if r.handlers is None]


def handlers_of(identity: IdentityConfig, persona: str) -> list[str]:
    mcp = identity.personas[persona].mcp
    if not mcp.enabled:
        return []
    if mcp.allowed_handlers is None:
        return [EVERY]
    return sorted(mcp.allowed_handlers)


def reach(identity: IdentityConfig, persona: str) -> Reach:
    """The personas `persona` can reach and their handlers, nearest first. KeyError if
    `persona` is not declared."""
    if persona not in identity.personas:
        raise KeyError(persona)
    edges_on = identity.guardrails.delegation_edges
    out = Reach(persona=persona, edges_on=edges_on)
    seen = {persona}
    queue = deque([[persona]])
    while queue:
        path = queue.popleft()
        name = path[-1]
        if name not in identity.personas:
            out.reached.append(Reached(name, path, None))
            continue
        out.reached.append(Reached(name, path, handlers_of(identity, name)))
        nexts = identity.personas[name].may_delegate_to if edges_on else sorted(identity.personas)
        for target in nexts:
            if target not in seen:
                seen.add(target)
                queue.append([*path, target])
    return out


def render(r: Reach) -> str:
    def names(hs: list[str] | None) -> str:
        if hs is None:
            return "outside this cabal; its handlers aren't known here"
        if hs == [EVERY]:
            return "every handler (tools on, no allowed_handlers)"
        return ", ".join(hs) if hs else "no handlers"

    how = ("through its may_delegate_to edges" if r.edges_on
           else "with delegation_edges off, so it may ask any persona it has a dispatch route to")
    lines = [f"{r.persona} can reach {len(r.reached) - 1} other persona(s), {how}:"]
    for x in r.reached:
        via = "itself" if len(x.path) == 1 else " -> ".join(x.path)
        lines.append(f"  {x.persona}  ({via}): {names(x.handlers)}")
    lines.append(f"Handlers in reach: {names(r.handlers)}")
    if r.outside:
        lines.append(f"Plus whatever {', '.join(r.outside)} can reach, outside this cabal.")
    return "\n".join(lines) + "\n"
