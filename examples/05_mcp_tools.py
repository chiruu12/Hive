"""MCP Tools — connect to any MCP server and use its tools.

This example connects to a filesystem MCP server over stdio and gives
the agent real filesystem access through the MCP protocol.

It can also connect to a *remote* MCP server over SSE / Streamable HTTP:
set HIVE_MCP_REMOTE_URL (e.g. http://localhost:3001/mcp) and the example
additionally connects with MCPToolkit.from_url, which auto-detects the
transport from the URL.

Requires: npx (Node.js) installed for the stdio MCP server.

Run: uv run python examples/05_mcp_tools.py
Remote: HIVE_MCP_REMOTE_URL=http://localhost:3001/mcp uv run python examples/05_mcp_tools.py
"""

import asyncio
import os

from hive import Agent, MCPToolkit, Task
from hive.models.anthropic import Anthropic
from hive.models.base import BaseProvider

REMOTE_URL = os.environ.get("HIVE_MCP_REMOTE_URL")


async def stdio_demo(provider: BaseProvider) -> None:
    print("Connecting to filesystem MCP server (stdio)...")
    async with await MCPToolkit.from_stdio(
        "npx",
        ["-y", "@modelcontextprotocol/server-filesystem", "/tmp/hive-mcp-demo"],
    ) as mcp:
        print(f"Connected! {mcp.tool_count} tools available:")
        for t in mcp.get_tools():
            print(f"  - {t.name}: {t.description[:60]}")

        agent = Agent(
            name="explorer",
            model=provider,
            system_prompt="You explore filesystems and report what you find.",
            toolkits=[mcp],
            max_steps=10,
        )

        result = await agent.run(
            Task(instruction=("Create notes.txt with today's date, then list the directory."))
        )

        print(f"\nStatus: {result.status}")
        print(f"Tool calls: {result.tool_calls_made}")
        print(f"\nOutput:\n{result.output}")


async def remote_demo(provider: BaseProvider, url: str) -> None:
    print(f"\nConnecting to remote MCP server: {url}")
    # from_url auto-detects the transport: URLs ending in /sse use SSE,
    # everything else (e.g. /mcp) uses Streamable HTTP. Pass headers for
    # auth tokens; timeouts are configurable:
    #
    #   await MCPToolkit.from_sse(url, headers={...}, timeout=5.0)
    #   await MCPToolkit.from_streamable_http(url, headers={...}, timeout=30.0)
    async with await MCPToolkit.from_url(
        url,
        headers={"Authorization": "Bearer <token>"},  # drop if the server is open
    ) as mcp:
        print(f"Connected! {mcp.tool_count} tools from {mcp.server_name}:")
        for t in mcp.get_tools():
            print(f"  - {t.name}: {t.description[:60]}")

        agent = Agent(
            name="remote-explorer",
            model=provider,
            toolkits=[mcp],
            max_steps=10,
        )
        result = await agent.run(
            Task(instruction="List the tools you have and describe what each does.")
        )
        print(f"\nStatus: {result.status}")
        print(f"\nOutput:\n{result.output}")


async def main() -> None:
    provider = Anthropic.lite()

    await stdio_demo(provider)

    if REMOTE_URL:
        await remote_demo(provider, REMOTE_URL)


if __name__ == "__main__":
    asyncio.run(main())
