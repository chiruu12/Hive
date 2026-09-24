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
        loader = PluginLoader([plugin_dir], allowlist=["greeting"])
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
        loader = PluginLoader([plugin_dir], allowlist=["internal"])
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
        loader = PluginLoader([plugin_dir], allowlist=["helper"])
        found = loader.discover()
        assert len(found) == 0

    def test_bad_plugin_logs_warning(
        self,
        plugin_dir: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import sys

        _write_plugin(plugin_dir / "broken.py", "raise RuntimeError('boom')")

        loader = PluginLoader([plugin_dir], allowlist=["broken"])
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
        loader = PluginLoader([plugin_dir], allowlist=["once"])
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
        loader = PluginLoader([plugin_dir], allowlist=["first", "second"])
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
        loader = PluginLoader([tmp_path / "nonexistent"], allowlist=["any"])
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
        loader = PluginLoader([plugin_dir], allowlist=["warned"])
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
        loader = PluginLoader([plugin_dir], allowlist=["multi"])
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

        loader = PluginLoader([directory_alias, plugin_dir], allowlist=["once"])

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

        loader = PluginLoader([plugin_dir, second_dir], allowlist=["duplicate"])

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

        loader = PluginLoader([plugin_dir], allowlist=["a", "b"])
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

        loader = PluginLoader([plugin_dir], allowlist=["linked"])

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

        loader = PluginLoader([plugin_dir], allowlist=["writable"])

        assert loader.discover() == []
        assert not marker.exists()
        assert "must not be group/world-writable" in caplog.text


class TestFailClosedAllowlist:
    """An enabled loader with an empty allowlist must never load anything."""

    _PLUGIN = """
from hive.tools import Toolkit, tool

class ClosedToolkit(Toolkit):
    @tool()
    def f(self) -> str:
        return "x"
"""

    @pytest.mark.parametrize("allowlist", [None, []])
    def test_empty_allowlist_fails_closed_when_enabled(
        self,
        plugin_dir: Path,
        allowlist: list[str] | None,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        _write_plugin(plugin_dir / "closed.py", self._PLUGIN)

        loader = PluginLoader([plugin_dir], allowlist=allowlist, enabled=True)

        assert loader.discover() == []
        assert loader.loaded_count == 0
        errors = loader.validate()
        assert any("plugins.allowlist is empty" in error for error in errors)
        assert "plugins.allowlist is empty" in caplog.text

    def test_empty_allowlist_is_fine_when_disabled(self, plugin_dir: Path) -> None:
        _write_plugin(plugin_dir / "closed.py", self._PLUGIN)

        loader = PluginLoader([plugin_dir], enabled=False)

        assert loader.discover() == []
        assert loader.validate() == []


class TestHashPinnedAllowlist:
    _PLUGIN = """
from hive.tools import Toolkit, tool

class PinnedToolkit(Toolkit):
    @tool()
    def f(self) -> str:
        return "x"
"""

    @staticmethod
    def _pin(path: Path) -> str:
        import hashlib

        return f"{path.stem}:sha256={hashlib.sha256(path.read_bytes()).hexdigest()}"

    @pytest.mark.parametrize("with_suffix", [False, True])
    def test_matching_pin_loads(self, plugin_dir: Path, with_suffix: bool) -> None:
        plugin = _write_plugin(plugin_dir / "pinned.py", self._PLUGIN)
        entry = self._pin(plugin)
        if with_suffix:
            entry = entry.replace("pinned:sha256=", "pinned.py:sha256=")

        loader = PluginLoader([plugin_dir], allowlist=[entry])

        assert [t.__name__ for t in loader.discover()] == ["PinnedToolkit"]
        assert loader.validate() == []

    def test_mismatched_pin_is_rejected_without_execution(
        self,
        plugin_dir: Path,
        tmp_path: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        marker = tmp_path / "executed"
        _write_plugin(
            plugin_dir / "pinned.py",
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n",
        )
        stale_pin = f"pinned:sha256={'0' * 64}"

        loader = PluginLoader([plugin_dir], allowlist=[stale_pin])

        assert loader.discover() == []
        assert not marker.exists()
        assert "plugin file hash mismatch" in caplog.text
        assert any("hash mismatch" in e for e in loader.validate())

    def test_edited_file_breaks_existing_pin(
        self,
        plugin_dir: Path,
    ) -> None:
        plugin = _write_plugin(plugin_dir / "pinned.py", self._PLUGIN)
        original_pin = self._pin(plugin)
        loader = PluginLoader([plugin_dir], allowlist=[original_pin])
        assert len(loader.discover()) == 1

        _write_plugin(plugin_dir / "pinned.py", self._PLUGIN + "\n# tampered\n")
        fresh = PluginLoader([plugin_dir], allowlist=[original_pin])

        assert fresh.discover() == []
        assert any("hash mismatch" in e for e in fresh.validate())

    @pytest.mark.parametrize(
        "entry",
        [
            "pinned:sha256=",
            "pinned:sha256=xyz",
            "pinned:sha256=0" * 10,
            ":sha256=" + "0" * 64,
        ],
    )
    def test_malformed_pin_fails_closed(
        self,
        plugin_dir: Path,
        entry: str,
    ) -> None:
        _write_plugin(plugin_dir / "pinned.py", self._PLUGIN)

        loader = PluginLoader([plugin_dir], allowlist=[entry])

        assert loader.discover() == []
        assert loader.validate()


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits required")
class TestWorldWritableDirectory:
    _PLUGIN = """
from hive.tools import Toolkit, tool

class DirToolkit(Toolkit):
    @tool()
    def f(self) -> str:
        return "x"
"""

    @pytest.mark.parametrize("strict", [False, True])
    def test_world_writable_dir_is_rejected_without_execution(
        self,
        tmp_path: Path,
        strict: bool,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        plugin_dir = tmp_path / "plugins"
        plugin_dir.mkdir()
        marker = tmp_path / "executed"
        _write_plugin(
            plugin_dir / "dirplugin.py",
            f"from pathlib import Path\nPath({str(marker)!r}).touch()\n",
        )
        plugin_dir.chmod(0o777)

        loader = PluginLoader([plugin_dir], allowlist=["dirplugin"], strict=strict)

        try:
            assert loader.discover() == []
            assert not marker.exists()
            assert "must not be" in caplog.text and "world-writable" in caplog.text
        finally:
            plugin_dir.chmod(0o755)

    def test_group_writable_dir_allowed_unless_strict(
        self,
        tmp_path: Path,
    ) -> None:
        plugin_dir = tmp_path / "plugins"
        plugin_dir.mkdir()
        plugin = _write_plugin(plugin_dir / "dirplugin.py", self._PLUGIN)
        plugin.chmod(0o644)
        plugin_dir.chmod(0o775)

        try:
            relaxed = PluginLoader([plugin_dir], allowlist=["dirplugin"], strict=False)
            assert [t.__name__ for t in relaxed.discover()] == ["DirToolkit"]

            strict_loader = PluginLoader([plugin_dir], allowlist=["dirplugin"], strict=True)
            assert strict_loader.discover() == []
            assert any("group/world-writable" in e for e in strict_loader.validate())
        finally:
            plugin_dir.chmod(0o755)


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
        cfg.plugins.allowlist = ["wired"]
        cfg.save(tmp_path / ".hive")

        daemon = HiveDaemon(tmp_path / ".hive", heartbeat=0, logs_dir=tmp_path / "logs")
        assert daemon._plugin_loader._enabled is True
        found = daemon._plugin_loader.discover()
        assert len(found) == 1
        assert found[0].__name__ == "WiredToolkit"

    def test_enabled_config_without_allowlist_fails_closed_in_daemon(self, tmp_path: Path) -> None:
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
        assert daemon._plugin_loader.discover() == []
        errors = daemon._plugin_loader.validate()
        assert any("plugins.allowlist is empty" in error for error in errors)
