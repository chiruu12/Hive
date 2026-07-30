"""Characterization tests locking Agent public behavior before the 0.7.0 split.

0.6.3-e prep (see docs/plans/agent-py-extraction-map.md): these tests assert only
behavior observable through the public API — run(), run_once(), observe_tools(),
get_tools(), last_conversation_messages, and the dunders — so they must pass
unchanged after agent.py is decomposed into mixins/modules. They cover the public
behaviors that were not already locked by test_agent.py / test_run_once.py /
test_structured.py / test_robustness.py.
"""

from __future__ import annotations

from typing import Any

import pytest

from hive.models.base import BaseProvider
from hive.runtime.agent import Agent
from hive.runtime.types import (
    GenerateResult,
    Message,
    Role,
    Task,
    TaskStatus,
    ToolCall,
)
from hive.tools import Toolkit, tool


class CostingProvider(BaseProvider):
    """Provider that returns pre-programmed responses with fixed usage metadata."""

    def __init__(
        self,
        responses: list[Message],
        *,
        input_tokens: int = 10,
        output_tokens: int = 5,
        cost_per_call: float = 0.001,
    ):
        super().__init__("mock-model")
        self._responses = list(responses)
        self._call_count = 0
        self._input_tokens = input_tokens
        self._output_tokens = output_tokens
        self._cost_per_call = cost_per_call
        self.calls: list[dict[str, Any]] = []

    @property
    def available(self) -> bool:
        return True

    async def generate_with_metadata(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> GenerateResult:
        self.calls.append({"messages": messages, "tools": tools})
        if self._call_count < len(self._responses):
            response = self._responses[self._call_count]
        else:
            response = Message.assistant("No more responses configured.")
        self._call_count += 1
        return GenerateResult(
            message=response,
            model="mock-model",
            input_tokens=self._input_tokens,
            output_tokens=self._output_tokens,
            cost_usd=self._cost_per_call,
        )

    async def generate_structured(
        self,
        messages: list[Message],
        output_type: type[Any],
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> Any:
        raise NotImplementedError


class AddToolkit(Toolkit):
    @tool()
    def add(self, a: int, b: int) -> str:
        """Add two numbers.

        Args:
            a: First number.
            b: Second number.
        """
        return str(int(a) + int(b))


class BoomToolkit(Toolkit):
    @tool()
    def boom(self) -> str:
        """Always raises."""
        raise RuntimeError("kaboom")


def _single_tool_agent(provider: CostingProvider) -> Agent:
    return Agent(name="calc", model=provider, toolkits=[AddToolkit()])


class TestRunResultTotals:
    """run() stamps accumulated cost/token totals onto the TaskResult."""

    @pytest.mark.asyncio
    async def test_run_stamps_cost_and_tokens(self) -> None:
        provider = CostingProvider(
            [
                Message.assistant(
                    "adding", [ToolCall(id="tc-1", name="add", arguments={"a": 1, "b": 2})]
                ),
                Message.assistant("The sum is 3."),
            ],
            input_tokens=10,
            output_tokens=5,
            cost_per_call=0.001,
        )
        agent = _single_tool_agent(provider)

        result = await agent.run(Task(instruction="Add 1 and 2"))

        assert result.status == TaskStatus.COMPLETED
        assert result.cost_usd == pytest.approx(0.002)
        assert result.total_tokens == 30

    @pytest.mark.asyncio
    async def test_run_totals_reset_between_runs(self) -> None:
        """Each run() restarts accounting; totals never accumulate across runs."""
        provider = CostingProvider([Message.assistant("done")], cost_per_call=0.001)
        agent = Agent(name="test", model=provider)

        first = await agent.run(Task(instruction="one"))
        second = await agent.run(Task(instruction="two"))

        assert first.cost_usd == pytest.approx(0.001)
        assert first.total_tokens == 15
        assert second.cost_usd == pytest.approx(first.cost_usd)
        assert second.total_tokens == first.total_tokens


class TestObserveTools:
    """observe_tools() registers/clears the per-tool observability callback."""

    @pytest.mark.asyncio
    async def test_callback_fires_with_name_arguments_and_ok(self) -> None:
        provider = CostingProvider(
            [
                Message.assistant(
                    "adding", [ToolCall(id="tc-1", name="add", arguments={"a": 3, "b": 4})]
                ),
                Message.assistant("The sum is 7."),
            ]
        )
        agent = _single_tool_agent(provider)
        events: list[tuple[str, dict[str, Any], bool]] = []
        agent.observe_tools(lambda name, args, ok: events.append((name, args, ok)))

        await agent.run(Task(instruction="Add 3 and 4"))

        assert events == [("add", {"a": 3, "b": 4}, True)]

    @pytest.mark.asyncio
    async def test_callback_reports_failure_with_ok_false(self) -> None:
        provider = CostingProvider(
            [
                Message.assistant("go", [ToolCall(id="tc-1", name="boom", arguments={})]),
                Message.assistant("It failed."),
            ]
        )
        agent = Agent(name="test", model=provider, toolkits=[BoomToolkit()])
        events: list[tuple[str, dict[str, Any], bool]] = []
        agent.observe_tools(lambda name, args, ok: events.append((name, args, ok)))

        result = await agent.run(Task(instruction="explode"))

        assert result.status == TaskStatus.COMPLETED
        assert events == [("boom", {}, False)]

    @pytest.mark.asyncio
    async def test_clear_with_none_stops_events(self) -> None:
        provider = CostingProvider(
            [
                Message.assistant(
                    "adding", [ToolCall(id="tc-1", name="add", arguments={"a": 1, "b": 1})]
                ),
                Message.assistant("2."),
            ]
        )
        agent = _single_tool_agent(provider)
        events: list[tuple[str, dict[str, Any], bool]] = []
        agent.observe_tools(lambda name, args, ok: events.append((name, args, ok)))
        agent.observe_tools(None)

        await agent.run(Task(instruction="Add"))

        assert events == []


class TestLastConversationMessages:
    """last_conversation_messages exposes the most recent run's non-system transcript."""

    @pytest.mark.asyncio
    async def test_returns_non_system_messages_from_latest_run(self) -> None:
        provider = CostingProvider([Message.assistant("The answer is 42.")])
        agent = Agent(name="test", model=provider, system_prompt="You are helpful.")

        await agent.run(Task(instruction="What is the answer?"))

        messages = agent.last_conversation_messages
        assert messages
        assert all(m.role is not Role.SYSTEM for m in messages)
        assert messages[0].role is Role.USER
        assert messages[0].content == "What is the answer?"
        assert messages[-1].role is Role.ASSISTANT
        assert messages[-1].content == "The answer is 42."

    @pytest.mark.asyncio
    async def test_returns_a_copy(self) -> None:
        provider = CostingProvider([Message.assistant("done")])
        agent = Agent(name="test", model=provider)

        await agent.run(Task(instruction="hi"))
        snapshot = agent.last_conversation_messages
        snapshot.clear()

        assert len(agent.last_conversation_messages) == 2

    @pytest.mark.asyncio
    async def test_replaced_between_runs(self) -> None:
        provider = CostingProvider([Message.assistant("done")])
        agent = Agent(name="test", model=provider)

        await agent.run(Task(instruction="first"))
        await agent.run(Task(instruction="second"))

        contents = [m.content for m in agent.last_conversation_messages]
        assert "second" in contents
        assert "first" not in contents


class TestGetToolsContract:
    @pytest.mark.asyncio
    async def test_duplicate_tool_names_warn_and_keep_all(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """get_tools() warns on duplicate names; last definition wins downstream."""
        provider = CostingProvider([Message.assistant("done")])
        agent = Agent(
            name="dup",
            model=provider,
            toolkits=[AddToolkit(), AddToolkit()],
        )

        with caplog.at_level("WARNING"):
            tools = agent.get_tools()

        assert [t.name for t in tools] == ["add", "add"]
        assert any("duplicate tool names" in r.message for r in caplog.records)


class TestDunders:
    def test_repr_contains_identity(self) -> None:
        provider = CostingProvider([Message.assistant("done")])
        agent = Agent(
            name="calc",
            model=provider,
            toolkits=[AddToolkit()],
            max_steps=7,
        )

        assert repr(agent) == "Agent(name='calc', model=CostingProvider, tools=1, max_steps=7)"

    def test_str_is_agent_name(self) -> None:
        provider = CostingProvider([Message.assistant("done")])
        agent = Agent(name="calc", model=provider)

        assert str(agent) == "Agent(calc)"


class TestConstructorValidation:
    def test_invalid_tools_entry_raises_type_error(self) -> None:
        provider = CostingProvider([Message.assistant("done")])

        with pytest.raises(TypeError, match="Expected Tool or callable"):
            Agent(name="bad", model=provider, tools=[42])


class TestRunOnceValidation:
    @pytest.mark.asyncio
    async def test_negative_max_tool_rounds_raises_value_error(self) -> None:
        provider = CostingProvider([Message.assistant("done")])
        agent = Agent(name="test", model=provider)

        with pytest.raises(ValueError, match="max_tool_rounds must be >= 0"):
            await agent.run_once("hi", max_tool_rounds=-1)


class TestTaskContextFolding:
    """task.context is folded into the user message the model actually sees."""

    @pytest.mark.asyncio
    async def test_context_folded_into_user_message(self) -> None:
        provider = CostingProvider([Message.assistant("done")])
        agent = Agent(name="test", model=provider)

        await agent.run(Task(instruction="do x", context={"k": "v"}))

        user_messages = [m for m in provider.calls[0]["messages"] if m.role is Role.USER]
        assert len(user_messages) == 1
        assert user_messages[0].content == "do x\n\nContext:\nk: v"
