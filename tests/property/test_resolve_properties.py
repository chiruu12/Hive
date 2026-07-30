"""Property-based tests: agent reference resolution invariants.

``resolve_agent`` must be exact: id match wins, unique names resolve, duplicate
names fail closed with ``AmbiguousAgentError``, and empty/unknown refs never
match. ``resolve_unique_id_ref`` adds unique-prefix behavior, also fail-closed.
"""

from __future__ import annotations

import string

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from hive.agents.resolve import resolve_agent, resolve_unique_id_ref
from hive.agents.state import AgentState
from hive.errors import AgentNotFoundError, AmbiguousAgentError

_REF_CHARS = string.ascii_lowercase + string.digits + "-_"
_ID = st.text(alphabet=_REF_CHARS, min_size=1, max_size=16)
_NAME = st.text(alphabet=_REF_CHARS + " ", min_size=1, max_size=16)


def _agent(agent_id: str, name: str) -> AgentState:
    return AgentState(agent_id=agent_id, name=name, role="tester", model="mock-model")


class TestResolveAgent:
    @given(
        ids=st.lists(_ID, min_size=1, max_size=8, unique=True),
        names=st.lists(_NAME, min_size=1, max_size=8, unique=True),
    )
    @settings(max_examples=100)
    def test_exact_id_always_matches(self, ids: list[str], names: list[str]) -> None:
        """Exact id resolves to exactly that agent, regardless of name overlap."""
        roster = [_agent(i, n) for i, n in zip(ids, names, strict=False)]
        assume(roster)
        for agent in roster:
            assert resolve_agent(roster, agent.agent_id) is agent

    @given(
        ids=st.lists(_ID, min_size=1, max_size=8, unique=True),
        names=st.lists(_NAME, min_size=1, max_size=8, unique=True),
    )
    @settings(max_examples=100)
    def test_exact_unique_name_matches(self, ids: list[str], names: list[str]) -> None:
        """A name shared by exactly one agent resolves to it (when no id shadows)."""
        assume(set(ids).isdisjoint(names))
        roster = [_agent(i, n) for i, n in zip(ids, names, strict=False)]
        for agent in roster:
            assert resolve_agent(roster, agent.name) is agent

    @given(name=_NAME, ids=st.lists(_ID, min_size=2, max_size=6, unique=True))
    @settings(max_examples=100)
    def test_ambiguous_name_always_raises(self, name: str, ids: list[str]) -> None:
        """Any name held by two or more agents fails closed."""
        assume(name not in ids)
        roster = [_agent(i, name) for i in ids]
        with pytest.raises(AmbiguousAgentError):
            resolve_agent(roster, name)

    @given(
        ids=st.lists(_ID, min_size=0, max_size=6, unique=True),
        names=st.lists(_NAME, min_size=0, max_size=6, unique=True),
    )
    @settings(max_examples=100)
    def test_empty_string_never_matches(self, ids: list[str], names: list[str]) -> None:
        roster = [_agent(i, n) for i, n in zip(ids, names, strict=False)]
        with pytest.raises(AgentNotFoundError):
            resolve_agent(roster, "")

    @given(
        ids=st.lists(_ID, min_size=1, max_size=6, unique=True),
        names=st.lists(_NAME, min_size=1, max_size=6, unique=True),
        ref=_ID,
    )
    @settings(max_examples=100)
    def test_unknown_ref_raises_not_found(self, ids: list[str], names: list[str], ref: str) -> None:
        assume(ref not in ids and ref not in names)
        roster = [_agent(i, n) for i, n in zip(ids, names, strict=False)]
        with pytest.raises(AgentNotFoundError):
            resolve_agent(roster, ref)


class TestResolveUniqueIdRef:
    @given(ids=st.lists(_ID, min_size=1, max_size=8, unique=True))
    @settings(max_examples=100)
    def test_exact_id_always_matches(self, ids: list[str]) -> None:
        for aid in ids:
            assert resolve_unique_id_ref(ids, aid) == aid

    @given(data=st.data())
    @settings(max_examples=100)
    def test_unique_prefix_resolves(self, data: st.DataObject) -> None:
        """A prefix matched by exactly one candidate id resolves to it."""
        ids = data.draw(
            st.lists(
                st.text(alphabet=_REF_CHARS, min_size=2, max_size=12),
                min_size=1,
                max_size=8,
                unique=True,
            )
        )
        target = data.draw(st.sampled_from(ids))
        cut = data.draw(st.integers(min_value=1, max_value=len(target) - 1))
        prefix = target[:cut]
        assume([x for x in ids if x.startswith(prefix)] == [target])
        assert resolve_unique_id_ref(ids, prefix) == target

    @given(
        prefix=st.text(alphabet=_REF_CHARS, min_size=1, max_size=8),
        suffixes=st.lists(
            st.text(alphabet=_REF_CHARS, min_size=1, max_size=8),
            min_size=2,
            max_size=5,
            unique=True,
        ),
    )
    @settings(max_examples=100)
    def test_ambiguous_prefix_always_raises(self, prefix: str, suffixes: list[str]) -> None:
        ids = [prefix + suffix for suffix in suffixes]
        assume(len(set(ids)) == len(ids))
        with pytest.raises(AmbiguousAgentError):
            resolve_unique_id_ref(ids, prefix)

    @given(ids=st.lists(_ID, min_size=0, max_size=6, unique=True))
    @settings(max_examples=100)
    def test_empty_ref_never_matches(self, ids: list[str]) -> None:
        """``str.startswith("")`` is true for all ids, so empty must fail closed."""
        with pytest.raises(AgentNotFoundError):
            resolve_unique_id_ref(ids, "")

    @given(ids=st.lists(_ID, min_size=1, max_size=6, unique=True), ref=_ID)
    @settings(max_examples=100)
    def test_unknown_ref_raises_not_found(self, ids: list[str], ref: str) -> None:
        assume(ref not in ids)
        assume(not any(aid.startswith(ref) for aid in ids))
        with pytest.raises(AgentNotFoundError):
            resolve_unique_id_ref(ids, ref)
