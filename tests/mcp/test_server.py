"""Tests for the Hive MCP server protocol + tool dispatch (F1 coverage).

Drives HiveMCPServer message handling directly -- no stdio transport.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from hive.mcp.server import HiveMCPServer


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HiveMCPServer:
    # Run in an isolated cwd with its own profiles/ so the spawn path resolves
    # `default_profiles_dir()` deterministically (it checks Path.cwd()/profiles
    # first) instead of depending on the ambient working directory.
    monkeypatch.chdir(tmp_path)
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "coder.yaml").write_text(
        'name: coder\nrole: "Test agent"\nmodel: claude-haiku-4-5\nautonomy: high\nmax_steps: 5\n'
    )
    hive_dir = tmp_path / ".hive"
    hive_dir.mkdir(parents=True)  # so the store's hive.db parent exists
    return HiveMCPServer(hive_dir=hive_dir)


class TestProtocol:
    async def test_initialize_returns_capabilities(self, server: HiveMCPServer) -> None:
        resp = await server._handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert resp is not None
        assert resp["id"] == 1
        assert resp["result"]["protocolVersion"]
        assert "tools" in resp["result"]["capabilities"]
        assert resp["result"]["serverInfo"]["name"] == "hive"

    async def test_tools_list_exposes_all_tools(self, server: HiveMCPServer) -> None:
        resp = await server._handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert resp is not None
        names = {t["name"] for t in resp["result"]["tools"]}
        assert {"hive_init", "hive_start", "hive_status", "hive_spawn", "hive_models"} <= names
        # Every tool advertises an input schema.
        assert all("inputSchema" in t for t in resp["result"]["tools"])

    async def test_unknown_method_returns_error(self, server: HiveMCPServer) -> None:
        resp = await server._handle_message({"id": 9, "method": "resources/list"})
        assert resp is not None
        assert resp["id"] == 9
        assert resp["error"]["code"] == -32601
        assert "resources/list" in resp["error"]["message"]

    async def test_unknown_notification_returns_none(self, server: HiveMCPServer) -> None:
        assert await server._handle_message({"method": "notifications/progress"}) is None


class TestToolsCall:
    async def test_status_on_empty_hive(self, server: HiveMCPServer) -> None:
        resp = await server._handle_message(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "hive_status", "arguments": {}},
            }
        )
        assert resp is not None
        text = resp["result"]["content"][0]["text"]
        assert "No agents" in text

    async def test_spawn_then_status(self, server: HiveMCPServer) -> None:
        spawn = await server._handle_message(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "hive_spawn", "arguments": {"profile": "coder"}},
            }
        )
        assert "Spawned" in spawn["result"]["content"][0]["text"]

        status = await server._handle_message(
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "hive_status", "arguments": {}},
            }
        )
        assert "coder" in status["result"]["content"][0]["text"]

    async def test_missing_required_arg_is_caught(self, server: HiveMCPServer) -> None:
        """A KeyError from a missing required arg becomes an error result, not a crash."""
        resp = await server._handle_message(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "hive_spawn", "arguments": {}},  # missing "profile"
            }
        )
        text = resp["result"]["content"][0]["text"]
        assert text.startswith("Error:")
        assert resp["result"]["isError"] is True
        # The error names the missing argument instead of an opaque KeyError.
        assert "profile" in text

    async def test_successful_tool_is_not_error(self, server: HiveMCPServer) -> None:
        resp = await server._handle_message(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "hive_status", "arguments": {}},
            }
        )
        assert resp["result"]["isError"] is False


class TestHandleTool:
    async def test_unknown_tool(self, server: HiveMCPServer) -> None:
        assert await server.handle_tool("hive_teleport", {}) == "Unknown tool: hive_teleport"

    async def test_spawn_unknown_profile(self, server: HiveMCPServer) -> None:
        assert (await server.handle_tool("hive_spawn", {"profile": "ghost"})).startswith(
            "Profile not found"
        )

    async def test_kill_missing_agent(self, server: HiveMCPServer) -> None:
        assert (await server.handle_tool("hive_kill", {"agent": "nobody"})).startswith(
            "Agent not found"
        )

    async def test_kill_requires_exact_id_or_name(self, server: HiveMCPServer) -> None:
        """Prefix refs must not match -- avoids killing the wrong agent."""
        from hive.agents.state import AgentState, AgentStatus

        await server._store.initialize()
        await server._store.save_agent(
            AgentState(
                agent_id="coder-abc12345",
                name="coder",
                role="t",
                model="m",
                status=AgentStatus.IDLE,
            )
        )
        # Prefix of agent_id is not enough.
        assert (await server.handle_tool("hive_kill", {"agent": "coder-abc"})).startswith(
            "Agent not found"
        )
        # Exact name still works.
        text = await server.handle_tool("hive_kill", {"agent": "coder"})
        assert text.startswith("Killed coder")

    async def test_kill_ambiguous_name_fails_closed(self, server: HiveMCPServer) -> None:
        """Two agents sharing a name must not be killable by that bare name."""
        from hive.agents.state import AgentState, AgentStatus

        await server._store.initialize()
        for aid in ("coder-aaa11111", "coder-bbb22222"):
            await server._store.save_agent(
                AgentState(
                    agent_id=aid,
                    name="coder",
                    role="t",
                    model="m",
                    status=AgentStatus.IDLE,
                )
            )

        text = await server.handle_tool("hive_kill", {"agent": "coder"})
        assert "Ambiguous" in text
        for aid in ("coder-aaa11111", "coder-bbb22222"):
            agent = await server._store.get_agent(aid)
            assert agent is not None
            assert agent.status == AgentStatus.IDLE

        # Full id still works as the unambiguous escape hatch.
        killed = await server.handle_tool("hive_kill", {"agent": "coder-aaa11111"})
        assert killed.startswith("Killed coder")
        a1 = await server._store.get_agent("coder-aaa11111")
        a2 = await server._store.get_agent("coder-bbb22222")
        assert a1 is not None and a1.status == AgentStatus.DEAD
        assert a2 is not None and a2.status == AgentStatus.IDLE


class TestStopAwaitsTeardown:
    async def test_stop_awaits_cancelled_daemon_task(self, server: HiveMCPServer) -> None:
        """hive_stop must await task teardown (not cancel-and-drop) so shutdown runs."""
        shutdown_ran = asyncio.Event()

        async def fake_start() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                shutdown_ran.set()
                raise

        daemon = MagicMock()
        daemon.stop = MagicMock()
        task = asyncio.create_task(fake_start())
        server._daemon = daemon
        server._daemon_task = task
        await asyncio.sleep(0)  # let fake_start reach the wait

        result = await server._stop()
        assert result == "Daemon stopped."
        assert shutdown_ran.is_set()
        assert task.done()
        assert server._daemon_task is None
        assert server._daemon is None
        daemon.stop.assert_called_once()

    async def test_stop_when_idle(self, server: HiveMCPServer) -> None:
        assert await server._stop() == "No daemon running."


class TestInitFromRunningLoop:
    async def test_hive_init_inside_running_loop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """hive_init must await async setup -- never nest asyncio.run."""
        monkeypatch.chdir(tmp_path)
        profiles = tmp_path / "profiles"
        profiles.mkdir()
        (profiles / "coder.yaml").write_text(
            'name: coder\nrole: "t"\nmodel: claude-haiku-4-5\nautonomy: high\nmax_steps: 5\n'
        )
        # Do not pre-create .hive -- init should scaffold it.
        server = HiveMCPServer(hive_dir=tmp_path / ".hive")
        text = await server.handle_tool("hive_init", {})
        assert "initialized" in text.lower()
        assert (tmp_path / ".hive" / "hive.db").exists()
        assert (tmp_path / ".hive" / "config.yaml").exists()


class TestStartHardening:
    async def test_start_rejects_non_int_heartbeat(self, server: HiveMCPServer) -> None:
        text = await server.handle_tool("hive_start", {"heartbeat": "soon"})
        assert text.startswith("Error:")
        assert "heartbeat" in text

    async def test_start_rejects_bool_heartbeat(self, server: HiveMCPServer) -> None:
        text = await server.handle_tool("hive_start", {"heartbeat": True})
        assert text.startswith("Error:")
        assert "heartbeat" in text

    async def test_start_reports_failure_when_daemon_dies_immediately(
        self, server: HiveMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def boom(self: object, max_cycles: int | None = None) -> None:
            raise RuntimeError("boom at start")

        monkeypatch.setattr("hive.daemon.loop.HiveDaemon.start", boom)
        monkeypatch.setattr("hive.daemon.run_lifecycle.check_no_live_daemon", lambda _d: None)
        text = await server.handle_tool("hive_start", {"profiles": "coder", "heartbeat": 15})
        assert text.startswith("Error:")
        assert "failed to start" in text or "exited immediately" in text
        assert server._daemon_task is None

    async def test_start_resumes_existing_agents(
        self, server: HiveMCPServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from hive.agents.state import AgentState, AgentStatus

        await server._store.initialize()
        await server._store.save_agent(
            AgentState(
                agent_id="coder-deadbeef",
                name="coder",
                role="t",
                model="m",
                status=AgentStatus.IDLE,
            )
        )

        started = asyncio.Event()

        async def hang(self: object, max_cycles: int | None = None) -> None:
            started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr("hive.daemon.loop.HiveDaemon.start", hang)
        monkeypatch.setattr("hive.daemon.run_lifecycle.check_no_live_daemon", lambda _d: None)
        text = await server.handle_tool("hive_start", {"profiles": "coder"})
        assert "Hive started" in text
        assert "[resumed]" in text
        assert started.is_set()
        # Tear down so the hanging task does not leak.
        await server._stop()


class TestProtocolEdgeCases:
    async def test_arguments_null_treated_as_empty(self, server: HiveMCPServer) -> None:
        resp = await server._handle_message(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "hive_status", "arguments": None},
            }
        )
        assert resp is not None
        assert "error" not in resp
        assert resp["result"]["isError"] is False

    async def test_arguments_non_object_invalid_params(self, server: HiveMCPServer) -> None:
        resp = await server._handle_message(
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {"name": "hive_status", "arguments": ["nope"]},
            }
        )
        assert resp is not None
        assert resp["error"]["code"] == -32602

    async def test_parse_error_response_shape(self) -> None:
        """JSON-RPC parse errors use code -32700 with id null."""
        payload = HiveMCPServer._parse_error_response()
        assert payload["error"]["code"] == -32700
        assert payload["id"] is None
        assert payload["error"]["message"] == "Parse error"
