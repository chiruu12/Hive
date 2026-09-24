"""Factory for creating STT providers."""

from __future__ import annotations

from hive.stt.base import STTProvider
from hive.stt.deepgram_stt import DeepgramSTT
from hive.stt.groq_stt import GroqSTT
from hive.stt.whisper_local import WhisperLocal

_PROVIDERS: dict[str, type[WhisperLocal | GroqSTT | DeepgramSTT]] = {
    "whisper": WhisperLocal,
    "groq": GroqSTT,
    "deepgram": DeepgramSTT,
}

_UNAVAILABLE: dict[str, str] = {
    "whisper": (
        "STT provider 'whisper' is unavailable. Install mlx-whisper "
        "(Apple Silicon) or faster-whisper (Linux/CPU)."
    ),
    "groq": ("STT provider 'groq' is unavailable. Set GROQ_API_KEY for the Groq Whisper API."),
    "deepgram": (
        "STT provider 'deepgram' is unavailable. Set DEEPGRAM_API_KEY for the Deepgram Nova-2 API."
    ),
}

_NO_PROVIDER = (
    "No STT provider available. Options:\n"
    "  1. Install mlx-whisper (Apple Silicon) or faster-whisper (Linux/CPU)\n"
    "  2. Set GROQ_API_KEY for Groq Whisper API\n"
    "  3. Set DEEPGRAM_API_KEY for Deepgram Nova-2 API"
)


def create_stt_provider(name: str | None = None) -> STTProvider:
    """Create an STT provider by name, or auto-detect the best available.

    Fail-closed selection and config:

    - Explicit ``name`` with a missing API key / backend raises ``RuntimeError``
      with a clear message (never returns an unusable provider).
    - Auto-detect raises ``RuntimeError`` when no provider is available.
    - Unknown ``name`` raises ``ValueError``.
    - Cloud providers (Groq / Deepgram) treat permanent 4xx responses
      (including 401) as non-retryable and fail immediately -- they do not
      loop on auth or client errors.
    """
    if name is not None:
        cls = _PROVIDERS.get(name)
        if cls is None:
            raise ValueError(f"Unknown STT provider: {name!r}. Choose from: {list(_PROVIDERS)}")
        provider = cls()
        if not provider.available:
            raise RuntimeError(_UNAVAILABLE.get(name, f"STT provider {name!r} is unavailable."))
        return provider

    # Auto-detect: local whisper first, then cloud APIs
    local = WhisperLocal()
    if local.available:
        return local

    groq = GroqSTT()
    if groq.available:
        return groq

    deepgram = DeepgramSTT()
    if deepgram.available:
        return deepgram

    raise RuntimeError(_NO_PROVIDER)
