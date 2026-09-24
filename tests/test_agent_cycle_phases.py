"""Phase enter/exit pairing harness for the agent cycle.

Every emitted ``phase_enter`` must be matched by exactly one ``phase_exit``,
in strict LIFO order, on every path: success, early returns (waiting_approval,
guarded, schedule-fire), injected exceptions, and cancellation.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from hive.agents.state import AgentState, AgentStatus
from hive.config import HiveConfig, set_config
from hive.daemon.phase import CyclePhase
from hive.memory.store import HiveStore
from hive.models.base import BaseProvider
from hive.runtime.types import GenerateResult, Message


class _NoGoalProvider(BaseProvider):
    """Returns no goal so the cycle runs generation then cleanup."""

    def __init__(self) -> None:
        super().__init__("mock-model")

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
        content = json.dumps({"goal": None, "reasoning": "nothing to do"})
        return GenerateResult(
            message=Message.assistant(content),
            model="mock-model",
            input_tokens=10,
            output_tokens=5,
            cost_usd=0.0001,
            duration_ms=50,
        )

    async def generate_structured(
        self,
        messages: list[Message],
        output_type: type[Any],
        temperature: float = 0.0,
        max_tokens: int = 4096,
    ) -> Any:
        raise NotImplementedError


def _mock_provider(_model: str) -> _NoGoalProvider:
    return _NoGoalProvider()


@pytest.fixture
def hive_dir(tmp_path: Path) -> Path:
    hive = tmp_path / ".hive"
    hive.mkdir()
    for sub in ("sessions", "workspaces", "comms", "agent_memory", "checkpoints"):
        (hive / sub).mkdir()
    cfg = HiveConfig()
    cfg.economy.enabled = False
    set_config(cfg)
    cfg.save(hive)
    return hive


async def _seed_agent(store: HiveStore, status: AgentStatus = AgentStatus.IDLE) -> AgentState:
    state = AgentState(
        agent_id="phase-test001",
        name="researcher",
        role="research assistant",
        model="mock-model",
        status=status,
        workspace=".",
    )
    await store.save_agent(state)
    return state


class _PhaseRecorder:
    """Records phase_enter/phase_exit hook events and checks LIFO pairing."""

    def __init__(self) -> None:
        self.events: list[str] = []

    async def _on_enter(self, **kwargs: object) -> None:
        phase = kwargs.get("phase")
        if isinstance(phase, CyclePhase):
            self.events.append(f"enter:{phase.value}")

    async def _on_exit(self, **kwargs: object) -> None:
        phase = kwargs.get("phase")
        if isinstance(phase, CyclePhase):
            self.events.append(f"exit:{phase.value}")

    def install(self, daemon: Any) -> None:
        daemon.hooks.on("phase_enter", self._on_enter)
        daemon.hooks.on("phase_exit", self._on_exit)

    def entered(self) -> list[str]:
        return [e.split(":", 1)[1] for e in self.events if e.startswith("enter:")]

    def assert_balanced(self) -> None:
        stack: list[str] = []
        for event in self.events:
            kind, _, name = event.partition(":")
            if kind == "enter":
                stack.append(name)
            else:
                assert stack, f"phase_exit:{name} with no matching phase_enter"
                opened = stack.pop()
                assert opened == name, f"phase_exit:{name} closed {opened}; events: {self.events}"
        assert stack == [], f"phase_enter without phase_exit: {stack}; events: {self.events}"


async def _make_daemon_and_store(hive_dir: Path) -> tuple[Any, HiveStore]:
    from hive.daemon.loop import HiveDaemon

    store = HiveStore(hive_dir / "hive.db")
    await store.initialize()
    daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")
    return daemon, store


class TestPhaseExitPairing:
    @pytest.mark.asyncio
    async def test_waiting_approval_path_exits_approval_gate(self, hive_dir: Path) -> None:
        """Approval-gate early return must still pair its phase_exit."""
        cfg = HiveConfig.load(hive_dir)
        cfg.approval.enabled = True
        set_config(cfg)
        cfg.save(hive_dir)

        daemon, store = await _make_daemon_and_store(hive_dir)
        agent = await _seed_agent(store, status=AgentStatus.WAITING)
        await store.create_approval(
            "ap-pending-1",
            agent.agent_id,
            "shell_exec",
            "{}",
            "h1",
        )
        recorder = _PhaseRecorder()
        recorder.install(daemon)

        with patch(
            "hive.daemon.loop.create_runtime_provider",
            side_effect=_mock_provider,
        ):
            result = await daemon._run_agent_cycle(agent)

        assert result == "waiting_approval"
        assert recorder.events == ["enter:approval_gate", "exit:approval_gate"]
        recorder.assert_balanced()

    @pytest.mark.asyncio
    async def test_pursuit_reserve_fail_exits_goal_pursuit(self, hive_dir: Path) -> None:
        """Budget reserve failure mid-pursuit must still pair its phase_exit."""
        cfg = HiveConfig.load(hive_dir)
        # Reserve estimate for pursuit is 0.10 USD; a 0.05 cap cannot fit it.
        cfg.daemon.budget_usd = 0.05
        set_config(cfg)
        cfg.save(hive_dir)

        daemon, store = await _make_daemon_and_store(hive_dir)
        agent = await _seed_agent(store)
        await store.save_goal("goal-reserve-fail", agent.agent_id, "do guarded work")
        recorder = _PhaseRecorder()
        recorder.install(daemon)

        with patch(
            "hive.daemon.loop.create_runtime_provider",
            side_effect=_mock_provider,
        ):
            result = await daemon._run_agent_cycle(agent)

        assert result == "guarded"
        assert "goal_pursuit" in recorder.entered()
        recorder.assert_balanced()

    @pytest.mark.asyncio
    async def test_generation_budget_exceeded_exits_goal_generation(self, hive_dir: Path) -> None:
        """Post-generation budget kill-switch return must still pair its phase_exit."""
        daemon, store = await _make_daemon_and_store(hive_dir)
        agent = await _seed_agent(store)
        recorder = _PhaseRecorder()
        recorder.install(daemon)
        # Trip the daemon-level kill switch directly; the CostBudgetGuard reads
        # BudgetTracker.is_exceeded() (still False), so entry is allowed and the
        # guarded return happens inside the phase body.
        daemon._budget_exceeded = True

        with patch(
            "hive.daemon.loop.create_runtime_provider",
            side_effect=_mock_provider,
        ):
            result = await daemon._run_agent_cycle(agent)

        assert result == "guarded"
        assert "goal_generation" in recorder.entered()
        recorder.assert_balanced()

    @pytest.mark.asyncio
    async def test_schedule_fire_early_return_exits_goal_generation(self, hive_dir: Path) -> None:
        """Schedule-fired goal short-circuit must still pair its phase_exit."""
        daemon, store = await _make_daemon_and_store(hive_dir)
        agent = await _seed_agent(store)
        # every_n_cycles=0 is due immediately at cycle 0.
        await store.save_schedule("sched-due-1", agent.agent_id, "hourly report", 0)
        recorder = _PhaseRecorder()
        recorder.install(daemon)

        with patch(
            "hive.daemon.loop.create_runtime_provider",
            side_effect=_mock_provider,
        ):
            result = await daemon._run_agent_cycle(agent)

        assert result == "idle"
        assert "goal_generation" in recorder.entered()
        # Schedule fire saves a goal and returns before any LLM work.
        assert await store.get_active_goal(agent.agent_id) is not None
        recorder.assert_balanced()

    @pytest.mark.asyncio
    async def test_exception_mid_pursuit_still_exits_phase(self, hive_dir: Path) -> None:
        """An exception inside goal pursuit must still pair its phase_exit."""
        daemon, store = await _make_daemon_and_store(hive_dir)
        agent = await _seed_agent(store)
        await store.save_goal("goal-boom", agent.agent_id, "exploding work")
        recorder = _PhaseRecorder()
        recorder.install(daemon)

        async def _boom(self: Any, *a: Any, **k: Any) -> Any:
            raise RuntimeError("injected pursuit failure")

        with (
            patch(
                "hive.daemon.agent_cycle_phases.DaemonAgentAdapter.pursue_goal",
                _boom,
            ),
            patch(
                "hive.daemon.loop.create_runtime_provider",
                side_effect=_mock_provider,
            ),
        ):
            with pytest.raises(RuntimeError, match="injected pursuit failure"):
                await daemon._run_agent_cycle(agent)

        assert "goal_pursuit" in recorder.entered()
        recorder.assert_balanced()

    @pytest.mark.asyncio
    async def test_cancel_mid_pursuit_still_exits_phase(self, hive_dir: Path) -> None:
        """CancelledError inside goal pursuit must still pair its phase_exit."""
        daemon, store = await _make_daemon_and_store(hive_dir)
        agent = await _seed_agent(store)
        await store.save_goal("goal-cancel", agent.agent_id, "cancelled work")
        recorder = _PhaseRecorder()
        recorder.install(daemon)

        async def _cancel(self: Any, *a: Any, **k: Any) -> Any:
            raise asyncio.CancelledError()

        with (
            patch(
                "hive.daemon.agent_cycle_phases.DaemonAgentAdapter.pursue_goal",
                _cancel,
            ),
            patch(
                "hive.daemon.loop.create_runtime_provider",
                side_effect=_mock_provider,
            ),
        ):
            with pytest.raises(asyncio.CancelledError):
                await daemon._run_agent_cycle(agent)

        assert "goal_pursuit" in recorder.entered()
        recorder.assert_balanced()
