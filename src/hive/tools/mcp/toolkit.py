"""MCP client — connect to any MCP server and use its tools as a Hive Toolkit."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from hive.errors import MCPConnectionError, require_dependency
from hive.tools.base import Tool, Toolkit
from hive.tools.url_safety import validate_url

logger = logging.getLogger(__name__)

#: Transports supported for remote (URL-based) MCP servers.
REMOTE_TRANSPORTS = ("sse", "streamable_http")


def _require_safe_remote_url(url: str) -> None:
    """Reject SSRF-prone remote MCP URLs before opening a transport.

    Non-loopback targets must pass :func:`hive.tools.url_safety.validate_url`.
    Loopback (``localhost`` / ``127.0.0.0/8`` / ``::1``) is allowed so local
    MCP servers keep working; httpx clients use ``follow_redirects=False`` so a
    public URL cannot bounce onto metadata or private addresses.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(
            f"Blocked: only http/https MCP URLs are allowed (got '{parsed.scheme or 'none'}')."
        )
    host = parsed.hostname
    if not host:
        raise ValueError("Blocked: MCP URL has no host.")
    lowered = host.lower()
    if lowered == "localhost":
        return
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    # Allow only true loopback literals (not other RFC1918 / link-local).
    # IPv4-mapped forms are deferred to validate_url so mapped metadata stays blocked.
    if ip is not None and ip.version == 4 and ip.is_loopback:
        return
    if ip is not None and ip.version == 6 and ip == ipaddress.IPv6Address("::1"):
        return
    error, validated_ip = validate_url(url)
    if error or not validated_ip:
        raise ValueError(error or "Blocked: MCP URL failed SSRF validation.")


def _sse_httpx_client_factory(
    headers: dict[str, str] | None = None,
    timeout: Any = None,
    auth: Any = None,
) -> Any:
    """httpx client factory for SSE: never follow redirects blindly."""
    import httpx2

    kwargs: dict[str, Any] = {"follow_redirects": False}
    if headers is not None:
        kwargs["headers"] = headers
    if timeout is not None:
        kwargs["timeout"] = timeout
    if auth is not None:
        kwargs["auth"] = auth
    return httpx2.AsyncClient(**kwargs)


def _task_cancellation_requested() -> bool:
    """True when the *calling* task was cancelled (vs. a remote-side cancel scope)."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


def _unwrap_exception_group(exc: BaseException) -> BaseException:
    """Collapse single-member exception groups to their inner exception."""
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    return exc


def _select_cause(primary: BaseException, cleanup_error: BaseException | None) -> BaseException:
    """Pick the error that best explains a failed connect.

    Transports with background tasks (Streamable HTTP) fail the handshake with
    an opaque ``CancelledError`` while the real HTTP error (e.g. a 401)
    surfaces from the transport's task group during cleanup.
    """
    if cleanup_error is not None and (
        isinstance(primary, asyncio.CancelledError) or not str(primary)
    ):
        return _unwrap_exception_group(cleanup_error)
    return primary


class MCPToolkit(Toolkit):
    """Toolkit that wraps an MCP server's tools as Hive Tools.

    Usage (stdio):
        toolkit = await MCPToolkit.from_stdio(
            "npx", ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
        )
        agent = Agent(name="fs", model=provider, toolkits=[toolkit])
        result = await agent.run(Task(instruction="List files in /tmp"))
        await toolkit.close()

    Usage (remote, Streamable HTTP):
        toolkit = await MCPToolkit.from_streamable_http(
            "http://localhost:3001/mcp",
            headers={"Authorization": "Bearer <token>"},
        )

    Or as a context manager:
        async with await MCPToolkit.from_stdio("npx", [...]) as toolkit:
            agent = Agent(name="fs", model=provider, toolkits=[toolkit])
            ...
    """

    def __init__(
        self,
        session: Any,
        context_stack: AsyncExitStack,
        mcp_tools: list[Any],
        server_name: str = "",
    ) -> None:
        self._session = session
        self._stack = context_stack
        self._mcp_tools = mcp_tools
        self._server_name = server_name
        self._closed = False

    @classmethod
    async def from_stdio(
        cls,
        command: str,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        cwd: str | Path | None = None,
    ) -> MCPToolkit:
        """Connect to an MCP server via stdio transport."""
        require_dependency("mcp", "mcp")
        from mcp import StdioServerParameters
        from mcp.client.stdio import stdio_client

        server_params = StdioServerParameters(
            command=command,
            args=args or [],
            env=env,
            cwd=str(cwd) if cwd else None,
        )
        return await cls._connect(stdio_client(server_params), server_name=command)

    @classmethod
    async def from_sse(
        cls,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 5.0,
        sse_read_timeout: float = 300.0,
    ) -> MCPToolkit:
        """Connect to a remote MCP server via SSE (Server-Sent Events) transport.

        Args:
            url: The SSE endpoint URL, e.g. ``http://localhost:3001/sse``.
            headers: Optional HTTP headers (e.g. ``Authorization: Bearer ...``).
            timeout: HTTP timeout in seconds for regular operations.
            sse_read_timeout: Timeout in seconds for SSE read operations.
        """
        _require_safe_remote_url(url)
        require_dependency("mcp", "mcp")
        from mcp.client.sse import sse_client

        transport = sse_client(
            url,
            headers=headers,
            timeout=timeout,
            sse_read_timeout=sse_read_timeout,
            httpx_client_factory=_sse_httpx_client_factory,
        )
        return await cls._connect(transport, server_name=url)

    @classmethod
    async def from_streamable_http(
        cls,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float = 30.0,
        sse_read_timeout: float = 300.0,
    ) -> MCPToolkit:
        """Connect to a remote MCP server via Streamable HTTP transport.

        Streamable HTTP is the successor to the SSE transport in the MCP spec;
        prefer it for new servers (typically mounted at ``/mcp``).

        Args:
            url: The endpoint URL, e.g. ``http://localhost:3001/mcp``.
            headers: Optional HTTP headers (e.g. ``Authorization: Bearer ...``).
            timeout: HTTP timeout in seconds for regular operations.
            sse_read_timeout: Timeout in seconds for streaming read operations.
        """
        _require_safe_remote_url(url)
        require_dependency("mcp", "mcp")
        import httpx2
        from mcp.client.streamable_http import streamable_http_client

        # mcp 1.27+ applies headers/timeouts via a caller-provided httpx2 client;
        # the toolkit owns its lifecycle through the shared exit stack.
        # Do not follow redirects: each hop would need its own SSRF check, and
        # the MCP SDK does not expose a per-hop validator.
        client = httpx2.AsyncClient(
            headers=headers,
            timeout=httpx2.Timeout(timeout, read=sse_read_timeout),
            follow_redirects=False,
        )
        transport = streamable_http_client(url, http_client=client)
        return await cls._connect(transport, server_name=url, extra_resources=[client])

    @classmethod
    async def from_url(
        cls,
        url: str,
        headers: dict[str, str] | None = None,
        transport: str = "auto",
        timeout: float | None = None,
        sse_read_timeout: float = 300.0,
    ) -> MCPToolkit:
        """Connect to a remote MCP server, detecting the transport when ``auto``.

        Detection heuristic for ``transport="auto"``: URLs whose path ends in
        ``/sse`` use the SSE transport; everything else uses Streamable HTTP
        (the current MCP standard).

        Args:
            url: The server endpoint URL (``http://`` or ``https://``).
            headers: Optional HTTP headers (e.g. auth tokens).
            transport: ``"auto"``, ``"sse"``, or ``"streamable_http"``.
            timeout: HTTP timeout in seconds; ``None`` uses the transport default.
            sse_read_timeout: Timeout in seconds for streaming reads.
        """
        if transport == "auto":
            transport = cls._detect_transport(url)
        if transport not in REMOTE_TRANSPORTS:
            raise ValueError(
                f"Unknown MCP transport {transport!r}; "
                f"expected one of {REMOTE_TRANSPORTS} or 'auto'"
            )

        kwargs: dict[str, Any] = {"headers": headers, "sse_read_timeout": sse_read_timeout}
        if timeout is not None:
            kwargs["timeout"] = timeout
        if transport == "sse":
            return await cls.from_sse(url, **kwargs)
        return await cls.from_streamable_http(url, **kwargs)

    @staticmethod
    def _detect_transport(url: str) -> str:
        """Pick a remote transport from the URL shape.

        ``.../sse`` paths are the legacy SSE endpoint convention; everything
        else defaults to Streamable HTTP, the current MCP standard.
        """
        path = url.split("?", 1)[0].rstrip("/")
        if path.endswith("/sse"):
            return "sse"
        return "streamable_http"

    @classmethod
    async def from_config(cls, config: dict[str, Any]) -> MCPToolkit:
        """Connect from a config dict.

        Stdio (local server subprocess)::

            {"command": "npx", "args": [...], "env": {...}, "cwd": "..."}

        Remote (SSE or Streamable HTTP)::

            {
                "url": "http://localhost:3001/sse",
                "headers": {"Authorization": "Bearer ..."},
                "transport": "auto",           # or "sse" / "streamable_http"
                "timeout": 10.0,               # optional, seconds
                "sse_read_timeout": 300.0,     # optional, seconds
            }
        """
        if "url" in config:
            return await cls.from_url(
                url=config["url"],
                headers=config.get("headers"),
                transport=config.get("transport", "auto"),
                timeout=config.get("timeout"),
                sse_read_timeout=config.get("sse_read_timeout", 300.0),
            )
        if "command" in config:
            return await cls.from_stdio(
                command=config["command"],
                args=config.get("args"),
                env=config.get("env"),
                cwd=config.get("cwd"),
            )
        raise ValueError(
            "MCP config must include either 'url' (remote server) "
            "or 'command' (stdio server); got keys: " + ", ".join(sorted(config))
        )

    @classmethod
    async def _connect(
        cls,
        transport: Any,
        server_name: str,
        extra_resources: list[Any] | None = None,
    ) -> MCPToolkit:
        """Enter a transport context, initialize the session, and list tools.

        ``transport`` is an async context manager from the ``mcp`` package
        yielding ``(read, write)`` -- or ``(read, write, get_session_id)`` for
        Streamable HTTP. ``extra_resources`` are additional async context
        managers (e.g. a caller-provided httpx client) whose lifecycle is tied
        to the connection. Connection failures are re-raised as
        :class:`MCPConnectionError` with the transport stack cleaned up.
        """
        from mcp import ClientSession

        stack = AsyncExitStack()
        try:
            for resource in extra_resources or []:
                await stack.enter_async_context(resource)
            streams = await stack.enter_async_context(transport)
            read, write = streams[0], streams[1]
            session = await stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            tools_result = await session.list_tools()
        except BaseException as primary:
            # Cleanup may itself raise (e.g. a transport task group holding the
            # real HTTP error); never let it mask the connection report.
            cleanup_error: BaseException | None = None
            try:
                await stack.aclose()
            except BaseException as e:
                cleanup_error = e
            if isinstance(primary, (KeyboardInterrupt, SystemExit, MCPConnectionError)):
                raise primary
            if isinstance(primary, asyncio.CancelledError) and _task_cancellation_requested():
                raise primary
            cause = _select_cause(primary, cleanup_error)
            detail = str(cause) or type(cause).__name__
            raise MCPConnectionError(
                f"Failed to connect to MCP server {server_name!r}: {detail}"
            ) from cause

        logger.info("MCP connected: %s (%d tools)", server_name, len(tools_result.tools))

        return cls(
            session=session,
            context_stack=stack,
            mcp_tools=tools_result.tools,
            server_name=server_name,
        )

    def get_tools(self) -> list[Tool]:
        """Convert MCP tools to Hive Tool objects."""
        hive_tools: list[Tool] = []
        for mcp_tool in self._mcp_tools:
            hive_tools.append(
                Tool(
                    name=mcp_tool.name,
                    description=mcp_tool.description or "(no description)",
                    parameters=mcp_tool.inputSchema or {"type": "object", "properties": {}},
                    fn=self._make_call_fn(mcp_tool.name),
                    is_async=True,
                )
            )
        return hive_tools

    def _make_call_fn(self, tool_name: str) -> Any:
        """Create an async callable that invokes the MCP tool."""
        session = self._session

        async def call_mcp_tool(**kwargs: Any) -> str:
            try:
                result = await session.call_tool(tool_name, arguments=kwargs)
                texts: list[str] = []
                for content_block in result.content:
                    if hasattr(content_block, "text"):
                        texts.append(content_block.text)
                    else:
                        texts.append(f"[{type(content_block).__name__}]")
                output = "\n".join(texts)
                if result.isError:
                    return f"Error: {output}"
                return output
            except Exception as e:
                return f"MCP tool error: {e}"

        return call_mcp_tool

    @property
    def tool_count(self) -> int:
        return len(self._mcp_tools)

    @property
    def server_name(self) -> str:
        return self._server_name

    async def close(self) -> None:
        """Close the MCP server connection and kill the subprocess."""
        if not self._closed:
            self._closed = True
            await self._stack.aclose()
            logger.info("MCP disconnected: %s", self._server_name)

    async def __aenter__(self) -> MCPToolkit:
        return self

    async def __aexit__(self, *args: Any) -> None:
        await self.close()
