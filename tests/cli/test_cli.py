"""CLI smoke/behavior tests via Typer's CliRunner (F1 coverage).

Covers the read-only / no-daemon commands: argument parsing, exit codes, and
error paths. The async TUI/daemon commands (start, watch, orchestrate, agent
chat) are out of scope here.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from hive.cli.main import app

runner = CliRunner()


@pytest.fixture
def in_tmp_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run each command inside an isolated cwd (the CLI uses Path.cwd()/.hive)."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _init(in_tmp_cwd: Path) -> None:
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0


def _write_profile(cwd: Path, name: str = "coder") -> None:
    """Make `name`.yaml available to `hive spawn`, which reads cwd/profiles."""
    dest_dir = cwd / "profiles"
    dest_dir.mkdir(exist_ok=True)
    (dest_dir / f"{name}.yaml").write_text(
        f'name: {name}\nrole: "Test agent"\nmodel: claude-haiku-4-5\nautonomy: high\nmax_steps: 5\n'
    )


class TestInit:
    def test_init_creates_hive(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["init"])
        assert result.exit_code == 0
        assert (in_tmp_cwd / ".hive").is_dir()
        assert (in_tmp_cwd / ".hive" / "hive.db").exists()

    def test_init_idempotent(self, in_tmp_cwd: Path) -> None:
        runner.invoke(app, ["init"])
        result = runner.invoke(app, ["init"])
        assert result.exit_code == 0
        assert "already initialized" in result.output.lower()


class TestGuardsRequireInit:
    @pytest.mark.parametrize(
        "args",
        [
            ["status"],
            ["spawn", "coder"],
            ["kill", "x"],
            ["nudge", "x", "hi"],
            ["tasks"],
            ["messages", "x"],
            ["threads"],
        ],
    )
    def test_commands_exit_1_without_hive(self, in_tmp_cwd: Path, args: list[str]) -> None:
        result = runner.invoke(app, args)
        assert result.exit_code == 1
        assert "init" in result.output.lower()


class TestStatus:
    def test_status_empty(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["status"])
        assert result.exit_code == 0
        assert "No agents" in result.output


class TestSpawn:
    def test_spawn_unknown_profile(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["spawn", "ghost"])
        assert result.exit_code == 1
        assert "not found" in result.output.lower()

    def test_spawn_success_then_status_lists_it(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        _write_profile(in_tmp_cwd, "coder")
        result = runner.invoke(app, ["spawn", "coder"])
        assert result.exit_code == 0
        assert "Spawned" in result.output

        status = runner.invoke(app, ["status"])
        assert "coder" in status.output


class TestAgentLookupErrors:
    def test_kill_unknown_agent(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["kill", "nobody"])
        assert result.exit_code == 1
        assert "not found" in result.output.lower()

    def test_kill_short_prefix_fails_exact_id_works(self, in_tmp_cwd: Path) -> None:
        """Prefix of a real agent_id must not kill; exact id/name must."""
        import asyncio

        from hive.agents.state import AgentStatus
        from hive.memory.store import HiveStore

        _init(in_tmp_cwd)
        _write_profile(in_tmp_cwd, "coder")
        spawn = runner.invoke(app, ["spawn", "coder"])
        assert spawn.exit_code == 0

        store = HiveStore(in_tmp_cwd / ".hive" / "hive.db")
        agents = asyncio.run(store.list_agents())
        assert len(agents) == 1
        agent_id = agents[0].agent_id
        prefix = agent_id[:8]
        assert prefix != agent_id

        bad = runner.invoke(app, ["kill", prefix])
        assert bad.exit_code == 1
        assert "not found" in bad.output.lower()
        still = asyncio.run(store.get_agent(agent_id))
        assert still is not None
        assert still.status != AgentStatus.DEAD

        by_name = runner.invoke(app, ["kill", "coder"])
        assert by_name.exit_code == 0
        dead = asyncio.run(store.get_agent(agent_id))
        assert dead is not None
        assert dead.status == AgentStatus.DEAD

    def test_nudge_unknown_agent(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["nudge", "nobody", "do the thing"])
        assert result.exit_code == 1
        assert "not found" in result.output.lower()


class TestReadOnlyListings:
    def test_tasks_empty(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["tasks"])
        assert result.exit_code == 0
        assert "No pending tasks" in result.output

    def test_notes_empty(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["notes"])
        assert result.exit_code == 0
        assert "No notes" in result.output

    def test_messages_empty_inbox_with_acl_store(self, in_tmp_cwd: Path) -> None:
        """CLI messages/threads must wire HiveStore into A2AStore (existence ACL)."""
        _init(in_tmp_cwd)
        _write_profile(in_tmp_cwd, "coder")
        spawn = runner.invoke(app, ["spawn", "coder"])
        assert spawn.exit_code == 0

        unknown = runner.invoke(app, ["messages", "nobody"])
        assert unknown.exit_code == 1
        assert "not found" in unknown.output.lower()

        inbox = runner.invoke(app, ["messages", "coder"])
        assert inbox.exit_code == 0
        assert "empty" in inbox.output.lower()

        threads = runner.invoke(app, ["threads", "coder"])
        assert threads.exit_code == 0

    def test_runs_empty(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["runs"])
        assert result.exit_code == 0
        assert "No runs" in result.output

    def test_models_runs_without_hive(self, in_tmp_cwd: Path) -> None:
        # `models` inspects providers; it must not require an initialized hive.
        result = runner.invoke(app, ["models"])
        assert result.exit_code == 0


class TestHelp:
    def test_no_args_shows_help(self) -> None:
        result = runner.invoke(app, [])
        # no_args_is_help=True -> usage shown, non-crashing exit.
        assert "Usage" in result.output or "Commands" in result.output


class TestStopCommand:
    def test_stop_without_pidfile(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["stop"])
        assert result.exit_code == 1
        assert "no daemon" in result.output.lower() or "not running" in result.output.lower()

    def test_stop_with_stale_pidfile(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        pid_file = in_tmp_cwd / ".hive" / "daemon.pid"
        pid_file.write_text("99999999")  # PID that almost certainly doesn't exist
        result = runner.invoke(app, ["stop"])
        assert result.exit_code == 0
        assert "not found" in result.output.lower() or "stale" in result.output.lower()
        assert not pid_file.exists()

    def test_stop_with_invalid_pidfile(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        pid_file = in_tmp_cwd / ".hive" / "daemon.pid"
        pid_file.write_text("not_a_number")
        result = runner.invoke(app, ["stop"])
        assert result.exit_code == 1
        assert "invalid" in result.output.lower()

    def test_stop_refuses_identity_mismatch(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Recycled PID with wrong start fingerprint must not be signaled."""
        import os

        from hive.daemon.pidfile import write_daemon_pid

        _init(in_tmp_cwd)
        pid_file = in_tmp_cwd / ".hive" / "daemon.pid"
        write_daemon_pid(pid_file)
        monkeypatch.setattr(
            "hive.daemon.pidfile.process_start_token",
            lambda pid: "lstart:OTHER PROCESS",
        )
        killed: list[int] = []

        def _spy_kill(pid: int, sig: int = 0) -> None:
            if sig != 0:
                killed.append(sig)
            # Preserve liveness probe for the real test process.
            if pid == os.getpid() and sig == 0:
                return
            raise ProcessLookupError()

        monkeypatch.setattr("os.kill", _spy_kill)
        result = runner.invoke(app, ["stop"])
        assert result.exit_code == 0
        assert "identity" in result.output.lower() or "recycled" in result.output.lower()
        assert killed == []
        assert not pid_file.exists()


class TestRestartCommand:
    def test_restart_guard_requires_init(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["restart"])
        assert result.exit_code == 1
        assert "init" in result.output.lower()


class TestBudgetStandalone:
    def test_budget_status_from_ledger_without_rest(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        config = in_tmp_cwd / ".hive" / "config.yaml"
        config.write_text(
            "daemon:\n  budget_persist: true\n  budget_usd: 5.0\n  budget_tokens: 1000\n"
        )
        ledger = in_tmp_cwd / ".hive" / "budget.json"
        ledger.write_text('{"spent_usd": 1.25, "spent_tokens": 200}\n')
        result = runner.invoke(app, ["budget"])
        assert result.exit_code == 0
        assert "1.2500" in result.output
        assert "standalone" in result.output.lower()

    def test_budget_reset_writes_ledger(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        config = in_tmp_cwd / ".hive" / "config.yaml"
        config.write_text("daemon:\n  budget_persist: true\n")
        ledger = in_tmp_cwd / ".hive" / "budget.json"
        ledger.write_text('{"spent_usd": 9.0, "spent_tokens": 900}\n')
        result = runner.invoke(app, ["budget", "reset"])
        assert result.exit_code == 0
        import json

        data = json.loads(ledger.read_text())
        assert data["spent_usd"] == 0.0
        assert data["spent_tokens"] == 0

    def test_budget_status_falls_back_on_non_200(self, in_tmp_cwd: Path, monkeypatch) -> None:
        """503 from serve-without-daemon falls through to ledger snapshot."""
        _init(in_tmp_cwd)
        config = in_tmp_cwd / ".hive" / "config.yaml"
        config.write_text(
            "daemon:\n  budget_persist: true\n  budget_usd: 5.0\n  budget_tokens: 1000\n"
        )
        ledger = in_tmp_cwd / ".hive" / "budget.json"
        ledger.write_text('{"spent_usd": 2.5, "spent_tokens": 400}\n')

        class _FakeResponse:
            status_code = 503

            def json(self) -> dict[str, object]:
                return {}

        class _FakeClient:
            def get(self, *args: object, **kwargs: object) -> _FakeResponse:
                return _FakeResponse()

        monkeypatch.setattr("httpx.get", _FakeClient().get)
        result = runner.invoke(app, ["budget"])
        assert result.exit_code == 0
        assert "2.5000" in result.output
        assert "standalone" in result.output.lower()


class TestSpawnBundledProfiles:
    def test_spawn_uses_config_profiles_dir(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        repo_profiles = Path(__file__).resolve().parents[2] / "profiles"
        config = in_tmp_cwd / ".hive" / "config.yaml"
        config.write_text(f'profiles_dir: "{repo_profiles}"\n')
        result = runner.invoke(app, ["spawn", "researcher"])
        assert result.exit_code == 0
        assert "Spawned" in result.output


class TestConfigTruth:
    def test_config_effective_flag(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "--effective"])
        assert result.exit_code == 0
        assert "Effective Configuration" in result.output
        assert "Profiles:" in result.output

    def test_config_default_is_explicitly_persisted(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config"])
        assert result.exit_code == 0
        assert "Persisted Configuration" in result.output

    def test_config_set_restart_policy_without_daemon_exits_0(self, in_tmp_cwd: Path) -> None:
        """No restart is needed before first start, even for a restart-only field."""
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "guardrails.enabled", "true"])
        assert result.exit_code == 0
        assert "next start" in result.output.lower()
        assert "restart-only" in result.output.lower()

    def test_config_set_running_daemon_restart_field_exits_2(
        self,
        in_tmp_cwd: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _init(in_tmp_cwd)
        monkeypatch.setattr("hive.config.is_daemon_running", lambda hive_dir: True)
        result = runner.invoke(app, ["config", "guardrails.enabled", "true"])
        assert result.exit_code == 2
        assert "restart required" in result.output.lower()

    def test_config_set_unknown_key_exits_1(self, in_tmp_cwd: Path) -> None:
        """Typos must not silently persist junk YAML."""
        _init(in_tmp_cwd)
        before = (in_tmp_cwd / ".hive" / "config.yaml").read_text()
        result = runner.invoke(app, ["config", "guradrails.enabled", "true"])
        assert result.exit_code == 1
        assert "unknown" in result.output.lower() or "invalid" in result.output.lower()
        assert (in_tmp_cwd / ".hive" / "config.yaml").read_text() == before

    def test_config_set_invalid_value_exits_1(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "daemon.heartbeat", "0"])
        assert result.exit_code == 1
        assert "invalid" in result.output.lower()

    def test_config_set_hot_reload_exits_0(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "daemon.heartbeat", "30"])
        assert result.exit_code == 0
        assert "Set daemon.heartbeat = 30" in result.output

    def test_secure_template_path_is_copyable_without_init(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["config", "--secure-template"])
        assert result.exit_code == 0
        path = Path(result.output.strip())
        assert path.name == "_secure.yaml.example"
        assert path.is_file()

    def test_apply_secure_template_merges_production_posture(self, in_tmp_cwd: Path) -> None:
        from hive.config import HiveConfig

        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "--apply-secure"])
        assert result.exit_code == 0
        assert "Applied secure template" in result.output
        cfg = HiveConfig.load(in_tmp_cwd / ".hive")
        assert cfg.guardrails.enabled is True
        assert cfg.approval.enabled is True
        assert cfg.daemon.budget_usd > 0
        assert cfg.daemon.budget_tokens > 0
        assert cfg.daemon.budget_persist is True
        assert cfg.event_log_fsync is True
        assert cfg.tools.shell_allow_dev_commands is False
        assert cfg.plugins.enabled is False

    def test_apply_secure_template_preserves_existing_api_key(self, in_tmp_cwd: Path) -> None:
        from hive.config import HiveConfig

        _init(in_tmp_cwd)
        cfg = HiveConfig.load(in_tmp_cwd / ".hive")
        cfg.server.api_key = "already-configured-secret"
        cfg.save(in_tmp_cwd / ".hive")

        result = runner.invoke(app, ["config", "--apply-secure"])

        assert result.exit_code == 0
        applied = HiveConfig.load(in_tmp_cwd / ".hive")
        assert applied.server.api_key == "already-configured-secret"

    def test_config_live_requires_reachable_api(
        self,
        in_tmp_cwd: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import httpx

        _init(in_tmp_cwd)

        def _offline(*args: object, **kwargs: object) -> object:
            raise httpx.ConnectError("offline")

        monkeypatch.setattr("httpx.get", _offline)
        result = runner.invoke(app, ["config", "--live"])
        assert result.exit_code == 1
        assert "standalone" in result.output.lower()

    def test_config_live_reports_remote_scope_and_pending_restart(
        self,
        in_tmp_cwd: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _init(in_tmp_cwd)

        class _Response:
            status_code = 200

            def json(self) -> dict[str, object]:
                return {
                    "live": {"guardrails": {"enabled": False}},
                    "live_source": "embedded_daemon",
                    "pending_restart_fields": ["guardrails.enabled"],
                    "profiles": {
                        "live": {
                            "path": "/tmp/package/hive/profiles",
                            "source": "package",
                        }
                    },
                }

        monkeypatch.setattr("httpx.get", lambda *args, **kwargs: _Response())
        result = runner.invoke(app, ["config", "--live"])
        assert result.exit_code == 0
        assert "embedded_daemon" in result.output
        assert "guardrails.enabled" in result.output
        assert "source: package" in result.output


class TestDoctorExitCode:
    def test_doctor_fails_on_stale_pid(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        (in_tmp_cwd / ".hive" / "daemon.pid").write_text("99999999")
        result = runner.invoke(app, ["doctor"])
        assert result.exit_code == 1
        assert "Stale" in result.output or "critical" in result.output.lower()


class TestDaemonHealthCommand:
    def test_daemon_not_running(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["daemon"])
        assert result.exit_code == 1
        assert "not running" in result.output.lower()

    def test_daemon_status_budget_ledger_fallback(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """When REST budget returns 503, daemon status shows ledger fallback."""

        _init(in_tmp_cwd)
        config = in_tmp_cwd / ".hive" / "config.yaml"
        config.write_text(
            "daemon:\n  budget_persist: true\n  budget_usd: 5.0\n  budget_tokens: 1000\n"
        )
        ledger = in_tmp_cwd / ".hive" / "budget.json"
        ledger.write_text('{"spent_usd": 0.75, "spent_tokens": 150}\n')
        from hive.daemon.pidfile import write_daemon_pid

        write_daemon_pid(in_tmp_cwd / ".hive" / "daemon.pid")

        class _Budget503:
            status_code = 503

            def json(self) -> dict[str, object]:
                return {}

        class _Status404:
            status_code = 404

            def json(self) -> list[object]:
                return []

        def _fake_get(url: str, *args: object, **kwargs: object) -> object:
            if url.endswith("/budget"):
                return _Budget503()
            return _Status404()

        monkeypatch.setattr("httpx.get", _fake_get)
        result = runner.invoke(app, ["daemon"])
        assert result.exit_code == 0
        assert "0.7500" in result.output
        assert "ledger fallback" in result.output.lower()


class TestNewCommand:
    def test_new_minimal(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["new", "myproject", "--template", "minimal"])
        assert result.exit_code == 0
        # scaffold_project creates .hive/ directly in cwd, not in a subdirectory
        assert (in_tmp_cwd / ".hive" / "config.yaml").exists()
        assert (in_tmp_cwd / "profiles" / "assistant.yaml").exists()

    def test_new_team(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["new", "teamproject", "--template", "team"])
        assert result.exit_code == 0
        profiles = in_tmp_cwd / "profiles"
        assert (profiles / "architect.yaml").exists()
        assert (profiles / "developer.yaml").exists()
        assert (profiles / "reviewer.yaml").exists()

    def test_new_invalid_name(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["new", "bad name!", "--template", "minimal"])
        assert result.exit_code == 1

    def test_new_invalid_template(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["new", "proj", "--template", "nonexistent"])
        assert result.exit_code == 1

    def test_new_existing_dir_without_force(self, in_tmp_cwd: Path) -> None:
        runner.invoke(app, ["new", "proj", "--template", "minimal"])
        result = runner.invoke(app, ["new", "proj", "--template", "minimal"])
        assert result.exit_code == 1


class TestExportExitCodes:
    def test_export_missing_logs_dir_exits_1(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["export", "run-missing"])
        assert result.exit_code == 1
        assert "logs" in result.output.lower()

    def test_export_unknown_run_exits_1(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        # resolve_logs_dir defaults to <project>/logs (sibling of .hive).
        (in_tmp_cwd / "logs" / "runs").mkdir(parents=True)
        result = runner.invoke(app, ["export", "run-does-not-exist"])
        assert result.exit_code == 1
        assert "not found" in result.output.lower()


class TestBenchmarkAndServeExitCodes:
    """Thin CLI guards -- same shape as export (init required, clear exit 1)."""

    def test_benchmark_without_init_exits_1(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["benchmark", "claude-haiku-4-5"])
        assert result.exit_code == 1
        assert "init" in result.output.lower()

    def test_serve_without_init_exits_1(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["serve"])
        assert result.exit_code == 1
        assert "init" in result.output.lower()

    def test_serve_non_loopback_without_api_key_exits_1(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Bind footgun must fail before uvicorn starts (no silent open bind)."""
        pytest.importorskip("uvicorn")
        import uvicorn

        _init(in_tmp_cwd)
        monkeypatch.delenv("HIVE_API_ALLOW_INSECURE", raising=False)

        def _uvicorn_must_not_run(*_a: object, **_k: object) -> None:
            raise AssertionError("uvicorn.run must not be called after bind refusal")

        monkeypatch.setattr(uvicorn, "run", _uvicorn_must_not_run)
        result = runner.invoke(app, ["serve", "--host", "0.0.0.0"])
        assert result.exit_code == 1
        assert "non-loopback" in result.output.lower() or "api_key" in result.output.lower()


class TestCreateCliSttProvider:
    """Voice CLI path is thin -- surface STT failures without a traceback."""

    def test_runtime_error_prints_message_and_exits(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import typer

        from hive.cli import main as cli_main

        def _boom(name: str | None = None) -> object:
            raise RuntimeError(
                "STT provider 'groq' is unavailable. Set GROQ_API_KEY for the Groq Whisper API."
            )

        monkeypatch.setattr("hive.stt.create_stt_provider", _boom)
        with pytest.raises(typer.Exit) as exc_info:
            cli_main._create_cli_stt_provider("groq")
        assert exc_info.value.exit_code == 1
        captured = capsys.readouterr()
        assert "GROQ_API_KEY" in captured.out
        assert "Traceback" not in captured.out
        assert "Traceback" not in captured.err

    def test_value_error_prints_message_and_exits(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        import typer

        from hive.cli import main as cli_main

        def _boom(name: str | None = None) -> object:
            raise ValueError("Unknown STT provider: 'nope'")

        monkeypatch.setattr("hive.stt.create_stt_provider", _boom)
        with pytest.raises(typer.Exit) as exc_info:
            cli_main._create_cli_stt_provider("nope")
        assert exc_info.value.exit_code == 1
        assert "Unknown STT provider" in capsys.readouterr().out

    def test_success_returns_provider(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from hive.cli import main as cli_main

        sentinel = object()
        monkeypatch.setattr("hive.stt.create_stt_provider", lambda name=None: sentinel)
        assert cli_main._create_cli_stt_provider("groq") is sentinel
