"""Exact agent resolution shared by CLI, Hive API, REST, and MCP.

Prefix matching is intentionally unsupported for agent records -- short prefixes
can hit the wrong agent when several IDs share a common stem. Id-only indexes
(biography / journal) may use :func:`resolve_unique_id_ref` for intentional
short-id UX with fail-closed ambiguity.
"""

from __future__ import annotations

from collections.abc import Sequence

from hive.agents.state import AgentState
from hive.errors import AgentNotFoundError, AmbiguousAgentError


def resolve_agent(agents: Sequence[AgentState], ref: str) -> AgentState:
    """Resolve by exact ``agent_id`` or exact unique ``name``.

    Raises:
        AgentNotFoundError: no exact id/name match.
        AmbiguousAgentError: multiple agents share the exact name.
    """
    for a in agents:
        if a.agent_id == ref:
            return a
    name_matches = [a for a in agents if a.name == ref]
    if len(name_matches) == 1:
        return name_matches[0]
    if len(name_matches) > 1:
        ids = ", ".join(a.agent_id for a in name_matches)
        raise AmbiguousAgentError(
            f"Ambiguous agent name: {ref} "
            f"(matches {len(name_matches)} agents; use full agent_id: {ids})"
        )
    raise AgentNotFoundError(f"Agent not found: {ref}")


def resolve_agent_id(agents: Sequence[AgentState], ref: str) -> str:
    """Like :func:`resolve_agent` but returns the ``agent_id`` string."""
    return resolve_agent(agents, ref).agent_id


def resolve_unique_id_ref(candidate_ids: Sequence[str], ref: str) -> str:
    """Resolve an id-only index by exact id, else a unique id-prefix.

    Used for biography / journal lookups where the index is agent_ids only
    (no names). Ambiguous prefixes fail closed. Empty refs fail closed --
    ``str.startswith("")`` is true for every id.
    """
    if not ref:
        raise AgentNotFoundError(f"Agent not found: {ref!r}")
    exact = [aid for aid in candidate_ids if aid == ref]
    if exact:
        return exact[0]
    prefix = [aid for aid in candidate_ids if aid.startswith(ref)]
    if len(prefix) == 1:
        return prefix[0]
    if len(prefix) > 1:
        raise AmbiguousAgentError(f"Ambiguous match for '{ref}': {prefix}")
    raise AgentNotFoundError(f"Agent not found: {ref}")
