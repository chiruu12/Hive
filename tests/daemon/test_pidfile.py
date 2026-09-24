"""Daemon PID lockfile identity binding."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hive.daemon.pidfile import (
    DaemonPid,
    looks_like_hive_daemon,
    matches_daemon_pid,
    process_start_token,
    read_daemon_pid,
    write_daemon_pid,
)


class TestDaemonPidfile:
    def test_write_read_roundtrip(self, tmp_path: Path) -> None:
        path = tmp_path / "daemon.pid"
        written = write_daemon_pid(path)
        assert written.pid == os.getpid()
        assert path.exists()
        loaded = read_daemon_pid(path)
        assert loaded is not None
        assert loaded.pid == written.pid
        assert loaded.start_token == written.start_token
        assert matches_daemon_pid(loaded)

    def test_legacy_pid_only_parses(self, tmp_path: Path) -> None:
        path = tmp_path / "daemon.pid"
        path.write_text(f"{os.getpid()}\n")
        loaded = read_daemon_pid(path)
        assert loaded == DaemonPid(pid=os.getpid(), start_token=None)

    def test_invalid_contents(self, tmp_path: Path) -> None:
        path = tmp_path / "daemon.pid"
        path.write_text("not-a-pid\n")
        assert read_daemon_pid(path) is None

    def test_start_token_mismatch_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        path = tmp_path / "daemon.pid"
        write_daemon_pid(path)
        record = read_daemon_pid(path)
        assert record is not None
        assert record.start_token is not None

        monkeypatch.setattr(
            "hive.daemon.pidfile.process_start_token",
            lambda pid: "lstart:SOME OTHER TIME",
        )
        assert matches_daemon_pid(record) is False

    def test_dead_pid_rejected(self, tmp_path: Path) -> None:
        record = DaemonPid(pid=999_999_99, start_token="lstart:fake")
        assert matches_daemon_pid(record) is False

    def test_legacy_requires_hive_cmdline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(
            "hive.daemon.pidfile.pid_is_alive",
            lambda pid: True,
        )
        monkeypatch.setattr(
            "hive.daemon.pidfile.looks_like_hive_daemon",
            lambda pid: False,
        )
        assert matches_daemon_pid(DaemonPid(pid=os.getpid(), start_token=None)) is False

        monkeypatch.setattr(
            "hive.daemon.pidfile.looks_like_hive_daemon",
            lambda pid: True,
        )
        assert matches_daemon_pid(DaemonPid(pid=os.getpid(), start_token=None)) is True

    @pytest.mark.parametrize(
        ("cmdline", "expected"),
        [
            ("/usr/bin/hive start", True),
            ("python -m hive.cli start", True),
            ("uv run hive start --fresh", True),
            ("/usr/bin/python3 /path/to/hive/cli/main.py", True),
            ("/bin/bash", False),
            ("python -m pytest", False),
        ],
    )
    def test_cmdline_heuristic(
        self, cmdline: str, expected: bool, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "hive.daemon.pidfile.process_cmdline",
            lambda pid: cmdline,
        )
        assert looks_like_hive_daemon(1) is expected

    def test_process_start_token_available_for_self(self) -> None:
        token = process_start_token(os.getpid())
        # ps/lstart or /proc should work in normal CI/dev environments.
        assert token is not None
        assert token.startswith(("proc:", "lstart:"))
