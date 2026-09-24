"""Tests for auto-resume — checkpoint on shutdown, restore on restart."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from hive.agents.state import AgentState, AgentStatus
from hive.agents.suffering import StressorType, SufferingState
from hive.checkpoint import CheckpointManager
from hive.config import HiveConfig, set_config
from hive.context import ExecutionContext
from hive.daemon.loop import HiveDaemon
from hive.memory.store import HiveStore
from hive.models.base import BaseProvider
from hive.runtime.types import GenerateResult, Message, ToolCall


class MockResumeProvider(BaseProvider):
    def __init__(self) -> None:
        super().__init__("mock")
        self._call_count = 0

    @property
    def available(self) -> bool:
        return True

    async def generate_with_metadata(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> GenerateResult:
        self._call_count += 1
        prompt = " ".join(m.content for m in messages).lower()

        if "what is the single most valuable" in prompt or "your task" in prompt:
            content = json.dumps(
                {
                    "goal": "Learn testing patterns",
                    "reasoning": "Improve code quality",
                }
            )
            msg = Message.assistant(content)
        elif tools:
            msg = Message.assistant(
                "Storing results.",
                [
                    ToolCall(
                        id=f"tc-{self._call_count}",
                        name="memory_set",
                        arguments={"key": "data", "value": "test"},
                    )
                ],
            )
        else:
            msg = Message.assistant("Done.")

        return GenerateResult(
            message=msg,
            model="mock",
            input_tokens=10,
            output_tokens=5,
            cost_usd=0.0,
            duration_ms=10,
        )

    async def generate_structured(
        self,
        messages: list[Message],
        output_type: type[Any],
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> Any:
        raise NotImplementedError("MockResumeProvider does not support structured output")


def _mock_provider(model_name: str) -> MockResumeProvider:
    return MockResumeProvider()


@pytest.fixture
def hive_dir(tmp_path: Path) -> Path:
    hive = tmp_path / ".hive"
    hive.mkdir()
    for d in ["sessions", "workspaces", "comms", "agent_memory", "checkpoints"]:
        (hive / d).mkdir()
    cfg = HiveConfig()
    cfg.economy.enabled = False
    set_config(cfg)
    cfg.save(hive)
    return hive


async def _seed_agent(store: HiveStore, agent_id: str = "coder-test01") -> AgentState:
    state = AgentState(
        agent_id=agent_id,
        name="coder",
        role="developer",
        model="mock",
        status=AgentStatus.IDLE,
        workspace=".",
    )
    await store.save_agent(state)
    return state


class TestShutdownCheckpoint:
    @pytest.mark.asyncio
    async def test_shutdown_creates_checkpoints(self, hive_dir: Path) -> None:
        """Shutdown saves a checkpoint for each alive agent."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await _seed_agent(store, "agent-a")
        await _seed_agent(store, "agent-b")

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")

        daemon._store = store
        daemon._running = False

        with patch("hive.daemon.loop.create_runtime_provider", side_effect=_mock_provider):
            await daemon._shutdown()

        cp_mgr = CheckpointManager(hive_dir)
        cps_a = cp_mgr.list_checkpoints("agent-a")
        cps_b = cp_mgr.list_checkpoints("agent-b")
        assert len(cps_a) >= 1
        assert len(cps_b) >= 1
        assert cps_a[0].label == "daemon_shutdown"

    @pytest.mark.asyncio
    async def test_shutdown_abandons_active_goals_when_legacy_flag(self, hive_dir: Path) -> None:
        """Legacy: active goals are abandoned on shutdown when preserve is false."""
        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.preserve_active_goals_on_restart = False
        set_config(cfg)
        cfg.save(hive_dir)

        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await _seed_agent(store, "agent-c")
        await store.save_goal("goal-1", "agent-c", "In-progress work")

        active = await store.get_active_goal("agent-c")
        assert active is not None

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")
        daemon._store = store
        daemon._running = False

        with patch("hive.daemon.loop.create_runtime_provider", side_effect=_mock_provider):
            await daemon._shutdown()

        active_after = await store.get_active_goal("agent-c")
        assert active_after is None

        goals = await store.list_agent_goals("agent-c")
        assert goals[0]["status"] == "abandoned"

    @pytest.mark.asyncio
    async def test_shutdown_preserves_active_goals_by_default(self, hive_dir: Path) -> None:
        """Default policy keeps active goals on graceful shutdown."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await _seed_agent(store, "agent-p")
        await store.save_goal("goal-p", "agent-p", "In-progress work")

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")
        daemon._store = store
        daemon._running = False

        with patch("hive.daemon.loop.create_runtime_provider", side_effect=_mock_provider):
            await daemon._shutdown()

        active_after = await store.get_active_goal("agent-p")
        assert active_after is not None
        assert active_after["goal_id"] == "goal-p"
        assert active_after["status"] == "active"


class TestResumeIdentityRestore:
    @pytest.mark.asyncio
    async def test_resume_restores_missing_identity_from_checkpoint(self, hive_dir: Path) -> None:
        """When the identity file is gone, resume fills it from the checkpoint."""
        from hive.agents.identity import AgentIdentity

        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await _seed_agent(store, "agent-id1")

        identity = AgentIdentity(
            agent_id="agent-id1",
            display_name="RestoredName",
            narrative="chapter one",
        )
        suffering = SufferingState(agent_id="agent-id1")
        cp_mgr = CheckpointManager(hive_dir)
        ctx = ExecutionContext(
            store=store,
            comms_dir=hive_dir / "comms",
            memory_dir=hive_dir / "agent_memory",
        )
        cp_mgr.save("agent-id1", "daemon_shutdown", suffering, identity, ctx, [])

        # Simulate lost identity file after checkpoint.
        id_path = hive_dir / "identity" / "agent-id1.json"
        if id_path.exists():
            id_path.unlink()

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs", fresh=False)

        async def _no_run(max_cycles: int | None = None) -> None:
            daemon._running = False

        daemon._run = _no_run  # type: ignore[assignment]

        with patch("hive.daemon.loop.create_runtime_provider", side_effect=_mock_provider):
            await daemon.start()

        loaded = daemon._identity.load("agent-id1")
        assert loaded is not None
        assert loaded.display_name == "RestoredName"
        assert loaded.narrative == "chapter one"

    @pytest.mark.asyncio
    async def test_resume_does_not_overwrite_existing_identity(self, hive_dir: Path) -> None:
        """On-disk identity wins over an older checkpoint snapshot."""
        from hive.agents.identity import AgentIdentity, IdentityManager

        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await _seed_agent(store, "agent-id2")

        old = AgentIdentity(
            agent_id="agent-id2",
            display_name="CheckpointName",
            narrative="old",
        )
        live = AgentIdentity(
            agent_id="agent-id2",
            display_name="LiveName",
            narrative="newer on disk",
        )
        suffering = SufferingState(agent_id="agent-id2")
        cp_mgr = CheckpointManager(hive_dir)
        ctx = ExecutionContext(
            store=store,
            comms_dir=hive_dir / "comms",
            memory_dir=hive_dir / "agent_memory",
        )
        cp_mgr.save("agent-id2", "daemon_shutdown", suffering, old, ctx, [])
        IdentityManager(hive_dir).save(live)

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs", fresh=False)

        async def _no_run(max_cycles: int | None = None) -> None:
            daemon._running = False

        daemon._run = _no_run  # type: ignore[assignment]

        with patch("hive.daemon.loop.create_runtime_provider", side_effect=_mock_provider):
            await daemon.start()

        loaded = daemon._identity.load("agent-id2")
        assert loaded is not None
        assert loaded.display_name == "LiveName"
        assert loaded.narrative == "newer on disk"


class TestResumeOnStart:
    @pytest.mark.asyncio
    async def test_resume_restores_agents(self, hive_dir: Path) -> None:
        """Daemon resumes existing agents when fresh=False."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await _seed_agent(store, "agent-r1")

        suffering = SufferingState(agent_id="agent-r1")
        suffering.add_stressor(
            StressorType.FUTILITY,
            "stuck",
            "complete a goal",
            initial_severity=0.42,
        )
        cp_mgr = CheckpointManager(hive_dir)
        ctx = ExecutionContext(
            store=store,
            comms_dir=hive_dir / "comms",
            memory_dir=hive_dir / "agent_memory",
        )
        cp_mgr.save("agent-r1", "daemon_shutdown", suffering, None, ctx, [])

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs", fresh=False)

        async def _no_run(max_cycles: int | None = None) -> None:
            daemon._running = False

        daemon._run = _no_run  # type: ignore[assignment]

        with patch("hive.daemon.loop.create_runtime_provider", side_effect=_mock_provider):
            await daemon.start()

        restored_suffering = daemon._suffering.get("agent-r1")
        assert restored_suffering is not None
        assert restored_suffering.cumulative_load > 0.0
        assert len(restored_suffering.active) == 1

    @pytest.mark.asyncio
    async def test_fresh_ignores_existing(self, hive_dir: Path) -> None:
        """Daemon with fresh=True does not restore suffering from checkpoints."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await _seed_agent(store, "agent-f1")

        suffering = SufferingState(agent_id="agent-f1")
        suffering.add_stressor(
            StressorType.FUTILITY,
            "stuck",
            "complete a goal",
            initial_severity=0.75,
        )
        cp_mgr = CheckpointManager(hive_dir)
        ctx = ExecutionContext(
            store=store,
            comms_dir=hive_dir / "comms",
            memory_dir=hive_dir / "agent_memory",
        )
        cp_mgr.save("agent-f1", "daemon_shutdown", suffering, None, ctx, [])

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs", fresh=True)

        async def _no_run(max_cycles: int | None = None) -> None:
            daemon._running = False

        daemon._run = _no_run  # type: ignore[assignment]

        with patch("hive.daemon.loop.create_runtime_provider", side_effect=_mock_provider):
            await daemon.start()

        restored = daemon._suffering.get("agent-f1")
        if restored is not None:
            assert restored.cumulative_load == 0.0

    @pytest.mark.asyncio
    async def test_corrupt_suffering_snapshot_falls_back_to_fresh(
        self, hive_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A snapshot that can't be validated must not leave suffering unset."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await _seed_agent(store, "agent-corrupt")

        suffering = SufferingState(agent_id="agent-corrupt")
        suffering.add_stressor(StressorType.FUTILITY, "stuck", "finish", initial_severity=0.5)
        cp_mgr = CheckpointManager(hive_dir)
        ctx = ExecutionContext(
            store=store,
            comms_dir=hive_dir / "comms",
            memory_dir=hive_dir / "agent_memory",
        )
        cp_mgr.save("agent-corrupt", "daemon_shutdown", suffering, None, ctx, [])

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs", fresh=False)

        async def _no_run(max_cycles: int | None = None) -> None:
            daemon._running = False

        daemon._run = _no_run  # type: ignore[assignment]

        with (
            patch("hive.daemon.loop.create_runtime_provider", side_effect=_mock_provider),
            patch.object(
                SufferingState, "model_validate", side_effect=ValueError("corrupt snapshot")
            ),
            caplog.at_level("WARNING"),
        ):
            await daemon.start()

        restored = daemon._suffering.get("agent-corrupt")
        assert restored is not None  # not left unset
        assert restored.cumulative_load == 0.0  # fresh state
        assert any("Could not restore suffering" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_resume_abandons_stale_goals_when_legacy_flag(self, hive_dir: Path) -> None:
        """Legacy: stale active goals are abandoned on resume when preserve is false."""
        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.preserve_active_goals_on_restart = False
        set_config(cfg)
        cfg.save(hive_dir)

        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await _seed_agent(store, "agent-s1")
        await store.save_goal("stale-goal", "agent-s1", "Was mid-execution")

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs", fresh=False)

        async def _no_run(max_cycles: int | None = None) -> None:
            daemon._running = False

        daemon._run = _no_run  # type: ignore[assignment]

        with patch("hive.daemon.loop.create_runtime_provider", side_effect=_mock_provider):
            await daemon.start()

        active = await store.get_active_goal("agent-s1")
        assert active is None

        goals = await store.list_agent_goals("agent-s1")
        assert goals[0]["status"] == "abandoned"

    @pytest.mark.asyncio
    async def test_resume_preserves_active_goals_by_default(self, hive_dir: Path) -> None:
        """Default policy keeps active goals when resuming from a previous run."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await _seed_agent(store, "agent-s2")
        await store.save_goal("active-goal", "agent-s2", "Was mid-execution")

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs", fresh=False)

        async def _no_run(max_cycles: int | None = None) -> None:
            daemon._running = False

        daemon._run = _no_run  # type: ignore[assignment]

        with patch("hive.daemon.loop.create_runtime_provider", side_effect=_mock_provider):
            await daemon.start()

        active = await store.get_active_goal("agent-s2")
        assert active is not None
        assert active["goal_id"] == "active-goal"
        assert active["status"] == "active"
