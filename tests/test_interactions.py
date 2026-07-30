"""Tests for the interactions exchange system."""

from __future__ import annotations

import pytest

from hive.interactions import (
    EnvironmentParticipant,
    ExchangeRunner,
    InteractionMessage,
    Participant,
    agent_chat,
    debate,
    group_discussion,
)
from hive.interactions.base import ExchangeConfig


class MockParticipant:
    """Participant that returns canned responses."""

    def __init__(self, pid: str, name: str, responses: list[str] | None = None):
        self._id = pid
        self._name = name
        self._responses = list(responses or [f"Response from {name}"])
        self._call_count = 0

    @property
    def participant_id(self) -> str:
        return self._id

    @property
    def name(self) -> str:
        return self._name

    async def respond(
        self,
        messages: list[InteractionMessage],
        context: str = "",
        system_prompt: str = "",
    ) -> str:
        idx = min(self._call_count, len(self._responses) - 1)
        self._call_count += 1
        return self._responses[idx]


class TestParticipantProtocol:
    def test_mock_satisfies_protocol(self):
        p = MockParticipant("a", "Alice")
        assert isinstance(p, Participant)

    def test_environment_satisfies_protocol(self):
        p = EnvironmentParticipant()
        assert isinstance(p, Participant)


class TestExchangeRunner:
    @pytest.mark.asyncio
    async def test_round_table_basic(self):
        p1 = MockParticipant("a", "Alice", ["Hello from Alice"])
        p2 = MockParticipant("b", "Bob", ["Hello from Bob"])

        config = ExchangeConfig(pattern="round_table", num_rounds=2)
        runner = ExchangeRunner(config)
        result = await runner.run([p1, p2])

        assert result.rounds_completed == 2
        assert len(result.messages) == 4
        assert result.participant_ids == ["a", "b"]

    @pytest.mark.asyncio
    async def test_pairs_basic(self):
        p1 = MockParticipant("a", "Alice")
        p2 = MockParticipant("b", "Bob")

        config = ExchangeConfig(pattern="pairs", num_rounds=1)
        runner = ExchangeRunner(config)
        result = await runner.run([p1, p2])

        assert result.rounds_completed == 1
        assert len(result.messages) == 2

    @pytest.mark.asyncio
    async def test_freeform_basic(self):
        p1 = MockParticipant("a", "Alice")
        p2 = MockParticipant("b", "Bob")
        p3 = MockParticipant("c", "Charlie")

        config = ExchangeConfig(pattern="freeform", num_rounds=1)
        runner = ExchangeRunner(config)
        result = await runner.run([p1, p2, p3])

        assert len(result.messages) == 3
        # Plain-text responses fall back to broadcast (not silent round_table alias).
        for msg in result.messages:
            assert msg.recipient_id == "all"
            assert set(msg.visible_to) == {"a", "b", "c"}

    @pytest.mark.asyncio
    async def test_freeform_whisper_is_private(self):
        p1 = MockParticipant("a", "Alice", ['{"to": "b", "message": "secret for Bob"}'])
        p2 = MockParticipant("b", "Bob", ['{"to": "all", "message": "public reply"}'])
        p3 = MockParticipant("c", "Charlie", ["plain broadcast"])

        config = ExchangeConfig(pattern="freeform", num_rounds=1)
        runner = ExchangeRunner(config)
        result = await runner.run([p1, p2, p3])

        whisper, broadcast_json, broadcast_plain = result.messages
        assert whisper.recipient_id == "b"
        assert whisper.content == "secret for Bob"
        assert set(whisper.visible_to) == {"a", "b"}
        assert "c" not in whisper.visible_to

        assert broadcast_json.recipient_id == "all"
        assert broadcast_json.content == "public reply"
        assert set(broadcast_json.visible_to) == {"a", "b", "c"}

        assert broadcast_plain.recipient_id == "all"
        assert "plain broadcast" in broadcast_plain.content

    @pytest.mark.asyncio
    async def test_freeform_malformed_json_fails_closed(self):
        """Brace-looking but invalid JSON must not broadcast intended whispers."""
        from hive.interactions.patterns.freeform import parse_freeform_address

        to, msg = parse_freeform_address(
            '{"to": "b", "message": secret}',
            ["a", "b"],
            "a",
            name_labels=["Bob (b)"],
        )
        assert to is None
        assert "secret" in msg

        p1 = MockParticipant("a", "Alice", ['{"to": "b", "message": secret}'])
        p2 = MockParticipant("b", "Bob", ['{"to": "all", "message": "ok"}'])
        result = await ExchangeRunner(ExchangeConfig(pattern="freeform", num_rounds=1)).run(
            [p1, p2]
        )
        assert all("secret" not in m.content for m in result.messages)
        assert any(m.recipient_id == "all" and m.content == "ok" for m in result.messages)

    @pytest.mark.asyncio
    async def test_freeform_unknown_to_fails_closed(self):
        """Unknown JSON recipient must not broadcast to everyone."""
        from hive.interactions.patterns.freeform import parse_freeform_address

        to, msg = parse_freeform_address(
            '{"to": "nobody", "message": "leak"}',
            ["a", "b", "c"],
            "a",
            name_labels=["Bob (b)", "Charlie (c)"],
        )
        assert to is None
        assert msg == "leak"

        p1 = MockParticipant("a", "Alice", ['{"to": "nobody", "message": "should drop"}'])
        p2 = MockParticipant("b", "Bob", ['{"to": "all", "message": "ok"}'])
        result = await ExchangeRunner(ExchangeConfig(pattern="freeform", num_rounds=1)).run(
            [p1, p2]
        )
        assert all(m.content != "should drop" for m in result.messages)
        assert any(m.recipient_id == "all" and m.content == "ok" for m in result.messages)

    @pytest.mark.asyncio
    async def test_freeform_resolves_name_label(self):
        from hive.interactions.patterns.freeform import parse_freeform_address

        to, msg = parse_freeform_address(
            '{"to": "Bob", "message": "hi"}',
            ["a", "b"],
            "a",
            name_labels=["Bob (b)"],
        )
        assert to == "b"
        assert msg == "hi"

        p1 = MockParticipant("a", "Alice", ['{"to": "Bob", "message": "by name"}'])
        p2 = MockParticipant("b", "Bob", ["ok"])
        result = await ExchangeRunner(ExchangeConfig(pattern="freeform", num_rounds=1)).run(
            [p1, p2]
        )
        whisper = next(m for m in result.messages if m.sender_id == "a")
        assert whisper.recipient_id == "b"
        assert set(whisper.visible_to) == {"a", "b"}

    @pytest.mark.asyncio
    async def test_freeform_distinct_from_round_table(self):
        """Whisper visibility differs from round_table's all-see-all."""
        whisperer = MockParticipant("a", "Alice", ['{"to": "b", "message": "only Bob"}'])
        bob = MockParticipant("b", "Bob", ["ok"])
        charlie = MockParticipant("c", "Charlie", ["ok"])

        freeform = await ExchangeRunner(ExchangeConfig(pattern="freeform", num_rounds=1)).run(
            [whisperer, bob, charlie]
        )
        round_table = await ExchangeRunner(ExchangeConfig(pattern="round_table", num_rounds=1)).run(
            [
                MockParticipant("a", "Alice", ['{"to": "b", "message": "only Bob"}']),
                MockParticipant("b", "Bob", ["ok"]),
                MockParticipant("c", "Charlie", ["ok"]),
            ]
        )

        assert set(freeform.messages[0].visible_to) == {"a", "b"}
        assert set(round_table.messages[0].visible_to) == {"a", "b", "c"}
        # round_table does not parse address JSON -- content stays raw.
        assert round_table.messages[0].content.startswith("{")
        assert freeform.messages[0].content == "only Bob"

    @pytest.mark.asyncio
    async def test_freeform_includes_address_prompt(self):
        received: list[str] = []

        class CapturingParticipant:
            participant_id = "cap"
            name = "Capturer"

            async def respond(self, messages, context="", system_prompt=""):
                received.append(context)
                return '{"to": "all", "message": "ok"}'

        other = MockParticipant("b", "Bob")
        config = ExchangeConfig(pattern="freeform", num_rounds=1, topic="design")
        await ExchangeRunner(config).run([CapturingParticipant(), other])

        assert "design" in received[0]
        assert "Other agents:" in received[0]
        assert "Bob (b)" in received[0]
        assert '"to"' in received[0]

    @pytest.mark.asyncio
    async def test_unknown_pattern_raises(self):
        alice = MockParticipant("a", "Alice")
        config = ExchangeConfig(pattern="telepathy", num_rounds=1)
        runner = ExchangeRunner(config)
        with pytest.raises(ValueError, match="Unknown interaction pattern"):
            await runner.run([alice])

    @pytest.mark.asyncio
    async def test_visibility_round_table(self):
        p1 = MockParticipant("a", "Alice")
        p2 = MockParticipant("b", "Bob")

        config = ExchangeConfig(pattern="round_table", num_rounds=1)
        runner = ExchangeRunner(config)
        result = await runner.run([p1, p2])

        for msg in result.messages:
            assert "a" in msg.visible_to
            assert "b" in msg.visible_to

    @pytest.mark.asyncio
    async def test_visibility_pairs(self):
        p1 = MockParticipant("a", "Alice")
        p2 = MockParticipant("b", "Bob")

        config = ExchangeConfig(pattern="pairs", num_rounds=1)
        runner = ExchangeRunner(config)
        result = await runner.run([p1, p2])

        for msg in result.messages:
            assert len(msg.visible_to) == 2

    @pytest.mark.asyncio
    async def test_topic_passed_to_participants(self):
        received_contexts: list[str] = []

        class CapturingParticipant:
            participant_id = "cap"
            name = "Capturer"

            async def respond(self, messages, context="", system_prompt=""):
                received_contexts.append(context)
                return "ok"

        config = ExchangeConfig(
            pattern="round_table",
            num_rounds=1,
            topic="AI ethics",
        )
        runner = ExchangeRunner(config)
        await runner.run([CapturingParticipant()])

        assert "AI ethics" in received_contexts[0]


class TestEnvironmentParticipant:
    @pytest.mark.asyncio
    async def test_no_fn_returns_empty(self):
        env = EnvironmentParticipant()
        result = await env.respond([])
        assert result == ""

    @pytest.mark.asyncio
    async def test_sync_fn(self):
        env = EnvironmentParticipant(
            response_fn=lambda msgs: f"Got {len(msgs)} messages",
        )
        result = await env.respond(
            [
                InteractionMessage(round=0, sender_id="a", sender_name="A", content="hi"),
            ]
        )
        assert result == "Got 1 messages"

    @pytest.mark.asyncio
    async def test_async_fn(self):
        async def my_fn(msgs):
            return f"Async: {len(msgs)}"

        env = EnvironmentParticipant(response_fn=my_fn)
        result = await env.respond([])
        assert result == "Async: 0"


class TestPresets:
    def test_agent_chat(self):
        config = agent_chat(rounds=5, topic="testing")
        assert config.num_rounds == 5
        assert config.topic == "testing"
        assert config.pattern == "round_table"

    def test_group_discussion(self):
        config = group_discussion(rounds=3, topic="design")
        assert config.num_rounds == 3
        assert config.memory_strategy == "selective"

    def test_debate(self):
        config = debate(topic="AI rights")
        assert "debate" in config.context.lower()
        assert config.topic == "AI rights"
