"""Adversarial tests: MCP remote URL construction SSRF guards."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from hive.tools.mcp.toolkit import MCPToolkit, _require_safe_remote_url, _sse_httpx_client_factory


class TestMCPRemoteURLSSRF:
    """Mirror ``test_ssrf_bypass`` style checks for MCP URL construction."""

    def test_blocks_metadata_and_private_literals(self) -> None:
        blocked = [
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/mcp",
            "http://192.168.1.1/sse",
            "http://[::ffff:127.0.0.1]/mcp",
            "http://[::ffff:169.254.169.254]/mcp",
            "file:///etc/passwd",
            "ftp://example.com/mcp",
            "http://",
        ]
        for url in blocked:
            with pytest.raises(ValueError, match="Blocked"):
                _require_safe_remote_url(url)

    def test_allows_loopback_for_local_mcp_servers(self) -> None:
        _require_safe_remote_url("http://127.0.0.1:3001/mcp")
        _require_safe_remote_url("http://localhost:3001/sse")
        _require_safe_remote_url("http://[::1]/mcp")

    def test_allows_public_ip_literal(self) -> None:
        _require_safe_remote_url("http://1.1.1.1/mcp")

    @pytest.mark.asyncio
    async def test_sse_httpx_factory_disables_redirects(self) -> None:
        client = _sse_httpx_client_factory(headers={"X-Test": "1"})
        try:
            assert client.follow_redirects is False
            assert client.headers["x-test"] == "1"
        finally:
            await client.aclose()

    @pytest.mark.asyncio
    async def test_from_streamable_http_rejects_before_connect(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        http_transport = MagicMock()
        monkeypatch.setattr(
            "mcp.client.streamable_http.streamable_http_client",
            http_transport,
        )
        with pytest.raises(ValueError, match="Blocked"):
            await MCPToolkit.from_streamable_http("http://169.254.169.254/mcp")
        http_transport.assert_not_called()

    @pytest.mark.asyncio
    async def test_from_sse_rejects_before_connect(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sse_client = MagicMock()
        monkeypatch.setattr("mcp.client.sse.sse_client", sse_client)
        with pytest.raises(ValueError, match="Blocked"):
            await MCPToolkit.from_sse("http://10.0.0.5/sse")
        sse_client.assert_not_called()

    @pytest.mark.asyncio
    async def test_from_url_rejects_private_target(self) -> None:
        with pytest.raises(ValueError, match="Blocked"):
            await MCPToolkit.from_url("http://192.168.0.10/mcp")

    @pytest.mark.asyncio
    async def test_streamable_http_client_follow_redirects_false(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        class _FakeTransport:
            async def __aenter__(self) -> tuple[str, str, None]:
                return ("r", "w", None)

            async def __aexit__(self, *exc: object) -> bool:
                return False

        http_transport = MagicMock(return_value=_FakeTransport())
        monkeypatch.setattr(
            "mcp.client.streamable_http.streamable_http_client",
            http_transport,
        )

        session = AsyncMock()
        session.initialize = AsyncMock()
        tools_result = MagicMock()
        tools_result.tools = []
        session.list_tools = AsyncMock(return_value=tools_result)

        class _FakeSessionCM:
            def __init__(self, *args: object) -> None:
                pass

            async def __aenter__(self) -> AsyncMock:
                return session

            async def __aexit__(self, *exc: object) -> bool:
                return False

        monkeypatch.setattr("mcp.ClientSession", _FakeSessionCM)
        monkeypatch.setattr(
            "hive.tools.mcp.toolkit._require_safe_remote_url",
            lambda url: None,
        )

        toolkit = await MCPToolkit.from_streamable_http("http://1.1.1.1/mcp")
        client = http_transport.call_args.kwargs["http_client"]
        assert client.follow_redirects is False
        await toolkit.close()
