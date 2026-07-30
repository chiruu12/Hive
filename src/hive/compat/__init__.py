"""Adapters for external LLM tool-calling stacks (OpenAI SDK, LiteLLM).

Only schema conversion and call dispatch -- no agent-framework bridging.
"""

from hive.compat.litellm import LiteLLMProvider
from hive.compat.openai import (
    HiveToolAdapter,
    from_openai_tool_call,
    to_openai_functions,
    to_openai_tools,
)

__all__ = [
    "HiveToolAdapter",
    "LiteLLMProvider",
    "from_openai_tool_call",
    "to_openai_functions",
    "to_openai_tools",
]
