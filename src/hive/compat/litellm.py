"""LiteLLM-backed provider (optional ``compat`` extra).

Any LiteLLM model string (``"gpt-4o"``, ``"ollama/llama3"``, ...) works
anywhere a Hive ``BaseProvider`` is accepted. ``litellm`` is only imported
inside generations, so importing this module never requires the extra.
"""

from __future__ import annotations

import importlib.util
import sys
from typing import Any

from hive.errors import require_dependency
from hive.models.base import BaseProvider
from hive.models.conversion import (
    messages_to_openai,
    openai_response_to_message,
    tools_to_openai,
)
from hive.runtime.types import GenerateResult, Message


class LiteLLMProvider(BaseProvider):
    """A Hive provider that routes generations through LiteLLM.

    Extra keyword arguments are forwarded to ``litellm.acompletion``
    (e.g. ``api_base``, ``timeout``, ``num_retries``).
    """

    def __init__(self, model: str, api_key: str | None = None, **litellm_kwargs: Any) -> None:
        super().__init__(model, api_key)
        self._litellm_kwargs = litellm_kwargs

    @property
    def available(self) -> bool:
        if "litellm" in sys.modules:
            return True
        try:
            return importlib.util.find_spec("litellm") is not None
        except ValueError:  # imported without a spec (e.g. a test double)
            return False

    async def generate_with_metadata(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> GenerateResult:
        litellm = require_dependency("litellm", "compat")

        kwargs: dict[str, Any] = {
            "model": self._model,
            "messages": messages_to_openai(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            **self._litellm_kwargs,
        }
        if self._api_key:
            kwargs["api_key"] = self._api_key
        if tools:
            kwargs["tools"] = tools_to_openai(tools)

        response = await self._retry_with_backoff(litellm.acompletion, **kwargs)

        input_tokens = output_tokens = 0
        usage = getattr(response, "usage", None)
        if usage is not None:
            input_tokens = getattr(usage, "prompt_tokens", 0) or 0
            output_tokens = getattr(usage, "completion_tokens", 0) or 0

        return GenerateResult(
            message=openai_response_to_message(response),
            model=self._model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
        )
