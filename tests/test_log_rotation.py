"""Tests for log rotation and run cleanup."""

from __future__ import annotations

from pathlib import Path

from hive.logging.models import ToolLog
from hive.logging.writer import LogWriter


class TestLogRotation:
    def test_cleanup_old_runs(self, tmp_path: Path):
        writer = LogWriter(tmp_path)
        runs_dir = tmp_path / "runs"

        # Create 5 fake run directories
        for i in range(5):
            d = runs_dir / f"run-20250101-00000{i}-abc{i:03d}"
            d.mkdir()
            (d / "run.json").write_text("{}")

        # Keep only 3
        deleted = writer.cleanup_old_runs(3)
        assert deleted == 2
        remaining = [d for d in runs_dir.iterdir() if d.is_dir()]
        assert len(remaining) == 3

    def test_cleanup_noop_when_under_limit(self, tmp_path: Path):
        writer = LogWriter(tmp_path)
        runs_dir = tmp_path / "runs"

        for i in range(3):
            d = runs_dir / f"run-20250101-00000{i}-abc{i:03d}"
            d.mkdir()

        deleted = writer.cleanup_old_runs(5)
        assert deleted == 0
        remaining = [d for d in runs_dir.iterdir() if d.is_dir()]
        assert len(remaining) == 3

    def test_cleanup_unlimited_when_zero(self, tmp_path: Path):
        writer = LogWriter(tmp_path)
        runs_dir = tmp_path / "runs"

        for i in range(10):
            d = runs_dir / f"run-20250101-00000{i}-abc{i:03d}"
            d.mkdir()

        deleted = writer.cleanup_old_runs(0)
        assert deleted == 0

    def test_cleanup_preserves_newest(self, tmp_path: Path):
        writer = LogWriter(tmp_path)
        runs_dir = tmp_path / "runs"

        names = []
        for i in range(5):
            name = f"run-2025010{i + 1}-000000-abc{i:03d}"
            names.append(name)
            d = runs_dir / name
            d.mkdir()
            (d / "run.json").write_text("{}")

        writer.cleanup_old_runs(2)
        remaining = sorted(d.name for d in runs_dir.iterdir() if d.is_dir())
        assert len(remaining) == 2
        # Newest should survive
        assert names[-1] in remaining
        assert names[-2] in remaining


class TestSizeBasedRotation:
    def _writer(self, tmp_path: Path, **kwargs) -> LogWriter:
        writer = LogWriter(tmp_path, **kwargs)
        writer.start_run(heartbeat=10, profiles=[], agents=["a"], tools=[])
        return writer

    def _log_line(self, writer: LogWriter, output_size: int) -> None:
        writer.log_tool(ToolLog(agent_id="a", tool_name="shell_exec", output="x" * output_size))

    def _tools_file(self, tmp_path: Path, writer: LogWriter) -> Path:
        return tmp_path / "runs" / writer.run_id / "agents" / "a" / "tools.jsonl"

    def test_rotates_when_over_cap(self, tmp_path: Path):
        writer = self._writer(tmp_path, max_file_bytes=600)
        self._log_line(writer, 700)  # first record lands whole, over the cap
        self._log_line(writer, 10)  # rotation triggers before this append
        path = self._tools_file(tmp_path, writer)
        rotated = path.with_name("tools.jsonl.1")
        assert rotated.exists()
        assert rotated.stat().st_size >= 600
        assert 0 < path.stat().st_size < 600

    def test_generations_capped(self, tmp_path: Path):
        writer = self._writer(tmp_path, max_file_bytes=60, max_file_generations=2)
        for _ in range(4):
            self._log_line(writer, 100)  # every serialized record exceeds the cap
        base = self._tools_file(tmp_path, writer)
        assert base.with_name("tools.jsonl.1").exists()
        assert base.with_name("tools.jsonl.2").exists()
        assert not base.with_name("tools.jsonl.3").exists()

    def test_disabled_by_default(self, tmp_path: Path):
        writer = self._writer(tmp_path)  # max_file_bytes=0
        self._log_line(writer, 5000)
        base = self._tools_file(tmp_path, writer)
        assert not base.with_name("tools.jsonl.1").exists()

    def test_no_rotation_under_cap(self, tmp_path: Path):
        writer = self._writer(tmp_path, max_file_bytes=10**9)
        self._log_line(writer, 100)
        base = self._tools_file(tmp_path, writer)
        assert not base.with_name("tools.jsonl.1").exists()

    def test_active_file_keeps_only_recent_lines(self, tmp_path: Path):
        writer = self._writer(tmp_path, max_file_bytes=60)
        self._log_line(writer, 100)
        self._log_line(writer, 5)
        base = self._tools_file(tmp_path, writer)
        assert len(base.read_text().strip().splitlines()) == 1
