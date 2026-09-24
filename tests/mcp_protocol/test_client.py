"""Tests for MCPToolkit — MCP server tools as Hive Tools."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import AsyncExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hive.errors import HiveError, MCPConnectionError
from hive.tools import Tool
from hive.tools.mcp import MCPToolkit
from hive.tools.mcp.toolkit import (
    _require_safe_remote_url,
    _select_cause,
    _sse_httpx_client_factory,
    _unwrap_exception_group,
)


@pytest.fixture(autouse=True)
def _allow_unit_test_mcp_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests use ``http://x.test/...`` placeholders; keep real SSRF elsewhere."""

    def _guard(url: str) -> None:
        if "://x.test" in url or url.startswith("http://x.test"):
            return
        _require_safe_remote_url(url)

    monkeypatch.setattr(
        "hive.tools.mcp.toolkit._require_safe_remote_url",
        _guard,
    )


def _make_mcp_tool(
    name: str = "test_tool",
    description: str = "A test tool",
    input_schema: dict[str, Any] | None = None,
) -> MagicMock:
    """Create a mock MCP Tool object."""
    tool = MagicMock()
    tool.name = name
    tool.description = description
    tool.inputSchema = input_schema or {
        "type": "object",
        "properties": {"arg1": {"type": "string"}},
    }
    return tool


def _make_call_result(
    text: str = "result",
    is_error: bool = False,
) -> MagicMock:
    """Create a mock CallToolResult."""
    content_block = MagicMock()
    content_block.text = text
    result = MagicMock()
    result.content = [content_block]
    result.isError = is_error
    return result


def _make_toolkit(
    mcp_tools: list[Any] | None = None,
    session: Any = None,
) -> MCPToolkit:
    """Create an MCPToolkit with mock session and tools."""
    if mcp_tools is None:
        mcp_tools = [_make_mcp_tool()]
    if session is None:
        session = AsyncMock()
    return MCPToolkit(
        session=session,
        context_stack=AsyncExitStack(),
        mcp_tools=mcp_tools,
        server_name="mock-server",
    )


class TestMCPToolConversion:
    def test_single_tool(self) -> None:
        toolkit = _make_toolkit()
        tools = toolkit.get_tools()
        assert len(tools) == 1
        assert isinstance(tools[0], Tool)
        assert tools[0].name == "test_tool"
        assert tools[0].description == "A test tool"
        assert tools[0].is_async is True

    def test_multiple_tools(self) -> None:
        mcp_tools = [
            _make_mcp_tool("read", "Read a file"),
            _make_mcp_tool("write", "Write a file"),
            _make_mcp_tool("list", "List files"),
        ]
        toolkit = _make_toolkit(mcp_tools=mcp_tools)
        tools = toolkit.get_tools()
        assert len(tools) == 3
        names = {t.name for t in tools}
        assert names == {"read", "write", "list"}

    def test_no_description_fallback(self) -> None:
        tool_mock = _make_mcp_tool(description=None)
        toolkit = _make_toolkit(mcp_tools=[tool_mock])
        tools = toolkit.get_tools()
        assert tools[0].description == "(no description)"

    def test_schema_preserved(self) -> None:
        schema = {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "recursive": {"type": "boolean"},
            },
            "required": ["path"],
        }
        tool_mock = _make_mcp_tool(input_schema=schema)
        toolkit = _make_toolkit(mcp_tools=[tool_mock])
        tools = toolkit.get_tools()
        assert tools[0].parameters == schema

    def test_tool_count(self) -> None:
        toolkit = _make_toolkit(mcp_tools=[_make_mcp_tool(), _make_mcp_tool("b")])
        assert toolkit.tool_count == 2

    def test_server_name(self) -> None:
        toolkit = _make_toolkit()
        assert toolkit.server_name == "mock-server"


class TestMCPToolExecution:
    @pytest.mark.asyncio
    async def test_call_success(self) -> None:
        session = AsyncMock()
        session.call_tool.return_value = _make_call_result("hello world")
        toolkit = _make_toolkit(session=session)

        tools = toolkit.get_tools()
        result = await tools[0].call(arg1="test")
        assert result == "hello world"
        session.call_tool.assert_called_once_with("test_tool", arguments={"arg1": "test"})

    @pytest.mark.asyncio
    async def test_call_error_flag(self) -> None:
        session = AsyncMock()
        session.call_tool.return_value = _make_call_result("bad input", is_error=True)
        toolkit = _make_toolkit(session=session)

        tools = toolkit.get_tools()
        result = await tools[0].call(arg1="x")
        assert result.startswith("Error: ")
        assert "bad input" in result

    @pytest.mark.asyncio
    async def test_call_exception(self) -> None:
        session = AsyncMock()
        session.call_tool.side_effect = ConnectionError("server died")
        toolkit = _make_toolkit(session=session)

        tools = toolkit.get_tools()
        result = await tools[0].call(arg1="x")
        assert "MCP tool error" in result
        assert "server died" in result

    @pytest.mark.asyncio
    async def test_multiple_content_blocks(self) -> None:
        block1 = MagicMock()
        block1.text = "line 1"
        block2 = MagicMock()
        block2.text = "line 2"
        call_result = MagicMock()
        call_result.content = [block1, block2]
        call_result.isError = False

        session = AsyncMock()
        session.call_tool.return_value = call_result
        toolkit = _make_toolkit(session=session)

        tools = toolkit.get_tools()
        result = await tools[0].call()
        assert "line 1" in result
        assert "line 2" in result

    @pytest.mark.asyncio
    async def test_non_text_content(self) -> None:
        block = MagicMock(spec=[])
        del block.text
        call_result = MagicMock()
        call_result.content = [block]
        call_result.isError = False

        session = AsyncMock()
        session.call_tool.return_value = call_result
        toolkit = _make_toolkit(session=session)

        tools = toolkit.get_tools()
        result = await tools[0].call()
        assert "[MagicMock]" in result


class TestMCPToolkitLifecycle:
    @pytest.mark.asyncio
    async def test_close(self) -> None:
        stack = AsyncExitStack()
        toolkit = MCPToolkit(
            session=AsyncMock(),
            context_stack=stack,
            mcp_tools=[],
            server_name="test",
        )
        await toolkit.close()
        await toolkit.close()  # idempotent

    @pytest.mark.asyncio
    async def test_context_manager(self) -> None:
        stack = AsyncExitStack()
        toolkit = MCPToolkit(
            session=AsyncMock(),
            context_stack=stack,
            mcp_tools=[_make_mcp_tool()],
            server_name="test",
        )
        async with toolkit as tk:
            assert tk.tool_count == 1


# ---------------------------------------------------------------------------
# Remote transports (SSE / Streamable HTTP)
# ---------------------------------------------------------------------------


class _FakeTransport:
    """Stand-in for an mcp package transport async context manager."""

    def __init__(
        self,
        streams: tuple[Any, ...] = ("read-stream", "write-stream"),
        enter_error: Exception | None = None,
    ) -> None:
        self.streams = streams
        self.enter_error = enter_error
        self.exited = False

    async def __aenter__(self) -> tuple[Any, ...]:
        if self.enter_error is not None:
            raise self.enter_error
        return self.streams

    async def __aexit__(self, *exc: Any) -> bool:
        self.exited = True
        return False


def _install_fake_session(
    monkeypatch: pytest.MonkeyPatch,
    tools: list[Any] | None = None,
    initialize_error: Exception | None = None,
) -> AsyncMock:
    """Patch ``mcp.ClientSession`` to yield a mock session."""
    session = AsyncMock()
    if initialize_error is not None:
        session.initialize.side_effect = initialize_error
    tools_result = MagicMock()
    tools_result.tools = tools if tools is not None else [_make_mcp_tool()]
    session.list_tools.return_value = tools_result

    class _FakeSessionCM:
        def __init__(self, *args: Any) -> None:
            pass

        async def __aenter__(self) -> AsyncMock:
            return session

        async def __aexit__(self, *exc: Any) -> bool:
            return False

    monkeypatch.setattr("mcp.ClientSession", _FakeSessionCM)
    return session


class TestTransportDetection:
    def test_sse_path(self) -> None:
        assert MCPToolkit._detect_transport("http://localhost:3001/sse") == "sse"

    def test_sse_path_with_query(self) -> None:
        assert MCPToolkit._detect_transport("http://x.test/sse?token=abc") == "sse"

    def test_sse_trailing_slash(self) -> None:
        assert MCPToolkit._detect_transport("https://x.test/api/sse/") == "sse"

    def test_mcp_path(self) -> None:
        assert MCPToolkit._detect_transport("http://localhost:3001/mcp") == "streamable_http"

    def test_bare_host(self) -> None:
        assert MCPToolkit._detect_transport("https://tools.example.com") == "streamable_http"

    def test_other_path(self) -> None:
        assert MCPToolkit._detect_transport("https://x.test/v1/tools") == "streamable_http"


class TestFromUrlDispatch:
    @pytest.mark.asyncio
    async def test_auto_detects_sse(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from_sse = AsyncMock(return_value="sse-toolkit")
        from_http = AsyncMock(return_value="http-toolkit")
        monkeypatch.setattr(MCPToolkit, "from_sse", from_sse)
        monkeypatch.setattr(MCPToolkit, "from_streamable_http", from_http)

        result = await MCPToolkit.from_url("http://x.test/sse", headers={"A": "b"})

        assert result == "sse-toolkit"
        from_sse.assert_called_once_with(
            "http://x.test/sse", headers={"A": "b"}, sse_read_timeout=300.0
        )
        from_http.assert_not_called()

    @pytest.mark.asyncio
    async def test_auto_detects_streamable_http(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from_sse = AsyncMock(return_value="sse-toolkit")
        from_http = AsyncMock(return_value="http-toolkit")
        monkeypatch.setattr(MCPToolkit, "from_sse", from_sse)
        monkeypatch.setattr(MCPToolkit, "from_streamable_http", from_http)

        result = await MCPToolkit.from_url("http://x.test/mcp")

        assert result == "http-toolkit"
        from_http.assert_called_once_with("http://x.test/mcp", headers=None, sse_read_timeout=300.0)
        from_sse.assert_not_called()

    @pytest.mark.asyncio
    async def test_explicit_transport_overrides_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from_sse = AsyncMock(return_value="sse-toolkit")
        monkeypatch.setattr(MCPToolkit, "from_sse", from_sse)

        result = await MCPToolkit.from_url("http://x.test/mcp", transport="sse")

        assert result == "sse-toolkit"
        from_sse.assert_called_once()

    @pytest.mark.asyncio
    async def test_invalid_transport_raises(self) -> None:
        with pytest.raises(ValueError, match="Unknown MCP transport"):
            await MCPToolkit.from_url("http://x.test/mcp", transport="carrier-pigeon")

    @pytest.mark.asyncio
    async def test_timeout_forwarded_when_set(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from_http = AsyncMock(return_value="http-toolkit")
        monkeypatch.setattr(MCPToolkit, "from_streamable_http", from_http)

        await MCPToolkit.from_url("http://x.test/mcp", timeout=10.0, sse_read_timeout=60.0)

        from_http.assert_called_once_with(
            "http://x.test/mcp", headers=None, timeout=10.0, sse_read_timeout=60.0
        )

    @pytest.mark.asyncio
    async def test_timeout_omitted_when_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """timeout=None must not override the transport's own default."""
        from_http = AsyncMock(return_value="http-toolkit")
        monkeypatch.setattr(MCPToolkit, "from_streamable_http", from_http)

        await MCPToolkit.from_url("http://x.test/mcp", timeout=None)

        _, kwargs = from_http.call_args
        assert "timeout" not in kwargs


class TestFromSSE:
    @pytest.mark.asyncio
    async def test_connects_lists_tools(self, monkeypatch: pytest.MonkeyPatch) -> None:
        transport = _FakeTransport()
        sse_client = MagicMock(return_value=transport)
        monkeypatch.setattr("mcp.client.sse.sse_client", sse_client)
        _install_fake_session(monkeypatch, tools=[_make_mcp_tool("remote_tool")])

        toolkit = await MCPToolkit.from_sse("http://x.test/sse")

        assert toolkit.server_name == "http://x.test/sse"
        assert toolkit.tool_count == 1
        assert toolkit.get_tools()[0].name == "remote_tool"

        await toolkit.close()
        assert transport.exited

    @pytest.mark.asyncio
    async def test_headers_and_timeouts_forwarded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        transport = _FakeTransport()
        sse_client = MagicMock(return_value=transport)
        monkeypatch.setattr("mcp.client.sse.sse_client", sse_client)
        _install_fake_session(monkeypatch)

        headers = {"Authorization": "Bearer tok-123"}
        await MCPToolkit.from_sse(
            "http://x.test/sse",
            headers=headers,
            timeout=12.0,
            sse_read_timeout=42.0,
        )

        sse_client.assert_called_once_with(
            "http://x.test/sse",
            headers=headers,
            timeout=12.0,
            sse_read_timeout=42.0,
            httpx_client_factory=_sse_httpx_client_factory,
        )


class TestFromStreamableHTTP:
    @pytest.mark.asyncio
    async def test_connects_lists_tools(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Streamable HTTP yields a 3-tuple (read, write, get_session_id).
        transport = _FakeTransport(("read-stream", "write-stream", lambda: "session-id"))
        http_transport = MagicMock(return_value=transport)
        monkeypatch.setattr("mcp.client.streamable_http.streamable_http_client", http_transport)
        _install_fake_session(monkeypatch, tools=[_make_mcp_tool("http_tool")])

        toolkit = await MCPToolkit.from_streamable_http("http://x.test/mcp")

        assert toolkit.server_name == "http://x.test/mcp"
        assert toolkit.tool_count == 1
        assert toolkit.get_tools()[0].name == "http_tool"

        await toolkit.close()
        assert transport.exited

    @pytest.mark.asyncio
    async def test_headers_and_timeouts_forwarded(self, monkeypatch: pytest.MonkeyPatch) -> None:
        transport = _FakeTransport(("r", "w", lambda: None))
        http_transport = MagicMock(return_value=transport)
        monkeypatch.setattr("mcp.client.streamable_http.streamable_http_client", http_transport)
        _install_fake_session(monkeypatch)

        toolkit = await MCPToolkit.from_streamable_http(
            "http://x.test/mcp",
            headers={"Authorization": "Bearer tok-123"},
            timeout=45.0,
            sse_read_timeout=90.0,
        )

        # mcp 1.27+ receives a pre-configured httpx.AsyncClient.
        (url,), kwargs = http_transport.call_args
        assert url == "http://x.test/mcp"
        client = kwargs["http_client"]
        assert client.headers["authorization"] == "Bearer tok-123"
        assert client.timeout.connect == 45.0
        assert client.timeout.read == 90.0
        assert client.follow_redirects is False

        await toolkit.close()
        # The toolkit owns the client's lifecycle.
        assert client.is_closed

    @pytest.mark.asyncio
    async def test_client_closed_on_connect_failure(self, monkeypatch: pytest.MonkeyPatch) -> None:
        transport = _FakeTransport(enter_error=ConnectionRefusedError("refused"))
        http_transport = MagicMock(return_value=transport)
        monkeypatch.setattr("mcp.client.streamable_http.streamable_http_client", http_transport)
        _install_fake_session(monkeypatch)

        with pytest.raises(MCPConnectionError):
            await MCPToolkit.from_streamable_http("http://x.test/mcp")

        client = http_transport.call_args.kwargs["http_client"]
        assert client.is_closed


class TestFromConfigRemote:
    @pytest.mark.asyncio
    async def test_stdio_config_unchanged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from_stdio = AsyncMock(return_value="stdio-toolkit")
        monkeypatch.setattr(MCPToolkit, "from_stdio", from_stdio)

        config = {
            "command": "npx",
            "args": ["-y", "server"],
            "env": {"A": "1"},
            "cwd": "/tmp",
        }
        result = await MCPToolkit.from_config(config)

        assert result == "stdio-toolkit"
        from_stdio.assert_called_once_with(
            command="npx", args=["-y", "server"], env={"A": "1"}, cwd="/tmp"
        )

    @pytest.mark.asyncio
    async def test_url_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from_url = AsyncMock(return_value="remote-toolkit")
        monkeypatch.setattr(MCPToolkit, "from_url", from_url)

        config = {
            "url": "http://localhost:3001/sse",
            "headers": {"Authorization": "Bearer x"},
            "transport": "sse",
            "timeout": 10.0,
            "sse_read_timeout": 120.0,
        }
        result = await MCPToolkit.from_config(config)

        assert result == "remote-toolkit"
        from_url.assert_called_once_with(
            url="http://localhost:3001/sse",
            headers={"Authorization": "Bearer x"},
            transport="sse",
            timeout=10.0,
            sse_read_timeout=120.0,
        )

    @pytest.mark.asyncio
    async def test_url_config_defaults(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from_url = AsyncMock(return_value="remote-toolkit")
        monkeypatch.setattr(MCPToolkit, "from_url", from_url)

        await MCPToolkit.from_config({"url": "http://localhost:3001/mcp"})

        from_url.assert_called_once_with(
            url="http://localhost:3001/mcp",
            headers=None,
            transport="auto",
            timeout=None,
            sse_read_timeout=300.0,
        )

    @pytest.mark.asyncio
    async def test_config_missing_url_and_command_raises(self) -> None:
        with pytest.raises(ValueError, match="either 'url'.*or 'command'"):
            await MCPToolkit.from_config({"args": ["-y"]})


class TestConnectionFailures:
    @pytest.mark.asyncio
    async def test_connection_refused_wrapped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        transport = _FakeTransport(enter_error=ConnectionRefusedError("connection refused"))
        monkeypatch.setattr("mcp.client.sse.sse_client", MagicMock(return_value=transport))
        _install_fake_session(monkeypatch)

        with pytest.raises(MCPConnectionError, match="http://x.test/sse") as exc_info:
            await MCPToolkit.from_sse("http://x.test/sse")

        assert isinstance(exc_info.value, ConnectionError)
        assert isinstance(exc_info.value, HiveError)
        assert "connection refused" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_auth_failure_wrapped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        transport = _FakeTransport(enter_error=PermissionError("401 Unauthorized"))
        monkeypatch.setattr(
            "mcp.client.streamable_http.streamable_http_client", MagicMock(return_value=transport)
        )
        _install_fake_session(monkeypatch)

        with pytest.raises(MCPConnectionError, match="401 Unauthorized"):
            await MCPToolkit.from_streamable_http("http://x.test/mcp")

    @pytest.mark.asyncio
    async def test_initialize_failure_cleans_up_transport(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        transport = _FakeTransport()
        monkeypatch.setattr("mcp.client.sse.sse_client", MagicMock(return_value=transport))
        _install_fake_session(monkeypatch, initialize_error=RuntimeError("handshake failed"))

        with pytest.raises(MCPConnectionError, match="handshake failed"):
            await MCPToolkit.from_sse("http://x.test/sse")

        assert transport.exited

    @pytest.mark.asyncio
    async def test_stdio_failure_also_wrapped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        transport = _FakeTransport(enter_error=FileNotFoundError("npx not found"))
        monkeypatch.setattr("mcp.client.stdio.stdio_client", MagicMock(return_value=transport))
        _install_fake_session(monkeypatch)

        with pytest.raises(MCPConnectionError, match="npx not found"):
            await MCPToolkit.from_stdio("npx", ["-y", "server"])

    @pytest.mark.asyncio
    async def test_caller_cancellation_propagates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Cancelling the calling task must not be wrapped as MCPConnectionError."""

        class _BlockingTransport:
            entered = asyncio.Event()

            async def __aenter__(self) -> tuple[Any, ...]:
                self.entered.set()
                await asyncio.Event().wait()  # blocks until cancelled
                return ("r", "w")

            async def __aexit__(self, *exc: Any) -> bool:
                return False

        transport = _BlockingTransport()
        monkeypatch.setattr("mcp.client.sse.sse_client", MagicMock(return_value=transport))
        _install_fake_session(monkeypatch)

        connect_task = asyncio.create_task(MCPToolkit.from_sse("http://x.test/sse"))
        await transport.entered.wait()
        connect_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await connect_task

    @pytest.mark.asyncio
    async def test_cleanup_error_selected_over_opaque_cancel(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Background-task transports surface the real error during cleanup."""

        class _CancelTransport:
            async def __aenter__(self) -> tuple[Any, ...]:
                return ("r", "w")

            async def __aexit__(self, *exc: Any) -> bool:
                raise ExceptionGroup("unhandled", [ConnectionError("401 Unauthorized")])

        transport = _CancelTransport()
        monkeypatch.setattr("mcp.client.sse.sse_client", MagicMock(return_value=transport))
        # Remote-side cancel scope kills the handshake; the current task is
        # not itself cancelled, so this must wrap (not propagate) the cancel.
        _install_fake_session(monkeypatch, initialize_error=asyncio.CancelledError())

        with pytest.raises(MCPConnectionError, match="401 Unauthorized"):
            await MCPToolkit.from_sse("http://x.test/sse")


class TestConnectErrorHelpers:
    def test_unwrap_single_member_group(self) -> None:
        inner = ValueError("boom")
        group = ExceptionGroup("eg", [inner])
        assert _unwrap_exception_group(group) is inner

    def test_unwrap_nested_groups(self) -> None:
        inner = ValueError("boom")
        group = ExceptionGroup("outer", [ExceptionGroup("inner", [inner])])
        assert _unwrap_exception_group(group) is inner

    def test_unwrap_multi_member_group_kept(self) -> None:
        group = ExceptionGroup("eg", [ValueError("a"), TypeError("b")])
        assert _unwrap_exception_group(group) is group

    def test_select_cause_prefers_cleanup_for_cancelled(self) -> None:
        cleanup: BaseException = ExceptionGroup("eg", [ConnectionError("refused")])
        cause = _select_cause(asyncio.CancelledError(), cleanup)
        assert isinstance(cause, ConnectionError)

    def test_select_cause_prefers_cleanup_for_empty_primary(self) -> None:
        cleanup: BaseException = ExceptionGroup("eg", [ConnectionError("refused")])
        cause = _select_cause(ValueError(), cleanup)
        assert isinstance(cause, ConnectionError)

    def test_select_cause_prefers_informative_primary(self) -> None:
        primary = ConnectionRefusedError("refused")
        cleanup: BaseException = ExceptionGroup("eg", [ValueError("other")])
        assert _select_cause(primary, cleanup) is primary

    def test_select_cause_without_cleanup(self) -> None:
        primary = TimeoutError("timed out")
        assert _select_cause(primary, None) is primary


# ---------------------------------------------------------------------------
# End-to-end against a real MCP server (FastMCP + uvicorn on 127.0.0.1)
# ---------------------------------------------------------------------------


def _build_fastmcp_app(kind: str) -> tuple[Any, str]:
    """Build a real MCP server ASGI app with one ``echo`` tool."""
    from mcp.server.fastmcp import FastMCP

    mcp_server = FastMCP("hive-test-remote")

    @mcp_server.tool()
    def echo(text: str) -> str:
        """Echo the input back."""
        return f"echo: {text}"

    if kind == "sse":
        return mcp_server.sse_app(), "/sse"
    return mcp_server.streamable_http_app(), "/mcp"


def _require_bearer(app: Any, token: str) -> Callable[..., Any]:
    """Raw ASGI wrapper that rejects requests without the bearer token."""
    expected = f"Bearer {token}".encode()

    async def wrapper(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            if headers.get(b"authorization") != expected:
                await send({"type": "http.response.start", "status": 401, "headers": []})
                await send({"type": "http.response.body", "body": b"unauthorized"})
                return
        await app(scope, receive, send)

    return wrapper


class _ServerRunner:
    """Start/stop uvicorn servers on ephemeral localhost ports."""

    def __init__(self) -> None:
        self._running: list[tuple[Any, asyncio.Task[None]]] = []

    async def start(self, app: Any) -> str:
        import uvicorn

        config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve())
        for _ in range(500):
            if server.started:
                break
            await asyncio.sleep(0.01)
        else:
            task.cancel()
            raise RuntimeError("uvicorn failed to start")
        port = server.servers[0].sockets[0].getsockname()[1]
        self._running.append((server, task))
        return f"http://127.0.0.1:{port}"

    async def stop_all(self) -> None:
        for server, _ in self._running:
            server.should_exit = True
        for _, task in self._running:
            await asyncio.wait_for(task, timeout=5)
        self._running.clear()


@pytest.fixture
async def server_runner() -> AsyncGenerator[_ServerRunner, None]:
    runner = _ServerRunner()
    yield runner
    await runner.stop_all()


class TestRealRemoteServer:
    @pytest.mark.asyncio
    async def test_sse_end_to_end(self, server_runner: _ServerRunner) -> None:
        app, path = _build_fastmcp_app("sse")
        base = await server_runner.start(app)

        async with await MCPToolkit.from_sse(base + path) as toolkit:
            assert toolkit.tool_count == 1
            echo_tool = toolkit.get_tools()[0]
            assert echo_tool.name == "echo"
            output = await echo_tool.call(text="hi")
            assert "echo: hi" in output

    @pytest.mark.asyncio
    async def test_streamable_http_end_to_end(self, server_runner: _ServerRunner) -> None:
        app, path = _build_fastmcp_app("streamable_http")
        base = await server_runner.start(app)

        async with await MCPToolkit.from_streamable_http(base + path) as toolkit:
            assert toolkit.tool_count == 1
            echo_tool = toolkit.get_tools()[0]
            assert echo_tool.name == "echo"
            output = await echo_tool.call(text="hi")
            assert "echo: hi" in output

    @pytest.mark.asyncio
    async def test_from_url_auto_detects_real_server(self, server_runner: _ServerRunner) -> None:
        app, path = _build_fastmcp_app("streamable_http")
        base = await server_runner.start(app)

        async with await MCPToolkit.from_url(base + path) as toolkit:
            assert toolkit.tool_count == 1

    @pytest.mark.asyncio
    async def test_auth_header_enforced(self, server_runner: _ServerRunner) -> None:
        app, path = _build_fastmcp_app("sse")
        base = await server_runner.start(_require_bearer(app, "s3cret"))

        with pytest.raises(MCPConnectionError):
            await MCPToolkit.from_sse(base + path)

        headers = {"Authorization": "Bearer s3cret"}
        async with await MCPToolkit.from_sse(base + path, headers=headers) as toolkit:
            assert toolkit.tool_count == 1

    @pytest.mark.asyncio
    async def test_streamable_http_auth_header_enforced(self, server_runner: _ServerRunner) -> None:
        app, path = _build_fastmcp_app("streamable_http")
        base = await server_runner.start(_require_bearer(app, "s3cret"))

        with pytest.raises(MCPConnectionError):
            await MCPToolkit.from_streamable_http(base + path)

        headers = {"Authorization": "Bearer s3cret"}
        async with await MCPToolkit.from_streamable_http(base + path, headers=headers) as toolkit:
            assert toolkit.tool_count == 1
            output = await toolkit.get_tools()[0].call(text="hi")
            assert "echo: hi" in output
