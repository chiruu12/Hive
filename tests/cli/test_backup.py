"""Tests for ``hive backup`` / ``restore`` / ``migrate`` (T1-3)."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hive.cli.backup import create_backup, default_archive_name, restore_backup
from hive.cli.main import app

runner = CliRunner()


@pytest.fixture
def in_tmp_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _init(cwd: Path) -> None:
    result = runner.invoke(app, ["init", "--yes"])
    assert result.exit_code == 0
    assert (cwd / ".hive").is_dir()


class TestBackupCore:
    def test_create_excludes_logs_and_workspaces(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        hive = in_tmp_cwd / ".hive"
        (hive / "workspaces" / "agent-1").mkdir(parents=True)
        (hive / "workspaces" / "agent-1" / "file.txt").write_text("x")
        (hive / "logs").mkdir()
        (hive / "logs" / "run.log").write_text("log")
        (hive / "journals" / "agent-1").mkdir(parents=True)
        (hive / "journals" / "agent-1" / "notepad.md").write_text("notes")

        archive = in_tmp_cwd / "test-backup.tar.gz"
        result = create_backup(hive, archive)
        assert archive.is_file()
        assert result.bytes > 0
        with tarfile.open(archive, "r:gz") as tar:
            names = set(tar.getnames())
        assert "manifest.json" in names
        assert "data/hive.db" in names
        assert "data/journals/agent-1/notepad.md" in names
        assert not any(n.startswith("data/workspaces") for n in names)
        assert not any(n.startswith("data/logs") for n in names)
        assert "daemon.pid" not in {Path(n).name for n in names}

    def test_restore_roundtrip(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        hive = in_tmp_cwd / ".hive"
        (hive / "journals" / "a1").mkdir(parents=True)
        (hive / "journals" / "a1" / "notepad.md").write_text("hello")
        archive = in_tmp_cwd / "round.tar.gz"
        create_backup(hive, archive)

        target = in_tmp_cwd / "restored"
        target.mkdir()
        restore_backup(archive, target, force=False)
        assert (target / ".hive" / "hive.db").exists()
        assert (target / ".hive" / "journals" / "a1" / "notepad.md").read_text() == "hello"

    def test_default_archive_name_prefix(self) -> None:
        assert default_archive_name().startswith("hive-backup-")
        assert default_archive_name().endswith(".tar.gz")


class TestBackupCLI:
    def test_backup_json(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        out = in_tmp_cwd / "cli-backup.tar.gz"
        result = runner.invoke(app, ["backup", str(out), "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["ok"] is True
        assert payload["action"] == "backup"
        assert Path(payload["archive"]).exists()

    def test_backup_refuses_running_daemon(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _init(in_tmp_cwd)
        monkeypatch.setattr("hive.cli.backup.is_daemon_running", lambda _h: True)
        result = runner.invoke(app, ["backup", "--json"])
        assert result.exit_code == 1
        err = json.loads(result.stderr)
        assert "Daemon is running" in err["error"]

    def test_backup_force_while_daemon_running(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _init(in_tmp_cwd)
        monkeypatch.setattr("hive.cli.backup.is_daemon_running", lambda _h: True)
        out = in_tmp_cwd / "forced.tar.gz"
        result = runner.invoke(app, ["backup", str(out), "--force", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["forced"] is True

    def test_restore_and_migrate_json(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        archive = in_tmp_cwd / "m.tar.gz"
        runner.invoke(app, ["backup", str(archive)])
        target = in_tmp_cwd / "host-b"
        target.mkdir()
        result = runner.invoke(
            app, ["migrate", str(archive), "--target", str(target), "--json"]
        )
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["action"] == "migrate"
        assert (target / ".hive" / "config.yaml").exists()

    def test_restore_refuses_existing_without_force(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        archive = in_tmp_cwd / "x.tar.gz"
        runner.invoke(app, ["backup", str(archive)])
        result = runner.invoke(app, ["restore", str(archive), "--json"])
        assert result.exit_code == 1
