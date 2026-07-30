"""Additional IntentRouter contracts beyond the denote substring guard.

Locks fallback wiring, punctuation-adjacent word boundaries, and unexpected
structured-output shapes that production providers sometimes return.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from hive.routing.router import IntentClassification, IntentRouter
from hive.runtime.types import Message

INTENTS = {
    "task": "user wants to create a todo item",
    "note": "user wants to save information",
    "query": "user is asking a question",
}


def _text_provider(response_text: str) -> MagicMock:
    provider = MagicMock()
    provider.generate_structured = AsyncMock(side_effect=Exception("not supported"))
    provider.generate = AsyncMock(return_value=Message.assistant(response_text))
    return provider


class TestIntentRouterContracts:
    @pytest.mark.asyncio
    async def test_text_fallback_matches_intent_with_trailing_punctuation(self) -> None:
        """Word-boundary match must accept 'note.' / 'note!' as the intent token."""
        provider = _text_provider("intent: note.")
        router = IntentRouter(model=provider, intents=INTENTS, fallback="query")

        result = await router.classify("remember this")

        assert result.intent == "note"
        assert result.confidence == 0.5

    @pytest.mark.asyncio
    async def test_text_fallback_first_listed_intent_wins_on_multi_match(self) -> None:
        """Intent dict order wins -- not first occurrence in the model text."""
        provider = _text_provider("this looks like a query or a note")
        router = IntentRouter(model=provider, intents=INTENTS, fallback="task")

        result = await router.classify("ambiguous")

        # INTENTS order is task, note, query. "note" is checked before "query".
        assert result.intent == "note"

    @pytest.mark.asyncio
    async def test_structured_unexpected_shape_falls_back_to_text(self) -> None:
        """Non-IntentClassification / non-.parsed structured results use text path."""
        provider = MagicMock()
        provider.generate_structured = AsyncMock(return_value={"intent": "note"})
        provider.generate = AsyncMock(return_value=Message.assistant("note"))

        router = IntentRouter(model=provider, intents=INTENTS, fallback="query")
        result = await router.classify("save this")

        assert result.intent == "note"
        assert result.confidence == 0.5
        provider.generate.assert_called_once()

    @pytest.mark.asyncio
    async def test_custom_fallback_used_for_unknown_structured_intent(self) -> None:
        provider = MagicMock()
        provider.generate_structured = AsyncMock(
            return_value=IntentClassification(intent="dance", confidence=0.99)
        )
        router = IntentRouter(model=provider, intents=INTENTS, fallback="query")

        result = await router.classify("let's dance")

        assert result.intent == "query"
        assert result.confidence == 0.0
