"""Tests for the guided ``hive init`` first-run wizard (T1-2)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from hive.cli.main import app
from hive.cli.wizard import (
    DEFAULT_PROFILES,
    InitMode,
    InitPlan,
    apply_secure_template,
    parse_profiles,
    resolve_init_plan,
    run_init_wizard,
)
from hive.config import HiveConfig

runner = CliRunner()


@pytest.fixture
def in_tmp_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


class TestParseAndResolve:
    def test_parse_profiles_defaults_and_splits(self) -> None:
        assert parse_profiles(None) == DEFAULT_PROFILES
        assert parse_profiles("") == DEFAULT_PROFILES
        assert parse_profiles("coder, researcher") == ("coder", "researcher")

    def test_non_tty_defaults_to_quick(self) -> None:
        plan = resolve_init_plan(interactive=False)
        assert plan == InitPlan(InitMode.QUICK, DEFAULT_PROFILES, False)

    def test_yes_flag_is_quick(self) -> None:
        plan = resolve_init_plan(yes=True, interactive=True)
        assert plan.mode is InitMode.QUICK
        assert plan.apply_secure is False

    def test_secure_flag_applies_template(self) -> None:
        plan = resolve_init_plan(secure=True, interactive=True)
        assert plan.mode is InitMode.SECURE
        assert plan.apply_secure is True

    def test_profiles_flag_is_custom(self) -> None:
        plan = resolve_init_plan(profiles="coder,gambler", interactive=True)
        assert plan.mode is InitMode.CUSTOM
        assert plan.profiles == ("coder", "gambler")
        assert plan.apply_secure is False

    def test_secure_plus_profiles(self) -> None:
        plan = resolve_init_plan(secure=True, profiles="researcher", interactive=False)
        assert plan.apply_secure is True
        assert plan.profiles == ("researcher",)

    def test_interactive_menu_quick(self) -> None:
        answers = iter(["1"])
        plan = resolve_init_plan(
            interactive=True,
            prompt_fn=lambda _m: next(answers),
        )
        assert plan.mode is InitMode.QUICK

    def test_interactive_menu_secure(self) -> None:
        answers = iter(["2"])
        plan = resolve_init_plan(
            interactive=True,
            prompt_fn=lambda _m: next(answers),
        )
        assert plan.mode is InitMode.SECURE
        assert plan.apply_secure is True

    def test_interactive_menu_custom_profiles(self) -> None:
        answers = iter(["3", "coder,philosopher"])
        plan = resolve_init_plan(
            interactive=True,
            prompt_fn=lambda _m: next(answers),
        )
        assert plan.mode is InitMode.CUSTOM
        assert plan.profiles == ("coder", "philosopher")


class TestCliInit:
    def test_init_yes_creates_hive_without_secure(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["init", "--yes"])
        assert result.exit_code == 0, result.output
        assert (in_tmp_cwd / ".hive" / "hive.db").exists()
        cfg = HiveConfig.load(in_tmp_cwd / ".hive")
        # Local-first defaults must not be flipped by quick start.
        assert cfg.guardrails.enabled is False
        assert cfg.approval.enabled is False
        assert "Next steps" in result.output
        assert "hive start -p coder" in result.output

    def test_init_non_tty_is_ci_safe_quick_start(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("hive.cli.wizard.is_interactive", lambda: False)
        result = runner.invoke(app, ["init"])
        assert result.exit_code == 0, result.output
        assert (in_tmp_cwd / ".hive").is_dir()
        cfg = HiveConfig.load(in_tmp_cwd / ".hive")
        assert cfg.guardrails.enabled is False
        assert "Next steps" in result.output

    def test_init_secure_applies_template(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["init", "--secure"])
        assert result.exit_code == 0, result.output
        assert "Applied secure template" in result.output
        cfg = HiveConfig.load(in_tmp_cwd / ".hive")
        assert cfg.guardrails.enabled is True
        assert cfg.approval.enabled is True
        assert cfg.daemon.budget_usd > 0
        assert cfg.daemon.budget_tokens > 0
        assert cfg.daemon.budget_persist is True
        assert cfg.event_log_fsync is True
        assert cfg.plugins.enabled is False

    def test_init_profiles_shows_in_next_steps(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["init", "--profiles", "coder,researcher"])
        assert result.exit_code == 0, result.output
        assert "hive start -p coder,researcher" in result.output

    def test_init_idempotent(self, in_tmp_cwd: Path) -> None:
        assert runner.invoke(app, ["init", "--yes"]).exit_code == 0
        result = runner.invoke(app, ["init", "--yes"])
        assert result.exit_code == 0
        assert "already initialized" in result.output.lower()

    def test_model_key_warning_when_none_set(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GROQ_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr("hive.cli.wizard.get_env", lambda _n: "")
        result = runner.invoke(app, ["init", "--yes"])
        assert result.exit_code == 0, result.output
        assert "no model api key" in result.output.lower()

    def test_no_model_key_warning_when_any_set(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            "hive.cli.wizard.get_env",
            lambda n: "sk-test" if n == "OPENAI_API_KEY" else "",
        )
        result = runner.invoke(app, ["init", "--yes"])
        assert result.exit_code == 0, result.output
        assert "no model api key" not in result.output.lower()

    def test_interactive_choice_secure_via_wizard_helper(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from rich.console import Console

        answers = iter(["2"])
        plan = run_init_wizard(
            interactive=True,
            prompt_fn=lambda _m: next(answers),
            console=Console(force_terminal=False),
            target=in_tmp_cwd,
        )
        assert plan is not None
        assert plan.apply_secure is True
        cfg = HiveConfig.load(in_tmp_cwd / ".hive")
        assert cfg.guardrails.enabled is True


class TestApplySecureHelper:
    def test_apply_secure_template_matches_config_command(self, in_tmp_cwd: Path) -> None:
        from hive.daemon.setup import initialize_hive

        initialize_hive(in_tmp_cwd)
        path = apply_secure_template(in_tmp_cwd / ".hive")
        assert path.name == "_secure.yaml.example"
        cfg = HiveConfig.load(in_tmp_cwd / ".hive")
        assert cfg.guardrails.enabled is True
        assert cfg.approval.enabled is True
