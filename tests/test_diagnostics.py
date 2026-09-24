"""Tests for hive doctor diagnostics."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hive.daemon.diagnostics import (
    CheckResult,
    check_budget_ledger,
    check_collaboration_safety,
    check_config_reload_policy,
    check_dangerous_opt_ins,
    check_dependencies,
    check_event_log_fsync,
    check_hive_dir,
    check_plugins_dir,
    check_profiles_dir,
    check_python_version,
    check_server_api_key,
    check_spend_budget,
    check_sqlite_integrity,
    check_stale_pid,
    run_all_checks,
)


class TestCheckPythonVersion:
    def test_returns_ok(self) -> None:
        result = check_python_version()
        assert result.status == "ok"
        assert "." in result.message


class TestCheckDependencies:
    def test_returns_ok(self) -> None:
        result = check_dependencies()
        assert result.status == "ok"
        assert result.message == "All installed"


class TestCheckHiveDir:
    def test_existing_dir(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "hive.db").touch()
        (hive / "config.yaml").touch()
        result = check_hive_dir(hive)
        assert result.status == "ok"

    def test_missing_dir(self, tmp_path: Path) -> None:
        result = check_hive_dir(tmp_path / "nonexistent")
        assert result.status == "fail"
        assert "Not found" in result.message
        assert result.fix

    def test_incomplete_dir(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        result = check_hive_dir(hive)
        assert result.status == "warn"
        assert "Missing" in result.message


class TestCheckSqliteIntegrity:
    def test_valid_db(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        db_path = hive / "hive.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE test (id TEXT)")
        conn.close()
        result = check_sqlite_integrity(hive)
        assert result.status == "ok"

    def test_no_db(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        result = check_sqlite_integrity(hive)
        assert result.status == "warn"


class TestRunAllChecks:
    def test_returns_list(self, tmp_path: Path) -> None:
        results = run_all_checks(tmp_path / ".hive")
        assert isinstance(results, list)
        assert len(results) >= 6
        assert all(isinstance(r, CheckResult) for r in results)

    def test_check_names_unique(self, tmp_path: Path) -> None:
        results = run_all_checks(tmp_path / ".hive")
        names = [r.name for r in results]
        assert len(names) == len(set(names))


class TestExtendedChecks:
    def test_stale_pid_fails(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "daemon.pid").write_text("99999999")
        result = check_stale_pid(hive)
        assert result.status == "fail"
        assert "Stale" in result.message

    def test_identity_mismatch_pid_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from hive.daemon.pidfile import write_daemon_pid

        hive = tmp_path / ".hive"
        hive.mkdir()
        write_daemon_pid(hive / "daemon.pid")
        monkeypatch.setattr(
            "hive.daemon.pidfile.process_start_token",
            lambda pid: "lstart:RECYCLED",
        )
        result = check_stale_pid(hive)
        assert result.status == "fail"
        assert "identity" in result.message.lower()

    def test_budget_ledger_readable(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        config = hive / "config.yaml"
        config.write_text("daemon:\n  budget_persist: true\n  budget_usd: 1.0\n")
        ledger = hive / "budget.json"
        ledger.write_text('{"spent_usd": 0.25, "spent_tokens": 100}\n')
        result = check_budget_ledger(hive)
        assert result.status == "ok"
        assert "budget.json" in result.message

    def test_budget_persist_false_warns_when_budgets_configured(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text("daemon:\n  budget_persist: false\n  budget_usd: 5.0\n")
        result = check_budget_ledger(hive)
        assert result.status == "warn"
        assert "budget_persist=false" in result.message
        assert "budget_persist" in result.fix

    def test_budget_persist_false_ok_without_budgets(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text("daemon:\n  budget_persist: false\n")
        result = check_budget_ledger(hive)
        assert result.status == "ok"
        assert "Persistence disabled" in result.message

    def test_profiles_dir_resolves_from_config(self, tmp_path: Path, monkeypatch) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        repo_profiles = Path(__file__).resolve().parents[1] / "profiles"
        (hive / "config.yaml").write_text(f'profiles_dir: "{repo_profiles}"\n')
        (hive / "hive.db").touch()
        monkeypatch.chdir(tmp_path)
        result = check_profiles_dir(hive)
        assert result.status == "ok"

    def test_plugins_dir_missing_ok(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text("plugins:\n  enabled: false\n")
        result = check_plugins_dir(hive)
        assert result.status == "ok"

    def test_plugins_dir_enabled_empty_allowlist_fails(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text("plugins:\n  enabled: true\n")
        result = check_plugins_dir(hive)
        assert result.status == "fail"
        assert "plugins.allowlist is empty" in result.message
        assert "allowlist" in result.fix

    def test_plugins_dir_enabled_unpinned_allowlist_warns(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text(
            "plugins:\n  enabled: true\n  allowlist:\n    - my_plugin\n"
        )
        result = check_plugins_dir(hive)
        assert result.status == "warn"
        assert "sha256" in result.message
        assert "name:sha256=" in result.fix

    def test_plugins_dir_enabled_pinned_allowlist_ok(self, tmp_path: Path) -> None:
        import hashlib

        hive = tmp_path / ".hive"
        plugins = hive / "plugins"
        plugins.mkdir(parents=True)
        plugin = plugins / "my_plugin.py"
        plugin.write_text("# trusted plugin\n")
        digest = hashlib.sha256(plugin.read_bytes()).hexdigest()
        (hive / "config.yaml").write_text(
            f'plugins:\n  enabled: true\n  allowlist:\n    - "my_plugin:sha256={digest}"\n'
        )
        result = check_plugins_dir(hive)
        assert result.status == "ok"

    def test_collaboration_safety_warns_when_off(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text("daemon:\n  heartbeat: 10\n")
        result = check_collaboration_safety(hive)
        assert result.status == "warn"
        assert "guardrails.enabled" in result.message
        assert "approval.enabled" in result.message
        assert "--apply-secure" in result.fix

    def test_collaboration_safety_ok_when_enabled(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text(
            "guardrails:\n  enabled: true\napproval:\n  enabled: true\n"
        )
        result = check_collaboration_safety(hive)
        assert result.status == "ok"
        assert "enabled" in result.message.lower()

    def test_server_api_key_warns_on_placeholder(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text('server:\n  api_key: "change-me-before-deploy"\n')
        result = check_server_api_key(hive)
        assert result.status == "warn"
        assert "Placeholder" in result.message
        assert "HIVE_API_KEY" in result.fix

    def test_server_api_key_ok_when_empty(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text("daemon:\n  heartbeat: 10\n")
        result = check_server_api_key(hive)
        assert result.status == "ok"
        assert "Not set" in result.message

    def test_server_api_key_ok_when_real(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text('server:\n  api_key: "prod-secret-key"\n')
        result = check_server_api_key(hive)
        assert result.status == "ok"
        assert result.message == "Configured"

    def test_spend_budget_warns_when_unlimited(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text("daemon:\n  heartbeat: 10\n")
        result = check_spend_budget(hive)
        assert result.status == "warn"
        assert "Unlimited" in result.message
        assert "budget_usd" in result.fix

    def test_spend_budget_ok_when_limited(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text("daemon:\n  budget_usd: 5.0\n  budget_tokens: 0\n")
        result = check_spend_budget(hive)
        assert result.status == "ok"
        assert "5" in result.message

    def test_event_log_fsync_warns_when_off(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text("daemon:\n  heartbeat: 10\n")
        result = check_event_log_fsync(hive)
        assert result.status == "warn"
        assert "event_log_fsync is off" in result.message
        assert "HIVE_EVENT_LOG_FSYNC" in result.fix

    def test_event_log_fsync_ok_when_on(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text("event_log_fsync: true\n")
        result = check_event_log_fsync(hive)
        assert result.status == "ok"
        assert "enabled" in result.message.lower()

    def test_dangerous_opt_ins_ok_by_default(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text("daemon:\n  heartbeat: 10\n")
        result = check_dangerous_opt_ins(hive)
        assert result.status == "ok"
        assert "No risky" in result.message

    def test_dangerous_opt_ins_warns_on_shell_and_plugins(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text(
            "tools:\n"
            "  shell_pass_env: true\n"
            "  shell_allow_dev_commands: true\n"
            "plugins:\n"
            "  enabled: true\n"
        )
        result = check_dangerous_opt_ins(hive)
        assert result.status == "warn"
        assert "shell_pass_env" in result.message
        assert "shell_allow_dev_commands" in result.message
        assert "plugins.enabled" in result.message

    def test_dangerous_opt_ins_warns_on_auto_approve_gated(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_text(
            "approval:\n  enabled: true\n  auto_approve:\n    - shell_exec\n"
        )
        result = check_dangerous_opt_ins(hive)
        assert result.status == "warn"
        assert "auto_approve" in result.message
        assert "shell_exec" in result.message

    def test_secure_template_satisfies_production_posture_checks(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from hive.agents.profile import secure_config_template_path

        hive = tmp_path / ".hive"
        hive.mkdir()
        (hive / "config.yaml").write_bytes(secure_config_template_path().read_bytes())
        monkeypatch.setenv("HIVE_API_KEY", "real-production-secret")

        assert check_collaboration_safety(hive).status == "ok"
        assert check_server_api_key(hive).status == "ok"
        assert check_spend_budget(hive).status == "ok"
        assert check_event_log_fsync(hive).status == "ok"
        assert check_dangerous_opt_ins(hive).status == "ok"

    def test_reload_policy_without_daemon_says_next_start(self, tmp_path: Path) -> None:
        hive = tmp_path / ".hive"
        hive.mkdir()

        result = check_config_reload_policy(hive)

        assert result.status == "ok"
        assert "next start" in result.message
