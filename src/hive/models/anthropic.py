"""Anthropic Claude provider."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from hive.config import get_env
from hive.errors import require_dependency
from hive.models.base import Availability, BaseProvider, Capability
from hive.models.conversion import anthropic_response_to_message, messages_to_anthropic
from hive.models.registry import estimate_cost
from hive.runtime.structured import StructuredGenerateResult, pydantic_to_json_schema
from hive.runtime.types import (
    GenerateResult,
    Message,
    StreamEvent,
    StreamEventType,
)

logger = logging.getLogger(__name__)


class Anthropic(BaseProvider):
    """Anthropic Claude provider with native tool_use support."""

    CAPABILITIES = BaseProvider.CAPABILITIES | {Capability.STREAMING}

    def __init__(self, model: str = "claude-sonnet-4-6", api_key: str | None = None):
        anthropic = require_dependency("anthropic", "anthropic")

        key = api_key or get_env("ANTHROPIC_API_KEY") or None
        super().__init__(model, key)
        self._client = anthropic.AsyncAnthropic(api_key=key)
        self._has_key = bool(key)
        # This endpoint's parameter dialect, learned from its own refusals.
        # The Claude 5 family rejects `temperature` outright with a 400 that
        # names the parameter. The dialect belongs to whatever endpoint the
        # operator pointed this key at, so it is asked rather than guessed
        # from the model name. Default is what every model here accepted
        # before 5.x, so an unchanged deployment sends an unchanged payload.
        self._send_temperature = True

    def _learn_dialect(self, exc: Exception) -> bool:
        """Adopt this endpoint's dialect from its refusal. True if it changed.

        Returning False matters as much as True: it means the caller should
        raise rather than retry, so an ordinary error does not become two of
        them. Matching is on the parameter the server itself names in the
        message ("Unsupported parameter: 'temperature' ..."), never on the
        model name.
        """
        msg = str(exc)
        low = msg.lower()
        changed = False
        if "'temperature'" in low and "unsupported" in low and self._send_temperature:
            # Dropped rather than set to a guessed value: omitting the key
            # lets the server apply its own default.
            self._send_temperature = False
            changed = True
        if changed:
            logger.info(
                "Anthropic %s: adopting endpoint dialect (%s)",
                self._model,
                "no temperature",
            )
        return changed

    async def _create(self, **kwargs: Any) -> Any:
        """One messages.create, adopting the endpoint's dialect once on refusal."""
        try:
            return await self._retry_with_backoff(self._client.messages.create, **kwargs)
        except Exception as e:
            if self._learn_dialect(e):
                return await self._retry_with_backoff(
                    self._client.messages.create, **self._without_temperature(kwargs)
                )
            raise

    def _without_temperature(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        shaped = dict(kwargs)
        shaped.pop("temperature", None)
        return shaped

    # --- Tier presets ---

    @classmethod
    def lite(cls, **kwargs: Any) -> Anthropic:
        """Claude Haiku — fast and cheap."""
        return cls(model="claude-haiku-4-5", **kwargs)

    @classmethod
    def standard(cls, **kwargs: Any) -> Anthropic:
        """Claude Sonnet — balanced."""
        return cls(model="claude-sonnet-4-6", **kwargs)

    @classmethod
    def pro(cls, **kwargs: Any) -> Anthropic:
        """Claude Opus — most capable."""
        return cls(model="claude-opus-4-6", **kwargs)

    # --- Provider interface ---

    @property
    def available(self) -> bool:
        return self._has_key

    def availability(self) -> Availability:
        return Availability.AVAILABLE if self._has_key else Availability.NO_API_KEY

    def _build_request(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
        temperature: float,
        max_tokens: int,
    ) -> dict[str, Any]:
        """Assemble the messages.create kwargs shared by streaming and non-streaming."""
        system, api_messages = messages_to_anthropic(messages)
        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": api_messages,
            "max_tokens": max_tokens,
        }
        if self._send_temperature:
            kwargs["temperature"] = temperature
        if system:
            kwargs["system"] = system
        if tools:
            kwargs["tools"] = [
                {
                    "name": t["name"],
                    "description": t["description"],
                    "input_schema": t["input_schema"],
                }
                for t in tools
            ]
        return kwargs

    async def generate_with_metadata(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> GenerateResult:
        kwargs = self._build_request(messages, tools, temperature, max_tokens)
        t0 = time.time()

        response = await self._create(**kwargs)
        duration_ms = int((time.time() - t0) * 1000)

        input_tokens = response.usage.input_tokens
        output_tokens = response.usage.output_tokens
        cost = estimate_cost(self._model, input_tokens, output_tokens)

        return GenerateResult(
            message=anthropic_response_to_message(response),
            model=self._model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
            duration_ms=duration_ms,
        )

    async def generate_stream(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> AsyncIterator[StreamEvent]:
        """Stream text deltas, then emit a DONE event with the final message.

        Streaming opens a single request without the retry wrapper used by the
        non-streaming path, since partial output cannot be safely replayed.
        """
        kwargs = self._build_request(messages, tools, temperature, max_tokens)
        t0 = time.time()

        try:
            async with self._client.messages.stream(**kwargs) as stream:
                async for text in stream.text_stream:
                    if text:
                        yield StreamEvent(type=StreamEventType.TEXT, text=text)
                final = await stream.get_final_message()
        except Exception as e:
            if not self._learn_dialect(e):
                raise
            # Dialect adopted; one retry on the shaped request. A 400 lands
            # before any tokens stream, so nothing is replayed.
            async with self._client.messages.stream(**self._without_temperature(kwargs)) as stream:
                async for text in stream.text_stream:
                    if text:
                        yield StreamEvent(type=StreamEventType.TEXT, text=text)
                final = await stream.get_final_message()

        duration_ms = int((time.time() - t0) * 1000)
        input_tokens = final.usage.input_tokens
        output_tokens = final.usage.output_tokens
        cost = estimate_cost(self._model, input_tokens, output_tokens)

        yield StreamEvent(
            type=StreamEventType.DONE,
            result=GenerateResult(
                message=anthropic_response_to_message(final),
                model=self._model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost,
                duration_ms=duration_ms,
            ),
        )

    async def generate_structured(
        self,
        messages: list[Message],
        output_type: type[Any],
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> Any:
        schema = pydantic_to_json_schema(output_type)
        system, api_messages = messages_to_anthropic(messages)
        t0 = time.time()

        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": api_messages,
            "max_tokens": max_tokens,
            "tools": [
                {
                    "name": "structured_output",
                    "description": f"Return a {output_type.__name__} response",
                    "input_schema": schema,
                }
            ],
            "tool_choice": {"type": "tool", "name": "structured_output"},
        }
        if self._send_temperature:
            kwargs["temperature"] = temperature
        if system:
            kwargs["system"] = system

        response = await self._create(**kwargs)
        duration_ms = int((time.time() - t0) * 1000)

        input_tokens = response.usage.input_tokens
        output_tokens = response.usage.output_tokens
        cost = estimate_cost(self._model, input_tokens, output_tokens)

        tool_input: dict[str, Any] = {}
        for block in response.content:
            if block.type == "tool_use":
                tool_input = block.input
                break

        parsed = output_type.model_validate(tool_input)

        gen_result = GenerateResult(
            message=Message.assistant(json.dumps(tool_input)),
            model=self._model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
            duration_ms=duration_ms,
        )
        return StructuredGenerateResult(result=gen_result, parsed=parsed)
