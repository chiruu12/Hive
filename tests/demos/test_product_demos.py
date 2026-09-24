"""Tests for the product demos: coding team, HITL approval, and MCP tools.

Each demo runs end-to-end on scripted mock providers -- no API keys, no
network, no external services. The MCP demo spawns only the demo's own
pure-Python stdio MCP server.
"""

from __future__ import annotations

import time

from hive.demos.coding_team import run_coding_team_demo
from hive.demos.hitl_demo import run_hitl_demo
from hive.demos.mcp_demo import run_mcp_demo
from hive.demos.registry import list_demos, run_demo

MAX_DEMO_SECONDS = 30


class TestCodingTeamDemo:
    def test_runs_to_completion(self) -> None:
        t0 = time.monotonic()
        result = run_coding_team_demo(quiet=True, rounds=2)
        assert time.monotonic() - t0 < MAX_DEMO_SECONDS

        assert result.name == "coding-team"
        assert result.agents == ["architect", "developer", "reviewer"]
        assert result.cycles == 2
        assert result.extra["messages"] == 6

    def test_default_rounds_show_full_collaboration(self) -> None:
        result = run_coding_team_demo(quiet=True)
        transcript = result.extra["transcript"]

        # 6 rounds x 3 agents speaking once per round.
        assert len(transcript) == 18
        senders = [m["sender"] for m in transcript[:3]]
        assert senders == ["architect", "developer", "reviewer"]

        # The arc: design first, approval last.
        assert "Design:" in transcript[0]["content"]
        assert "Approved" in transcript[-1]["content"]

    def test_runs_through_registry(self) -> None:
        result = run_demo("coding-team", quiet=True, rounds=1)
        assert result.name == "coding-team"
        assert result.extra["messages"] == 3


class TestHitlDemo:
    def test_runs_to_completion(self) -> None:
        t0 = time.monotonic()
        result = run_hitl_demo(quiet=True)
        assert time.monotonic() - t0 < MAX_DEMO_SECONDS

        assert result.name == "hitl"
        assert result.agents == ["ops-agent"]

    def test_approval_lifecycle(self) -> None:
        result = run_hitl_demo(quiet=True)

        # Two gated calls, each parking the agent before resuming.
        assert result.extra["statuses"] == [
            "waiting_approval",
            "completed",
            "waiting_approval",
            "completed",
        ]
        assert result.extra["approved"] == 1
        assert result.extra["denied"] == 1

        stages = result.extra["stages"]
        assert stages[0]["command"] == "mkdir build"
        assert stages[0]["verdict"] == "approved"
        assert stages[1]["command"] == "rm -rf build"
        assert stages[1]["verdict"] == "denied"
        # Approval ids are real (persisted in the store) and distinct.
        assert stages[0]["approval_id"] != stages[1]["approval_id"]

    def test_runs_through_registry(self) -> None:
        result = run_demo("hitl", quiet=True)
        assert result.name == "hitl"
        assert result.extra["approved"] == 1


class TestMcpDemo:
    def test_runs_to_completion(self) -> None:
        t0 = time.monotonic()
        result = run_mcp_demo(quiet=True)
        assert time.monotonic() - t0 < MAX_DEMO_SECONDS

        assert result.name == "mcp"
        assert result.agents == ["mcp-explorer"]

    def test_tool_discovery_and_usage(self) -> None:
        result = run_mcp_demo(quiet=True)

        assert result.extra["tools"] == ["list_files", "read_file", "write_file"]
        assert result.extra["tool_calls"] == 3
        assert result.extra["status"] == "completed"
        # The write_file call really landed: the agent read back what it wrote.
        assert "release v0.7" in result.extra["file_contents"]

    def test_runs_through_registry(self) -> None:
        result = run_demo("mcp", quiet=True)
        assert result.name == "mcp"
        assert result.extra["tool_calls"] == 3


class TestRegistryDiscovery:
    def test_all_product_demos_registered(self) -> None:
        demos = list_demos()
        for name in ("coding-team", "hitl", "mcp"):
            assert name in demos, f"{name} not registered"
            assert len(demos[name]) > 0

    def test_existing_demos_still_registered(self) -> None:
        demos = list_demos()
        assert "survival" in demos
        assert "detective" in demos
