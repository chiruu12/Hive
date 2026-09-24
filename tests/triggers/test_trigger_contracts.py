"""Contract tests for trigger failure modes and hotkey parse/fire semantics.

Locks dangerous/useful edges that the smoke tests in ``test_triggers.py`` skip:
webhook method mismatch, bad Content-Length, callback errors, and hotkey
combo parsing / in-flight dedup.
"""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, patch

import httpx
import pytest

from hive.triggers.webhook import WebhookTrigger


class TestWebhookFailureContracts:
    @pytest.mark.asyncio
    async def test_method_mismatch_returns_404_and_skips_callback(self) -> None:
        received: list[str] = []

        def handler(body: str) -> None:
            received.append(body)

        wh = WebhookTrigger(host="127.0.0.1", port=0)
        wh.register("/hook", handler, method="POST")
        await wh.start()
        port = wh._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.get(f"http://127.0.0.1:{port}/hook")
                assert resp.status_code == 404
        finally:
            await wh.stop()

        assert received == []

    @pytest.mark.asyncio
    async def test_invalid_content_length_returns_400(self) -> None:
        """Raw request -- httpx rewrites Content-Length, so speak HTTP by hand."""
        import asyncio

        received: list[str] = []

        def handler(body: str) -> None:
            received.append(body)

        wh = WebhookTrigger(host="127.0.0.1", port=0)
        wh.register("/hook", handler, method="POST")
        await wh.start()
        port = wh._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                b"POST /hook HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: not-a-number\r\n\r\n"
            )
            await writer.drain()
            status_line = await reader.readline()
            writer.close()
            await writer.wait_closed()
        finally:
            await wh.stop()

        assert status_line.startswith(b"HTTP/1.1 400")
        assert received == []

    @pytest.mark.asyncio
    async def test_callback_exception_returns_500(self) -> None:
        def handler(body: str) -> None:
            raise RuntimeError("boom")

        wh = WebhookTrigger(host="127.0.0.1", port=0)
        wh.register("/boom", handler, method="POST")
        await wh.start()
        port = wh._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

        try:
            async with httpx.AsyncClient() as client:
                resp = await client.post(
                    f"http://127.0.0.1:{port}/boom",
                    content=b"{}",
                )
                assert resp.status_code == 500
                assert resp.json()["status"] == 500
        finally:
            await wh.stop()


class TestHotkeyParseAndFireContracts:
    def test_parse_combo_requires_trigger_key(self) -> None:
        mock_keyboard = MagicMock()
        mock_keyboard.Key.cmd = "cmd_key"
        mod_attrs = {
            "cmd": "cmd_key",
            "ctrl": "ctrl_key",
            "alt": "alt_key",
            "shift": "shift_key",
        }
        with (
            patch("hive.triggers.hotkey._HAS_PYNPUT", True),
            patch("hive.triggers.hotkey.keyboard", mock_keyboard),
            patch("hive.triggers.hotkey._MODIFIER_ATTRS", mod_attrs),
        ):
            from hive.triggers.hotkey import _parse_combo

            with pytest.raises(ValueError, match="No trigger key"):
                _parse_combo("cmd+shift")

    def test_parse_combo_aliases_and_char_key(self) -> None:
        mock_keyboard = MagicMock()
        mock_keyboard.KeyCode.from_char.return_value = "m_key"
        mod_attrs = {
            "cmd": "cmd_key",
            "ctrl": "ctrl_key",
            "alt": "alt_key",
            "shift": "shift_key",
        }
        with (
            patch("hive.triggers.hotkey._HAS_PYNPUT", True),
            patch("hive.triggers.hotkey.keyboard", mock_keyboard),
            patch("hive.triggers.hotkey._MODIFIER_ATTRS", mod_attrs),
        ):
            from hive.triggers.hotkey import _parse_combo

            modifiers, key = _parse_combo("command+control+m")
            assert modifiers == frozenset({"cmd_key", "ctrl_key"})
            assert key == "m_key"
            mock_keyboard.KeyCode.from_char.assert_called_with("m")

    def test_fire_dedups_while_in_flight(self) -> None:
        mock_keyboard = MagicMock()
        mock_keyboard.Key.cmd = "cmd_key"
        mock_keyboard.KeyCode.from_char.return_value = "x_key"
        mod_attrs = {
            "cmd": "cmd_key",
            "ctrl": "ctrl_key",
            "alt": "alt_key",
            "shift": "shift_key",
        }

        started = threading.Event()
        release = threading.Event()
        calls = 0
        lock = threading.Lock()

        def slow_cb() -> None:
            nonlocal calls
            with lock:
                calls += 1
            started.set()
            release.wait(timeout=2.0)

        with (
            patch("hive.triggers.hotkey._HAS_PYNPUT", True),
            patch("hive.triggers.hotkey.keyboard", mock_keyboard),
            patch("hive.triggers.hotkey._MODIFIER_ATTRS", mod_attrs),
        ):
            from hive.triggers.hotkey import HotkeyTrigger

            ht = HotkeyTrigger()
            tid = ht.register("cmd+x", slow_cb)
            info = ht._triggers[tid]

            ht._fire(info)
            assert started.wait(timeout=1.0)
            ht._fire(info)  # must be ignored while first call runs
            release.set()
            deadline = time.monotonic() + 1.0
            while info["_in_flight"].is_set() and time.monotonic() < deadline:
                time.sleep(0.01)

        assert calls == 1
