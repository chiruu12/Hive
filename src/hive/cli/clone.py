"""``hive clone`` — duplicate an agent with optional memory/goals/identity.

Keeps clone logic out of ``main.py``. Default copies profile fields (role/model)
plus notepad; ``--with-memory``, ``--with-goals``, and ``--with-identity`` opt in
to heavier state. Shared by CLI and ``POST /agents/{id}/clone``.
"""

from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import typer
from rich.console import Console

from hive.agents.resolve import resolve_agent
from hive.agents.state import AgentState, AgentStatus
from hive.cli.jsonio import EXIT_ERROR, EXIT_OK, emit_error, emit_json
from hive.errors import AgentNotFoundError, AmbiguousAgentError
from hive.memory.store import HiveStore

console = Console()


class CloneError(Exception):
    """User-facing clone failure with a stable message."""


@dataclass
class CloneOptions:
    """What optional state to copy alongside profile + notepad."""

    with_memory: bool = False
    with_goals: bool = False
    with_identity: bool = False


@dataclass
class CloneResult:
    source_id: str
    agent_id: str
    name: str
    role: str
    model: str
    copied: list[str] = field(default_factory=list)


def _validate_new_name(name: str) -> str:
    cleaned = name.strip()
    if not cleaned:
        raise CloneError("New agent name must be non-empty.")
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise CloneError(f"Invalid agent name: {cleaned!r}")
    if any(ch.isspace() for ch in cleaned):
        raise CloneError("New agent name must not contain whitespace.")
    return cleaned


def _copy_notepad(hive_dir: Path, source_id: str, dest_id: str) -> bool:
    src = hive_dir / "journals" / source_id / "notepad.md"
    if not src.is_file():
        return False
    dest_dir = hive_dir / "journals" / dest_id
    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest_dir / "notepad.md")
    return True


def _rewrite_memory_agent_ids(memory_dir: Path, new_agent_id: str) -> int:
    """Rewrite ``agent_id`` inside ``memories.jsonl`` after a directory copy."""
    path = memory_dir / "memories.jsonl"
    if not path.is_file():
        return 0
    rewritten = 0
    lines_out: list[str] = []
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            lines_out.append(raw)
            continue
        if isinstance(data, dict) and data.get("agent_id") != new_agent_id:
            data["agent_id"] = new_agent_id
            rewritten += 1
        lines_out.append(json.dumps(data, default=str))
    path.write_text("\n".join(lines_out) + ("\n" if lines_out else ""))
    return rewritten


def _copy_memory(hive_dir: Path, source_id: str, dest_id: str) -> bool:
    src = hive_dir / "memory" / source_id
    if not src.is_dir():
        return False
    dest = hive_dir / "memory" / dest_id
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(src, dest)
    _rewrite_memory_agent_ids(dest, dest_id)
    return True


def _order_goals_parents_first(goals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Order goals so parents precede children (ignores ``created_at``).

    ``list_agent_goals`` returns ``created_at DESC``; reversing that is not a
    reliable parents-first order when timestamps are odd or backdated. Walk
    the ``parent_goal_id`` dependency graph instead.
    """
    by_id = {g["goal_id"]: g for g in goals}
    remaining = set(by_id)
    ordered: list[dict[str, Any]] = []
    while remaining:
        ready = sorted(
            gid for gid in remaining if by_id[gid].get("parent_goal_id") not in remaining
        )
        if not ready:
            # Cycle / self-parent: emit deterministically and continue.
            ready = sorted(remaining)
        for gid in ready:
            ordered.append(by_id[gid])
            remaining.remove(gid)
    return ordered


async def _copy_goals(store: HiveStore, source_id: str, dest_id: str) -> int:
    goals = await store.list_agent_goals(source_id, limit=1000)
    if not goals:
        return 0
    # Remap parent pointers within the copied set; insert parents before children.
    id_map = {g["goal_id"]: f"goal-{uuid4().hex[:12]}" for g in goals}
    copied = 0
    for goal in _order_goals_parents_first(goals):
        old_id = goal["goal_id"]
        new_id = id_map[old_id]
        parent = goal.get("parent_goal_id")
        new_parent = id_map.get(parent) if parent else None
        await store.save_goal(
            new_id,
            dest_id,
            goal["objective"],
            priority=int(goal.get("priority") or 4),
            parent_goal_id=new_parent,
        )
        status = goal.get("status") or "active"
        if status == "completed":
            await store.complete_goal(new_id)
        elif status == "abandoned":
            await store.abandon_goal(new_id)
        steps = int(goal.get("steps_completed") or 0)
        if steps:
            await store.update_goal_progress(new_id, steps, 0)
        copied += 1
    return copied


def _copy_identity(hive_dir: Path, source_id: str, dest_id: str) -> bool:
    from datetime import UTC

    from hive.agents.identity import AgentIdentity, IdentityManager

    mgr = IdentityManager(hive_dir)
    source = mgr.load(source_id)
    if source is None:
        return False
    # Suffix display name when already claimed so IdentityManager's pool stays unique.
    display = source.display_name
    existing_names: set[str] = set()
    for path in (hive_dir / "identity").glob("*.json"):
        try:
            data = json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            continue
        name = data.get("display_name")
        if isinstance(name, str):
            existing_names.add(name)
    if display in existing_names:
        display = f"{display}-clone"
    identity = AgentIdentity(
        agent_id=dest_id,
        display_name=display,
        traits=list(source.traits),
        domains=list(source.domains),
        narrative=source.narrative,
        chapters=list(source.chapters),
        worldview=source.worldview,
        opinions=[dict(o) for o in source.opinions],
        open_questions=list(source.open_questions),
        created_at=datetime.now(UTC),
    )
    mgr.save(identity)
    return True


async def _rollback_clone(store: HiveStore, hive_dir: Path, dest_id: str) -> None:
    """Undo a partially written clone. Best effort: never mask the original error.

    Deleting the agent row cascades to its goals; the copied directories and the
    identity file are outside the DB, so they are removed here.
    """
    for path in (
        hive_dir / "journals" / dest_id,
        hive_dir / "memory" / dest_id,
    ):
        try:
            shutil.rmtree(path)
        except OSError:
            pass
    try:
        (hive_dir / "identity" / f"{dest_id}.json").unlink()
    except OSError:
        pass
    try:
        await store.delete_agent(dest_id)
    except Exception:
        pass


async def clone_agent(
    hive_dir: Path,
    source_ref: str,
    new_name: str,
    options: CloneOptions | None = None,
) -> CloneResult:
    """Clone ``source_ref`` into a new agent named ``new_name``."""
    opts = options or CloneOptions()
    name = _validate_new_name(new_name)
    store = HiveStore(hive_dir / "hive.db")
    await store.initialize()
    agents = await store.list_agents()
    try:
        source = resolve_agent(agents, source_ref)
    except (AgentNotFoundError, AmbiguousAgentError) as exc:
        raise CloneError(str(exc)) from exc

    agent_id = f"{name}-{uuid4().hex[:8]}"
    state = AgentState(
        agent_id=agent_id,
        name=name,
        role=source.role,
        model=source.model,
        status=AgentStatus.IDLE,
        workspace=str(hive_dir / "workspaces" / agent_id),
        spawned_by=source.agent_id,
    )
    await store.save_agent(state)

    # The copies below touch disk and the DB after the agent row exists. Without
    # a rollback, an IO/DB failure here leaves a profile-only agent the daemon
    # will still schedule, and each retry mints a fresh agent_id -- so partial
    # clones accumulate. Undo the whole clone instead.
    copied: list[str] = ["profile"]
    try:
        if _copy_notepad(hive_dir, source.agent_id, agent_id):
            copied.append("notepad")
        if opts.with_memory and _copy_memory(hive_dir, source.agent_id, agent_id):
            copied.append("memory")
        if opts.with_goals:
            n = await _copy_goals(store, source.agent_id, agent_id)
            if n:
                copied.append("goals")
        if opts.with_identity and _copy_identity(hive_dir, source.agent_id, agent_id):
            copied.append("identity")
    except Exception as exc:
        await _rollback_clone(store, hive_dir, agent_id)
        raise CloneError(f"Clone failed while copying state: {exc}") from exc

    return CloneResult(
        source_id=source.agent_id,
        agent_id=agent_id,
        name=name,
        role=source.role,
        model=source.model,
        copied=copied,
    )


def clone_payload(result: CloneResult) -> dict[str, Any]:
    return {
        "ok": True,
        "action": "clone",
        "source_id": result.source_id,
        "agent_id": result.agent_id,
        "name": result.name,
        "role": result.role,
        "model": result.model,
        "copied": result.copied,
    }


def cmd_clone(
    source: str = typer.Argument(help="Source agent name or ID"),
    new_name: str = typer.Argument(help="Name for the cloned agent"),
    with_memory: bool = typer.Option(
        False,
        "--with-memory",
        help="Also copy semantic memory files",
    ),
    with_goals: bool = typer.Option(
        False,
        "--with-goals",
        help="Also copy goal history (remapped IDs)",
    ),
    with_identity: bool = typer.Option(
        False,
        "--with-identity",
        help="Also copy identity narrative / traits",
    ),
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    """Clone an agent (profile + notepad by default)."""
    hive_dir = Path.cwd() / ".hive"
    if not hive_dir.exists():
        msg = "No .hive directory. Run `hive init` first."
        if json_output:
            emit_error(msg, EXIT_ERROR)
        console.print(f"[red]{msg}[/red]")
        raise typer.Exit(EXIT_ERROR)

    try:
        result = asyncio.run(
            clone_agent(
                hive_dir,
                source,
                new_name,
                CloneOptions(
                    with_memory=with_memory,
                    with_goals=with_goals,
                    with_identity=with_identity,
                ),
            )
        )
    except CloneError as exc:
        if json_output:
            emit_error(str(exc), EXIT_ERROR)
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(EXIT_ERROR) from exc

    payload = clone_payload(result)
    if json_output:
        emit_json(payload)
        raise typer.Exit(EXIT_OK)

    console.print(f"[green]✓ Cloned[/green] {result.source_id} → {result.name} ({result.agent_id})")
    console.print(f"[dim]Copied: {', '.join(result.copied)}[/dim]")


def register(app: typer.Typer) -> None:
    """Attach ``hive clone`` as a top-level command."""
    app.command("clone")(cmd_clone)
