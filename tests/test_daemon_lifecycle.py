"""Daemon lifecycle robustness — shutdown always runs, cycle errors stay isolated."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest

from hive.agents.state import AgentState, AgentStatus
from hive.checkpoint import CheckpointManager
from hive.config import HiveConfig, set_config
from hive.daemon.loop import HiveDaemon
from hive.memory.store import HiveStore


@pytest.fixture
def hive_dir(tmp_path: Path) -> Path:
    hive = tmp_path / ".hive"
    hive.mkdir()
    (hive / "sessions").mkdir()
    (hive / "workspaces").mkdir()
    (hive / "comms").mkdir()
    (hive / "agent_memory").mkdir()

    cfg = HiveConfig()
    cfg.economy.enabled = False
    set_config(cfg)
    cfg.save(hive)

    return hive


async def _seed_agent(store: HiveStore, name: str) -> AgentState:
    state = AgentState(
        agent_id=f"{name}-test0001",
        name=name,
        role="test agent",
        model="mock-model",
        status=AgentStatus.IDLE,
        workspace=".",
    )
    await store.save_agent(state)
    return state


class TestShutdownAlwaysRuns:
    @pytest.mark.asyncio
    async def test_shutdown_on_cancellation(self, hive_dir: Path) -> None:
        """Cancelling the daemon task still writes shutdown checkpoints."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        agent = await _seed_agent(store, "sleeper")

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")
        entered_run = asyncio.Event()

        async def _hang(max_cycles: int | None = None) -> None:
            entered_run.set()
            await asyncio.Event().wait()

        daemon._run = _hang  # type: ignore[assignment]

        task = asyncio.create_task(daemon.start())
        await asyncio.wait_for(entered_run.wait(), timeout=10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        cps = CheckpointManager(hive_dir).list_checkpoints(agent.agent_id)
        assert cps and cps[0].label == "daemon_shutdown"
        # Alarm task was torn down, not orphaned.
        assert daemon._alarm_task.done()

    @pytest.mark.asyncio
    async def test_shutdown_on_run_exception(self, hive_dir: Path) -> None:
        """An exception escaping _run still triggers _shutdown."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        agent = await _seed_agent(store, "crasher")

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")

        async def _boom(max_cycles: int | None = None) -> None:
            raise RuntimeError("heartbeat blew up")

        daemon._run = _boom  # type: ignore[assignment]

        with pytest.raises(RuntimeError, match="heartbeat blew up"):
            await daemon.start()

        cps = CheckpointManager(hive_dir).list_checkpoints(agent.agent_id)
        assert cps and cps[0].label == "daemon_shutdown"
        assert daemon._alarm_task.done()


class TestHeartbeatInterruptible:
    @pytest.mark.asyncio
    async def test_stop_breaks_heartbeat_sleep(self, hive_dir: Path) -> None:
        """stop() must wake the heartbeat sleep immediately, not after a full beat."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        # A 100s heartbeat: if the sleep weren't interruptible, this test would
        # hang well past its wait_for timeout.
        daemon = HiveDaemon(hive_dir, heartbeat=100, logs_dir=hive_dir.parent / "logs")

        task = asyncio.create_task(daemon.start())
        # Wait until the daemon is in the loop (stop event created).
        for _ in range(200):
            if daemon._stop_event is not None:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)  # let it reach the heartbeat sleep

        daemon.stop()
        await asyncio.wait_for(task, timeout=5)
        assert not daemon._running

    @pytest.mark.asyncio
    async def test_stop_cancels_in_flight_cycles(self, hive_dir: Path) -> None:
        """stop() must cancel gather of cycles (not only wake sleep) so exit is not
        blocked by a stuck pursuit when cycle_timeout=0, and shutdown still
        checkpoints."""
        from hive.config import get_config

        cfg = get_config()
        cfg.daemon.cycle_timeout = 0
        set_config(cfg)
        cfg.save(hive_dir)

        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        agent = await _seed_agent(store, "stuck")

        daemon = HiveDaemon(hive_dir, heartbeat=100, logs_dir=hive_dir.parent / "logs")
        entered_cycle = asyncio.Event()

        async def hang_cycle(agent_state: AgentState) -> str:
            entered_cycle.set()
            await asyncio.Event().wait()  # block forever until cancelled
            return "idle"

        daemon._run_agent_cycle = hang_cycle  # type: ignore[assignment]

        task = asyncio.create_task(daemon.start())
        await asyncio.wait_for(entered_cycle.wait(), timeout=10)

        daemon.stop()
        await asyncio.wait_for(task, timeout=5)
        assert not daemon._running

        cps = CheckpointManager(hive_dir).list_checkpoints(agent.agent_id)
        assert cps and cps[0].label == "daemon_shutdown"


class TestShutdownCheckpointIsolation:
    @pytest.mark.asyncio
    async def test_one_agent_checkpoint_failure_does_not_skip_siblings(
        self, hive_dir: Path
    ) -> None:
        """A failing checkpoint for one agent must not prevent sibling checkpoints."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        bad = await _seed_agent(store, "bad")
        good = await _seed_agent(store, "good")

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")
        daemon._store = store
        daemon._running = False

        real_save = daemon._checkpoint.save

        def flaky_save(agent_id: str, *args: object, **kwargs: object) -> str:
            if agent_id == bad.agent_id:
                raise RuntimeError("disk full")
            return real_save(agent_id, *args, **kwargs)  # type: ignore[arg-type]

        daemon._checkpoint.save = flaky_save  # type: ignore[assignment]

        await daemon._shutdown()

        cps_good = CheckpointManager(hive_dir).list_checkpoints(good.agent_id)
        cps_bad = CheckpointManager(hive_dir).list_checkpoints(bad.agent_id)
        assert cps_good and cps_good[0].label == "daemon_shutdown"
        assert not cps_bad


class TestHeartbeatPostCycleResilience:
    @pytest.mark.asyncio
    async def test_heartbeat_survives_post_cycle_failures(self, hive_dir: Path) -> None:
        """auto_kill / payday / swarm failures must not abort the heartbeat or stop()."""
        cfg = HiveConfig()
        cfg.economy.enabled = True
        set_config(cfg)
        cfg.save(hive_dir)

        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await _seed_agent(store, "worker")

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")
        assert daemon._economy_enabled is True

        cycles_seen: list[int] = []

        async def boom_auto_kill() -> list[str]:
            raise RuntimeError("auto_kill_expired failed")

        def boom_payday(agents: list[AgentState]) -> None:
            raise RuntimeError("process_payday failed")

        async def boom_life_events(agents: list[AgentState]) -> None:
            return None

        async def boom_swarm(agent_ids: list[str]) -> object:
            raise RuntimeError("swarm run_cycle failed")

        async def fake_cycle(agent: AgentState) -> str:
            cycles_seen.append(daemon._cycle_count)
            return "idle"

        daemon._run_agent_cycle = fake_cycle  # type: ignore[assignment]
        daemon._sub_agents.auto_kill_expired = boom_auto_kill  # type: ignore[assignment]
        daemon._economy_hooks.process_payday = boom_payday  # type: ignore[assignment]
        daemon._economy_hooks.process_life_events = boom_life_events  # type: ignore[assignment]
        daemon._swarm.run_cycle = boom_swarm  # type: ignore[assignment]

        # First heartbeat becomes cycle 5 so the swarm path runs every cycle here.
        daemon._cycle_count = 4
        await daemon.start(max_cycles=2)
        assert cycles_seen == [5, 6]

        # stop() must still interrupt a sleeping heartbeat after the same failures.
        daemon2 = HiveDaemon(hive_dir, heartbeat=100, logs_dir=hive_dir.parent / "logs2")

        async def idle_cycle(agent: AgentState) -> str:
            return "idle"

        daemon2._run_agent_cycle = idle_cycle  # type: ignore[assignment]
        daemon2._sub_agents.auto_kill_expired = boom_auto_kill  # type: ignore[assignment]
        daemon2._economy_hooks.process_payday = boom_payday  # type: ignore[assignment]
        daemon2._economy_hooks.process_life_events = boom_life_events  # type: ignore[assignment]
        daemon2._swarm.run_cycle = boom_swarm  # type: ignore[assignment]
        daemon2._cycle_count = 4

        task = asyncio.create_task(daemon2.start())
        for _ in range(200):
            if daemon2._cycle_count >= 5:
                break
            await asyncio.sleep(0.01)
        assert daemon2._cycle_count >= 5
        daemon2.stop()
        await asyncio.wait_for(task, timeout=5)
        assert not daemon2._running


class TestCycleErrorIsolation:
    @pytest.mark.asyncio
    async def test_store_failure_in_error_handler_spares_siblings(self, hive_dir: Path) -> None:
        """A store that fails while recording an agent's error must not kill the
        heartbeat for sibling agents (the gather must never see an exception)."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        bad = await _seed_agent(store, "failing")
        good = await _seed_agent(store, "healthy")

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")

        async def fake_cycle(agent: AgentState) -> str:
            if agent.agent_id == bad.agent_id:
                raise RuntimeError("cycle blew up")
            return "completed"

        daemon._run_agent_cycle = fake_cycle  # type: ignore[assignment]

        async def failing_update(agent_id: str, status: AgentStatus, error: str = "") -> None:
            raise RuntimeError("db locked")

        daemon._store.update_agent_status = failing_update  # type: ignore[assignment]

        sem = asyncio.Semaphore(2)
        results = await asyncio.gather(
            daemon._run_agent_cycle_guarded(bad, 0, sem),
            daemon._run_agent_cycle_guarded(good, 0, sem),
        )
        assert results == [None, "completed"]

    @pytest.mark.asyncio
    async def test_store_failure_after_timeout_spares_siblings(self, hive_dir: Path) -> None:
        """Same isolation guarantee on the timeout path."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        slow = await _seed_agent(store, "slow")
        good = await _seed_agent(store, "quick")

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")

        async def fake_cycle(agent: AgentState) -> str:
            if agent.agent_id == slow.agent_id:
                await asyncio.sleep(30)
            return "completed"

        daemon._run_agent_cycle = fake_cycle  # type: ignore[assignment]

        async def failing_get(agent_id: str) -> None:
            raise RuntimeError("db locked")

        daemon._store.get_active_goal = failing_get  # type: ignore[assignment]

        sem = asyncio.Semaphore(2)
        results = await asyncio.gather(
            daemon._run_agent_cycle_guarded(slow, 1, sem),
            daemon._run_agent_cycle_guarded(good, 1, sem),
        )
        assert results == [None, "completed"]


class _QuickSource:
    """Wake source that fires once per wait, quickly, for wake-reason tests."""

    async def wait(self) -> str:
        await asyncio.sleep(0.02)
        return "test_event"


class TestHeartbeatSleepWake:
    """Sleep/wake path: wake reasons reported on both branches, tasks never leak."""

    @pytest.mark.asyncio
    async def test_sleep_or_wake_reports_stop(self, hive_dir: Path) -> None:
        """stop() winning the race returns the "stop" wake reason."""
        daemon = HiveDaemon(hive_dir, heartbeat=100, logs_dir=hive_dir.parent / "logs")
        daemon._stop_event = asyncio.Event()
        daemon._stop_event.set()

        reason = await daemon._heartbeat_loop._sleep_or_wake()
        assert reason == "stop"

    @pytest.mark.asyncio
    async def test_sleep_or_wake_reports_wake_source(self, hive_dir: Path) -> None:
        """A firing wake source beats the pending stop event and is reported."""
        daemon = HiveDaemon(hive_dir, heartbeat=100, logs_dir=hive_dir.parent / "logs")
        daemon._stop_event = asyncio.Event()  # never set
        daemon.add_wake_source(_QuickSource())

        reason = await daemon._heartbeat_loop._sleep_or_wake()
        assert reason == "test_event"

    @pytest.mark.asyncio
    async def test_sleep_or_wake_timeout_when_nothing_fires(self, hive_dir: Path) -> None:
        """With no stop and no wake, the race ends as a plain timeout beat."""
        daemon = HiveDaemon(hive_dir, heartbeat=100, logs_dir=hive_dir.parent / "logs")
        daemon._heartbeat = 0.05
        daemon._stop_event = asyncio.Event()  # never set

        reason = await daemon._heartbeat_loop._sleep_or_wake()
        assert reason == "timeout"

    @pytest.mark.asyncio
    async def test_sleep_or_wake_no_stop_event_branch(self, hive_dir: Path) -> None:
        """Without a stop event, the composite result is returned directly."""
        daemon = HiveDaemon(hive_dir, heartbeat=100, logs_dir=hive_dir.parent / "logs")
        daemon.add_wake_source(_QuickSource())
        assert daemon._stop_event is None

        reason = await daemon._heartbeat_loop._sleep_or_wake()
        assert reason == "test_event"

    @pytest.mark.asyncio
    async def test_sleep_or_wake_races_leave_no_pending_tasks(self, hive_dir: Path) -> None:
        """Repeated stop/wake/timeout races must always reap both race tasks."""
        daemon = HiveDaemon(hive_dir, heartbeat=100, logs_dir=hive_dir.parent / "logs")
        daemon._heartbeat = 0.05
        loop = daemon._heartbeat_loop

        def _pending() -> set[asyncio.Task[object]]:
            current = asyncio.current_task()
            return {t for t in asyncio.all_tasks() if t is not current and not t.done()}

        baseline = _pending()
        for i in range(30):
            daemon._stop_event = asyncio.Event()
            if i % 3 == 0:
                daemon._stop_event.set()  # stop already fired before the race
            elif i % 3 == 1:
                # stop lands mid-race, ahead of the heartbeat timeout
                asyncio.get_running_loop().call_later(0.01, daemon._stop_event.set)
            # i % 3 == 2: nothing fires -- heartbeat timeout wins
            reason = await loop._sleep_or_wake()
            assert reason in {"stop", "timeout"}

        await asyncio.sleep(0.1)  # let any reaped tasks finish unwinding
        assert _pending() == baseline

    @pytest.mark.asyncio
    async def test_wake_reason_logged_with_stop_event(
        self, hive_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """stop_event branch: an external wake is logged with its reason."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()

        daemon = HiveDaemon(hive_dir, heartbeat=100, logs_dir=hive_dir.parent / "logs")
        daemon.add_wake_source(_QuickSource())

        with caplog.at_level(logging.INFO, logger="hive.daemon.heartbeat"):
            await daemon.start(max_cycles=2)

        assert "Daemon woken by: test_event" in caplog.text

    @pytest.mark.asyncio
    async def test_wake_reason_logged_without_stop_event(
        self, hive_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """No-stop_event branch: the wake reason is logged there too."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()

        daemon = HiveDaemon(hive_dir, heartbeat=100, logs_dir=hive_dir.parent / "logs")
        daemon._store = store  # run() without start() needs an initialized store
        daemon._running = True
        daemon.add_wake_source(_QuickSource())
        # start() normally does this; run() needs a run dir for cycle logs.
        daemon._log.start_run(heartbeat=daemon._heartbeat, profiles=[], agents=[], tools=[])

        with caplog.at_level(logging.INFO, logger="hive.daemon.heartbeat"):
            await daemon._heartbeat_loop.run(max_cycles=2)

        assert "Daemon woken by: test_event" in caplog.text
