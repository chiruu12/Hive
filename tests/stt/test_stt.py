"""Tests for STT providers."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from hive.stt.base import TranscriptionResult
from hive.stt.deepgram_stt import DeepgramSTT
from hive.stt.factory import create_stt_provider
from hive.stt.groq_stt import GroqSTT
from hive.stt.whisper_local import WhisperLocal


class TestTranscriptionResult:
    def test_defaults(self) -> None:
        r = TranscriptionResult(text="hello")
        assert r.text == "hello"
        assert r.language == ""
        assert r.duration_ms == 0
        assert r.provider == ""

    def test_full(self) -> None:
        r = TranscriptionResult(text="hi", language="en", duration_ms=1500, provider="groq")
        assert r.language == "en"
        assert r.duration_ms == 1500

    def test_pydantic_serialization(self) -> None:
        r = TranscriptionResult(text="test", language="en", duration_ms=500, provider="groq")
        d = r.model_dump()
        assert d == {"text": "test", "language": "en", "duration_ms": 500, "provider": "groq"}
        r2 = TranscriptionResult.model_validate(d)
        assert r2.text == "test"

    def test_rejects_negative_duration(self) -> None:
        from pydantic import ValidationError

        with pytest.raises(ValidationError):
            TranscriptionResult(text="hi", duration_ms=-1)


class TestWhisperLocal:
    def test_available_without_backends(self) -> None:
        with (
            patch("hive.stt.whisper_local._HAS_MLX_WHISPER", False),
            patch("hive.stt.whisper_local._HAS_FASTER_WHISPER", False),
        ):
            w = WhisperLocal()
            w._backend = ""
            assert not w.available

    def test_ensure_model_raises_without_backend(self) -> None:
        w = WhisperLocal()
        w._backend = ""
        with pytest.raises(RuntimeError, match="No whisper backend"):
            w._ensure_model()

    @pytest.mark.asyncio
    async def test_transcribe_mlx(self, tmp_path: Path) -> None:
        audio_file = tmp_path / "test.wav"
        audio_file.write_bytes(b"fake-audio")

        mock_mod = MagicMock()
        mock_mod.transcribe.return_value = {
            "text": " hello world ",
            "language": "en",
            "segments": [],
        }

        w = WhisperLocal(model_size="tiny")
        w._backend = "mlx"
        w._model = "mlx-community/whisper-tiny"

        with patch("hive.stt.whisper_local._mlx_whisper_mod", mock_mod):
            result = await w.transcribe(audio_file)

        assert result.text == "hello world"
        assert result.language == "en"
        assert result.provider == "mlx-whisper"

    @pytest.mark.asyncio
    async def test_transcribe_faster(self, tmp_path: Path) -> None:
        audio_file = tmp_path / "test.wav"
        audio_file.write_bytes(b"fake-audio")

        mock_segment = MagicMock()
        mock_segment.text = " hello world"
        mock_info = MagicMock()
        mock_info.language = "en"
        mock_info.duration = 2.5

        mock_model = MagicMock()
        mock_model.transcribe.return_value = ([mock_segment], mock_info)

        w = WhisperLocal(model_size="base")
        w._backend = "faster"
        w._model = mock_model

        result = await w.transcribe(audio_file)

        assert result.text == "hello world"
        assert result.language == "en"
        assert result.duration_ms == 2500
        assert result.provider == "faster-whisper"


def _http_response(status_code: int, json_data: dict | None = None) -> MagicMock:
    """Build a mock httpx.Response; error statuses raise on raise_for_status()."""
    mock_resp = MagicMock(spec=httpx.Response)
    mock_resp.status_code = status_code
    mock_resp.json.return_value = json_data or {}
    mock_resp.request = MagicMock(spec=httpx.Request)
    if status_code >= 400:
        mock_resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            f"HTTP {status_code}",
            request=mock_resp.request,
            response=mock_resp,
        )
    else:
        mock_resp.raise_for_status = MagicMock()
    return mock_resp


_GROQ_OK = {"text": " hello ", "language": "en", "duration": 1.5}
_DEEPGRAM_OK = {
    "results": {
        "channels": [
            {
                "alternatives": [{"transcript": " hello deepgram "}],
                "detected_language": "en",
            }
        ],
        "metadata": {"duration": 2.0},
    }
}


class TestGroqSTT:
    def test_available_with_key(self) -> None:
        g = GroqSTT(api_key="test-key")
        assert g.available

    def test_not_available_without_key(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            g = GroqSTT(api_key="")
            assert not g.available

    @pytest.mark.asyncio
    async def test_transcribe(self, tmp_path: Path) -> None:
        audio_file = tmp_path / "test.wav"
        audio_file.write_bytes(b"fake-audio")

        mock_client = AsyncMock()
        mock_client.post.return_value = _http_response(200, _GROQ_OK)
        mock_client.is_closed = False

        g = GroqSTT(api_key="test-key")
        g._client = mock_client
        result = await g.transcribe(audio_file)

        assert result.text == "hello"
        assert result.language == "en"
        assert result.duration_ms == 1500
        assert result.provider == "groq"

    @pytest.mark.asyncio
    async def test_transcribe_bytes(self) -> None:
        response_data = {"text": "from bytes", "language": "fr", "duration": 0.8}

        mock_client = AsyncMock()
        mock_client.post.return_value = _http_response(200, response_data)
        mock_client.is_closed = False

        g = GroqSTT(api_key="test-key")
        g._client = mock_client
        result = await g.transcribe_bytes(b"raw-audio")

        assert result.text == "from bytes"
        assert result.provider == "groq"


class TestGroqSTTRetry:
    """Retry/backoff contracts for GroqSTT -- no real API key required."""

    @pytest.fixture
    def audio_file(self, tmp_path: Path) -> Path:
        path = tmp_path / "test.wav"
        path.write_bytes(b"fake-audio")
        return path

    @pytest.mark.asyncio
    @patch("hive.stt.groq_stt.asyncio.sleep", new_callable=AsyncMock)
    @pytest.mark.parametrize("status", [429, 500, 502, 503])
    async def test_retryable_status_retries_then_succeeds(
        self, mock_sleep: AsyncMock, audio_file: Path, status: int
    ) -> None:
        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            _http_response(status),
            _http_response(200, _GROQ_OK),
        ]
        mock_client.is_closed = False

        g = GroqSTT(api_key="test-key", max_retries=2)
        g._client = mock_client
        result = await g.transcribe(audio_file)

        assert result.text == "hello"
        assert mock_client.post.call_count == 2
        assert mock_sleep.call_count == 1
        assert mock_sleep.call_args.args[0] == 1.0

    @pytest.mark.asyncio
    @patch("hive.stt.groq_stt.asyncio.sleep", new_callable=AsyncMock)
    async def test_retryable_status_exhausted_raises(
        self, mock_sleep: AsyncMock, audio_file: Path
    ) -> None:
        mock_client = AsyncMock()
        mock_client.post.return_value = _http_response(429)
        mock_client.is_closed = False

        g = GroqSTT(api_key="test-key", max_retries=2)
        g._client = mock_client
        with pytest.raises(httpx.HTTPStatusError):
            await g.transcribe(audio_file)

        assert mock_client.post.call_count == 3  # initial + 2 retries
        assert mock_sleep.call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 401, 403, 404])
    async def test_non_retryable_status_fail_closed(self, audio_file: Path, status: int) -> None:
        mock_client = AsyncMock()
        mock_client.post.return_value = _http_response(status)
        mock_client.is_closed = False

        g = GroqSTT(api_key="test-key", max_retries=3)
        g._client = mock_client
        with pytest.raises(httpx.HTTPStatusError):
            await g.transcribe(audio_file)

        assert mock_client.post.call_count == 1

    @pytest.mark.asyncio
    @patch("hive.stt.groq_stt.asyncio.sleep", new_callable=AsyncMock)
    async def test_network_error_retries_then_succeeds(
        self, mock_sleep: AsyncMock, audio_file: Path
    ) -> None:
        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            httpx.ConnectError("refused"),
            _http_response(200, _GROQ_OK),
        ]
        mock_client.is_closed = False

        g = GroqSTT(api_key="test-key", max_retries=2)
        g._client = mock_client
        result = await g.transcribe(audio_file)

        assert result.text == "hello"
        assert mock_client.post.call_count == 2
        assert mock_sleep.call_count == 1

    @pytest.mark.asyncio
    @patch("hive.stt.groq_stt.asyncio.sleep", new_callable=AsyncMock)
    async def test_network_error_exhausted_raises(
        self, mock_sleep: AsyncMock, audio_file: Path
    ) -> None:
        mock_client = AsyncMock()
        mock_client.post.side_effect = httpx.ConnectError("refused")
        mock_client.is_closed = False

        g = GroqSTT(api_key="test-key", max_retries=1)
        g._client = mock_client
        with pytest.raises(httpx.ConnectError):
            await g.transcribe(audio_file)

        assert mock_client.post.call_count == 2
        assert mock_sleep.call_count == 1

    @pytest.mark.asyncio
    @patch("hive.stt.groq_stt.asyncio.sleep", new_callable=AsyncMock)
    async def test_exponential_backoff_delays(
        self, mock_sleep: AsyncMock, audio_file: Path
    ) -> None:
        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            _http_response(503),
            _http_response(503),
            _http_response(200, _GROQ_OK),
        ]
        mock_client.is_closed = False

        g = GroqSTT(api_key="test-key", max_retries=3)
        g._client = mock_client
        await g.transcribe(audio_file)

        delays = [call.args[0] for call in mock_sleep.call_args_list]
        assert delays == [1.0, 2.0]


class TestDeepgramSTT:
    def test_available_with_key(self) -> None:
        d = DeepgramSTT(api_key="test-key")
        assert d.available

    def test_not_available_without_key(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            d = DeepgramSTT(api_key="")
            assert not d.available

    @pytest.mark.asyncio
    async def test_transcribe(self, tmp_path: Path) -> None:
        audio_file = tmp_path / "test.wav"
        audio_file.write_bytes(b"fake-audio")

        mock_client = AsyncMock()
        mock_client.post.return_value = _http_response(200, _DEEPGRAM_OK)
        mock_client.is_closed = False

        d = DeepgramSTT(api_key="test-key")
        d._client = mock_client
        result = await d.transcribe(audio_file)

        assert result.text == "hello deepgram"
        assert result.language == "en"
        assert result.duration_ms == 2000
        assert result.provider == "deepgram"


class TestDeepgramSTTRetry:
    """Retry/backoff contracts for DeepgramSTT -- no real API key required."""

    @pytest.fixture
    def audio_file(self, tmp_path: Path) -> Path:
        path = tmp_path / "test.wav"
        path.write_bytes(b"fake-audio")
        return path

    @pytest.mark.asyncio
    @patch("hive.stt.deepgram_stt.asyncio.sleep", new_callable=AsyncMock)
    @pytest.mark.parametrize("status", [429, 500, 502, 503])
    async def test_retryable_status_retries_then_succeeds(
        self, mock_sleep: AsyncMock, audio_file: Path, status: int
    ) -> None:
        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            _http_response(status),
            _http_response(200, _DEEPGRAM_OK),
        ]
        mock_client.is_closed = False

        d = DeepgramSTT(api_key="test-key", max_retries=2)
        d._client = mock_client
        result = await d.transcribe(audio_file)

        assert result.text == "hello deepgram"
        assert mock_client.post.call_count == 2
        assert mock_sleep.call_count == 1

    @pytest.mark.asyncio
    @patch("hive.stt.deepgram_stt.asyncio.sleep", new_callable=AsyncMock)
    async def test_retryable_status_exhausted_raises(
        self, mock_sleep: AsyncMock, audio_file: Path
    ) -> None:
        mock_client = AsyncMock()
        mock_client.post.return_value = _http_response(500)
        mock_client.is_closed = False

        d = DeepgramSTT(api_key="test-key", max_retries=2)
        d._client = mock_client
        with pytest.raises(httpx.HTTPStatusError):
            await d.transcribe(audio_file)

        assert mock_client.post.call_count == 3
        assert mock_sleep.call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [400, 401, 403, 404])
    async def test_non_retryable_status_fail_closed(self, audio_file: Path, status: int) -> None:
        mock_client = AsyncMock()
        mock_client.post.return_value = _http_response(status)
        mock_client.is_closed = False

        d = DeepgramSTT(api_key="test-key", max_retries=3)
        d._client = mock_client
        with pytest.raises(httpx.HTTPStatusError):
            await d.transcribe(audio_file)

        assert mock_client.post.call_count == 1

    @pytest.mark.asyncio
    @patch("hive.stt.deepgram_stt.asyncio.sleep", new_callable=AsyncMock)
    async def test_network_error_retries_then_succeeds(
        self, mock_sleep: AsyncMock, audio_file: Path
    ) -> None:
        mock_client = AsyncMock()
        mock_client.post.side_effect = [
            httpx.TimeoutException("timed out"),
            _http_response(200, _DEEPGRAM_OK),
        ]
        mock_client.is_closed = False

        d = DeepgramSTT(api_key="test-key", max_retries=2)
        d._client = mock_client
        result = await d.transcribe(audio_file)

        assert result.text == "hello deepgram"
        assert mock_client.post.call_count == 2
        assert mock_sleep.call_count == 1

    @pytest.mark.asyncio
    @patch("hive.stt.deepgram_stt.asyncio.sleep", new_callable=AsyncMock)
    async def test_network_error_exhausted_raises(
        self, mock_sleep: AsyncMock, audio_file: Path
    ) -> None:
        mock_client = AsyncMock()
        mock_client.post.side_effect = httpx.ConnectError("refused")
        mock_client.is_closed = False

        d = DeepgramSTT(api_key="test-key", max_retries=1)
        d._client = mock_client
        with pytest.raises(httpx.ConnectError):
            await d.transcribe(audio_file)

        assert mock_client.post.call_count == 2
        assert mock_sleep.call_count == 1


class TestFactory:
    def test_explicit_groq(self) -> None:
        with patch.dict("os.environ", {"GROQ_API_KEY": "key123"}):
            provider = create_stt_provider("groq")
        assert isinstance(provider, GroqSTT)

    def test_explicit_deepgram(self) -> None:
        with patch.dict("os.environ", {"DEEPGRAM_API_KEY": "key456"}):
            provider = create_stt_provider("deepgram")
        assert isinstance(provider, DeepgramSTT)

    def test_explicit_whisper(self) -> None:
        with patch.object(WhisperLocal, "available", new_callable=lambda: property(lambda s: True)):
            provider = create_stt_provider("whisper")
        assert isinstance(provider, WhisperLocal)

    def test_unknown_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown STT provider"):
            create_stt_provider("nonexistent")

    def test_explicit_groq_missing_key_fail_closed(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            with pytest.raises(RuntimeError, match="GROQ_API_KEY"):
                create_stt_provider("groq")

    def test_explicit_deepgram_missing_key_fail_closed(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            with pytest.raises(RuntimeError, match="DEEPGRAM_API_KEY"):
                create_stt_provider("deepgram")

    def test_explicit_whisper_unavailable_fail_closed(self) -> None:
        with patch.object(
            WhisperLocal, "available", new_callable=lambda: property(lambda s: False)
        ):
            with pytest.raises(RuntimeError, match="whisper"):
                create_stt_provider("whisper")

    def test_auto_detect_groq(self) -> None:
        with (
            patch.object(WhisperLocal, "available", new_callable=lambda: property(lambda s: False)),
            patch.dict("os.environ", {"GROQ_API_KEY": "key123"}),
        ):
            provider = create_stt_provider()
            assert isinstance(provider, GroqSTT)

    def test_auto_detect_deepgram(self) -> None:
        with (
            patch.object(WhisperLocal, "available", new_callable=lambda: property(lambda s: False)),
            patch.dict("os.environ", {"DEEPGRAM_API_KEY": "key456"}, clear=True),
        ):
            provider = create_stt_provider()
            assert isinstance(provider, DeepgramSTT)

    def test_auto_detect_none_raises(self) -> None:
        with (
            patch.object(WhisperLocal, "available", new_callable=lambda: property(lambda s: False)),
            patch.dict("os.environ", {}, clear=True),
        ):
            with pytest.raises(RuntimeError, match="No STT provider available"):
                create_stt_provider()
