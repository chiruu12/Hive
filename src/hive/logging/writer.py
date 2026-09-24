"""Structured log writer — appends typed records to JSONL files."""

import json
import logging
import shutil
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from hive.logging.models import (
    CycleLog,
    DecisionLog,
    GoalLog,
    RunLog,
    SufferingLog,
    ToolLog,
)

_lock = threading.Lock()
logger = logging.getLogger(__name__)


class LogWriter:
    """Writes structured log records to run-scoped JSONL files.

    When ``max_file_bytes`` > 0, each JSONL stream rotates to ``<name>.1``,
    ``<name>.2``, ... (keeping ``max_file_generations`` generations) once it
    reaches the size cap, bounding per-run log growth on disk.
    """

    def __init__(
        self,
        logs_dir: Path,
        *,
        max_file_bytes: int = 0,
        max_file_generations: int = 3,
    ):
        self._logs_dir = logs_dir / "runs"
        self._logs_dir.mkdir(parents=True, exist_ok=True)
        self._run_id: str = ""
        self._run_dir: Path = Path()
        self._max_file_bytes = max(0, max_file_bytes)
        self._max_file_generations = max(1, max_file_generations)

    def start_run(
        self,
        heartbeat: int,
        profiles: list[str],
        agents: list[str],
        tools: list[str],
        *,
        seed: int | None = None,
        economy_enabled: bool = False,
        model: dict[str, Any] | None = None,
    ) -> str:
        self._run_id = f"run-{datetime.now(UTC).strftime('%Y%m%d-%H%M%S')}-{uuid4().hex[:6]}"
        self._run_dir = self._logs_dir / self._run_id
        self._run_dir.mkdir(parents=True)
        (self._run_dir / "cycles").mkdir()
        (self._run_dir / "agents").mkdir()

        run = RunLog(
            run_id=self._run_id,
            heartbeat=heartbeat,
            profiles=profiles,
            agents_spawned=agents,
            tools_available=tools,
        )
        self._write_json(self._run_dir / "run.json", run.model_dump_json(indent=2))
        self._write_manifest(
            heartbeat=heartbeat,
            profiles=profiles,
            agents=agents,
            tools=tools,
            seed=seed,
            economy_enabled=economy_enabled,
            model=model or {},
        )
        return self._run_id

    def _write_manifest(
        self,
        *,
        heartbeat: int,
        profiles: list[str],
        agents: list[str],
        tools: list[str],
        seed: int | None,
        economy_enabled: bool,
        model: dict[str, Any],
    ) -> None:
        """Write a reproducibility manifest for the run.

        Captures everything needed to re-create the run's setup: the hive
        version, the world-RNG seed, the model config, and the spawned agents.
        """
        # Lazy import avoids a circular import at module load (hive package init
        # pulls in logging); by call time the package is fully imported.
        from hive import __version__

        manifest = {
            "run_id": self._run_id,
            "hive_version": __version__,
            "created_at": datetime.now(UTC).isoformat(),
            "seed": seed,
            "heartbeat": heartbeat,
            "economy_enabled": economy_enabled,
            "profiles": profiles,
            "agents": agents,
            "tools": tools,
            "model": model,
        }
        self._write_json(self._run_dir / "manifest.json", json.dumps(manifest, indent=2))

    @property
    def run_id(self) -> str:
        return self._run_id

    def log_cycle(self, cycle: CycleLog) -> None:
        path = self._run_dir / "cycles" / f"cycle_{cycle.cycle:04d}.jsonl"
        self._append(path, cycle.model_dump_json())

    def log_goal(self, goal: GoalLog) -> None:
        agent_dir = self._ensure_agent_dir(goal.agent_id)
        self._append(agent_dir / "goals.jsonl", goal.model_dump_json())

    def log_decision(self, decision: DecisionLog) -> None:
        agent_dir = self._ensure_agent_dir(decision.agent_id)
        self._append(agent_dir / "decisions.jsonl", decision.model_dump_json())

    def log_tool(self, tool: ToolLog) -> None:
        agent_dir = self._ensure_agent_dir(tool.agent_id)
        self._append(agent_dir / "tools.jsonl", tool.model_dump_json())

    def log_suffering(self, suffering: SufferingLog) -> None:
        agent_dir = self._ensure_agent_dir(suffering.agent_id)
        self._append(agent_dir / "suffering.jsonl", suffering.model_dump_json())

    def _ensure_agent_dir(self, agent_id: str) -> Path:
        d = self._run_dir / "agents" / agent_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _append(self, path: Path, line: str) -> None:
        with _lock:
            self._rotate_if_oversize(path)
            with open(path, "a") as f:
                f.write(line + "\n")

    def _rotate_if_oversize(self, path: Path) -> None:
        """Shift an oversize JSONL stream to ``<name>.1``, cascading older generations.

        A single record larger than the cap still lands whole; rotation
        triggers on the next append. Rotation failures never block logging.
        """
        if self._max_file_bytes <= 0:
            return
        try:
            if not path.exists() or path.stat().st_size < self._max_file_bytes:
                return
            oldest = path.with_name(f"{path.name}.{self._max_file_generations}")
            oldest.unlink(missing_ok=True)
            for n in range(self._max_file_generations - 1, 0, -1):
                gen = path.with_name(f"{path.name}.{n}")
                if gen.exists():
                    gen.rename(path.with_name(f"{path.name}.{n + 1}"))
            path.rename(path.with_name(f"{path.name}.1"))
            logger.info("Rotated oversize run log: %s", path.name)
        except OSError as e:
            logger.warning("Log rotation failed for %s: %s", path, e)

    def _write_json(self, path: Path, content: str) -> None:
        with _lock:
            path.write_text(content)

    def cleanup_old_runs(self, max_runs: int) -> int:
        """Delete the oldest run directories, keeping at most ``max_runs``.

        Returns the number of directories deleted.  ``max_runs <= 0`` means
        unlimited (no cleanup).
        """
        if max_runs <= 0:
            return 0
        runs_dir = self._logs_dir
        if not runs_dir.exists():
            return 0
        run_dirs = sorted(
            [d for d in runs_dir.iterdir() if d.is_dir()],
            key=lambda d: d.name,
        )
        to_delete = run_dirs[:-max_runs] if len(run_dirs) > max_runs else []
        for d in to_delete:
            try:
                shutil.rmtree(d)
                logger.info("Cleaned up old run: %s", d.name)
            except OSError:
                logger.warning("Failed to clean up run: %s", d.name)
        return len(to_delete)
