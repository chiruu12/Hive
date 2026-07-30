"""Isolation edge-case matrix for ``AgentCycleRunner.run_guarded`` (0.6.4-d).

Locks agent status transitions under every failure mode of the guarded cycle.
Rows already locked elsewhere are referenced; rows 5-9 are locked here.

Matrix (scenario -> expected status after -> coverage):
 1. Timeout + HITL WAITING -> WAITING preserved
    -> tests/test_daemon_timeout.py::test_cycle_timeout_preserves_waiting_hitl
 2. Timeout + preserve goals on -> IDLE, goal parked
    -> tests/test_daemon_timeout.py::test_cycle_timeout_preserves_goal_and_transcript
 3. Timeout + preserve goals off -> IDLE, goal abandoned
    -> tests/test_daemon_timeout.py::test_cycle_timeout_abandons_goal_when_legacy_flag
 4. Cancel + WORKING -> IDLE
    -> tests/test_agent_cycle_characterization.py::TestAgentCycleTimeoutBranch
       ::test_run_guarded_cancel_resets_working_status
 5. Cancel + WAITING (HITL) -> WAITING untouched
    -> TestCancelWaitingHitl (this file)
 6. Exception mid-cycle -> ERROR with persisted error message
    -> TestExceptionIsolation (this file); status-only in
       tests/test_budget.py::test_pursuit_exception_releases_reservation
 7. ERROR persist failure -> logged, no crash
    -> TestExceptionIsolation (this file)
 8. Sibling isolation under gather cancel -> other agents handled per-agent
    -> TestGatherCancelIsolation (this file)
 9. Guard veto (guarded) -> no status change, no spurious enter/exit
    -> TestGuardVeto (this file)
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from hive.agents.state import AgentState, AgentStatus
from hive.config import HiveConfig, set_config
from hive.daemon.phase import CyclePhase, PhaseGate
from hive.memory.store import HiveStore
from hive.models.base import BaseProvider
from hive.runtime.types import GenerateResult, Message


class _NoGoalProvider(BaseProvider):
    """Minimal provider stub so context assembly never touches a real backend."""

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


class _VetoGuard:
    """Vetoes whichever phase it is registered on."""

    def should_proceed(self, gate: PhaseGate) -> bool:
        return False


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


async def _seed_agent(store: HiveStore, agent_id: str) -> AgentState:
    state = AgentState(
        agent_id=agent_id,
        name=agent_id,
        role="tester",
        model="mock-model",
        status=AgentStatus.IDLE,
        workspace=".",
    )
    await store.save_agent(state)
    return state


async def _make_store(hive_dir: Path) -> HiveStore:
    store = HiveStore(hive_dir / "hive.db")
    await store.initialize()
    return store


def _make_daemon(hive_dir: Path) -> Any:
    from hive.daemon.loop import HiveDaemon

    return HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")


class TestCancelWaitingHitl:
    @pytest.mark.asyncio
    async def test_cancel_leaves_waiting_hitl_untouched(self, hive_dir: Path) -> None:
        """Row 5: CancelledError reaching run_guarded must not touch a
        HITL-parked (WAITING) agent — approvals stay live."""
        store = await _make_store(hive_dir)
        agent = await _seed_agent(store, "iso-cancel-wait")
        await store.save_goal("goal-cancel-wait", agent.agent_id, "gated work")
        await store.update_agent_status(agent.agent_id, AgentStatus.WAITING)
        await store.create_approval(
            "ap-cancel-wait",
            agent.agent_id,
            "shell_exec",
            "{}",
            "h1",
            goal_id="goal-cancel-wait",
        )

        daemon = _make_daemon(hive_dir)
        entered = asyncio.Event()

        async def _hanging_cycle(_agent: AgentState) -> str:
            entered.set()
            await asyncio.Event().wait()
            return "completed"

        daemon._run_agent_cycle = _hanging_cycle  # type: ignore[method-assign]

        sem = asyncio.Semaphore(8)
        task = asyncio.create_task(
            daemon._cycle_runner.run_guarded(agent, cycle_timeout=0, sem=sem)
        )
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        updated = await store.get_agent(agent.agent_id)
        assert updated is not None
        assert updated.status == AgentStatus.WAITING
        assert len(await store.get_pending_approvals(agent.agent_id)) == 1
        active = await store.get_active_goal(agent.agent_id)
        assert active is not None
        assert active["goal_id"] == "goal-cancel-wait"


class TestExceptionIsolation:
    @pytest.mark.asyncio
    async def test_exception_marks_error_with_message(self, hive_dir: Path) -> None:
        """Row 6: a generic cycle exception parks the agent in ERROR and
        persists the exception message on the agent row."""
        store = await _make_store(hive_dir)
        agent = await _seed_agent(store, "iso-boom")

        daemon = _make_daemon(hive_dir)

        async def _boom(_agent: AgentState) -> str:
            raise RuntimeError("pursuit blew up")

        daemon._run_agent_cycle = _boom  # type: ignore[method-assign]

        sem = asyncio.Semaphore(8)
        result = await daemon._cycle_runner.run_guarded(agent, cycle_timeout=0, sem=sem)

        assert result is None
        updated = await store.get_agent(agent.agent_id)
        assert updated is not None
        assert updated.status == AgentStatus.ERROR
        assert updated.error is not None
        assert "pursuit blew up" in updated.error

    @pytest.mark.asyncio
    async def test_error_persist_failure_logged_not_raised(
        self,
        hive_dir: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Row 7: if marking ERROR itself fails, run_guarded logs and still
        returns None — the failure handler must never crash the loop."""
        store = await _make_store(hive_dir)
        agent = await _seed_agent(store, "iso-persist-fail")

        daemon = _make_daemon(hive_dir)

        async def _boom(_agent: AgentState) -> str:
            raise RuntimeError("pursuit blew up")

        async def _failing_update(*a: Any, **k: Any) -> None:
            raise OSError("disk full")

        daemon._run_agent_cycle = _boom  # type: ignore[method-assign]
        monkeypatch.setattr(HiveStore, "update_agent_status", _failing_update)

        caplog.set_level(logging.ERROR, logger="hive.daemon.agent_cycle_runner")
        sem = asyncio.Semaphore(8)
        result = await daemon._cycle_runner.run_guarded(agent, cycle_timeout=0, sem=sem)

        assert result is None
        assert "could not mark agent" in caplog.text


class TestGatherCancelIsolation:
    @pytest.mark.asyncio
    async def test_gather_cancel_handles_each_sibling_per_agent(self, hive_dir: Path) -> None:
        """Row 8: mirrors heartbeat stop-cancel — one cancel hits every
        in-flight run_guarded child, and each agent's status is resolved
        independently: the WORKING sibling frees to IDLE while the
        HITL-parked sibling stays WAITING."""
        store = await _make_store(hive_dir)
        working = await _seed_agent(store, "iso-g-work")
        waiting = await _seed_agent(store, "iso-g-wait")
        await store.save_goal("goal-g-wait", waiting.agent_id, "gated work")
        await store.update_agent_status(working.agent_id, AgentStatus.WORKING)
        await store.update_agent_status(waiting.agent_id, AgentStatus.WAITING)
        await store.create_approval(
            "ap-g-wait",
            waiting.agent_id,
            "shell_exec",
            "{}",
            "h1",
            goal_id="goal-g-wait",
        )

        daemon = _make_daemon(hive_dir)
        entered = {a.agent_id: asyncio.Event() for a in (working, waiting)}

        async def _hanging_cycle(agent: AgentState) -> str:
            entered[agent.agent_id].set()
            await asyncio.Event().wait()
            return "completed"

        daemon._run_agent_cycle = _hanging_cycle  # type: ignore[method-assign]

        # asyncio.gather cancel() simply cancels each child task, and the
        # gather future resolves on the FIRST cancelled child -- so cancel
        # both children directly and reap each one before asserting.
        sem = asyncio.Semaphore(8)
        tasks = [
            asyncio.create_task(daemon._cycle_runner.run_guarded(a, 0, sem))
            for a in (working, waiting)
        ]
        for ev in entered.values():
            await asyncio.wait_for(ev.wait(), timeout=5)
        for t in tasks:
            t.cancel()
        for t in tasks:
            with pytest.raises(asyncio.CancelledError):
                await t

        freed = await store.get_agent(working.agent_id)
        assert freed is not None
        assert freed.status == AgentStatus.IDLE

        parked = await store.get_agent(waiting.agent_id)
        assert parked is not None
        assert parked.status == AgentStatus.WAITING
        assert len(await store.get_pending_approvals(waiting.agent_id)) == 1


class TestGuardVeto:
    @pytest.mark.asyncio
    async def test_pause_veto_no_status_change_no_spurious_hooks(self, hive_dir: Path) -> None:
        """Row 9 (first-phase veto): a paused daemon returns "guarded" before
        any phase runs — no status write, no phase_enter, no phase_exit."""
        store = await _make_store(hive_dir)
        agent = await _seed_agent(store, "iso-veto-first")

        daemon = _make_daemon(hive_dir)
        daemon.pause()

        phase_log: list[str] = []

        async def on_phase_enter(**kwargs: object) -> None:
            phase = kwargs.get("phase")
            if isinstance(phase, CyclePhase):
                phase_log.append(f"enter:{phase.value}")

        async def on_phase_exit(**kwargs: object) -> None:
            phase = kwargs.get("phase")
            if isinstance(phase, CyclePhase):
                phase_log.append(f"exit:{phase.value}")

        daemon.hooks.on("phase_enter", on_phase_enter)
        daemon.hooks.on("phase_exit", on_phase_exit)

        with patch(
            "hive.daemon.loop.create_runtime_provider",
            side_effect=_mock_provider,
        ):
            result = await daemon._run_agent_cycle(agent)

        assert result == "guarded"
        assert phase_log == []
        updated = await store.get_agent(agent.agent_id)
        assert updated is not None
        assert updated.status == AgentStatus.IDLE

    @pytest.mark.asyncio
    async def test_mid_cycle_veto_skips_phase_without_status_change(self, hive_dir: Path) -> None:
        """Row 9 (mid-cycle veto): a guard vetoing GOAL_PURSUIT returns
        "guarded" with every entered phase still enter/exit paired, no
        pursuit enter/exit, and WORKING never written. Cleanup still runs:
        run_inner treats a pursuit veto as a skippable phase, not an abort."""
        store = await _make_store(hive_dir)
        agent = await _seed_agent(store, "iso-veto-mid")
        await store.save_goal("goal-veto-mid", agent.agent_id, "vetoed work")

        daemon = _make_daemon(hive_dir)
        daemon.hooks.register_guard(CyclePhase.GOAL_PURSUIT, _VetoGuard())

        phase_log: list[str] = []

        async def on_phase_enter(**kwargs: object) -> None:
            phase = kwargs.get("phase")
            if isinstance(phase, CyclePhase):
                phase_log.append(f"enter:{phase.value}")

        async def on_phase_exit(**kwargs: object) -> None:
            phase = kwargs.get("phase")
            if isinstance(phase, CyclePhase):
                phase_log.append(f"exit:{phase.value}")

        daemon.hooks.on("phase_enter", on_phase_enter)
        daemon.hooks.on("phase_exit", on_phase_exit)

        with patch(
            "hive.daemon.loop.create_runtime_provider",
            side_effect=_mock_provider,
        ):
            result = await daemon._run_agent_cycle(agent)

        assert result == "guarded"
        # The vetoed phase emits neither enter nor exit.
        assert "enter:goal_pursuit" not in phase_log
        assert "exit:goal_pursuit" not in phase_log
        # Every phase that ran (before/after the veto) stays enter/exit paired.
        for ran in (
            "approval_gate",
            "suffering_escalation",
            "context_assembly",
            "cleanup",
        ):
            assert phase_log.count(f"enter:{ran}") == 1
            assert phase_log.count(f"exit:{ran}") == 1

        updated = await store.get_agent(agent.agent_id)
        assert updated is not None
        assert updated.status == AgentStatus.IDLE
        active = await store.get_active_goal(agent.agent_id)
        assert active is not None
        assert active["goal_id"] == "goal-veto-mid"
