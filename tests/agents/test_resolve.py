"""Exact agent resolution (CLI / Hive / MCP parity)."""

from __future__ import annotations

import pytest

from hive.agents.resolve import resolve_agent, resolve_agent_id, resolve_unique_id_ref
from hive.agents.state import AgentState, AgentStatus
from hive.errors import AgentNotFoundError, AmbiguousAgentError


def _agent(aid: str, name: str) -> AgentState:
    return AgentState(
        agent_id=aid,
        name=name,
        role="t",
        model="m",
        status=AgentStatus.IDLE,
    )


class TestResolveAgent:
    def test_exact_id(self) -> None:
        agents = [_agent("coder-abc12345", "coder")]
        assert resolve_agent(agents, "coder-abc12345").agent_id == "coder-abc12345"

    def test_exact_name(self) -> None:
        agents = [_agent("coder-abc12345", "coder")]
        assert resolve_agent_id(agents, "coder") == "coder-abc12345"

    def test_prefix_does_not_match(self) -> None:
        agents = [_agent("coder-abc12345", "coder")]
        with pytest.raises(AgentNotFoundError, match="Agent not found"):
            resolve_agent(agents, "coder-abc")

    def test_ambiguous_name(self) -> None:
        agents = [
            _agent("coder-aaa11111", "coder"),
            _agent("coder-bbb22222", "coder"),
        ]
        with pytest.raises(AmbiguousAgentError, match="Ambiguous agent name"):
            resolve_agent(agents, "coder")

    def test_id_wins_over_name(self) -> None:
        """Exact id match is preferred even when another agent shares a name."""
        agents = [
            _agent("researcher-xxx", "coder"),
            _agent("coder-yyy", "other"),
        ]
        assert resolve_agent_id(agents, "researcher-xxx") == "researcher-xxx"


class TestResolveUniqueIdRef:
    def test_exact(self) -> None:
        assert resolve_unique_id_ref(["a-111", "b-222"], "a-111") == "a-111"

    def test_unique_prefix(self) -> None:
        assert resolve_unique_id_ref(["coder-abc12345", "other-zzz"], "coder-abc") == (
            "coder-abc12345"
        )

    def test_ambiguous_prefix(self) -> None:
        ids = ["coder-aaa", "coder-bbb"]
        with pytest.raises(AmbiguousAgentError, match="Ambiguous match"):
            resolve_unique_id_ref(ids, "coder")

    def test_missing(self) -> None:
        with pytest.raises(AgentNotFoundError):
            resolve_unique_id_ref(["a-1"], "nobody")

    def test_empty_ref_fails_closed(self) -> None:
        """Empty ref must not match every id via str.startswith('')."""
        with pytest.raises(AgentNotFoundError, match="Agent not found"):
            resolve_unique_id_ref(["a-111", "b-222"], "")
