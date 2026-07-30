"""CLI smoke/behavior tests via Typer's CliRunner (F1 coverage).

Covers the read-only / no-daemon commands: argument parsing, exit codes, and
error paths. The async TUI/daemon commands (start, watch, orchestrate, agent
chat) are out of scope here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import Result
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

    def test_status_goal_column_truncates_and_dashes(self, in_tmp_cwd: Path) -> None:
        """Goal cell shows the objective truncated to 40 chars, '-' when goalless."""
        import asyncio

        from hive.memory.store import HiveStore

        _init(in_tmp_cwd)
        _write_profile(in_tmp_cwd, "coder")
        _write_profile(in_tmp_cwd, "reviewer")
        assert runner.invoke(app, ["spawn", "coder"]).exit_code == 0
        assert runner.invoke(app, ["spawn", "reviewer"]).exit_code == 0

        store = HiveStore(in_tmp_cwd / ".hive" / "hive.db")
        agents = asyncio.run(store.list_agents())
        coder_id = next(a.agent_id for a in agents if a.name == "coder")
        asyncio.run(store.save_goal("g1", coder_id, "word " * 30))

        result = runner.invoke(app, ["status"])
        assert result.exit_code == 0
        # Rich wraps the cell at spaces; drop whitespace and box borders so the
        # wrapped goal text is contiguous. 40 chars = 8 "word"s; the 9th must be cut.
        squashed = "".join(result.output.split()).replace("│", "")
        assert "word" * 8 in squashed
        assert "word" * 9 not in squashed

        reviewer_row = next(line for line in result.output.splitlines() if "reviewer" in line)
        cells = [cell.strip() for cell in reviewer_row.split("│")]
        assert cells[-2] == "-"  # goal is the last column

    def test_status_fetches_goals_in_one_batch_query(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """status must batch the goal fetch, not issue one query per agent (N+1)."""
        import asyncio

        from hive.memory.store import HiveStore

        _init(in_tmp_cwd)
        for name in ("coder", "reviewer", "researcher"):
            _write_profile(in_tmp_cwd, name)
            assert runner.invoke(app, ["spawn", name]).exit_code == 0

        store = HiveStore(in_tmp_cwd / ".hive" / "hive.db")
        agents = asyncio.run(store.list_agents())
        assert len(agents) == 3
        for i, agent in enumerate(agents):
            asyncio.run(store.save_goal(f"g{i}", agent.agent_id, f"objective {i}"))

        calls = {"get_active_goal": 0, "get_active_goals_map": 0}
        real_one = HiveStore.get_active_goal
        real_map = HiveStore.get_active_goals_map

        async def _one_spy(self: HiveStore, agent_id: str) -> dict[str, Any] | None:
            calls["get_active_goal"] += 1
            return await real_one(self, agent_id)

        async def _map_spy(self: HiveStore) -> dict[str, str]:
            calls["get_active_goals_map"] += 1
            return await real_map(self)

        monkeypatch.setattr(HiveStore, "get_active_goal", _one_spy)
        monkeypatch.setattr(HiveStore, "get_active_goals_map", _map_spy)

        result = runner.invoke(app, ["status"])
        assert result.exit_code == 0
        assert calls == {"get_active_goal": 0, "get_active_goals_map": 1}
        for i in range(3):
            assert f"objective {i}" in result.output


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

    def test_budget_status_falls_back_on_non_200(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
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


def _json_stdout(result: Result) -> Any:
    """Parse the raw stdout stream as JSON -- fails if any Rich markup leaked.

    Uses ``result.stdout`` rather than ``result.output`` (click 8.2+ mixes
    stderr into ``output``), so a pass proves the stdout contract is clean.
    """
    return json.loads(result.stdout)


def _json_stderr(result: Result) -> Any:
    return json.loads(result.stderr)


class TestJsonioHelpers:
    def test_emit_json_prints_single_document(self, capsys: pytest.CaptureFixture[str]) -> None:
        from hive.cli.jsonio import emit_json

        emit_json({"a": 1, "b": ["x", 2], "c": None})
        captured = capsys.readouterr()
        assert json.loads(captured.out) == {"a": 1, "b": ["x", 2], "c": None}
        assert "\x1b[" not in captured.out
        assert captured.err == ""

    def test_emit_error_writes_stderr_and_exits(self, capsys: pytest.CaptureFixture[str]) -> None:
        import typer

        from hive.cli.jsonio import emit_error

        with pytest.raises(typer.Exit) as exc_info:
            emit_error("boom", 2)
        assert exc_info.value.exit_code == 2
        captured = capsys.readouterr()
        assert json.loads(captured.err) == {"error": "boom", "exit_code": 2}
        assert captured.out == ""

    def test_emit_error_default_exit_code_is_1(self) -> None:
        import typer

        from hive.cli.jsonio import emit_error

        with pytest.raises(typer.Exit) as exc_info:
            emit_error("nope")
        assert exc_info.value.exit_code == 1

    def test_redact_secrets_masks_credentials_not_counts(self) -> None:
        from hive.cli.jsonio import REDACTED, redact_secrets

        data = {
            "server": {"api_key": "sk-secret", "port": 8000},
            "daemon": {"budget_tokens": 1000, "spent_tokens": 5},
            "tools": [{"auth_token": "tok-abc", "name": "shell"}],
            "empty_key": "",
        }
        out = redact_secrets(data)
        assert out["server"]["api_key"] == REDACTED
        assert out["server"]["port"] == 8000
        assert out["daemon"]["budget_tokens"] == 1000
        assert out["daemon"]["spent_tokens"] == 5
        assert out["tools"][0]["auth_token"] == REDACTED
        assert out["tools"][0]["name"] == "shell"
        # Empty values stay empty so scripts can tell "unset" from "redacted".
        assert out["empty_key"] == ""
        assert "sk-secret" not in repr(out)
        assert "tok-abc" not in repr(out)


class TestStatusJson:
    def test_requires_init(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["status", "--json"])
        assert result.exit_code == 1
        assert result.stdout == ""
        err = _json_stderr(result)
        assert err["exit_code"] == 1
        assert "init" in err["error"].lower()

    def test_empty_hive(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["status", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        assert data["agents"] == []
        assert data["daemon"]["running"] is False
        assert data["daemon"]["pid"] is None
        assert data["daemon"]["paused"] is False
        assert data["budget"]["spent_usd"] == 0.0
        assert "exceeded" in data["budget"]

    def test_lists_spawned_agent(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        _write_profile(in_tmp_cwd, "coder")
        assert runner.invoke(app, ["spawn", "coder"]).exit_code == 0
        result = runner.invoke(app, ["status", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        assert len(data["agents"]) == 1
        agent = data["agents"][0]
        assert agent["name"] == "coder"
        assert agent["model"] == "claude-haiku-4-5"
        assert agent["status"] == "idle"
        assert agent["goal"] is None
        assert agent["agent_id"]


class TestDoctorJson:
    def test_fail_exits_1_with_check_array(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        (in_tmp_cwd / ".hive" / "daemon.pid").write_text("99999999")
        result = runner.invoke(app, ["doctor", "--json"])
        assert result.exit_code == 1
        data = _json_stdout(result)
        assert isinstance(data["checks"], list) and data["checks"]
        for check in data["checks"]:
            assert set(check) == {"name", "status", "message", "fix"}
            assert check["status"] in {"ok", "warn", "fail"}
        assert data["summary"]["fail"] >= 1
        assert data["summary"]["total"] == len(data["checks"])

    def test_output_is_always_parseable(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["doctor", "--json"])
        assert result.exit_code in (0, 1, 2)
        data = _json_stdout(result)
        summary = data["summary"]
        assert summary["ok"] + summary["warn"] + summary["fail"] == summary["total"]


class TestBudgetJson:
    def _write_ledger(self, cwd: Path, spent_usd: float = 1.25, spent_tokens: int = 200) -> None:
        (cwd / ".hive" / "config.yaml").write_text(
            "daemon:\n  budget_persist: true\n  budget_usd: 5.0\n  budget_tokens: 1000\n"
        )
        (cwd / ".hive" / "budget.json").write_text(
            f'{{"spent_usd": {spent_usd}, "spent_tokens": {spent_tokens}}}\n'
        )

    def test_ledger_snapshot(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        self._write_ledger(in_tmp_cwd)
        result = runner.invoke(app, ["budget", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        assert data["spent_usd"] == 1.25
        assert data["spent_tokens"] == 200
        assert data["budget_usd"] == 5.0
        assert data["budget_tokens"] == 1000
        assert data["exceeded"] is False
        assert data["source"] == "standalone"

    def test_rest_source_exceeded_exits_1(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _init(in_tmp_cwd)

        class _Response:
            status_code = 200

            def json(self) -> dict[str, object]:
                return {
                    "budget_usd": 1.0,
                    "budget_tokens": 100,
                    "spent_usd": 2.0,
                    "spent_tokens": 50,
                    "reserved_usd": 0.0,
                    "reserved_tokens": 0,
                    "remaining_usd": None,
                    "remaining_tokens": 50,
                    "exceeded": True,
                    "unlimited": False,
                    "mode": "reserve",
                    "status": "limited",
                }

        monkeypatch.setattr("httpx.get", lambda *a, **k: _Response())
        result = runner.invoke(app, ["budget", "--json"])
        assert result.exit_code == 1
        data = _json_stdout(result)
        assert data["source"] == "rest"
        assert data["exceeded"] is True

    def test_no_server_no_hive_exits_1(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import httpx

        def _offline(*args: object, **kwargs: object) -> object:
            raise httpx.ConnectError("offline")

        monkeypatch.setattr("httpx.get", _offline)
        result = runner.invoke(app, ["budget", "--json"])
        assert result.exit_code == 1
        assert result.stdout == ""
        err = _json_stderr(result)
        assert "init" in err["error"].lower()


class TestConfigJson:
    def test_plain_json_emits_all_views(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        for field in ("persisted", "effective", "restart_required_fields", "profiles"):
            assert field in data
        assert "daemon" in data["persisted"]
        assert "daemon" in data["effective"]

    def test_effective_view_json(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "--effective", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        assert data["view"] == "effective"
        assert "daemon" in data["config"]
        assert isinstance(data["restart_required_fields"], list)

    def test_persisted_view_json(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "--persisted", "--json"])
        assert result.exit_code == 0
        assert _json_stdout(result)["view"] == "persisted"

    def test_api_key_redacted(self, in_tmp_cwd: Path) -> None:
        from hive.cli.jsonio import REDACTED
        from hive.config import HiveConfig

        _init(in_tmp_cwd)
        cfg = HiveConfig.load(in_tmp_cwd / ".hive")
        cfg.server.api_key = "super-secret-key"
        cfg.save(in_tmp_cwd / ".hive")

        result = runner.invoke(app, ["config", "--json"])
        assert result.exit_code == 0
        assert "super-secret-key" not in result.output
        data = _json_stdout(result)
        assert data["persisted"]["server"]["api_key"] == REDACTED
        assert data["effective"]["server"]["api_key"] == REDACTED

    def test_key_read_json(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "daemon.heartbeat", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        assert data["key"] == "daemon.heartbeat"
        assert data["value"] == 10
        assert data["view"] == "persisted"

    def test_secret_key_read_redacted(self, in_tmp_cwd: Path) -> None:
        from hive.cli.jsonio import REDACTED
        from hive.config import HiveConfig

        _init(in_tmp_cwd)
        cfg = HiveConfig.load(in_tmp_cwd / ".hive")
        cfg.server.api_key = "super-secret-key"
        cfg.save(in_tmp_cwd / ".hive")

        result = runner.invoke(app, ["config", "server.api_key", "--json"])
        assert result.exit_code == 0
        assert "super-secret-key" not in result.output
        assert _json_stdout(result)["value"] == REDACTED

    def test_key_not_found_exits_1(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "nope.nope", "--json"])
        assert result.exit_code == 1
        assert "not found" in _json_stderr(result)["error"].lower()

    def test_validate_json(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "--validate", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        assert data["valid"] is True
        assert isinstance(data["warnings"], list)

    def test_set_hot_reload_exits_0(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "daemon.heartbeat", "30", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        assert data["set"] == "daemon.heartbeat"
        assert data["value"] == 30
        assert data["restart_required"] is False

    def test_set_restart_required_exits_2(
        self,
        in_tmp_cwd: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        _init(in_tmp_cwd)
        monkeypatch.setattr("hive.config.is_daemon_running", lambda hive_dir: True)
        result = runner.invoke(app, ["config", "guardrails.enabled", "true", "--json"])
        assert result.exit_code == 2
        data = _json_stdout(result)
        assert data["set"] == "guardrails.enabled"
        assert data["restart_required"] is True

    def test_set_invalid_value_exits_1(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "daemon.heartbeat", "0", "--json"])
        assert result.exit_code == 1
        assert "invalid" in _json_stderr(result)["error"].lower()

    def test_secure_template_json(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["config", "--secure-template", "--json"])
        assert result.exit_code == 0
        path = Path(_json_stdout(result)["secure_template"])
        assert path.name == "_secure.yaml.example"
        assert path.is_file()


class TestRunsJson:
    def test_empty(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["runs", "--json"])
        assert result.exit_code == 0
        assert _json_stdout(result) == {"runs": []}

    def test_lists_recorded_run(self, in_tmp_cwd: Path) -> None:
        run_dir = in_tmp_cwd / "logs" / "runs" / "run-1"
        run_dir.mkdir(parents=True)
        (run_dir / "run.json").write_text(
            json.dumps(
                {
                    "run_id": "run-1",
                    "started_at": "2026-01-01T00:00:00+00:00",
                    "heartbeat": 10,
                    "profiles": ["coder"],
                    "agents_spawned": ["a1", "a2"],
                }
            )
        )
        result = runner.invoke(app, ["runs", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        assert len(data["runs"]) == 1
        run = data["runs"][0]
        assert run["run_id"] == "run-1"
        assert run["started_at"] == "2026-01-01T00:00:00+00:00"
        assert run["heartbeat"] == 10
        assert run["profiles"] == ["coder"]
        assert run["agents_spawned"] == ["a1", "a2"]
        assert run["agent_count"] == 2


class TestApprovalsJson:
    def test_requires_init(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["approvals", "--json"])
        assert result.exit_code == 1
        assert result.stdout == ""
        assert _json_stderr(result)["exit_code"] == 1

    def test_no_pending_exits_0(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["approvals", "--json"])
        assert result.exit_code == 0
        assert _json_stdout(result) == {"pending": [], "count": 0}

    def test_pending_exits_2_with_redacted_arguments(self, in_tmp_cwd: Path) -> None:
        import asyncio

        from hive.cli.jsonio import REDACTED
        from hive.memory.store import HiveStore

        _init(in_tmp_cwd)
        _write_profile(in_tmp_cwd, "coder")
        assert runner.invoke(app, ["spawn", "coder"]).exit_code == 0

        store = HiveStore(in_tmp_cwd / ".hive" / "hive.db")
        asyncio.run(store.initialize())
        agents = asyncio.run(store.list_agents())
        asyncio.run(
            store.create_approval(
                approval_id="ap-1",
                agent_id=agents[0].agent_id,
                tool_name="shell",
                arguments='{"command": "deploy --prod", "api_key": "sekret-token"}',
                args_hash="hash",
                cycle_created=3,
            )
        )

        result = runner.invoke(app, ["approvals", "--json"])
        assert result.exit_code == 2
        assert "sekret-token" not in result.output
        data = _json_stdout(result)
        assert data["count"] == 1
        entry = data["pending"][0]
        assert entry["approval_id"] == "ap-1"
        assert entry["agent_id"] == agents[0].agent_id
        assert entry["tool_name"] == "shell"
        assert entry["arguments"]["command"] == "deploy --prod"
        assert entry["arguments"]["api_key"] == REDACTED
        assert entry["cycle_created"] == 3
        assert entry["created_at"]
