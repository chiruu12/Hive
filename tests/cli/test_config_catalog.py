"""Unit + CLI tests for ``hive config --explain`` (T3-18)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hive.cli.config_catalog import (
    build_catalog,
    explain_payload,
    list_sections,
    load_effective_config,
    resolve_path,
    value_source,
)
from hive.cli.main import app
from hive.config import HiveConfig, env_override_for_path, reload_class_for_path

runner = CliRunner()


@pytest.fixture
def in_tmp_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _init(cwd: Path) -> None:
    result = runner.invoke(app, ["init", "-y"])
    assert result.exit_code == 0
    assert (cwd / ".hive").is_dir()


def _json_stdout(result: object) -> dict:
    assert hasattr(result, "stdout")
    return json.loads(result.stdout)  # type: ignore[attr-defined]


def _json_stderr(result: object) -> dict:
    assert hasattr(result, "stderr")
    return json.loads(result.stderr)  # type: ignore[attr-defined]


class TestCatalogBuilders:
    def test_catalog_includes_budget_usd(self) -> None:
        paths = {item.path for item in build_catalog()}
        assert "daemon.budget_usd" in paths
        assert "daemon.heartbeat" in paths
        assert "server.api_key" in paths
        assert "event_log_fsync" in paths

    def test_budget_usd_metadata(self) -> None:
        item = next(i for i in build_catalog() if i.path == "daemon.budget_usd")
        assert item.type_name == "float"
        assert item.default == 0.0
        assert item.reload_class == "restart_required"
        assert item.env_override == "HIVE_BUDGET_USD"
        assert "budget" in item.description.lower() or "kill-switch" in item.description.lower()

    def test_heartbeat_is_hot_reload(self) -> None:
        assert reload_class_for_path("daemon.heartbeat") == "applied"
        item = next(i for i in build_catalog() if i.path == "daemon.heartbeat")
        assert item.reload_class == "applied"
        assert item.env_override == "HIVE_HEARTBEAT"

    def test_sections_cover_nested_models(self) -> None:
        names = {s.name for s in list_sections()}
        for expected in ("daemon", "economy", "model", "server", "approval", "guardrails"):
            assert expected in names
        # Must not inherit Pydantic BaseModel's mkdocs docstring.
        for section in list_sections():
            assert "Usage Documentation" not in section.description
            assert "../concepts/models.md" not in section.description

    def test_env_override_helper(self) -> None:
        assert env_override_for_path("daemon.budget_usd") == "HIVE_BUDGET_USD"
        assert env_override_for_path("profiles_dir") == "HIVE_PROFILES_DIR"
        assert env_override_for_path("daemon.cycle_timeout") is None

    def test_resolve_section_returns_children(self) -> None:
        resolved = resolve_path("daemon")
        assert isinstance(resolved, list)
        assert any(item.path == "daemon.budget_usd" for item in resolved)

    def test_explain_payload_leaf(self) -> None:
        cfg = HiveConfig()
        cfg.daemon.budget_usd = 12.5
        payload = explain_payload("daemon.budget_usd", cfg)
        assert payload["path"] == "daemon.budget_usd"
        assert payload["current"] == 12.5
        assert payload["default"] == 0.0
        assert payload["type"] == "float"
        assert payload["reload_class"] == "restart_required"
        assert payload["env_override"] == "HIVE_BUDGET_USD"
        assert payload["source"] == "default"

    def test_value_source_file_env_default(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        hive_dir = tmp_path / ".hive"
        hive_dir.mkdir()
        (hive_dir / "config.yaml").write_text("daemon:\n  budget_usd: 3.0\n")
        assert value_source("daemon.budget_usd", hive_dir) == "file"
        assert value_source("daemon.heartbeat", hive_dir) == "default"
        monkeypatch.setenv("HIVE_BUDGET_USD", "9")
        assert value_source("daemon.budget_usd", hive_dir) == "env"


class TestExplainCli:
    def test_explain_lists_sections(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["config", "--explain"])
        assert result.exit_code == 0
        assert "Config sections:" in result.output
        assert "daemon" in result.output
        assert "daemon.budget_usd" in result.output

    def test_explain_leaf_detail(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "--explain", "daemon.budget_usd"])
        assert result.exit_code == 0
        out = result.output
        assert "daemon.budget_usd" in out
        assert "Current:" in out
        assert "Default:" in out
        assert "Source:" in out
        assert "Type:" in out
        assert "float" in out
        assert "Reload class:" in out
        assert "restart_required" in out
        assert "HIVE_BUDGET_USD" in out

    def test_explain_source_from_file(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        cfg = load_effective_config(in_tmp_cwd / ".hive")
        cfg.daemon.budget_usd = 4.5
        cfg.save(in_tmp_cwd / ".hive")
        result = runner.invoke(app, ["config", "--explain", "daemon.budget_usd", "--json"])
        assert result.exit_code == 0
        assert _json_stdout(result)["source"] == "file"

    def test_explain_source_from_env(
        self, in_tmp_cwd: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _init(in_tmp_cwd)
        monkeypatch.setenv("HIVE_BUDGET_USD", "11")
        result = runner.invoke(app, ["config", "--explain", "daemon.budget_usd", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        assert data["source"] == "env"
        assert data["current"] == 11.0

    def test_explain_reflects_persisted_current(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        cfg = load_effective_config(in_tmp_cwd / ".hive")
        cfg.daemon.budget_usd = 7.25
        cfg.save(in_tmp_cwd / ".hive")
        result = runner.invoke(app, ["config", "--explain", "daemon.budget_usd"])
        assert result.exit_code == 0
        assert "7.25" in result.output

    def test_explain_section_lists_keys(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["config", "--explain", "daemon"])
        assert result.exit_code == 0
        assert "daemon.budget_usd" in result.output
        assert "daemon.heartbeat" in result.output

    def test_explain_unknown_exits_1(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["config", "--explain", "nope.missing"])
        assert result.exit_code == 1
        assert "unknown" in result.output.lower()

    def test_explain_json_sections(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["config", "--explain", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        assert "sections" in data
        names = {row["name"] for row in data["sections"]}
        assert "daemon" in names

    def test_explain_json_leaf(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["config", "--explain", "daemon.budget_usd", "--json"])
        assert result.exit_code == 0
        data = _json_stdout(result)
        assert data["path"] == "daemon.budget_usd"
        assert data["type"] == "float"
        assert data["reload_class"] == "restart_required"
        assert data["env_override"] == "HIVE_BUDGET_USD"
        assert data["source"] in {"default", "file", "env"}
        assert "default" in data
        assert "current" in data
        assert "description" in data

    def test_explain_json_redacts_api_key(self, in_tmp_cwd: Path) -> None:
        from hive.cli.jsonio import REDACTED

        _init(in_tmp_cwd)
        cfg = HiveConfig.load(in_tmp_cwd / ".hive")
        cfg.server.api_key = "super-secret-key"
        cfg.save(in_tmp_cwd / ".hive")
        result = runner.invoke(app, ["config", "--explain", "server.api_key", "--json"])
        assert result.exit_code == 0
        assert "super-secret-key" not in result.output
        data = _json_stdout(result)
        assert data["current"] == REDACTED

    def test_explain_text_redacts_api_key(self, in_tmp_cwd: Path) -> None:
        from hive.cli.jsonio import REDACTED

        _init(in_tmp_cwd)
        cfg = HiveConfig.load(in_tmp_cwd / ".hive")
        cfg.server.api_key = "super-secret-key"
        cfg.save(in_tmp_cwd / ".hive")
        result = runner.invoke(app, ["config", "--explain", "server.api_key"])
        assert result.exit_code == 0, result.output
        assert "super-secret-key" not in result.output
        assert REDACTED in result.output

    def test_explain_json_unknown(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["config", "--explain", "nope.missing", "--json"])
        assert result.exit_code == 1
        assert result.stdout == ""
        assert "unknown" in _json_stderr(result)["error"].lower()

    def test_explain_conflicts_with_validate(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["config", "--explain", "--validate"])
        assert result.exit_code == 1
        assert "exactly one" in result.output.lower()
