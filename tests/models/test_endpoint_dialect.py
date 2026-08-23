"""Tests for endpoint dialect learning (unsupported-parameter adoption).

"OpenAI-compatible" and "Anthropic-compatible" are families of dialects, not
specs. The gpt-5.x line rejects ``max_tokens`` (it wants
``max_completion_tokens``) and rejects any temperature but the default; the
Claude 5 family rejects ``temperature`` outright. Both refusals are 400s that
name the offending parameter, so the provider adopts the dialect the endpoint's
own refusal names and retries once, rather than sniffing the model name.
"""

from __future__ import annotations

from typing import Any

import pytest

from hive.models.anthropic import Anthropic
from hive.models.openai import OpenAI
from hive.runtime.types import Message


class _DialectError(Exception):
    """A 400 that names an unsupported parameter, as both SDKs deliver."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.status_code = 400


def _response(text: str = "ok") -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=7, completion_tokens=4),
    )


class TestOpenAIDialect:
    @pytest.mark.asyncio
    async def test_max_tokens_refusal_switches_to_max_completion_tokens(self) -> None:
        p = OpenAI(api_key="sk-test")
        calls: list[dict[str, Any]] = []

        async def fake_create(**kwargs: Any) -> Any:
            calls.append(kwargs)
            if "max_tokens" in kwargs:
                raise _DialectError(
                    "Unsupported parameter: 'max_tokens' is not supported with "
                    "this model. Use 'max_completion_tokens' instead."
                )
            return _response()

        p._client.chat.completions.create = fake_create
        result = await p.generate_with_metadata([Message.user("hi")], None)

        assert result.message.content == "ok"
        assert len(calls) == 2
        assert "max_tokens" not in calls[1]
        assert calls[1]["max_completion_tokens"] == 4096

    @pytest.mark.asyncio
    async def test_temperature_refusal_drops_the_key(self) -> None:
        p = OpenAI(api_key="sk-test")
        calls: list[dict[str, Any]] = []

        async def fake_create(**kwargs: Any) -> Any:
            calls.append(kwargs)
            if "temperature" in kwargs:
                raise _DialectError(
                    "Unsupported value: 'temperature' does not support 0 with this model."
                )
            return _response()

        p._client.chat.completions.create = fake_create
        await p.generate_with_metadata([Message.user("hi")], None)

        assert len(calls) == 2
        assert "temperature" not in calls[1]

    @pytest.mark.asyncio
    async def test_learned_dialect_persists_across_calls(self) -> None:
        p = OpenAI(api_key="sk-test")
        calls: list[dict[str, Any]] = []

        async def fake_create(**kwargs: Any) -> Any:
            calls.append(kwargs)
            if "temperature" in kwargs:
                raise _DialectError(
                    "Unsupported value: 'temperature' does not support 0 with this model."
                )
            return _response()

        p._client.chat.completions.create = fake_create
        await p.generate_with_metadata([Message.user("one")], None)
        await p.generate_with_metadata([Message.user("two")], None)

        assert len(calls) == 3, "the second generate should not re-learn"
        assert all("temperature" not in c for c in calls[1:])

    @pytest.mark.asyncio
    async def test_an_ordinary_400_raises_without_adoption_retry(self) -> None:
        p = OpenAI(api_key="sk-test")
        calls: list[dict[str, Any]] = []

        async def fake_create(**kwargs: Any) -> Any:
            calls.append(kwargs)
            raise _DialectError("Invalid value for 'model': nope.")

        p._client.chat.completions.create = fake_create
        with pytest.raises(_DialectError):
            await p.generate_with_metadata([Message.user("hi")], None)

        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_default_payload_is_unchanged_for_tolerant_endpoints(self) -> None:
        p = OpenAI(api_key="sk-test")
        calls: list[dict[str, Any]] = []

        async def fake_create(**kwargs: Any) -> Any:
            calls.append(kwargs)
            return _response()

        p._client.chat.completions.create = fake_create
        await p.generate_with_metadata([Message.user("hi")], None)

        assert calls[0]["max_tokens"] == 4096
        assert calls[0]["temperature"] == 0.0
        assert "max_completion_tokens" not in calls[0]


class TestAnthropicDialect:
    @pytest.mark.asyncio
    async def test_temperature_refusal_drops_the_key_and_retries_once(self) -> None:
        from types import SimpleNamespace

        p = Anthropic(model="claude-opus-5", api_key="sk-test")
        calls: list[dict[str, Any]] = []

        async def fake_create(**kwargs: Any) -> Any:
            calls.append(kwargs)
            if "temperature" in kwargs:
                raise _DialectError(
                    "Unsupported parameter: 'temperature' is not supported with this model."
                )
            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="hello")],
                usage=SimpleNamespace(input_tokens=3, output_tokens=2),
                stop_reason=None,
            )

        p._client.messages.create = fake_create
        result = await p.generate_with_metadata([Message.user("hi")], None)

        assert result.message.content == "hello"
        assert len(calls) == 2
        assert "temperature" in calls[0]
        assert "temperature" not in calls[1]

    @pytest.mark.asyncio
    async def test_default_payload_still_carries_temperature(self) -> None:
        p = Anthropic(model="claude-sonnet-4-6", api_key="sk-test")

        async def fake_create(**kwargs: Any) -> Any:
            from types import SimpleNamespace

            return SimpleNamespace(
                content=[SimpleNamespace(type="text", text="ok")],
                usage=SimpleNamespace(input_tokens=1, output_tokens=1),
                stop_reason=None,
            )

        p._client.messages.create = fake_create
        await p.generate_with_metadata([Message.user("hi")], None)

        # Built lazily; inspect what a single call would send.
        kwargs = p._build_request([Message.user("hi")], None, 0.0, 4096)
        assert kwargs["temperature"] == 0.0
        assert kwargs["max_tokens"] == 4096
