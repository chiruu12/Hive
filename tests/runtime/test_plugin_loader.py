"""Tests for PluginLoader — dynamic Toolkit discovery from directories."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hive.runtime.plugin_loader import PluginLoader


def _write_plugin(path: Path, content: str) -> Path:
    path.write_text(content)
    return path


@pytest.fixture
def plugin_dir(tmp_path: Path) -> Path:
    d = tmp_path / "plugins"
    d.mkdir()
    return d


class TestPluginDiscovery:
    def test_discovers_toolkit_subclass(self, plugin_dir: Path) -> None:
        _write_plugin(
            plugin_dir / "greeting.py",
            """
from hive.tools import Toolkit, tool

class GreetingToolkit(Toolkit):
    @tool()
    def greet(self, name: str) -> str:
        return f"Hello, {name}!"
""",
        )
        loader = PluginLoader([plugin_dir])
        found = loader.discover()
        assert len(found) == 1
        assert found[0].__name__ == "GreetingToolkit"
        assert loader.loaded_count == 1

    def test_skips_underscore_prefixed(self, plugin_dir: Path) -> None:
        _write_plugin(
            plugin_dir / "_internal.py",
            """
from hive.tools import Toolkit, tool

class InternalToolkit(Toolkit):
    @tool()
    def secret(self) -> str:
        return "hidden"
""",
        )
        loader = PluginLoader([plugin_dir])
        found = loader.discover()
        assert len(found) == 0

    def test_ignores_non_toolkit_classes(self, plugin_dir: Path) -> None:
        _write_plugin(
            plugin_dir / "helper.py",
            """
class SomeHelper:
    pass

class AnotherClass:
    def do_stuff(self):
        pass
""",
        )
        loader = PluginLoader([plugin_dir])
        found = loader.discover()
        assert len(found) == 0

    def test_bad_plugin_logs_warning(
        self,
        plugin_dir: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import sys

        _write_plugin(plugin_dir / "broken.py", "raise RuntimeError('boom')")

        loader = PluginLoader([plugin_dir])
        found = loader.discover()
        assert len(found) == 0
        assert "Failed to load plugin broken.py" in caplog.text
        # The half-initialized module must not linger in sys.modules.
        assert not any(m.startswith("hive_plugin_broken_") for m in sys.modules)

    def test_same_file_not_loaded_twice(self, plugin_dir: Path) -> None:
        _write_plugin(
            plugin_dir / "once.py",
            """
from hive.tools import Toolkit, tool

class OnceToolkit(Toolkit):
    @tool()
    def ping(self) -> str:
        return "pong"
""",
        )
        loader = PluginLoader([plugin_dir])
        first = loader.discover()
        second = loader.discover()
        assert len(first) == 1
        assert len(second) == 0
        assert loader.loaded_count == 1

    def test_hot_reload_finds_new_files(self, plugin_dir: Path) -> None:
        _write_plugin(
            plugin_dir / "first.py",
            """
from hive.tools import Toolkit, tool

class FirstToolkit(Toolkit):
    @tool()
    def one(self) -> str:
        return "1"
""",
        )
        loader = PluginLoader([plugin_dir])
        first = loader.discover()
        assert len(first) == 1

        _write_plugin(
            plugin_dir / "second.py",
            """
from hive.tools import Toolkit, tool

class SecondToolkit(Toolkit):
    @tool()
    def two(self) -> str:
        return "2"
""",
        )
        second = loader.discover()
        assert len(second) == 1
        assert second[0].__name__ == "SecondToolkit"
        assert loader.loaded_count == 2

    def test_missing_directory_is_safe(self, tmp_path: Path) -> None:
        loader = PluginLoader([tmp_path / "nonexistent"])
        found = loader.discover()
        assert len(found) == 0

    @pytest.mark.parametrize("allowlist_entry", ["first", "first.py"])
    def test_allowlist_filters_by_exact_stem_or_name(
        self,
        plugin_dir: Path,
        allowlist_entry: str,
    ) -> None:
        for name, cls in (("first", "FirstToolkit"), ("second", "SecondToolkit")):
            _write_plugin(
                plugin_dir / f"{name}.py",
                f"""
from hive.tools import Toolkit, tool

class {cls}(Toolkit):
    @tool()
    def f(self) -> str:
        return "x"
""",
            )
        loader = PluginLoader([plugin_dir], allowlist=[allowlist_entry])
        found = loader.discover()
        assert [t.__name__ for t in found] == ["FirstToolkit"]

    def test_disabled_loader_loads_nothing(self, plugin_dir: Path) -> None:
        _write_plugin(
            plugin_dir / "any.py",
            """
from hive.tools import Toolkit, tool

class AnyToolkit(Toolkit):
    @tool()
    def f(self) -> str:
        return "x"
""",
        )
        loader = PluginLoader([plugin_dir], enabled=False)
        assert loader.discover() == []
        assert loader.loaded_count == 0

    def test_first_load_warns_about_code_execution(
        self, plugin_dir: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        _write_plugin(
            plugin_dir / "warned.py",
            """
from hive.tools import Toolkit, tool

class WarnedToolkit(Toolkit):
    @tool()
    def f(self) -> str:
        return "x"
""",
        )
        loader = PluginLoader([plugin_dir])
        loader.discover()
        assert "Executing plugin code" in caplog.text

    def test_multiple_toolkits_in_one_file(
        self,
        plugin_dir: Path,
    ) -> None:
        _write_plugin(
            plugin_dir / "multi.py",
            """
from hive.tools import Toolkit, tool

class AlphaToolkit(Toolkit):
    @tool()
    def alpha(self) -> str:
        return "a"

class BetaToolkit(Toolkit):
    @tool()
    def beta(self) -> str:
        return "b"
""",
        )
        loader = PluginLoader([plugin_dir])
        found = loader.discover()
        assert len(found) == 2
        names = {t.__name__ for t in found}
        assert names == {"AlphaToolkit", "BetaToolkit"}


class TestPluginValidation:
    _PLUGIN = """
from hive.tools import Toolkit, tool

class {class_name}(Toolkit):
    @tool()
    def origin(self) -> str:
        return {origin!r}
"""

    @pytest.mark.parametrize(
        "allowlist",
        [
            ["SafeToolkit", "../unsafe"],
            ["SafeToolkit", "SafeToolkit.py"],
        ],
    )
    def test_invalid_allowlist_fails_closed(
        self,
        plugin_dir: Path,
        allowlist: list[str],
    ) -> None:
        _write_plugin(
            plugin_dir / "SafeToolkit.py",
            self._PLUGIN.format(class_name="SafeToolkit", origin="safe"),
        )

        loader = PluginLoader([plugin_dir], allowlist=allowlist)

        assert loader.discover() == []
        assert loader.loaded_count == 0
        assert loader.validate()

    def test_canonical_directory_alias_is_loaded_once(self, plugin_dir: Path) -> None:
        _write_plugin(
            plugin_dir / "once.py",
            self._PLUGIN.format(class_name="OnceToolkit", origin="once"),
        )
        directory_alias = plugin_dir / ".." / plugin_dir.name

        loader = PluginLoader([directory_alias, plugin_dir])

        assert [toolkit.__name__ for toolkit in loader.discover()] == ["OnceToolkit"]
        assert loader.loaded_count == 1

    def test_duplicate_module_names_are_rejected(
        self,
        plugin_dir: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        second_dir = plugin_dir.parent / "second-plugins"
        second_dir.mkdir()
        _write_plugin(
            plugin_dir / "duplicate.py",
            self._PLUGIN.format(class_name="FirstToolkit", origin="first"),
        )
        _write_plugin(
            second_dir / "duplicate.py",
            self._PLUGIN.format(class_name="SecondToolkit", origin="second"),
        )

        loader = PluginLoader([plugin_dir, second_dir])

        assert loader.discover() == []
        assert "duplicate plugin module name 'duplicate'" in caplog.text

    def test_duplicate_toolkit_name_rejects_later_module(
        self,
        plugin_dir: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        for filename, origin in (("a.py", "first"), ("b.py", "second")):
            _write_plugin(
                plugin_dir / filename,
                self._PLUGIN.format(class_name="SharedToolkit", origin=origin),
            )

        loader = PluginLoader([plugin_dir])
        found = loader.discover()

        assert [toolkit.__name__ for toolkit in found] == ["SharedToolkit"]
        assert "duplicate Toolkit class name(s): SharedToolkit" in caplog.text

    def test_symlink_plugin_is_rejected_without_execution(
        self,
        plugin_dir: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        marker = tmp_path / "executed"
        outside_plugin = _write_plugin(
            tmp_path / "outside.py",
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n",
        )
        try:
            (plugin_dir / "linked.py").symlink_to(outside_plugin)
        except (NotImplementedError, OSError):
            pytest.skip("symbolic links are not available on this platform")

        loader = PluginLoader([plugin_dir])

        assert loader.discover() == []
        assert not marker.exists()
        assert "plugin file must not be a symbolic link" in caplog.text

    @pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits required")
    def test_group_writable_plugin_is_rejected_without_execution(
        self,
        plugin_dir: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        marker = tmp_path / "executed"
        plugin = _write_plugin(
            plugin_dir / "writable.py",
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n",
        )
        plugin.chmod(0o664)

        loader = PluginLoader([plugin_dir])

        assert loader.discover() == []
        assert not marker.exists()
        assert "must not be group/world-writable" in caplog.text


class TestPluginConfigWiring:
    """Daemon reads ``plugins.enabled`` from config; opt-in path must still load."""

    _PLUGIN = """
from hive.tools import Toolkit, tool

class WiredToolkit(Toolkit):
    @tool()
    def ping(self) -> str:
        return "pong"
"""

    def test_default_config_disables_daemon_plugin_discovery(self, tmp_path: Path) -> None:
        from hive.config import HiveConfig
        from hive.daemon.loop import HiveDaemon
        from hive.daemon.setup import initialize_hive

        initialize_hive(tmp_path)
        plugins_dir = tmp_path / ".hive" / "plugins"
        plugins_dir.mkdir()
        (plugins_dir / "wired.py").write_text(self._PLUGIN)

        assert HiveConfig().plugins.enabled is False
        daemon = HiveDaemon(tmp_path / ".hive", heartbeat=0, logs_dir=tmp_path / "logs")
        assert daemon._plugin_loader._enabled is False
        assert daemon._plugin_loader.discover() == []

    def test_enabled_config_loads_plugins_in_daemon(self, tmp_path: Path) -> None:
        from hive.config import HiveConfig
        from hive.daemon.loop import HiveDaemon
        from hive.daemon.setup import initialize_hive

        initialize_hive(tmp_path)
        plugins_dir = tmp_path / ".hive" / "plugins"
        plugins_dir.mkdir()
        (plugins_dir / "wired.py").write_text(self._PLUGIN)

        cfg = HiveConfig()
        cfg.plugins.enabled = True
        cfg.save(tmp_path / ".hive")

        daemon = HiveDaemon(tmp_path / ".hive", heartbeat=0, logs_dir=tmp_path / "logs")
        assert daemon._plugin_loader._enabled is True
        found = daemon._plugin_loader.discover()
        assert len(found) == 1
        assert found[0].__name__ == "WiredToolkit"
