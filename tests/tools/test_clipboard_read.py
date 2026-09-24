"""Tests for ClipboardToolkit.read_clipboard."""

from __future__ import annotations

import logging

import pytest

from hive.tools.clipboard import toolkit as cb


@pytest.mark.asyncio
async def test_read_clipboard_returns_trimmed_text(monkeypatch):
    async def fake() -> str:
        return "  https://example.com  \n"

    monkeypatch.setattr(cb, "_read_from_system_clipboard", fake)
    tk = cb.ClipboardToolkit()
    assert await tk.read_clipboard() == "https://example.com"


@pytest.mark.asyncio
async def test_read_clipboard_empty(monkeypatch):
    async def fake() -> str:
        return "   \n"

    monkeypatch.setattr(cb, "_read_from_system_clipboard", fake)
    tk = cb.ClipboardToolkit()
    assert "empty" in (await tk.read_clipboard()).lower()


@pytest.mark.asyncio
async def test_read_clipboard_unavailable(monkeypatch):
    async def fake() -> None:
        return None

    monkeypatch.setattr(cb, "_read_from_system_clipboard", fake)
    tk = cb.ClipboardToolkit()
    assert "couldn't read" in (await tk.read_clipboard()).lower()


@pytest.mark.asyncio
async def test_read_clipboard_under_limit_pass_through(monkeypatch):
    text = "x" * cb.MAX_CLIPBOARD_BYTES

    async def fake() -> str:
        return text

    monkeypatch.setattr(cb, "_read_from_system_clipboard", fake)
    tk = cb.ClipboardToolkit()
    assert await tk.read_clipboard() == text


@pytest.mark.asyncio
async def test_read_clipboard_truncates_over_limit(monkeypatch):
    over = cb.MAX_CLIPBOARD_BYTES + 500

    async def fake() -> str:
        return "y" * over

    monkeypatch.setattr(cb, "_read_from_system_clipboard", fake)
    tk = cb.ClipboardToolkit()
    result = await tk.read_clipboard()

    assert f"truncated ({over} chars > {cb.MAX_CLIPBOARD_BYTES} limit)" in result
    assert result.endswith("...")
    assert len(result.split("\n", 1)[1]) == cb.MAX_CLIPBOARD_BYTES + 3  # content + "..."


@pytest.mark.asyncio
async def test_read_clipboard_binary_replaced(monkeypatch):
    """Invalid UTF-8 from the OS clipboard is decoded with replacement chars."""

    async def fake() -> str:
        return b"\xff\xfebinary blob\xff".decode("utf-8", errors="replace")

    monkeypatch.setattr(cb, "_read_from_system_clipboard", fake)
    tk = cb.ClipboardToolkit()
    result = await tk.read_clipboard()
    assert "\ufffd" in result
    assert "binary blob" in result


@pytest.mark.asyncio
async def test_read_clipboard_exposed_as_tool() -> None:
    tk = cb.ClipboardToolkit()
    tk.bind("agent")
    assert "read_clipboard" in {t.name for t in tk.get_tools()}


@pytest.mark.asyncio
async def test_helper_unsupported_platform(monkeypatch):
    monkeypatch.setattr(cb.platform, "system", lambda: "Windows")
    assert await cb._read_from_system_clipboard() is None


class _FakeProc:
    def __init__(self, returncode: int, stdout: bytes) -> None:
        self.returncode = returncode
        self._stdout = stdout

    async def communicate(self):
        return self._stdout, b""


@pytest.mark.asyncio
async def test_helper_reads_subprocess_stdout(monkeypatch):
    """The macOS/Linux path returns decoded stdout when the command succeeds."""
    monkeypatch.setattr(cb.platform, "system", lambda: "Darwin")

    async def fake_exec(*cmd, **kwargs):
        return _FakeProc(0, b"copied text\n")

    monkeypatch.setattr(cb.asyncio, "create_subprocess_exec", fake_exec)
    assert await cb._read_from_system_clipboard() == "copied text\n"


@pytest.mark.asyncio
async def test_helper_nonzero_returncode_is_none(monkeypatch):
    """A failed clipboard command yields None (never raises)."""
    monkeypatch.setattr(cb.platform, "system", lambda: "Linux")

    async def fake_exec(*cmd, **kwargs):
        return _FakeProc(1, b"")

    monkeypatch.setattr(cb.asyncio, "create_subprocess_exec", fake_exec)
    assert await cb._read_from_system_clipboard() is None


class TestReadClipboardSensitiveWarning:
    @pytest.mark.asyncio
    async def test_private_key_warns_but_returns_content(self, monkeypatch):
        pem = (
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "b3BlbnNzaC1rZXktdjEAAAAA\n"
            "-----END OPENSSH PRIVATE KEY-----"
        )

        async def fake() -> str:
            return pem

        monkeypatch.setattr(cb, "_read_from_system_clipboard", fake)
        tk = cb.ClipboardToolkit()
        result = await tk.read_clipboard()
        assert "WARNING" in result
        assert "private_key_block" in result
        assert pem in result  # warns, does not block

    @pytest.mark.asyncio
    async def test_api_key_warns_and_log_never_leaks_secret(self, monkeypatch, caplog):
        secret = "sk-ant-" + "a" * 40

        async def fake() -> str:
            return f"here is the key: {secret}"

        monkeypatch.setattr(cb, "_read_from_system_clipboard", fake)
        tk = cb.ClipboardToolkit()
        tk.bind("agent-a")
        with caplog.at_level(logging.WARNING, logger="hive.tools.clipboard.toolkit"):
            result = await tk.read_clipboard()
        assert "openai_or_anthropic_key" in result
        assert "agent-a" in caplog.text
        assert "openai_or_anthropic_key" in caplog.text
        assert secret not in caplog.text

    @pytest.mark.asyncio
    async def test_credential_assignment_warns(self, monkeypatch):
        async def fake() -> str:
            return "db settings\npassword: correct-horse-battery-staple"

        monkeypatch.setattr(cb, "_read_from_system_clipboard", fake)
        tk = cb.ClipboardToolkit()
        result = await tk.read_clipboard()
        assert "credential_assignment" in result

    @pytest.mark.asyncio
    async def test_truncated_sensitive_content_still_warns(self, monkeypatch):
        payload = ("x" * (cb.MAX_CLIPBOARD_BYTES + 500)) + "\n" + ("ghp_" + "b" * 40)

        async def fake() -> str:
            return payload

        monkeypatch.setattr(cb, "_read_from_system_clipboard", fake)
        tk = cb.ClipboardToolkit()
        result = await tk.read_clipboard()
        assert "truncated" in result
        assert "github_token" in result

    @pytest.mark.asyncio
    async def test_clean_content_has_no_warning(self, monkeypatch):
        async def fake() -> str:
            return "https://example.com release notes"

        monkeypatch.setattr(cb, "_read_from_system_clipboard", fake)
        tk = cb.ClipboardToolkit()
        result = await tk.read_clipboard()
        assert "WARNING" not in result

    def test_detector_names_patterns(self):
        assert cb._detect_sensitive_patterns("nothing sensitive here") == []
        assert cb._detect_sensitive_patterns("AKIA" + "1" * 16) == ["aws_access_key_id"]
        jwt = "eyJ" + "a" * 12 + "." + "b" * 12 + "." + "c" * 12
        assert "jwt" in cb._detect_sensitive_patterns(f"token {jwt}")
