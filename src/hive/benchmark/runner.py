"""Benchmark runner — run scenarios across multiple models and compare."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hive.agents.existence import ExistenceLoop
from hive.agents.profile import AgentProfile, resolve_profiles_dir
from hive.agents.suffering import SufferingState
from hive.memory.events import EventLog
from hive.memory.store import HiveStore
from hive.models.factory import create_runtime_provider
from hive.runtime.types import Message

logger = logging.getLogger(__name__)


@dataclass
class ModelResult:
    model: str
    goals_completed: int = 0
    goals_abandoned: int = 0
    total_steps: int = 0
    total_tokens: int = 0
    total_cost: float = 0.0
    duration_ms: int = 0
    errors: int = 0
    responses: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class BenchmarkResult:
    scenario: str
    runs_per_model: int
    model_results: list[ModelResult] = field(default_factory=list)
    # Set when the outer coroutine is cancelled mid-run; partial model_results
    # already collected are preserved for the caller.
    cancelled: bool = False


class BenchmarkRunner:
    """Run a scenario across multiple models and collect metrics."""

    def __init__(self, hive_dir: Path):
        self._hive_dir = hive_dir
        self._store = HiveStore(hive_dir / "hive.db")
        self._events = EventLog(hive_dir)
        # Populated when a run is cancelled mid-flight so callers can inspect
        # partial metrics even though ``CancelledError`` is re-raised.
        self.last_result: BenchmarkResult | None = None

    async def _await_or_timeout(self, coro: Any, timeout: float | None) -> Any:
        """Await ``coro``, optionally bounding wall-clock with ``asyncio.wait_for``."""
        if timeout is None:
            return await coro
        return await asyncio.wait_for(coro, timeout=timeout)

    async def run_goal_benchmark(
        self,
        models: list[str],
        profile_name: str = "coder",
        cycles: int = 5,
        runs: int = 1,
        timeout: float | None = None,
    ) -> BenchmarkResult:
        """Run N cycles of goal generation per model and compare.

        ``timeout`` bounds each ``generate_goal`` call (seconds). ``None`` (default)
        waits indefinitely. On timeout the cycle counts as an error and the run
        continues. On ``CancelledError``, stash partial results on ``last_result``,
        set ``cancelled=True``, and re-raise.
        """
        await self._store.initialize()

        profiles_dir = resolve_profiles_dir(self._hive_dir)
        try:
            profile = AgentProfile.from_preset(profile_name, profiles_dir)
        except FileNotFoundError:
            profile = AgentProfile(name="benchmark", role="Complete tasks")

        result = BenchmarkResult(
            scenario=f"goal-{cycles}-cycles",
            runs_per_model=runs,
        )
        self.last_result = result

        try:
            for model_name in models:
                mr = ModelResult(model=model_name)
                try:
                    provider = create_runtime_provider(model_name)
                except Exception as e:
                    logger.error("Failed to create provider for %s: %s", model_name, e)
                    mr.errors = runs
                    result.model_results.append(mr)
                    continue

                for _ in range(runs):
                    start = time.monotonic()
                    suffering = SufferingState(agent_id=f"bench-{model_name[:10]}")

                    for cycle in range(cycles):
                        agent_id = f"bench-{model_name[:10]}-{cycle}"
                        existence = ExistenceLoop(
                            agent_id=agent_id,
                            profile=profile,
                            provider=provider,
                            store=self._store,
                            event_log=self._events,
                            economy_enabled=False,
                        )
                        try:
                            generated = await self._await_or_timeout(
                                existence.generate_goal(suffering, [], []),
                                timeout,
                            )
                            if generated.objective:
                                mr.goals_completed += 1
                                mr.responses.append({"cycle": cycle, "goal": generated.objective})
                            else:
                                mr.goals_abandoned += 1
                        except TimeoutError:
                            mr.errors += 1
                            logger.error(
                                "Benchmark timeout (%s cycle %d, limit=%.1fs)",
                                model_name,
                                cycle,
                                timeout or 0,
                            )
                        except asyncio.CancelledError:
                            mr.errors += 1
                            result.model_results.append(mr)
                            result.cancelled = True
                            raise
                        except Exception as e:
                            mr.errors += 1
                            logger.error("Benchmark error (%s cycle %d): %s", model_name, cycle, e)
                        mr.total_steps += 1

                    elapsed = int((time.monotonic() - start) * 1000)
                    mr.duration_ms += elapsed

                result.model_results.append(mr)
        except asyncio.CancelledError:
            result.cancelled = True
            raise

        return result

    async def run_task_benchmark(
        self,
        models: list[str],
        task: str = "What are the three laws of robotics?",
        runs: int = 3,
        timeout: float | None = None,
    ) -> BenchmarkResult:
        """Run a single task across models and compare responses.

        ``timeout`` bounds each provider call (seconds). ``None`` (default) waits
        indefinitely. Timed-out runs count as errors; remaining runs continue so
        callers still get partial metrics. On ``CancelledError``, stash partial
        results on ``last_result``, set ``cancelled=True``, and re-raise.
        """
        result = BenchmarkResult(scenario=f"task: {task[:40]}", runs_per_model=runs)
        self.last_result = result

        try:
            for model_name in models:
                mr = ModelResult(model=model_name)
                try:
                    provider = create_runtime_provider(model_name)
                except Exception as e:
                    logger.error("Failed to create provider for %s: %s", model_name, e)
                    mr.errors = runs
                    result.model_results.append(mr)
                    continue

                for i in range(runs):
                    start = time.monotonic()
                    try:
                        gen_result = await self._await_or_timeout(
                            provider.generate_with_metadata(messages=[Message.user(task)]),
                            timeout,
                        )
                        mr.total_tokens += gen_result.input_tokens + gen_result.output_tokens
                        mr.total_cost += gen_result.cost_usd or 0
                        mr.goals_completed += 1
                        mr.responses.append(
                            {
                                "run": i,
                                "response": gen_result.message.content[:500],
                                "tokens": gen_result.input_tokens + gen_result.output_tokens,
                            }
                        )
                    except TimeoutError:
                        mr.errors += 1
                        logger.error(
                            "Task benchmark timeout (%s run %d, limit=%.1fs)",
                            model_name,
                            i,
                            timeout or 0,
                        )
                    except asyncio.CancelledError:
                        mr.errors += 1
                        result.model_results.append(mr)
                        result.cancelled = True
                        raise
                    except Exception as e:
                        mr.errors += 1
                        logger.error("Task benchmark error (%s run %d): %s", model_name, i, e)
                    mr.total_steps += 1
                    elapsed = int((time.monotonic() - start) * 1000)
                    mr.duration_ms += elapsed

                result.model_results.append(mr)
        except asyncio.CancelledError:
            result.cancelled = True
            raise

        return result
