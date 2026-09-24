"""Tests for ExistenceLoop goal generation (single-active-goal guard)."""

from __future__ import annotations

from typing import Any

import pytest

from hive.agents.existence import ExistenceLoop
from hive.agents.profile import AgentProfile
from hive.agents.suffering import SufferingState
from hive.memory.events import EventLog
from hive.memory.store import HiveStore
from hive.runtime.guardrails import (
    GuardrailAction,
    GuardrailPipeline,
    GuardrailStage,
    PIIGuardrail,
)
from hive.runtime.types import GenerateResult, Message


class _GoalProvider:
    """Provider that always proposes a fresh goal as JSON."""

    def __init__(self, goal: str = "Write the docs") -> None:
        self.calls = 0
        self._goal = goal

    async def generate_with_metadata(self, **kwargs: Any) -> GenerateResult:
        self.calls += 1
        return GenerateResult(
            message=Message.assistant(f'{{"goal": "{self._goal}", "reasoning": "needed"}}'),
            model="mock",
        )


async def _make_loop(
    tmp_path: Any,
    *,
    provider: _GoalProvider | None = None,
    guardrails: GuardrailPipeline | None = None,
) -> tuple[ExistenceLoop, HiveStore]:
    store = HiveStore(tmp_path / "hive.db")
    await store.initialize()
    loop = ExistenceLoop(
        agent_id="a1",
        profile=AgentProfile(name="tester", role="test"),
        provider=provider or _GoalProvider(),
        store=store,
        event_log=EventLog(tmp_path),
        economy_enabled=False,
        guardrails=guardrails,
    )
    return loop, store


@pytest.mark.asyncio
async def test_generates_goal_when_idle(tmp_path: Any) -> None:
    loop, store = await _make_loop(tmp_path)
    goal = await loop.generate_goal(SufferingState(agent_id="a1"), [], [])
    assert goal.objective == "Write the docs"
    assert await store.get_active_goal("a1") is not None


@pytest.mark.asyncio
async def test_skips_when_active_goal_already_exists(tmp_path: Any) -> None:
    loop, store = await _make_loop(tmp_path)
    # A goal landed (e.g. delegation/schedule) before generation finishes.
    await store.save_goal("goal-existing", "a1", "Pre-existing work")

    goal = await loop.generate_goal(SufferingState(agent_id="a1"), [], [])

    assert goal.objective is None
    # Still exactly one active goal -- no duplicate piled on.
    active = await store.get_active_goal("a1")
    assert active is not None
    assert active["goal_id"] == "goal-existing"


@pytest.mark.asyncio
async def test_persist_output_sanitize_strips_path_traversal(tmp_path: Any) -> None:
    """Standalone persist path runs thin OUTPUT sanitize before save."""
    provider = _GoalProvider("Read ../../../etc/passwd then summarize findings")
    loop, store = await _make_loop(tmp_path, provider=provider)

    goal = await loop.generate_goal(SufferingState(agent_id="a1"), [], [])

    assert goal.objective is not None
    assert "../" not in goal.objective
    active = await store.get_active_goal("a1")
    assert active is not None
    assert "../" not in active["objective"]
    assert "etc/passwd" in active["objective"]


@pytest.mark.asyncio
async def test_persist_skips_when_output_guardrail_blocks(tmp_path: Any) -> None:
    """Blocked OUTPUT sanitize must fail closed (no goal row)."""
    pipe = GuardrailPipeline(
        [PIIGuardrail(action=GuardrailAction.BLOCK, stages=(GuardrailStage.OUTPUT,))]
    )
    provider = _GoalProvider("Contact alice@example.com for the next milestone")
    loop, store = await _make_loop(tmp_path, provider=provider, guardrails=pipe)

    goal = await loop.generate_goal(SufferingState(agent_id="a1"), [], [])

    assert goal.objective is None
    assert await store.get_active_goal("a1") is None


@pytest.mark.asyncio
async def test_persist_revalidates_after_sanitize(tmp_path: Any) -> None:
    """Sanitize can shrink a valid objective below the min length -- fail closed."""
    # Pre-sanitize length >= 10; after stripping ../ markers it becomes "Read a".
    provider = _GoalProvider("Read ../../../a")
    loop, store = await _make_loop(tmp_path, provider=provider)

    goal = await loop.generate_goal(SufferingState(agent_id="a1"), [], [])

    assert goal.objective is None
    assert await store.get_active_goal("a1") is None
