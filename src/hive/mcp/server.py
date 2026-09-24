"""MCP server — expose Hive as tools for Claude Code and other MCP clients."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from hive.agents.profile import AgentProfile, resolve_profiles_dir
from hive.agents.state import AgentState, AgentStatus
from hive.memory.store import HiveStore

if TYPE_CHECKING:
    from hive.daemon.loop import HiveDaemon

logger = logging.getLogger(__name__)


class HiveMCPServer:
    """Stdio-based MCP server that exposes Hive operations as tools."""

    def __init__(self, hive_dir: Path | None = None):
        self._hive_dir = hive_dir or Path.cwd() / ".hive"
        self._store = HiveStore(self._hive_dir / "hive.db")
        self._daemon_task: asyncio.Task[None] | None = None
        self._daemon: HiveDaemon | None = None

    def _tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "hive_init",
                "description": "Initialize a new hive in the current directory",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "hive_start",
                "description": "Start the hive daemon with agents",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "profiles": {
                            "type": "string",
                            "description": "Comma-separated profile names (default: coder)",
                        },
                        "heartbeat": {
                            "type": "integer",
                            "description": "Seconds between cycles (default: 15)",
                        },
                    },
                },
            },
            {
                "name": "hive_stop",
                "description": "Stop the running hive daemon",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "hive_status",
                "description": "Show all agents, their goals, and suffering levels",
                "inputSchema": {"type": "object", "properties": {}},
            },
            {
                "name": "hive_spawn",
                "description": "Add a new agent to the running hive",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "profile": {
                            "type": "string",
                            "description": "Profile name (coder, researcher, reviewer, tester)",
                        },
                    },
                    "required": ["profile"],
                },
            },
            {
                "name": "hive_kill",
                "description": "Remove an agent from the hive",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent": {
                            "type": "string",
                            "description": "Agent name or ID",
                        },
                    },
                    "required": ["agent"],
                },
            },
            {
                "name": "hive_nudge",
                "description": "Give direction to an agent",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent": {"type": "string", "description": "Agent name or ID"},
                        "message": {"type": "string", "description": "Direction to give"},
                    },
                    "required": ["agent", "message"],
                },
            },
            {
                "name": "hive_logs",
                "description": "Get recent events for an agent",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent": {"type": "string", "description": "Agent name or ID"},
                        "limit": {"type": "integer", "description": "Max events (default: 20)"},
                    },
                    "required": ["agent"],
                },
            },
            {
                "name": "hive_models",
                "description": "List available model providers and their status",
                "inputSchema": {"type": "object", "properties": {}},
            },
        ]

    @staticmethod
    def _require(args: dict[str, Any], *keys: str) -> None:
        """Validate that required arguments are present (per the tool's schema)."""
        missing = [k for k in keys if k not in args]
        if missing:
            raise ValueError(f"missing required argument(s): {', '.join(missing)}")

    async def handle_tool(self, name: str, args: dict[str, Any]) -> str:
        """Execute a tool and return the result as text."""
        if name == "hive_init":
            return await self._init()
        if name == "hive_start":
            return await self._start(
                args.get("profiles", "coder"),
                args.get("heartbeat", 15),
            )
        if name == "hive_stop":
            return await self._stop()
        if name == "hive_status":
            return await self._status()
        if name == "hive_spawn":
            self._require(args, "profile")
            return await self._spawn(args["profile"])
        if name == "hive_kill":
            self._require(args, "agent")
            return await self._kill(args["agent"])
        if name == "hive_nudge":
            self._require(args, "agent", "message")
            return await self._nudge(args["agent"], args["message"])
        if name == "hive_logs":
            self._require(args, "agent")
            return await self._logs(args["agent"], args.get("limit", 20))
        if name == "hive_models":
            return await self._models()
        return f"Unknown tool: {name}"

    async def _init(self) -> str:
        from hive.daemon.setup import initialize_hive_async

        if self._hive_dir.exists():
            return "Hive already initialized."
        await initialize_hive_async(self._hive_dir.parent)
        return "Hive initialized. Use hive_start to bring agents alive."

    @staticmethod
    def _parse_heartbeat(heartbeat: Any) -> int | str:
        """Validate heartbeat as a positive int; return error string on failure."""
        if isinstance(heartbeat, bool):
            return "Error: heartbeat must be an integer"
        if isinstance(heartbeat, int):
            parsed = heartbeat
        else:
            # Allow int-like strings while rejecting other non-integer values.
            try:
                parsed = int(heartbeat)
            except (TypeError, ValueError):
                return "Error: heartbeat must be an integer"
        if parsed < 1:
            return "Error: heartbeat must be >= 1"
        return parsed

    async def _start(self, profiles_str: str, heartbeat: Any = 15) -> str:
        parsed = self._parse_heartbeat(heartbeat)
        if isinstance(parsed, str):
            return parsed
        heartbeat_s = parsed

        if self._daemon_task and not self._daemon_task.done():
            return "Daemon is already running."

        from hive.config import resolve_logs_dir
        from hive.daemon.loop import HiveDaemon
        from hive.daemon.run_lifecycle import DaemonAlreadyRunningError, check_no_live_daemon

        try:
            check_no_live_daemon(self._hive_dir)
        except DaemonAlreadyRunningError as e:
            return str(e)

        if not self._hive_dir.exists():
            from hive.daemon.setup import initialize_hive_async

            await initialize_hive_async(self._hive_dir.parent)

        await self._store.initialize()
        profiles_dir = resolve_profiles_dir(self._hive_dir)
        profile_names = [p.strip() for p in str(profiles_str).split(",") if p.strip()]
        spawned: list[str] = []

        # Align with CLI `hive start`: resume living agents instead of always
        # spawning fresh duplicates for the requested profiles.
        existing = await self._store.list_agents()
        resumable = [a for a in existing if a.status != AgentStatus.DEAD]
        if resumable:
            spawned = [f"{a.name} ({a.agent_id[:16]}) [resumed]" for a in resumable]
        else:
            for name in profile_names:
                try:
                    profile = AgentProfile.from_preset(name, profiles_dir)
                    agent_id = f"{profile.name}-{uuid4().hex[:8]}"
                    state = AgentState(
                        agent_id=agent_id,
                        name=profile.name,
                        role=profile.role,
                        model=profile.model,
                        status=AgentStatus.IDLE,
                        workspace=str(self._hive_dir / "workspaces" / agent_id),
                    )
                    await self._store.save_agent(state)
                    spawned.append(f"{name} ({agent_id[:16]})")
                except FileNotFoundError:
                    spawned.append(f"{name} (profile not found)")

        daemon = HiveDaemon(
            self._hive_dir,
            heartbeat=heartbeat_s,
            logs_dir=resolve_logs_dir(self._hive_dir),
            profiles=profile_names or None,
        )
        self._daemon = daemon
        self._daemon_task = asyncio.create_task(daemon.start())

        # Yield so an immediately-failing start() is observed before success.
        await asyncio.sleep(0)
        task = self._daemon_task
        if task is not None and task.done():
            self._daemon = None
            self._daemon_task = None
            if task.cancelled():
                return "Error: daemon exited immediately"
            exc = task.exception()
            if exc is not None:
                return f"Error: daemon failed to start: {exc}"
            return "Error: daemon exited immediately"

        return f"Hive started. Heartbeat: {heartbeat_s}s. Agents: {', '.join(spawned)}"

    async def _stop(self) -> str:
        task = self._daemon_task
        daemon = self._daemon
        if task is None or task.done():
            self._daemon_task = None
            self._daemon = None
            return "No daemon running."

        # Match API lifespan: signal graceful stop, then cancel+await so
        # start()'s finally (shutdown checkpoints, alarm teardown) completes.
        if daemon is not None:
            daemon.stop()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
        self._daemon_task = None
        self._daemon = None
        return "Daemon stopped."

    async def _status(self) -> str:
        try:
            await self._store.initialize()
            agents = await self._store.list_agents()
        except Exception:
            return "No hive initialized. Use hive_init first."

        if not agents:
            return "No agents. Use hive_start to bring them alive."

        lines = []
        for a in agents:
            goal = await self._store.get_active_goal(a.agent_id)
            goal_text = goal["objective"][:60] if goal else "idle"
            status = a.status.value if hasattr(a.status, "value") else a.status
            lines.append(f"  {a.name} [{status}] model={a.model} goal={goal_text}")
        return "Agents:\n" + "\n".join(lines)

    async def _spawn(self, profile_name: str) -> str:
        profiles_dir = resolve_profiles_dir(self._hive_dir)
        try:
            profile = AgentProfile.from_preset(profile_name, profiles_dir)
        except FileNotFoundError:
            return f"Profile not found: {profile_name}"

        agent_id = f"{profile.name}-{uuid4().hex[:8]}"
        state = AgentState(
            agent_id=agent_id,
            name=profile.name,
            role=profile.role,
            model=profile.model,
            status=AgentStatus.IDLE,
            workspace=str(self._hive_dir / "workspaces" / agent_id),
        )
        await self._store.initialize()
        await self._store.save_agent(state)
        return f"Spawned {profile.name} ({agent_id})"

    async def _resolve_agent(self, agent_ref: str) -> AgentState | str:
        """Resolve by exact ``agent_id`` or exact ``name``; fail closed if none/ambiguous.

        Prefix matching is intentionally unsupported -- short prefixes can hit
        the wrong agent when several IDs share a common stem.
        """
        from hive.agents.resolve import resolve_agent
        from hive.errors import AgentNotFoundError, AmbiguousAgentError

        await self._store.initialize()
        agents = await self._store.list_agents()
        try:
            return resolve_agent(agents, agent_ref)
        except (AgentNotFoundError, AmbiguousAgentError) as e:
            return str(e)

    async def _kill(self, agent_ref: str) -> str:
        target = await self._resolve_agent(agent_ref)
        if isinstance(target, str):
            return target
        await self._store.update_agent_status(target.agent_id, AgentStatus.DEAD)
        return f"Killed {target.name} ({target.agent_id})"

    async def _nudge(self, agent_ref: str, message: str) -> str:
        target = await self._resolve_agent(agent_ref)
        if isinstance(target, str):
            return target
        nudge_id = f"nudge-{uuid4().hex[:8]}"
        await self._store.save_nudge(nudge_id, target.agent_id, message)
        from hive.daemon.wakeup import touch_nudge_wake_file

        touch_nudge_wake_file(self._hive_dir, nudge_id)
        return f"Nudged {target.name}: {message}"

    async def _logs(self, agent_ref: str, limit: int) -> str:
        from hive.memory.events import EventLog

        target = await self._resolve_agent(agent_ref)
        if isinstance(target, str):
            return target

        event_log = EventLog(self._hive_dir)
        sessions = await event_log.list_sessions(target.agent_id)
        if not sessions:
            return f"No events for {target.name}"

        latest = sessions[-1]
        events = await event_log.replay(target.agent_id, latest)
        lines = []
        for e in events[-limit:]:
            ts = e.ts.strftime("%H:%M:%S")
            lines.append(f"  [{ts}] {e.event_type}: {json.dumps(e.data)[:100]}")
        return f"Events for {target.name} (session {latest}):\n" + "\n".join(lines)

    async def _models(self) -> str:
        from hive.models.router import detect_models

        models = detect_models()
        lines = []
        for provider, model_list in models.items():
            avail = sum(1 for m in model_list if m.available)
            lines.append(f"  {provider}: {len(model_list)} models ({avail} available)")
            for m in model_list:
                status = "✓" if m.available else "✗"
                lines.append(f"    {status} {m.name}")
        return "Model Providers:\n" + "\n".join(lines)

    async def run_stdio(self) -> None:
        """Run as MCP server on stdin/stdout."""
        reader = asyncio.StreamReader()
        protocol = asyncio.StreamReaderProtocol(reader)
        await asyncio.get_event_loop().connect_read_pipe(lambda: protocol, sys.stdin)

        writer_transport, writer_protocol = await asyncio.get_event_loop().connect_write_pipe(
            asyncio.streams.FlowControlMixin, sys.stdout
        )
        writer = asyncio.StreamWriter(
            writer_transport, writer_protocol, None, asyncio.get_event_loop()
        )

        # Per the MCP lifecycle, `notifications/initialized` is sent by the
        # *client* after it receives the server's `initialize` result -- the
        # server must not emit it (and certainly not before initialize).

        while True:
            line = await reader.readline()
            if not line:
                break

            try:
                msg = json.loads(line.decode())
            except json.JSONDecodeError:
                await self._send(writer, self._parse_error_response())
                continue

            response = await self._handle_message(msg)
            if response:
                await self._send(writer, response)

    @staticmethod
    def _parse_error_response() -> dict[str, Any]:
        """JSON-RPC parse-error payload (id must be null)."""
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32700, "message": "Parse error"},
        }

    async def _handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        method = msg.get("method", "")
        req_id = msg.get("id")

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "hive", "version": "0.1.0"},
                },
            }

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": self._tools()},
            }

        if method == "tools/call":
            params = msg.get("params") or {}
            tool_name = params.get("name", "")
            # MCP clients sometimes send ``arguments: null``; treat as {}.
            tool_args = params.get("arguments", {})
            if tool_args is None:
                tool_args = {}
            if not isinstance(tool_args, dict):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {
                        "code": -32602,
                        "message": "Invalid params: arguments must be an object",
                    },
                }

            is_error = False
            try:
                result = await self.handle_tool(tool_name, tool_args)
            except Exception as e:
                result = f"Error: {e}"
                is_error = True
            else:
                is_error = result.startswith(("Error:", "Unknown tool:"))

            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": result}],
                    "isError": is_error,
                },
            }

        # Notifications (no id) get no response; requests get Method not found.
        if req_id is None:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32601,
                "message": f"Method not found: {method}",
            },
        }

    async def _send(self, writer: asyncio.StreamWriter, msg: dict[str, Any]) -> None:
        data = json.dumps(msg) + "\n"
        writer.write(data.encode())
        await writer.drain()


def main() -> None:
    """Entry point for `hive-mcp` command."""
    server = HiveMCPServer()
    asyncio.run(server.run_stdio())
