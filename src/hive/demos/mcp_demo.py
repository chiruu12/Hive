"""MCP tools demo -- an agent discovers and uses tools from a local MCP server.

Spawns a sandboxed filesystem MCP server (``mcp_demo_server.py``) as a stdio
subprocess, connects with the real ``MCPToolkit``, lists the discovered tools,
then runs an agent that writes, reads, and lists files through the MCP
protocol. Scripted mock provider, so no API keys or external services are
needed -- the only subprocess is the demo's own Python MCP server.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from hive.demos._mock import ScriptedProvider
from hive.demos.registry import DemoResult
from hive.runtime.agent import Agent
from hive.runtime.types import Message, Task, TaskResult, ToolCall
from hive.tools.mcp import MCPToolkit

console = Console()

AGENT_ID = "mcp-explorer"

_SERVER_SCRIPT = Path(__file__).resolve().parent / "mcp_demo_server.py"

_NOTE = "release v0.7: MCP filesystem tools verified end to end."


async def _run(tmp_dir: Path, quiet: bool) -> tuple[list[str], TaskResult, Path]:
    sandbox = tmp_dir / "sandbox"
    sandbox.mkdir()
    (sandbox / "README.txt").write_text("Sandbox seeded by the Hive MCP demo.")

    toolkit = await MCPToolkit.from_stdio(sys.executable, [str(_SERVER_SCRIPT), str(sandbox)])
    try:
        tools = toolkit.get_tools()
        tool_names = sorted(t.name for t in tools)

        if not quiet:
            console.print(
                f"  [green]Connected[/green] to {_SERVER_SCRIPT.name} over stdio -- "
                f"discovered {len(tools)} tools:"
            )
            for t in tools:
                console.print(f"    [cyan]{t.name}[/cyan]: {t.description.splitlines()[0]}")
            console.print()

        provider = ScriptedProvider(
            [
                Message.assistant(
                    "",
                    [
                        ToolCall(
                            id="tc-write",
                            name="write_file",
                            arguments={"path": "notes.txt", "content": _NOTE},
                        )
                    ],
                ),
                Message.assistant(
                    "",
                    [ToolCall(id="tc-read", name="read_file", arguments={"path": "notes.txt"})],
                ),
                Message.assistant(
                    "",
                    [ToolCall(id="tc-list", name="list_files", arguments={"path": "."})],
                ),
                Message.assistant(
                    "Done: wrote notes.txt through the MCP server, read it back "
                    "verbatim, and listed the sandbox (README.txt, notes.txt)."
                ),
            ]
        )
        agent = Agent(
            name=AGENT_ID,
            model=provider,
            instructions=(
                "You explore filesystems through MCP tools. "
                "Use the provided tools for every filesystem operation."
            ),
            toolkits=[toolkit],
            agent_id=AGENT_ID,
            max_steps=8,
        )
        result = await agent.run(
            Task(
                instruction=(
                    "Write a one-line release note to notes.txt, read it back to "
                    "verify, then list the directory."
                )
            )
        )

        if not quiet:
            _print_transcript(agent)

        return tool_names, result, sandbox
    finally:
        await toolkit.close()


def _print_transcript(agent: Agent) -> None:
    """Render the tool exchange from the agent's last conversation."""
    console.print("  [bold]Tool exchange[/bold]")
    for msg in agent.last_conversation_messages:
        if msg.tool_calls:
            for tc in msg.tool_calls:
                console.print(f"    [magenta]call[/magenta] {tc.name}({tc.arguments})")
        elif msg.role.value == "tool":
            first_line = (msg.content or "").splitlines()[0] if msg.content else ""
            console.print(f"    [blue]result[/blue] {first_line[:80]}")
    console.print()


def run_mcp_demo(quiet: bool = False) -> DemoResult:
    """Run the MCP tools demo end-to-end. Returns a DemoResult."""
    if not quiet:
        console.print(
            Panel(
                "[bold]Hive MCP Tools Demo[/bold]\n\n"
                "An agent connects to a local MCP server over stdio and drives its\n"
                "filesystem tools -- discovered at runtime, not hardcoded:\n"
                "  1. Spawn the sandboxed demo server (pure Python, no Node)\n"
                "  2. Discover its tools via the MCP handshake\n"
                "  3. write_file -> read_file -> list_files through the protocol\n\n"
                "[dim]Scripted mock provider -- no API keys or external services.[/dim]",
                border_style="magenta",
                title="MCP Tools",
            )
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="hive-mcp-"))
    try:
        tool_names, result, sandbox = asyncio.run(_run(tmp_dir, quiet))
        file_contents = (sandbox / "notes.txt").read_text()
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if not quiet:
        _print_summary(tool_names, result)

    return DemoResult(
        name="mcp",
        cycles=result.steps_taken,
        agents=[AGENT_ID],
        summary=(
            f"{len(tool_names)} MCP tools discovered, {result.tool_calls_made} calls "
            f"executed; notes.txt round-tripped ({result.status.value})."
        ),
        extra={
            "tools": tool_names,
            "tool_calls": result.tool_calls_made,
            "status": result.status.value,
            "file_contents": file_contents,
            "output": result.output,
        },
    )


def _print_summary(tool_names: list[str], result: TaskResult) -> None:
    table = Table(title="MCP Demo Results", show_lines=True)
    table.add_column("Metric", style="bold")
    table.add_column("Value")
    table.add_row("Tools discovered", ", ".join(tool_names))
    table.add_row("Tool calls", str(result.tool_calls_made))
    table.add_row("Steps", str(result.steps_taken))
    table.add_row("Status", result.status.value)
    table.add_row("Agent output", result.output[:80])

    console.print(table)
    console.print("[dim]Demo complete. MCP server stopped, sandbox cleaned up.[/dim]")


__all__ = ["run_mcp_demo"]
