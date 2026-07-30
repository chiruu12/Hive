"""Convert Hive tools to/from the OpenAI function-calling format.

The output matches what ``chat.completions.create(tools=...)`` expects, so it
works unchanged with the OpenAI SDK, LiteLLM, and OpenAI-compatible endpoints.
"""

from __future__ import annotations

import json
from typing import Any

from hive.models.conversion import tools_to_openai
from hive.tools.base import Tool, Toolkit

ToolSource = Toolkit | list[Tool]


def _as_tool_list(tools: ToolSource) -> list[Tool]:
    return tools.get_tools() if isinstance(tools, Toolkit) else list(tools)


def to_openai_tools(tools: ToolSource) -> list[dict[str, Any]]:
    """Hive tools -> the OpenAI ``tools=`` array (``type: "function"`` entries)."""
    return tools_to_openai([t.to_schema() for t in _as_tool_list(tools)])


def to_openai_functions(tools: ToolSource) -> list[dict[str, Any]]:
    """Hive tools -> the legacy OpenAI ``functions=`` array (bare function objects)."""
    return [
        {"name": t.name, "description": t.description, "parameters": t.parameters}
        for t in _as_tool_list(tools)
    ]


async def from_openai_tool_call(tool_call: Any, tools: ToolSource) -> str:
    """Execute one OpenAI tool call against Hive tools, returning the result string."""
    return await HiveToolAdapter(tools).from_openai_tool_call(tool_call)


def _parse_tool_call(tool_call: Any) -> tuple[str, dict[str, Any]]:
    """Pull ``(name, arguments)`` out of dict- or SDK-object-shaped tool calls."""
    fn = (
        tool_call.get("function", tool_call)
        if isinstance(tool_call, dict)
        else getattr(tool_call, "function", tool_call)
    )
    if isinstance(fn, dict):
        name: str = fn.get("name", "")
        raw_args = fn.get("arguments") or "{}"
    else:
        name = getattr(fn, "name", "")
        raw_args = getattr(fn, "arguments", None) or "{}"

    if not name:
        raise ValueError(f"OpenAI tool call is missing a function name: {tool_call!r}")
    if isinstance(raw_args, str):
        try:
            arguments = json.loads(raw_args)
        except json.JSONDecodeError as e:
            raise ValueError(f"Malformed JSON arguments for tool {name!r}: {raw_args!r}") from e
    else:
        arguments = raw_args
    if not isinstance(arguments, dict):
        raise ValueError(f"Arguments for tool {name!r} must decode to an object: {arguments!r}")
    return name, arguments


class HiveToolAdapter:
    """Adapt a Hive ``Toolkit`` (or ``list[Tool]``) to OpenAI tool calling.

    Converts tool schemas into the arrays OpenAI/LiteLLM expect and executes
    the tool calls they emit. Reusable across calls; tools are looked up by name.
    """

    def __init__(self, tools: ToolSource) -> None:
        self._tools = _as_tool_list(tools)
        self._by_name = {t.name: t for t in self._tools}

    def to_openai_tools(self) -> list[dict[str, Any]]:
        """OpenAI ``tools=`` array for ``chat.completions`` / ``litellm.completion``."""
        return to_openai_tools(self._tools)

    def to_openai_functions(self) -> list[dict[str, Any]]:
        """Legacy OpenAI ``functions=`` array."""
        return to_openai_functions(self._tools)

    async def from_openai_tool_call(self, tool_call: Any) -> str:
        """Execute one OpenAI tool call and return the tool's string result.

        Accepts the full ``{"type": "function", "function": {...}}`` dict, a
        bare ``{"name", "arguments"}`` dict, or an SDK object with
        ``.function.name`` / ``.function.arguments``.

        Raises ``ValueError`` for a missing name or malformed JSON arguments,
        and ``KeyError`` when the model names a tool this adapter doesn't have.
        """
        name, arguments = _parse_tool_call(tool_call)
        tool = self._by_name.get(name)
        if tool is None:
            raise KeyError(f"Unknown tool {name!r}; available: {sorted(self._by_name)}")
        return await tool.call(**arguments)
