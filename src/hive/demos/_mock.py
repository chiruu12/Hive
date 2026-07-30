"""Deterministic scripted provider for demos -- no API keys required.

Shared by the product demos (coding team, HITL, MCP) so they can drive real
runtime machinery (ReAct loop, approval gate, MCP toolkit) without network
access. Responses are queued in order; once the queue is exhausted the last
response repeats, matching the test-suite MockProvider contract.
"""

from __future__ import annotations

from typing import Any

from hive.models.base import BaseProvider
from hive.runtime.types import GenerateResult, Message


class ScriptedProvider(BaseProvider):
    """A ``BaseProvider`` that replays a fixed script of messages.

    Usage:
        provider = ScriptedProvider([Message.assistant("hello")])
        result = await provider.generate_with_metadata(messages=[...])

    Each call pops the next scripted message; calls beyond the script length
    repeat the final message so demos never crash on extra turns. Calls are
    recorded in ``calls`` for assertions.
    """

    def __init__(self, responses: list[Message], model: str = "hive-demo-mock"):
        super().__init__(model=model, api_key=None)
        self._responses = list(responses) or [Message.assistant("ok")]
        self._call_count = 0
        self.calls: list[list[Message]] = []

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
        self.calls.append(list(messages))
        idx = min(self._call_count, len(self._responses) - 1)
        response = self._responses[idx]
        self._call_count += 1
        approx_tokens = max(1, len(response.content) // 4)
        return GenerateResult(
            message=response,
            model=self._model,
            input_tokens=approx_tokens,
            output_tokens=approx_tokens,
            cost_usd=0.0,
        )
