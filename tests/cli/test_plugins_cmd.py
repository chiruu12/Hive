"""Tests for ``hive plugins`` list / validate / new."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hive.cli.main import app
from hive.cli.plugins_cmd import (
    TRUST_NOTE,
    plugin_class_name,
    scaffold_plugin,
    validate_plugin_name,
)

runner = CliRunner()


@pytest.fixture
def in_tmp_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _init(in_tmp_cwd: Path) -> Path:
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0
    return in_tmp_cwd / ".hive"


def _write_config(hive_dir: Path, body: str) -> None:
    (hive_dir / "config.yaml").write_text(body)


class TestHelpers:
    def test_validate_plugin_name_accepts_identifiers(self) -> None:
        assert validate_plugin_name("calculator") is None
        assert validate_plugin_name("my_plugin") is None

    def test_validate_plugin_name_rejects_bad(self) -> None:
        assert validate_plugin_name("") is not None
        assert validate_plugin_name("_hidden") is not None
        assert validate_plugin_name("calculator.py") is not None
        assert validate_plugin_name("my-plugin") is not None

    def test_plugin_class_name(self) -> None:
        assert plugin_class_name("calculator") == "CalculatorToolkit"
        assert plugin_class_name("my_plugin") == "MyPluginToolkit"

    def test_scaffold_plugin_writes_toolkit(self, tmp_path: Path) -> None:
        path = scaffold_plugin("calculator", tmp_path / "plugins")
        text = path.read_text()
        assert "class CalculatorToolkit(Toolkit)" in text
        assert "full process privileges" in text.lower()
        assert "from hive import Toolkit, tool" in text
        assert path.name == "calculator.py"


class TestPluginsList:
    def test_requires_init(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["plugins", "list"])
        assert result.exit_code == 1
        assert "init" in result.output.lower()

    def test_list_empty(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["plugins", "list"])
        assert result.exit_code == 0
        assert "no plugin" in result.output.lower()
        assert "full process privileges" in result.output.lower()

    def test_list_json(self, in_tmp_cwd: Path) -> None:
        hive = _init(in_tmp_cwd)
        plugins = hive / "plugins"
        plugins.mkdir()
        body = "from hive import Toolkit, tool\n\nclass X(Toolkit):\n    pass\n"
        (plugins / "demo.py").write_text(body)
        digest = hashlib.sha256(body.encode()).hexdigest()

        result = runner.invoke(app, ["plugins", "list", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["enabled"] is False
        assert data["trust_note"] == TRUST_NOTE
        assert len(data["plugins"]) == 1
        assert data["plugins"][0]["name"] == "demo"
        assert data["plugins"][0]["sha256"] == digest
        assert data["plugins"][0]["allowlisted"] is False

    def test_list_malformed_pin_not_allowlisted(self, in_tmp_cwd: Path) -> None:
        """CLI must not mark a stem allowlisted when the pin is loader-invalid."""
        hive = _init(in_tmp_cwd)
        plugins = hive / "plugins"
        plugins.mkdir()
        (plugins / "demo.py").write_text(
            "from hive import Toolkit, tool\n\nclass DemoToolkit(Toolkit):\n    pass\n"
        )
        _write_config(
            hive,
            "plugins:\n  enabled: false\n  allowlist:\n    - demo:sha256=not-a-valid-digest\n",
        )
        result = runner.invoke(app, ["plugins", "list", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["plugins"][0]["name"] == "demo"
        assert data["plugins"][0]["allowlisted"] is False
        assert data["plugins"][0]["pinned"] is False


class TestPluginsValidate:
    def test_validate_disabled_ok(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["plugins", "validate", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["status"] == "ok"
        assert data["enabled"] is False
        assert data["errors"] == []
        assert any("plugins.enabled is false" in w for w in data["warnings"])
        assert "full process privileges" in data["trust_note"].lower()

    def test_validate_enabled_empty_allowlist_fails(self, in_tmp_cwd: Path) -> None:
        hive = _init(in_tmp_cwd)
        _write_config(hive, "plugins:\n  enabled: true\n")
        result = runner.invoke(app, ["plugins", "validate", "--json"])
        assert result.exit_code == 1
        data = json.loads(result.output)
        assert data["status"] == "fail"
        assert any("allowlist is empty" in e for e in data["errors"])

    def test_validate_enabled_unpinned_warns(self, in_tmp_cwd: Path) -> None:
        hive = _init(in_tmp_cwd)
        plugins = hive / "plugins"
        plugins.mkdir()
        (plugins / "demo.py").write_text(
            "from hive import Toolkit, tool\n\nclass DemoToolkit(Toolkit):\n    pass\n"
        )
        _write_config(
            hive,
            "plugins:\n  enabled: true\n  allowlist:\n    - demo\n",
        )
        result = runner.invoke(app, ["plugins", "validate", "--json"])
        assert result.exit_code == 2
        data = json.loads(result.output)
        assert data["status"] == "warn"
        assert any("sha256-pinned" in w for w in data["warnings"])

    def test_validate_malformed_pin_fails(self, in_tmp_cwd: Path) -> None:
        hive = _init(in_tmp_cwd)
        plugins = hive / "plugins"
        plugins.mkdir()
        (plugins / "demo.py").write_text(
            "from hive import Toolkit, tool\n\nclass DemoToolkit(Toolkit):\n    pass\n"
        )
        _write_config(
            hive,
            "plugins:\n  enabled: true\n  allowlist:\n    - demo:sha256=xyz\n",
        )
        result = runner.invoke(app, ["plugins", "validate", "--json"])
        assert result.exit_code == 1
        data = json.loads(result.output)
        assert data["status"] == "fail"
        assert any("hash pin" in e for e in data["errors"])
        assert data["plugins"][0]["allowlisted"] is False

    def test_validate_does_not_import_plugin(self, in_tmp_cwd: Path) -> None:
        hive = _init(in_tmp_cwd)
        plugins = hive / "plugins"
        plugins.mkdir()
        (plugins / "boom.py").write_text("raise SystemExit('imported')\n")
        _write_config(
            hive,
            "plugins:\n  enabled: true\n  allowlist:\n    - boom\n",
        )
        result = runner.invoke(app, ["plugins", "validate", "--json"])
        # Must not execute the plugin module.
        assert "imported" not in result.output
        assert result.exit_code in {0, 2}
        data = json.loads(result.output)
        assert data["errors"] == [] or "imported" not in str(data)


class TestPluginsNew:
    def test_new_scaffolds_without_enabling(self, in_tmp_cwd: Path) -> None:
        hive = _init(in_tmp_cwd)
        result = runner.invoke(app, ["plugins", "new", "calculator"])
        assert result.exit_code == 0
        path = hive / "plugins" / "calculator.py"
        assert path.is_file()
        text = path.read_text()
        assert "class CalculatorToolkit(Toolkit)" in text
        assert "full process privileges" in result.output.lower()
        assert "plugins.enabled" in result.output
        # Must not flip the default.
        from hive.config import HiveConfig

        assert HiveConfig.load(hive).plugins.enabled is False

    def test_new_json_includes_pin(self, in_tmp_cwd: Path) -> None:
        hive = _init(in_tmp_cwd)
        result = runner.invoke(app, ["plugins", "new", "demo", "--json"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["name"] == "demo"
        assert data["enabled"] is False
        assert data["class_name"] == "DemoToolkit"
        assert data["sha256"]
        assert data["allowlist_pin"].startswith("demo:sha256=")
        assert (hive / "plugins" / "demo.py").is_file()
        assert "no sandbox" in data["trust_note"].lower()

    def test_new_rejects_existing(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        assert runner.invoke(app, ["plugins", "new", "demo"]).exit_code == 0
        result = runner.invoke(app, ["plugins", "new", "demo"])
        assert result.exit_code == 1
        assert "already exists" in result.output.lower()

    def test_new_force_overwrites(self, in_tmp_cwd: Path) -> None:
        hive = _init(in_tmp_cwd)
        runner.invoke(app, ["plugins", "new", "demo"])
        result = runner.invoke(app, ["plugins", "new", "demo", "--force"])
        assert result.exit_code == 0
        assert (hive / "plugins" / "demo.py").is_file()

    def test_new_rejects_invalid_name(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["plugins", "new", "bad-name"])
        assert result.exit_code == 1
