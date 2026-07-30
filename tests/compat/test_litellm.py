"""Tests for the optional LiteLLM provider (T3-13).

``litellm`` is not a test dependency: the happy-path tests inject a fake
``litellm`` module into ``sys.modules`` (``require_dependency`` picks it up),
and the guard-path tests simulate the package being absent.
"""

from __future__ import annotations

import importlib
import importlib.util
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from hive.compat import LiteLLMProvider
from hive.errors import MissingDependencyError
from hive.runtime.types import Message


def _fake_litellm(response: Any, recorded: dict[str, Any]) -> ModuleType:
    mod = ModuleType("litellm")

    async def acompletion(**kwargs: Any) -> Any:
        recorded.update(kwargs)
        return response

    mod.acompletion = acompletion  # type: ignore[attr-defined]
    return mod


def _text_response(text: str, usage: Any = None) -> Any:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text, tool_calls=None))],
        usage=usage,
    )


class TestAvailability:
    def test_unavailable_without_extra(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delitem(sys.modules, "litellm", raising=False)
        monkeypatch.setattr(importlib.util, "find_spec", lambda name, package=None: None)
        assert LiteLLMProvider(model="x").available is False

    def test_available_once_importable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setitem(sys.modules, "litellm", _fake_litellm(None, {}))
        assert LiteLLMProvider(model="x").available is True

    async def test_missing_extra_raises_clear_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delitem(sys.modules, "litellm", raising=False)
        real_import_module = importlib.import_module

        def fake_import_module(name: str, package: str | None = None) -> Any:
            if name == "litellm":
                raise ImportError("No module named 'litellm'")
            return real_import_module(name, package)

        monkeypatch.setattr(importlib, "import_module", fake_import_module)
        provider = LiteLLMProvider(model="gpt-4o")
        with pytest.raises(MissingDependencyError, match=r"hive-agent\[compat\]"):
            await provider.generate_with_metadata([Message.user("hi")])


class TestGenerate:
    async def test_generation_round_trips_openai_conversion(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        response = _text_response(
            "hi there", usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2)
        )
        recorded: dict[str, Any] = {}
        monkeypatch.setitem(sys.modules, "litellm", _fake_litellm(response, recorded))

        provider = LiteLLMProvider(model="claude-3-5-sonnet", api_key="k", timeout=30)
        tools = [{"name": "add", "description": "Add", "input_schema": {"type": "object"}}]
        result = await provider.generate_with_metadata(
            [Message.system("sys"), Message.user("hi")],
            tools=tools,
            temperature=0.5,
            max_tokens=100,
        )

        assert result.message.content == "hi there"
        assert result.model == "claude-3-5-sonnet"
        assert result.input_tokens == 3
        assert result.output_tokens == 2

        assert recorded["model"] == "claude-3-5-sonnet"
        assert recorded["api_key"] == "k"
        assert recorded["timeout"] == 30  # extra kwargs forwarded to litellm
        assert recorded["temperature"] == 0.5
        assert recorded["max_tokens"] == 100
        assert recorded["messages"] == [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
        ]
        assert recorded["tools"] == [
            {
                "type": "function",
                "function": {"name": "add", "description": "Add", "parameters": {"type": "object"}},
            }
        ]

    async def test_tool_call_response_and_no_usage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                id="c1",
                                function=SimpleNamespace(name="add", arguments='{"a": 1}'),
                            )
                        ],
                    )
                )
            ],
            usage=None,
        )
        monkeypatch.setitem(sys.modules, "litellm", _fake_litellm(response, {}))

        provider = LiteLLMProvider(model="gpt-4o")
        result = await provider.generate_with_metadata([Message.user("x")])

        assert result.message.tool_calls[0].id == "c1"
        assert result.message.tool_calls[0].name == "add"
        assert result.message.tool_calls[0].arguments == {"a": 1}
        assert result.input_tokens == 0
        assert result.output_tokens == 0

    async def test_no_tools_omits_tools_kwarg(self, monkeypatch: pytest.MonkeyPatch) -> None:
        recorded: dict[str, Any] = {}
        monkeypatch.setitem(sys.modules, "litellm", _fake_litellm(_text_response("ok"), recorded))

        provider = LiteLLMProvider(model="gpt-4o")
        await provider.generate_with_metadata([Message.user("hi")])

        assert "tools" not in recorded
        assert "api_key" not in recorded
