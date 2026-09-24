"""Contracts for shared profile path and source resolution."""

from pathlib import Path

import pytest

from hive.agents.profile import (
    profile_directory_info,
    resolve_profiles_dir,
    secure_config_template_path,
)


def test_project_profiles_resolve_from_hive_root_not_process_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    hive_dir = project / ".hive"
    profiles = project / "profiles"
    hive_dir.mkdir(parents=True)
    profiles.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    info = profile_directory_info(hive_dir)

    assert info.path == profiles
    assert info.source == "project"
    assert resolve_profiles_dir(hive_dir) == profiles


def test_relative_profiles_override_is_rooted_at_project(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    hive_dir = project / ".hive"
    hive_dir.mkdir(parents=True)
    (hive_dir / "config.yaml").write_text("profiles_dir: custom/profiles\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    info = profile_directory_info(hive_dir)

    assert info.path == project / "custom" / "profiles"
    assert info.source == "config"


def test_secure_template_is_package_accessible_and_copyable(tmp_path: Path) -> None:
    template = secure_config_template_path()
    copied = tmp_path / "_secure.yaml.example"
    copied.write_bytes(template.read_bytes())

    assert template.name == "_secure.yaml.example"
    assert copied.read_text().startswith("# Secure production config template")
