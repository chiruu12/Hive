"""Tests for the OpenAI/LiteLLM tool adapter (T3-13)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Literal

import pytest

from hive.compat import (
    HiveToolAdapter,
    from_openai_tool_call,
    to_openai_functions,
    to_openai_tools,
)
from hive.tools import Toolkit, collect_tools, tool


class MathToolkit(Toolkit):
    @tool()
    def add(self, a: int, b: int) -> int:
        """Add two numbers.

        Args:
            a: First addend.
            b: Second addend.
        """
        return a + b

    @tool()
    def greet(self, name: str, greeting: str = "hello") -> str:
        """Greet someone.

        Args:
            name: Who to greet.
            greeting: Greeting word.
        """
        return f"{greeting} {name}"

    @tool()
    async def fetch(self, urls: list[str], mode: Literal["html", "text"] = "text") -> str:
        """Fetch URLs.

        Args:
            urls: URLs to fetch.
            mode: Extraction mode.
        """
        return ",".join(urls) + f" ({mode})"


class TestToOpenAITools:
    def test_shape(self) -> None:
        out = to_openai_tools(MathToolkit())
        assert {t["type"] for t in out} == {"function"}
        by_name = {t["function"]["name"]: t["function"] for t in out}
        assert set(by_name) == {"add", "greet", "fetch"}

        add = by_name["add"]
        assert add["description"] == "Add two numbers."
        assert add["parameters"]["type"] == "object"
        assert add["parameters"]["properties"]["a"] == {
            "type": "integer",
            "description": "First addend.",
        }
        assert add["parameters"]["required"] == ["a", "b"]

    def test_serializable_and_complex_types(self) -> None:
        out = to_openai_tools(MathToolkit())
        json.dumps(out)  # the wire payload must be JSON-serializable

        fetch = next(t["function"] for t in out if t["function"]["name"] == "fetch")
        props = fetch["parameters"]["properties"]
        assert props["urls"] == {
            "type": "array",
            "items": {"type": "string"},
            "description": "URLs to fetch.",
        }
        assert props["mode"]["enum"] == ["html", "text"]
        # Params with defaults are not required.
        assert fetch["parameters"]["required"] == ["urls"]

    def test_empty_toolkit(self) -> None:
        class Empty(Toolkit):
            pass

        assert to_openai_tools(Empty()) == []
        assert to_openai_functions(Empty()) == []

    def test_functions_legacy_shape(self) -> None:
        out = to_openai_functions(MathToolkit())
        assert all(set(f) == {"name", "description", "parameters"} for f in out)
        json.dumps(out)

    def test_list_of_tools_accepted(self) -> None:
        def multiply(a: int, b: int) -> int:
            """Multiply two numbers.

            Args:
                a: First factor.
                b: Second factor.
            """
            return a * b

        out = to_openai_tools(collect_tools(multiply))
        assert out[0]["function"]["name"] == "multiply"

    def test_valid_against_openai_sdk_types(self) -> None:
        from openai.types.chat import ChatCompletionToolParam
        from pydantic import TypeAdapter

        for entry in to_openai_tools(MathToolkit()):
            TypeAdapter(ChatCompletionToolParam).validate_python(entry)


class TestFromOpenAIToolCall:
    async def test_round_trip_full_dict_shape(self) -> None:
        adapter = HiveToolAdapter(MathToolkit())
        call = {
            "id": "call_1",
            "type": "function",
            "function": {"name": "add", "arguments": json.dumps({"a": 2, "b": 3})},
        }
        assert await adapter.from_openai_tool_call(call) == "5"

    async def test_round_trip_sdk_object_shape(self) -> None:
        adapter = HiveToolAdapter(MathToolkit())
        call = SimpleNamespace(
            id="call_2",
            type="function",
            function=SimpleNamespace(name="greet", arguments='{"name": "ada", "greeting": "hi"}'),
        )
        assert await adapter.from_openai_tool_call(call) == "hi ada"

    async def test_arguments_already_a_dict_uses_defaults(self) -> None:
        adapter = HiveToolAdapter(MathToolkit())
        call = {"name": "greet", "arguments": {"name": "ada"}}
        assert await adapter.from_openai_tool_call(call) == "hello ada"

    async def test_empty_arguments(self) -> None:
        class NoArgs(Toolkit):
            @tool()
            def ping(self) -> str:
                """Ping."""
                return "pong"

        adapter = HiveToolAdapter(NoArgs())
        assert (
            await adapter.from_openai_tool_call({"function": {"name": "ping", "arguments": ""}})
            == "pong"
        )
        assert await adapter.from_openai_tool_call({"name": "ping", "arguments": "{}"}) == "pong"

    async def test_async_tool(self) -> None:
        adapter = HiveToolAdapter(MathToolkit())
        call = {"name": "fetch", "arguments": {"urls": ["https://x"], "mode": "html"}}
        assert await adapter.from_openai_tool_call(call) == "https://x (html)"

    async def test_module_level_function(self) -> None:
        call = {"name": "add", "arguments": '{"a": 1, "b": 1}'}
        assert await from_openai_tool_call(call, MathToolkit()) == "2"

    async def test_unknown_tool_raises_key_error(self) -> None:
        adapter = HiveToolAdapter(MathToolkit())
        with pytest.raises(KeyError, match="nope"):
            await adapter.from_openai_tool_call({"name": "nope", "arguments": "{}"})

    async def test_malformed_json_raises_value_error(self) -> None:
        adapter = HiveToolAdapter(MathToolkit())
        with pytest.raises(ValueError, match="Malformed JSON arguments"):
            await adapter.from_openai_tool_call({"name": "add", "arguments": "not json"})

    async def test_missing_name_raises_value_error(self) -> None:
        adapter = HiveToolAdapter(MathToolkit())
        with pytest.raises(ValueError, match="missing a function name"):
            await adapter.from_openai_tool_call({"function": {"arguments": "{}"}})
