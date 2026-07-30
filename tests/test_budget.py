"""Tests for BudgetTracker — daemon-level cost kill switch."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hive.agents.profile import AgentProfile
from hive.agents.state import AgentState, AgentStatus
from hive.config import HiveConfig, set_config
from hive.daemon.budget import BudgetSummary, BudgetTracker
from hive.daemon.loop import HiveDaemon
from hive.memory.store import HiveStore


class TestBudgetTracker:
    @pytest.mark.asyncio
    async def test_record_accumulates(self):
        tracker = BudgetTracker(budget_usd=10.0, budget_tokens=1000)
        await tracker.record(cost_usd=1.5, tokens=100)
        await tracker.record(cost_usd=2.0, tokens=200)
        assert tracker.spent_usd == 3.5
        assert tracker.spent_tokens == 300

    @pytest.mark.asyncio
    async def test_is_exceeded_usd(self):
        tracker = BudgetTracker(budget_usd=5.0)
        assert tracker.is_exceeded() is False
        await tracker.record(cost_usd=5.0)
        assert tracker.is_exceeded() is True

    @pytest.mark.asyncio
    async def test_is_exceeded_tokens(self):
        tracker = BudgetTracker(budget_tokens=100)
        assert tracker.is_exceeded() is False
        await tracker.record(tokens=100)
        assert tracker.is_exceeded() is True

    @pytest.mark.asyncio
    async def test_unlimited_when_zero(self):
        tracker = BudgetTracker(budget_usd=0.0, budget_tokens=0)
        await tracker.record(cost_usd=999999, tokens=999999)
        assert tracker.is_exceeded() is False

    @pytest.mark.asyncio
    async def test_remaining(self):
        tracker = BudgetTracker(budget_usd=10.0, budget_tokens=1000)
        await tracker.record(cost_usd=3.0, tokens=400)
        usd, tokens = tracker.remaining()
        assert usd == 7.0
        assert tokens == 600

    @pytest.mark.asyncio
    async def test_remaining_unlimited(self):
        tracker = BudgetTracker()
        usd, tokens = tracker.remaining()
        assert usd == float("inf")

    @pytest.mark.asyncio
    async def test_record_rejects_negative_values(self):
        tracker = BudgetTracker(budget_usd=10.0, budget_tokens=1000)
        await tracker.record(cost_usd=-1.0, tokens=-50)
        assert tracker.spent_usd == 0.0
        assert tracker.spent_tokens == 0

    @pytest.mark.asyncio
    async def test_callback_fires_once(self):
        calls = []

        async def on_exceeded(summary: BudgetSummary):
            calls.append(summary)

        tracker = BudgetTracker(budget_usd=2.0, on_exceeded=on_exceeded)
        await tracker.record(cost_usd=2.0)
        assert len(calls) == 1
        assert calls[0].exceeded is True
        # Second record should NOT fire again
        await tracker.record(cost_usd=1.0)
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_callback_sync(self):
        calls = []

        def on_exceeded(summary: BudgetSummary):
            calls.append(summary)

        tracker = BudgetTracker(budget_usd=1.0, on_exceeded=on_exceeded)
        await tracker.record(cost_usd=1.5)
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_callback_exception_does_not_propagate(self):
        def bad_callback(summary):
            raise RuntimeError("oops")

        tracker = BudgetTracker(budget_usd=1.0, on_exceeded=bad_callback)
        # Should not raise
        await tracker.record(cost_usd=2.0)
        assert tracker.is_exceeded() is True

    def test_summary(self):
        tracker = BudgetTracker(budget_usd=10.0, budget_tokens=500)
        s = tracker.summary()
        assert isinstance(s, BudgetSummary)
        assert s.budget_usd == 10.0
        assert s.spent_usd == 0.0
        assert s.remaining_usd == 10.0
        assert s.exceeded is False

    def test_properties(self):
        tracker = BudgetTracker(budget_usd=5.0, budget_tokens=100)
        assert tracker.budget_usd == 5.0
        assert tracker.budget_tokens == 100
        assert tracker.spent_usd == 0.0
        assert tracker.spent_tokens == 0


class TestBudgetReservation:
    @pytest.mark.asyncio
    async def test_reserve_blocks_second_concurrent_holder(self):
        tracker = BudgetTracker(budget_usd=0.10, mode="reserve")
        first = await tracker.reserve(0.06, 5)
        second = await tracker.reserve(0.06, 5)
        assert first is not None
        assert second is None
        assert tracker.reserved_usd == 0.06

    @pytest.mark.asyncio
    async def test_commit_releases_reservation_and_records_actual(self):
        tracker = BudgetTracker(budget_usd=1.0, mode="reserve")
        reservation = await tracker.reserve(0.10, 50)
        assert reservation is not None
        await tracker.commit(reservation, 0.08, 40)
        assert tracker.spent_usd == 0.08
        assert tracker.spent_tokens == 40
        assert tracker.reserved_usd == 0.0

    @pytest.mark.asyncio
    async def test_release_returns_capacity(self):
        tracker = BudgetTracker(budget_usd=0.10, mode="reserve")
        reservation = await tracker.reserve(0.06, 5)
        assert reservation is not None
        await tracker.release(reservation)
        again = await tracker.reserve(0.06, 5)
        assert again is not None

    @pytest.mark.asyncio
    async def test_record_only_skips_reservation_hold(self):
        tracker = BudgetTracker(budget_usd=0.10, mode="record_only")
        r1 = await tracker.reserve(0.06, 5)
        r2 = await tracker.reserve(0.06, 5)
        assert r1 is not None and r1.noop
        assert r2 is not None and r2.noop
        assert tracker.reserved_usd == 0.0

    @pytest.mark.asyncio
    async def test_is_at_capacity_when_fully_reserved(self):
        tracker = BudgetTracker(budget_usd=0.10, mode="reserve")
        assert tracker.is_at_capacity() is False
        reservation = await tracker.reserve(0.10, 0)
        assert reservation is not None
        assert tracker.is_at_capacity() is True

    @pytest.mark.asyncio
    async def test_persist_round_trip(self, tmp_path: Path):
        ledger = tmp_path / "budget.json"
        tracker = BudgetTracker(budget_usd=5.0)
        await tracker.record(cost_usd=1.25, tokens=10)
        tracker.save_to(ledger)

        reloaded = BudgetTracker(budget_usd=5.0)
        reloaded.load_from(ledger)
        assert reloaded.spent_usd == 1.25
        assert reloaded.spent_tokens == 10

    @pytest.mark.asyncio
    async def test_reset_clears_spend(self):
        tracker = BudgetTracker(budget_usd=1.0)
        await tracker.record(cost_usd=1.0)
        assert tracker.is_exceeded()
        await tracker.reset()
        assert tracker.spent_usd == 0.0
        assert tracker.is_exceeded() is False

    def test_summary_includes_unlimited_flag(self):
        tracker = BudgetTracker(budget_usd=0.0, budget_tokens=0)
        s = tracker.summary()
        assert s.unlimited is True
        assert s.mode == "reserve"

    @pytest.mark.asyncio
    async def test_commit_soft_caps_actual_above_budget(self):
        """Actual spend larger than remaining room is clamped to the hard ceiling."""
        tracker = BudgetTracker(budget_usd=0.10, budget_tokens=100, mode="reserve")
        reservation = await tracker.reserve(0.10, 50)
        assert reservation is not None
        await tracker.commit(reservation, actual_usd=0.25, actual_tokens=200)
        assert tracker.spent_usd == pytest.approx(0.10)
        assert tracker.spent_tokens == 100
        assert tracker.reserved_usd == 0.0
        assert tracker.is_exceeded() is True

    @pytest.mark.asyncio
    async def test_concurrent_record_respects_hard_ceiling(self):
        """Parallel commits cannot silently push spent past budget_usd."""
        tracker = BudgetTracker(budget_usd=0.10, mode="record_only")
        await asyncio.gather(
            tracker.record(0.08),
            tracker.record(0.08),
            tracker.record(0.08),
            tracker.record(0.08),
        )
        assert tracker.spent_usd == pytest.approx(0.10)
        assert tracker.is_exceeded() is True

    @pytest.mark.asyncio
    async def test_concurrent_commit_persist_preserves_total(self, tmp_path: Path):
        """Commit+persist under one lock must not drop spend via last-writer races."""
        ledger = tmp_path / "budget.json"
        tracker = BudgetTracker(budget_usd=10.0, mode="record_only")
        n = 20
        amount = 0.1

        async def _commit(i: int) -> None:
            await tracker.commit(None, amount, 1, persist_to=ledger)

        await asyncio.gather(*[_commit(i) for i in range(n)])
        expected = amount * n
        assert tracker.spent_usd == pytest.approx(expected)
        assert tracker.spent_tokens == n

        reloaded = BudgetTracker(budget_usd=10.0)
        reloaded.load_from(ledger)
        assert reloaded.spent_usd == pytest.approx(expected)
        assert reloaded.spent_tokens == n

    @pytest.mark.asyncio
    async def test_save_to_locked_sees_latest_spend(self, tmp_path: Path):
        """Locked persist re-reads spent fields so concurrent writers cannot clobber."""
        ledger = tmp_path / "budget.json"
        tracker = BudgetTracker(budget_usd=10.0, mode="record_only")

        async def _record_then_persist(cost: float) -> None:
            await tracker.record(cost_usd=cost, tokens=1)
            await tracker.save_to_locked(ledger)

        await asyncio.gather(*[_record_then_persist(0.25) for _ in range(8)])
        assert tracker.spent_usd == pytest.approx(2.0)

        reloaded = BudgetTracker(budget_usd=10.0)
        reloaded.load_from(ledger)
        assert reloaded.spent_usd == pytest.approx(2.0)
        assert reloaded.spent_tokens == 8

    @pytest.mark.asyncio
    async def test_commit_is_idempotent_per_reservation(self):
        """Second commit on the same reservation must not double-charge."""
        tracker = BudgetTracker(budget_usd=1.0, mode="reserve")
        reservation = await tracker.reserve(0.10, 50)
        assert reservation is not None
        await tracker.commit(reservation, 0.08, 40)
        await tracker.commit(reservation, 0.08, 40)
        assert tracker.spent_usd == pytest.approx(0.08)
        assert tracker.spent_tokens == 40
        assert tracker.reserved_usd == 0.0
        assert reservation.settled is True

    @pytest.mark.asyncio
    async def test_release_then_commit_is_noop(self):
        tracker = BudgetTracker(budget_usd=1.0, mode="reserve")
        reservation = await tracker.reserve(0.10, 50)
        assert reservation is not None
        await tracker.release(reservation)
        await tracker.commit(reservation, 0.08, 40)
        assert tracker.spent_usd == 0.0
        assert tracker.reserved_usd == 0.0

    @pytest.mark.asyncio
    async def test_cancel_during_exceeded_callback_no_double_charge(self):
        """CancelledError during on_exceeded must not re-commit the same reservation."""
        entered = asyncio.Event()

        async def slow_exceeded(_summary: BudgetSummary) -> None:
            entered.set()
            await asyncio.sleep(60)

        tracker = BudgetTracker(budget_usd=0.10, on_exceeded=slow_exceeded, mode="reserve")
        reservation = await tracker.reserve(0.10, 0)
        assert reservation is not None

        async def _commit() -> None:
            await tracker.commit(reservation, 0.10, 0)

        task = asyncio.create_task(_commit())
        await asyncio.wait_for(entered.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        # Simulate phase CancelledError handler re-committing the same reservation.
        await tracker.commit(reservation, 0.10, 0)
        assert tracker.spent_usd == pytest.approx(0.10)
        assert tracker.reserved_usd == 0.0


class TestDaemonBudgetIntegration:
    @pytest.fixture
    def hive_dir(self, tmp_path: Path) -> Path:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        (hive / "comms").mkdir()
        (hive / "agent_memory").mkdir()

        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.budget_usd = 1.0
        set_config(cfg)
        cfg.save(hive)
        return hive

    async def _seed_agent(self, store: HiveStore) -> AgentState:
        state = AgentState(
            agent_id="researcher-test0001",
            name="researcher",
            role="research assistant",
            model="mock-model",
            status=AgentStatus.IDLE,
            workspace=".",
        )
        await store.save_agent(state)
        return state

    @pytest.mark.asyncio
    async def test_exceeded_budget_returns_guarded(self, hive_dir: Path) -> None:
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        agent = await self._seed_agent(store)
        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")

        await daemon.budget.record(cost_usd=1.0)
        assert daemon.budget_exceeded is True

        result = await daemon._run_agent_cycle(agent)
        assert result == "guarded"

    @pytest.mark.asyncio
    async def test_at_capacity_returns_guarded(self, hive_dir: Path) -> None:
        """CostBudgetGuard must block cycles when capacity is held by reservation."""
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        agent = await self._seed_agent(store)
        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")

        reservation = await daemon.budget.reserve(1.0, 0)
        assert reservation is not None
        assert daemon.budget.is_exceeded() is False
        assert daemon.budget.is_at_capacity() is True

        result = await daemon._run_agent_cycle(agent)
        assert result == "guarded"

    @pytest.mark.asyncio
    async def test_on_exceeded_fires_once_via_daemon(self, hive_dir: Path) -> None:
        store = HiveStore(hive_dir / "hive.db")
        await store.initialize()
        await self._seed_agent(store)
        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")

        await daemon.budget.record(cost_usd=0.5)
        assert daemon.budget_exceeded is False
        await daemon.budget.record(cost_usd=0.6)
        assert daemon.budget_exceeded is True

    @pytest.mark.asyncio
    async def test_unlimited_budget_never_exceeds(self, hive_dir: Path) -> None:
        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.budget_usd = 0.0
        cfg.daemon.budget_tokens = 0
        set_config(cfg)
        cfg.save(hive_dir)

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=hive_dir.parent / "logs")
        await daemon.budget.record(cost_usd=999999.0, tokens=999999)
        assert daemon.budget.is_exceeded() is False
        assert daemon.budget_exceeded is False
        usd, tokens = daemon.budget.remaining()
        assert usd == float("inf")

    @pytest.mark.asyncio
    async def test_life_event_records_spend(self, tmp_path: Path, monkeypatch) -> None:
        """Life-event LLM calls increment BudgetTracker spend."""
        from typing import Any

        from hive.models.base import BaseProvider
        from hive.runtime.types import GenerateResult, Message
        from hive.world.events import Choice, LifeEvent

        cfg = HiveConfig()
        cfg.economy.enabled = True
        cfg.daemon.budget_usd = 10.0
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        cfg.save(hive)

        class _SpendProvider(BaseProvider):
            def __init__(self) -> None:
                super().__init__("mock")

            @property
            def available(self) -> bool:
                return True

            async def generate_with_metadata(self, *a: Any, **k: Any) -> GenerateResult:
                return GenerateResult(
                    message=Message.assistant("1"),
                    model="mock",
                    input_tokens=30,
                    output_tokens=20,
                    cost_usd=0.05,
                )

            async def generate_structured(self, *a: Any, **k: Any) -> Any:
                raise NotImplementedError

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        assert daemon._event_engine is not None
        await daemon._store.initialize()
        agent = AgentState(agent_id="a1", name="ada", role="t", model="m", status=AgentStatus.IDLE)
        await daemon._store.save_agent(agent)
        daemon._identity.load_or_create("a1", AgentProfile(name="ada", role="t"))

        event = LifeEvent(
            event_id="loss",
            name="Big Loss",
            description="You lost big.",
            category="financial",
            choices=[Choice(id="accept", description="Accept it")],
        )
        monkeypatch.setattr(daemon._event_engine, "roll_events", lambda aid, c: [event])
        monkeypatch.setattr("hive.daemon.loop.create_runtime_provider", lambda m: _SpendProvider())

        assert daemon.budget.spent_usd == 0.0
        assert daemon.budget.spent_tokens == 0
        await daemon._process_life_events([agent])
        assert daemon.budget.spent_usd == 0.05
        assert daemon.budget.spent_tokens == 50

    @pytest.mark.asyncio
    async def test_life_event_cancel_releases_reservation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CancelledError during life-event LLM must release the reservation."""
        from typing import Any

        from hive.models.base import BaseProvider
        from hive.runtime.types import GenerateResult
        from hive.world.events import Choice, LifeEvent

        cfg = HiveConfig()
        cfg.economy.enabled = True
        cfg.daemon.budget_usd = 10.0
        cfg.daemon.budget_mode = "reserve"
        cfg.daemon.budget_reserve_usd_generation = 0.10
        cfg.daemon.budget_reserve_tokens_generation = 50
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        cfg.save(hive)

        class _CancelProvider(BaseProvider):
            def __init__(self) -> None:
                super().__init__("mock")

            @property
            def available(self) -> bool:
                return True

            async def generate_with_metadata(self, *a: Any, **k: Any) -> GenerateResult:
                raise asyncio.CancelledError()

            async def generate_structured(self, *a: Any, **k: Any) -> Any:
                raise NotImplementedError

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        assert daemon._event_engine is not None
        await daemon._store.initialize()
        agent = AgentState(agent_id="a1", name="ada", role="t", model="m", status=AgentStatus.IDLE)
        await daemon._store.save_agent(agent)
        daemon._identity.load_or_create("a1", AgentProfile(name="ada", role="t"))

        event = LifeEvent(
            event_id="loss",
            name="Big Loss",
            description="You lost big.",
            category="financial",
            choices=[Choice(id="accept", description="Accept it")],
        )
        monkeypatch.setattr(daemon._event_engine, "roll_events", lambda aid, c: [event])
        monkeypatch.setattr("hive.daemon.loop.create_runtime_provider", lambda m: _CancelProvider())

        with pytest.raises(asyncio.CancelledError):
            await daemon._process_life_events([agent])
        assert daemon.budget.reserved_usd == 0.0
        assert daemon.budget.reserved_tokens == 0
        assert daemon.budget.spent_usd == 0.0

    @pytest.mark.asyncio
    async def test_life_events_skipped_while_daemon_paused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A paused daemon must not spend on life-event LLM calls; resume restores them."""
        from typing import Any

        from hive.models.base import BaseProvider
        from hive.runtime.types import GenerateResult, Message
        from hive.world.events import Choice, LifeEvent

        cfg = HiveConfig()
        cfg.economy.enabled = True
        cfg.daemon.budget_usd = 10.0
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        cfg.save(hive)

        class _CountingProvider(BaseProvider):
            calls = 0

            def __init__(self) -> None:
                super().__init__("mock")

            @property
            def available(self) -> bool:
                return True

            async def generate_with_metadata(self, *a: Any, **k: Any) -> GenerateResult:
                type(self).calls += 1
                return GenerateResult(
                    message=Message.assistant("1"),
                    model="mock",
                    input_tokens=30,
                    output_tokens=20,
                    cost_usd=0.05,
                )

            async def generate_structured(self, *a: Any, **k: Any) -> Any:
                raise NotImplementedError

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        assert daemon._event_engine is not None
        await daemon._store.initialize()
        agent = AgentState(agent_id="a1", name="ada", role="t", model="m", status=AgentStatus.IDLE)
        await daemon._store.save_agent(agent)
        daemon._identity.load_or_create("a1", AgentProfile(name="ada", role="t"))

        event = LifeEvent(
            event_id="loss",
            name="Big Loss",
            description="You lost big.",
            category="financial",
            choices=[Choice(id="accept", description="Accept it")],
        )
        monkeypatch.setattr(daemon._event_engine, "roll_events", lambda aid, c: [event])
        monkeypatch.setattr(
            "hive.daemon.loop.create_runtime_provider", lambda m: _CountingProvider()
        )

        daemon.pause()
        await daemon._process_life_events([agent])
        assert _CountingProvider.calls == 0
        assert daemon.budget.spent_usd == 0.0
        assert daemon.budget.reserved_usd == 0.0

        daemon.resume()
        await daemon._process_life_events([agent])
        assert _CountingProvider.calls == 1
        assert daemon.budget.spent_usd == 0.05

    @pytest.mark.asyncio
    async def test_payday_continues_while_daemon_paused(self, tmp_path: Path) -> None:
        """Payday is a deterministic world tick (no LLM) — pause must not freeze it."""
        cfg = HiveConfig()
        cfg.economy.enabled = True
        cfg.daemon.budget_usd = 10.0
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        cfg.save(hive)

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        await daemon._store.initialize()
        agent = AgentState(agent_id="a1", name="ada", role="t", model="m", status=AgentStatus.IDLE)
        await daemon._store.save_agent(agent)

        world = daemon._ctx.world
        assert world is not None
        job = next(j for j in world.available_jobs() if not j.required_skills)
        world.apply_job("a1", job.job_id)
        balance_before = world.get_finances("a1").balance

        daemon.pause()
        daemon._process_payday([agent])

        assert world.get_finances("a1").balance == balance_before + job.salary

    @pytest.mark.asyncio
    async def test_goal_generation_records_spend(self, tmp_path: Path, monkeypatch) -> None:
        """Existence-loop goal generation increments BudgetTracker spend."""
        from typing import Any

        from hive.models.base import BaseProvider
        from hive.runtime.types import GenerateResult, Message

        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.budget_usd = 10.0
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        (hive / "comms").mkdir()
        (hive / "agent_memory").mkdir()
        cfg.save(hive)

        class _GoalProvider(BaseProvider):
            def __init__(self) -> None:
                super().__init__("mock")

            @property
            def available(self) -> bool:
                return True

            async def generate_with_metadata(self, *a: Any, **k: Any) -> GenerateResult:
                return GenerateResult(
                    message=Message.assistant(
                        '{"goal": "Analyze quarterly metrics", "reasoning": "needed"}'
                    ),
                    model="mock",
                    input_tokens=40,
                    output_tokens=25,
                    cost_usd=0.08,
                )

            async def generate_structured(self, *a: Any, **k: Any) -> Any:
                raise NotImplementedError

        store = HiveStore(hive / "hive.db")
        await store.initialize()
        agent = AgentState(
            agent_id="researcher-test0001",
            name="researcher",
            role="research assistant",
            model="mock-model",
            status=AgentStatus.IDLE,
            workspace=".",
        )
        await store.save_agent(agent)

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        monkeypatch.setattr("hive.daemon.loop.create_runtime_provider", lambda m: _GoalProvider())

        assert daemon.budget.spent_usd == 0.0
        result = await daemon._run_agent_cycle(agent)
        assert result != "guarded"
        assert daemon.budget.spent_usd == 0.08
        assert daemon.budget.spent_tokens == 65

    @pytest.mark.asyncio
    async def test_custom_strategy_records_spend_without_goal(self, tmp_path: Path) -> None:
        """Custom GoalStrategy spend is metered even when no objective is returned."""
        from hive.agents.goal_strategy import GeneratedGoal, GoalContext

        class _SpendingNullStrategy:
            async def generate_goal(self, context: GoalContext) -> GeneratedGoal:
                return GeneratedGoal(objective=None, cost_usd=0.08, tokens=65)

        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.budget_usd = 0.05
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        (hive / "comms").mkdir()
        (hive / "agent_memory").mkdir()
        cfg.save(hive)

        store = HiveStore(hive / "hive.db")
        await store.initialize()
        agent = AgentState(
            agent_id="researcher-test0001",
            name="researcher",
            role="research assistant",
            model="mock-model",
            status=AgentStatus.IDLE,
            workspace=".",
        )
        await store.save_agent(agent)

        daemon = HiveDaemon(
            hive,
            heartbeat=0,
            logs_dir=tmp_path / "logs",
            goal_strategy=_SpendingNullStrategy(),
        )

        assert daemon.budget.spent_usd == 0.0
        result = await daemon._run_agent_cycle(agent)
        # Soft-cap: actual 0.08 clamped to budget_usd 0.05 (hard ceiling).
        assert daemon.budget.spent_usd == 0.05
        assert daemon.budget.spent_tokens == 65
        assert daemon.budget_exceeded is True
        assert result == "guarded"
        assert await store.get_active_goal(agent.agent_id) is None

    @pytest.mark.asyncio
    async def test_timeout_releases_generation_reservation(self, tmp_path: Path) -> None:
        """Cycle timeout mid-generation releases the reservation (no estimate book)."""
        from hive.agents.goal_strategy import GeneratedGoal, GoalContext

        class _SlowSpendStrategy:
            async def generate_goal(self, context: GoalContext) -> GeneratedGoal:
                await asyncio.sleep(5)
                return GeneratedGoal(objective=None, cost_usd=0.08, tokens=65)

        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.budget_usd = 10.0
        cfg.daemon.budget_reserve_usd_generation = 0.07
        cfg.daemon.budget_reserve_tokens_generation = 65
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        (hive / "comms").mkdir()
        (hive / "agent_memory").mkdir()
        cfg.save(hive)

        store = HiveStore(hive / "hive.db")
        await store.initialize()
        agent = AgentState(
            agent_id="researcher-test0001",
            name="researcher",
            role="research assistant",
            model="mock-model",
            status=AgentStatus.IDLE,
            workspace=".",
        )
        await store.save_agent(agent)

        daemon = HiveDaemon(
            hive,
            heartbeat=0,
            logs_dir=tmp_path / "logs",
            goal_strategy=_SlowSpendStrategy(),
        )

        sem = asyncio.Semaphore(1)
        result = await daemon._run_agent_cycle_guarded(agent, cycle_timeout=1, sem=sem)
        assert result is None
        # Cancel before GeneratedGoal exists: release estimate, do not book it.
        assert daemon.budget.spent_usd == 0.0
        assert daemon.budget.spent_tokens == 0
        assert daemon.budget.reserved_usd == 0.0
        assert daemon.budget.reserved_tokens == 0

    @pytest.mark.asyncio
    async def test_timeout_releases_pursuit_reservation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Cycle timeout mid-pursuit releases the reservation; agent not stuck WORKING."""
        from hive.models.base import BaseProvider
        from hive.runtime.types import GenerateResult, Message

        class _HangProvider(BaseProvider):
            def __init__(self) -> None:
                super().__init__("mock")

            @property
            def available(self) -> bool:
                return True

            async def generate_with_metadata(self, *a: object, **k: object) -> GenerateResult:
                return GenerateResult(message=Message.assistant("noop"), model="mock")

            async def generate_structured(self, *a: object, **k: object) -> object:
                raise NotImplementedError

        async def _hanging_pursue(self: object, *a: object, **k: object) -> object:
            await asyncio.sleep(5)
            raise AssertionError("pursue_goal should have been cancelled")

        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.budget_usd = 10.0
        cfg.daemon.budget_mode = "reserve"
        cfg.daemon.budget_reserve_usd_pursuit = 0.10
        cfg.daemon.budget_reserve_tokens_pursuit = 50
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        (hive / "comms").mkdir()
        (hive / "agent_memory").mkdir()
        cfg.save(hive)

        store = HiveStore(hive / "hive.db")
        await store.initialize()
        agent = AgentState(
            agent_id="researcher-test0001",
            name="researcher",
            role="research assistant",
            model="mock-model",
            status=AgentStatus.IDLE,
            workspace=".",
        )
        await store.save_agent(agent)
        await store.save_goal("g-pursue-timeout", agent.agent_id, "Hang mid pursuit")

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        monkeypatch.setattr("hive.daemon.loop.create_runtime_provider", lambda m: _HangProvider())
        monkeypatch.setattr(
            "hive.daemon.agent_cycle_phases.DaemonAgentAdapter.pursue_goal",
            _hanging_pursue,
        )

        sem = asyncio.Semaphore(1)
        result = await daemon._run_agent_cycle_guarded(agent, cycle_timeout=1, sem=sem)
        assert result is None
        assert daemon.budget.spent_usd == 0.0
        assert daemon.budget.spent_tokens == 0
        assert daemon.budget.reserved_usd == 0.0
        assert daemon.budget.reserved_tokens == 0
        updated = await store.get_agent(agent.agent_id)
        assert updated is not None
        assert updated.status == AgentStatus.IDLE

    @pytest.mark.asyncio
    async def test_pursuit_exception_releases_reservation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Exception during pursue_goal releases the held reservation."""
        from hive.models.base import BaseProvider
        from hive.runtime.types import GenerateResult, Message

        class _HangProvider(BaseProvider):
            def __init__(self) -> None:
                super().__init__("mock")

            @property
            def available(self) -> bool:
                return True

            async def generate_with_metadata(self, *a: object, **k: object) -> GenerateResult:
                return GenerateResult(message=Message.assistant("noop"), model="mock")

            async def generate_structured(self, *a: object, **k: object) -> object:
                raise NotImplementedError

        async def _boom_pursue(self: object, *a: object, **k: object) -> object:
            raise RuntimeError("pursuit blew up")

        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.budget_usd = 10.0
        cfg.daemon.budget_mode = "reserve"
        cfg.daemon.budget_reserve_usd_pursuit = 0.10
        cfg.daemon.budget_reserve_tokens_pursuit = 50
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        (hive / "comms").mkdir()
        (hive / "agent_memory").mkdir()
        cfg.save(hive)

        store = HiveStore(hive / "hive.db")
        await store.initialize()
        agent = AgentState(
            agent_id="researcher-test0001",
            name="researcher",
            role="research assistant",
            model="mock-model",
            status=AgentStatus.IDLE,
            workspace=".",
        )
        await store.save_agent(agent)
        await store.save_goal("g-pursue-boom", agent.agent_id, "Boom mid pursuit")

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        monkeypatch.setattr("hive.daemon.loop.create_runtime_provider", lambda m: _HangProvider())
        monkeypatch.setattr(
            "hive.daemon.agent_cycle_phases.DaemonAgentAdapter.pursue_goal",
            _boom_pursue,
        )

        sem = asyncio.Semaphore(1)
        result = await daemon._run_agent_cycle_guarded(agent, cycle_timeout=0, sem=sem)
        assert result is None
        assert daemon.budget.spent_usd == 0.0
        assert daemon.budget.reserved_usd == 0.0
        assert daemon.budget.reserved_tokens == 0
        updated = await store.get_agent(agent.agent_id)
        assert updated is not None
        assert updated.status == AgentStatus.ERROR

    @pytest.mark.asyncio
    async def test_pursuit_cancel_books_partial_spend_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CancelledError mid-pursuit commits actual spend, not the full reserve."""
        from hive.models.base import BaseProvider
        from hive.runtime import DaemonAgentAdapter
        from hive.runtime.types import GenerateResult, Message

        class _HangProvider(BaseProvider):
            def __init__(self) -> None:
                super().__init__("mock")

            @property
            def available(self) -> bool:
                return True

            async def generate_with_metadata(self, *a: object, **k: object) -> GenerateResult:
                return GenerateResult(message=Message.assistant("noop"), model="mock")

            async def generate_structured(self, *a: object, **k: object) -> object:
                raise NotImplementedError

        entered = asyncio.Event()

        async def _partial_then_hang(self: DaemonAgentAdapter, *a: object, **k: object) -> object:
            self._agent._total_cost = 0.03
            self._agent._total_tokens = 20
            entered.set()
            await asyncio.Event().wait()
            raise AssertionError("should have been cancelled")

        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.budget_usd = 10.0
        cfg.daemon.budget_mode = "reserve"
        cfg.daemon.budget_reserve_usd_pursuit = 0.10
        cfg.daemon.budget_reserve_tokens_pursuit = 50
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        (hive / "comms").mkdir()
        (hive / "agent_memory").mkdir()
        cfg.save(hive)

        store = HiveStore(hive / "hive.db")
        await store.initialize()
        agent = AgentState(
            agent_id="researcher-test0001",
            name="researcher",
            role="research assistant",
            model="mock-model",
            status=AgentStatus.IDLE,
            workspace=".",
        )
        await store.save_agent(agent)
        await store.save_goal("g-pursue-partial", agent.agent_id, "Partial spend then cancel")

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        monkeypatch.setattr("hive.daemon.loop.create_runtime_provider", lambda m: _HangProvider())
        monkeypatch.setattr(
            "hive.daemon.agent_cycle_phases.DaemonAgentAdapter.pursue_goal",
            _partial_then_hang,
        )

        task = asyncio.create_task(daemon._run_agent_cycle(agent))
        await asyncio.wait_for(entered.wait(), timeout=5)
        # Reservation must be held while pursuit is in flight.
        assert daemon.budget.reserved_usd == pytest.approx(0.10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert daemon.budget.spent_usd == pytest.approx(0.03)
        assert daemon.budget.spent_tokens == 20
        assert daemon.budget.reserved_usd == 0.0
        assert daemon.budget.reserved_tokens == 0

    @pytest.mark.asyncio
    async def test_pursuit_cancel_resets_working_and_releases_budget(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Real CancelledError in pursuit clears WORKING and settles the reservation."""
        from hive.models.base import BaseProvider
        from hive.runtime import DaemonAgentAdapter
        from hive.runtime.types import GenerateResult, Message

        class _HangProvider(BaseProvider):
            def __init__(self) -> None:
                super().__init__("mock")

            @property
            def available(self) -> bool:
                return True

            async def generate_with_metadata(self, *a: object, **k: object) -> GenerateResult:
                return GenerateResult(message=Message.assistant("noop"), model="mock")

            async def generate_structured(self, *a: object, **k: object) -> object:
                raise NotImplementedError

        entered = asyncio.Event()
        saw_working = asyncio.Event()

        async def _hang_pursue(self: DaemonAgentAdapter, *a: object, **k: object) -> object:
            entered.set()
            # Confirm the phase marked WORKING before we park.
            current = await daemon._store.get_agent(agent.agent_id)
            if current is not None and current.status == AgentStatus.WORKING:
                saw_working.set()
            await asyncio.Event().wait()
            raise AssertionError("should have been cancelled")

        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.budget_usd = 10.0
        cfg.daemon.budget_mode = "reserve"
        cfg.daemon.budget_reserve_usd_pursuit = 0.10
        cfg.daemon.budget_reserve_tokens_pursuit = 50
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        (hive / "comms").mkdir()
        (hive / "agent_memory").mkdir()
        cfg.save(hive)

        store = HiveStore(hive / "hive.db")
        await store.initialize()
        agent = AgentState(
            agent_id="researcher-test0001",
            name="researcher",
            role="research assistant",
            model="mock-model",
            status=AgentStatus.IDLE,
            workspace=".",
        )
        await store.save_agent(agent)
        await store.save_goal("g-pursue-cancel", agent.agent_id, "Cancel mid pursuit")

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        monkeypatch.setattr("hive.daemon.loop.create_runtime_provider", lambda m: _HangProvider())
        monkeypatch.setattr(
            "hive.daemon.agent_cycle_phases.DaemonAgentAdapter.pursue_goal",
            _hang_pursue,
        )

        # Drive the guarded path so CancelledError hits phase + runner handlers.
        sem = asyncio.Semaphore(1)
        task = asyncio.create_task(daemon._run_agent_cycle_guarded(agent, cycle_timeout=0, sem=sem))
        await asyncio.wait_for(entered.wait(), timeout=5)
        await asyncio.wait_for(saw_working.wait(), timeout=5)
        assert daemon.budget.reserved_usd == pytest.approx(0.10)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert daemon.budget.spent_usd == 0.0
        assert daemon.budget.reserved_usd == 0.0
        assert daemon.budget.reserved_tokens == 0
        updated = await store.get_agent(agent.agent_id)
        assert updated is not None
        assert updated.status == AgentStatus.IDLE

    @pytest.mark.asyncio
    async def test_budget_persist_across_daemon_restart(self, tmp_path: Path) -> None:
        """When budget_persist is enabled, spent totals reload on daemon start."""
        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.budget_usd = 5.0
        cfg.daemon.budget_persist = True
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        cfg.save(hive)

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        await daemon.budget.record(cost_usd=1.25, tokens=50)
        await daemon.persist_budget()

        daemon2 = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        assert daemon2.budget.spent_usd == 1.25
        assert daemon2.budget.spent_tokens == 50

    @pytest.mark.asyncio
    async def test_life_events_stop_after_budget_exceeded(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """Subsequent agents must not trigger life-event LLM calls after budget cap."""
        from typing import Any

        from hive.models.base import BaseProvider
        from hive.runtime.types import GenerateResult, Message
        from hive.world.events import Choice, LifeEvent

        cfg = HiveConfig()
        cfg.economy.enabled = True
        cfg.daemon.budget_usd = 0.05
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        cfg.save(hive)

        class _CountingProvider(BaseProvider):
            calls = 0

            def __init__(self) -> None:
                super().__init__("mock")

            @property
            def available(self) -> bool:
                return True

            async def generate_with_metadata(self, *a: Any, **k: Any) -> GenerateResult:
                _CountingProvider.calls += 1
                return GenerateResult(
                    message=Message.assistant("1"),
                    model="mock",
                    input_tokens=30,
                    output_tokens=20,
                    cost_usd=0.05,
                )

            async def generate_structured(self, *a: Any, **k: Any) -> Any:
                raise NotImplementedError

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        assert daemon._event_engine is not None
        await daemon._store.initialize()

        agents = []
        for agent_id, name in (("a1", "ada"), ("a2", "bob")):
            agent = AgentState(
                agent_id=agent_id,
                name=name,
                role="t",
                model="m",
                status=AgentStatus.IDLE,
            )
            await daemon._store.save_agent(agent)
            daemon._identity.load_or_create(agent_id, AgentProfile(name=name, role="t"))
            agents.append(agent)

        event = LifeEvent(
            event_id="loss",
            name="Big Loss",
            description="You lost big.",
            category="financial",
            choices=[Choice(id="accept", description="Accept it")],
        )
        monkeypatch.setattr(
            daemon._event_engine,
            "roll_events",
            lambda aid, c: [event],
        )
        monkeypatch.setattr(
            "hive.daemon.loop.create_runtime_provider",
            lambda m: _CountingProvider(),
        )

        _CountingProvider.calls = 0
        await daemon._process_life_events(agents)

        assert _CountingProvider.calls == 1
        assert daemon.budget_exceeded is True

    @pytest.mark.asyncio
    async def test_life_event_reserves_before_llm(self, tmp_path: Path, monkeypatch) -> None:
        """Life events hold budget capacity via reserve/commit in reserve mode."""
        from typing import Any

        from hive.models.base import BaseProvider
        from hive.runtime.types import GenerateResult, Message
        from hive.world.events import Choice, LifeEvent

        cfg = HiveConfig()
        cfg.economy.enabled = True
        cfg.daemon.budget_usd = 0.05
        cfg.daemon.budget_mode = "reserve"
        cfg.daemon.budget_reserve_usd_generation = 0.05
        set_config(cfg)

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        cfg.save(hive)

        class _SpendProvider(BaseProvider):
            def __init__(self) -> None:
                super().__init__("mock")

            @property
            def available(self) -> bool:
                return True

            async def generate_with_metadata(self, *a: Any, **k: Any) -> GenerateResult:
                return GenerateResult(
                    message=Message.assistant("1"),
                    model="mock",
                    input_tokens=10,
                    output_tokens=5,
                    cost_usd=0.01,
                )

            async def generate_structured(self, *a: Any, **k: Any) -> Any:
                raise NotImplementedError

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        assert daemon._event_engine is not None
        await daemon._store.initialize()
        agent = AgentState(agent_id="a1", name="ada", role="t", model="m", status=AgentStatus.IDLE)
        await daemon._store.save_agent(agent)
        daemon._identity.load_or_create("a1", AgentProfile(name="ada", role="t"))

        event = LifeEvent(
            event_id="loss",
            name="Big Loss",
            description="You lost big.",
            category="financial",
            choices=[Choice(id="accept", description="Accept it")],
        )
        monkeypatch.setattr(daemon._event_engine, "roll_events", lambda aid, c: [event])
        monkeypatch.setattr("hive.daemon.loop.create_runtime_provider", lambda m: _SpendProvider())

        # Pre-reserve the full budget so the life-event reserve should fail.
        reservation = await daemon.budget.reserve(0.05, 50)
        assert reservation is not None

        await daemon._process_life_events([agent])

        # Life event LLM should not have run; reservation still held.
        assert daemon.budget.reserved_usd == 0.05
        assert daemon.budget.spent_usd == 0.0


class TestBudgetRestLedgerParity:
    def test_rest_budget_matches_ledger_snapshot(self, tmp_path: Path) -> None:
        """REST /budget and read_budget_snapshot agree after daemon spend + persist."""
        pytest.importorskip("fastapi")
        from fastapi.testclient import TestClient

        from hive.daemon.budget import budget_snapshot_to_dict, read_budget_snapshot
        from hive.server.app import create_app

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "sessions").mkdir()
        (hive / "workspaces").mkdir()
        cfg = HiveConfig()
        cfg.daemon.budget_usd = 10.0
        cfg.daemon.budget_tokens = 5000
        cfg.daemon.budget_persist = True
        cfg.save(hive)

        app = create_app(root=tmp_path, with_daemon=True)
        with TestClient(app) as client:
            daemon = app.state.ctx.daemon
            assert daemon is not None

            async def _spend_and_persist() -> None:
                await daemon.budget.record(cost_usd=1.25, tokens=200)
                await daemon.persist_budget()

            asyncio.run(_spend_and_persist())

            rest = client.get("/budget")
            assert rest.status_code == 200
            rest_data = rest.json()
            ledger = budget_snapshot_to_dict(read_budget_snapshot(hive))

            for key in (
                "spent_usd",
                "spent_tokens",
                "budget_usd",
                "budget_tokens",
                "exceeded",
                "unlimited",
            ):
                assert rest_data[key] == ledger[key]
            assert abs(rest_data["remaining_usd"] - ledger["remaining_usd"]) < 0.001
