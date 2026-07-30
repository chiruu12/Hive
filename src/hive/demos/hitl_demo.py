"""HITL approval demo -- a human gates the agent's dangerous shell commands.

An ops agent runs with ``shell_exec`` (declared ``requires_approval=True``)
behind a real ``StoreApprovalGate`` with approvals enabled in config. The demo
walks the full lifecycle twice -- pending -> approved -> resumed, and
pending -> denied -> resumed -- with a simulated operator resolving approvals
through the same ``HiveStore`` the daemon and CLI use. Scripted mock provider,
so no API keys are needed.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from hive.agents.approval import ApprovalPolicy, StoreApprovalGate
from hive.config import HiveConfig, set_config
from hive.demos._mock import ScriptedProvider
from hive.demos.registry import DemoResult
from hive.memory.store import HiveStore
from hive.runtime.agent import Agent
from hive.runtime.types import Message, Task, TaskResult, TaskStatus, ToolCall
from hive.tools.shell.toolkit import ShellToolkit

console = Console()

AGENT_ID = "ops-agent"

SAFE_COMMAND = "mkdir build"
DANGER_COMMAND = "rm -rf build"


class _Stage:
    """One beat of the approval lifecycle, for the summary table."""

    def __init__(self, command: str, approval_id: str, verdict: str, outcome: str):
        self.command = command
        self.approval_id = approval_id
        self.verdict = verdict
        self.outcome = outcome


def _make_agent(
    store: HiveStore,
    policy: ApprovalPolicy,
    workspace: Path,
    responses: list[Message],
) -> Agent:
    """Build a fresh agent attempt, as the daemon does each heartbeat cycle."""
    return Agent(
        name=AGENT_ID,
        model=ScriptedProvider(responses),
        instructions=(
            "You are an ops agent preparing a release workspace. "
            "Use shell_exec for filesystem changes and report what you did."
        ),
        toolkits=[ShellToolkit(workspace=workspace)],
        agent_id=AGENT_ID,
        approval_gate=StoreApprovalGate(store, policy, AGENT_ID, cycle_provider=lambda: 1),
    )


def _shell_call(call_id: str, command: str) -> ToolCall:
    return ToolCall(id=call_id, name="shell_exec", arguments={"command": command})


async def _run_cycle(tmp_dir: Path, quiet: bool) -> tuple[list[_Stage], list[TaskResult]]:
    store = HiveStore(tmp_dir / "hive.db")
    await store.initialize()

    cfg = HiveConfig()
    cfg.approval.enabled = True
    set_config(cfg)
    policy = ApprovalPolicy(cfg.approval)
    workspace = tmp_dir / "workspace"

    stages: list[_Stage] = []
    results: list[TaskResult] = []

    async def _request(command: str, call_id: str) -> str:
        """Drive the agent until it parks on a pending approval. Returns its id."""
        agent = _make_agent(
            store,
            policy,
            workspace,
            [Message.assistant("", [_shell_call(call_id, command)])],
        )
        result = await agent.run(Task(instruction=f"Run `{command}` to prepare the release."))
        results.append(result)
        assert result.status is TaskStatus.WAITING_APPROVAL, f"unexpected status: {result.status}"
        pending = await store.get_pending_approvals(AGENT_ID)
        approval_id = str(pending[0]["approval_id"])
        if not quiet:
            console.print(
                f"  [yellow]PENDING[/yellow]  agent requested "
                f"[bold]shell_exec({command!r})[/bold] -- parked as {approval_id}"
            )
        return approval_id

    async def _resume(command: str, call_id: str, final: str) -> TaskResult:
        """Re-drive the agent after the operator resolved the approval."""
        agent = _make_agent(
            store,
            policy,
            workspace,
            [
                Message.assistant("", [_shell_call(call_id, command)]),
                Message.assistant(final),
            ],
        )
        result = await agent.run(Task(instruction=f"Run `{command}` to prepare the release."))
        results.append(result)
        return result

    # -- Beat 1: safe-ish command, operator approves. --------------------------
    approval_id = await _request(SAFE_COMMAND, "tc-mkdir-1")
    await store.resolve_approval(approval_id, "approved", resolved_by="operator")
    if not quiet:
        console.print(f"  [green]APPROVED[/green] operator approved {approval_id}")
    resumed = await _resume(SAFE_COMMAND, "tc-mkdir-2", "Build directory created.")
    assert resumed.status is TaskStatus.COMPLETED, f"unexpected status: {resumed.status}"
    stages.append(_Stage(SAFE_COMMAND, approval_id, "approved", resumed.output))
    if not quiet:
        console.print(f"  [green]RESUMED[/green]  tool executed; agent: {resumed.output}\n")

    # -- Beat 2: destructive command, operator denies. -------------------------
    approval_id = await _request(DANGER_COMMAND, "tc-rm-1")
    await store.resolve_approval(
        approval_id,
        "denied",
        resolved_by="operator",
        reason="keep build artifacts for debugging",
    )
    if not quiet:
        console.print(
            f"  [red]DENIED[/red]    operator denied {approval_id} "
            "(keep build artifacts for debugging)"
        )
    resumed = await _resume(
        DANGER_COMMAND,
        "tc-rm-2",
        "Understood -- keeping the build directory. Release prep is done.",
    )
    assert resumed.status is TaskStatus.COMPLETED, f"unexpected status: {resumed.status}"
    stages.append(_Stage(DANGER_COMMAND, approval_id, "denied", resumed.output))
    if not quiet:
        console.print(
            f"  [red]RESUMED[/red]    denial surfaced to agent; agent: {resumed.output}\n"
        )

    return stages, results


def run_hitl_demo(quiet: bool = False) -> DemoResult:
    """Run the HITL approval demo end-to-end. Returns a DemoResult."""
    if not quiet:
        console.print(
            Panel(
                "[bold]Hive HITL Approval Demo[/bold]\n\n"
                "An ops agent prepares a release workspace. Its shell_exec tool is\n"
                "gated: every call pauses for a human decision before it runs.\n"
                f"  1. [bold]{SAFE_COMMAND}[/bold] -- operator approves, tool executes\n"
                f"  2. [bold]{DANGER_COMMAND}[/bold] -- operator denies, agent adapts\n\n"
                "Approvals persist in the Hive store, so a paused agent survives\n"
                "daemon restarts. Grants are single-use and keyed to exact arguments.\n"
                "[dim]Scripted mock provider + simulated operator -- no API keys.[/dim]",
                border_style="yellow",
                title="HITL Approval",
            )
        )

    tmp_dir = Path(tempfile.mkdtemp(prefix="hive-hitl-"))
    try:
        stages, results = asyncio.run(_run_cycle(tmp_dir, quiet))
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    if not quiet:
        _print_summary(stages)

    approved = sum(1 for s in stages if s.verdict == "approved")
    denied = sum(1 for s in stages if s.verdict == "denied")
    return DemoResult(
        name="hitl",
        cycles=len(results),
        agents=[AGENT_ID],
        summary=(
            f"{len(stages)} gated calls: {approved} approved, {denied} denied; "
            "agent resumed and completed both times."
        ),
        extra={
            "approved": approved,
            "denied": denied,
            "statuses": [r.status.value for r in results],
            "stages": [
                {
                    "command": s.command,
                    "approval_id": s.approval_id,
                    "verdict": s.verdict,
                    "outcome": s.outcome,
                }
                for s in stages
            ],
        },
    )


def _print_summary(stages: list[_Stage]) -> None:
    table = Table(title="Approval Lifecycle", show_lines=True)
    table.add_column("Command", style="bold")
    table.add_column("Approval")
    table.add_column("Verdict")
    table.add_column("Agent outcome", max_width=50)

    for stage in stages:
        style = "green" if stage.verdict == "approved" else "red"
        table.add_row(
            stage.command,
            stage.approval_id,
            f"[{style}]{stage.verdict}[/{style}]",
            stage.outcome,
        )

    console.print(table)
    console.print("[dim]Demo complete. Scratch store and workspace cleaned up.[/dim]")
