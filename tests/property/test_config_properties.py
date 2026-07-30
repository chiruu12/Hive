"""Property-based tests: config patch flattening and deep-merge invariants.

``flatten_patch_keys`` is checked for navigability, completeness, and a
flatten/unflatten round-trip over arbitrary nested dicts. ``apply_config_patch``
is checked against an independent reference merge (siblings preserved), and
unknown keys at any depth must always be rejected.
"""

from __future__ import annotations

import copy
import string
import tempfile
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import assume, given, settings
from hypothesis import strategies as st

from hive.config import (
    ApprovalConfig,
    DaemonConfig,
    EconomyConfig,
    GuardrailConfig,
    HiveConfig,
    MemoryConfig,
    ModelConfig,
    PluginsConfig,
    RetentionConfig,
    ServerConfig,
    SufferingConfig,
    ToolsConfig,
    apply_config_patch,
    flatten_patch_keys,
)

_KEY = st.text(alphabet=string.ascii_lowercase + string.digits + "_", min_size=1, max_size=10)
_LEAF = st.one_of(
    st.text(alphabet=string.ascii_letters + string.digits, max_size=12),
    st.integers(min_value=-(10**6), max_value=10**6),
    st.booleans(),
    st.none(),
    st.lists(st.integers(min_value=-100, max_value=100), max_size=3),
)
_NESTED = st.recursive(_LEAF, lambda children: st.dictionaries(_KEY, children, max_size=5))
_PATCH_DICT = st.dictionaries(_KEY, _NESTED, max_size=6)

_PATH_CHARS = string.ascii_lowercase + string.digits + "-_/"
# Values that pass HiveConfig validation and round-trip through pydantic
# unchanged (ints/bools/strs only -- floats and coercible forms are excluded so
# the post-validation equality check in apply_config_patch is exercised, not
# tripped).
_DAEMON_PATCH = st.fixed_dictionaries(
    {},
    optional={
        "heartbeat": st.integers(min_value=1, max_value=10_000),
        "max_retries": st.integers(min_value=0, max_value=100),
        "cycle_timeout": st.integers(min_value=0, max_value=10_000),
        "max_concurrent_agents": st.integers(min_value=1, max_value=64),
        "budget_tokens": st.integers(min_value=0, max_value=10**9),
        "pursuit_resume": st.booleans(),
        "max_steps_policy": st.sampled_from(["continue", "abandon"]),
    },
)
_MODEL_PATCH = st.fixed_dictionaries(
    {},
    optional={
        "default_model": st.text(
            alphabet=string.ascii_lowercase + string.digits + "-:.", min_size=1, max_size=20
        ),
        "max_tokens": st.integers(min_value=1, max_value=100_000),
    },
)
_APPROVAL_PATCH = st.fixed_dictionaries(
    {},
    optional={
        "enabled": st.booleans(),
        "timeout_cycles": st.integers(min_value=0, max_value=100),
    },
)
_GUARDRAILS_PATCH = st.fixed_dictionaries(
    {},
    optional={
        "enabled": st.booleans(),
        "pii": st.booleans(),
        "prompt_injection": st.booleans(),
        "pii_action": st.sampled_from(["flag", "redact", "block"]),
        "injection_action": st.sampled_from(["flag", "redact", "block"]),
    },
)
_CONFIG_PATCH = st.fixed_dictionaries(
    {},
    optional={
        "daemon": _DAEMON_PATCH,
        "model": _MODEL_PATCH,
        "approval": _APPROVAL_PATCH,
        "guardrails": _GUARDRAILS_PATCH,
        "logs_dir": st.text(alphabet=_PATH_CHARS, min_size=1, max_size=20),
        "profiles_dir": st.text(alphabet=_PATH_CHARS, max_size=20),
        "event_log_fsync": st.booleans(),
        "seed": st.integers(min_value=0, max_value=10**9),
    },
)

_SECTION_MODELS: dict[str, set[str]] = {
    "suffering": set(SufferingConfig.model_fields),
    "economy": set(EconomyConfig.model_fields),
    "daemon": set(DaemonConfig.model_fields),
    "memory": set(MemoryConfig.model_fields),
    "model": set(ModelConfig.model_fields),
    "approval": set(ApprovalConfig.model_fields),
    "guardrails": set(GuardrailConfig.model_fields),
    "tools": set(ToolsConfig.model_fields),
    "plugins": set(PluginsConfig.model_fields),
    "retention": set(RetentionConfig.model_fields),
    "server": set(ServerConfig.model_fields),
}


def _leaf_count(data: dict[str, Any]) -> int:
    return sum(_leaf_count(v) if isinstance(v, dict) else 1 for v in data.values())


def _navigate(data: dict[str, Any], path: str) -> Any:
    node: Any = data
    for part in path.split("."):
        node = node[part]
    return node


def _contains_empty_dict(data: dict[str, Any]) -> bool:
    return any(
        isinstance(value, dict) and (not value or _contains_empty_dict(value))
        for value in data.values()
    )


def _reference_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Independent deep-merge used as the reference model for apply_config_patch."""
    merged = copy.deepcopy(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _reference_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _fresh_hive_dir() -> Path:
    """Isolated config directory per generated example (no fixture scoping)."""
    return Path(tempfile.mkdtemp(prefix="hive-config-property-"))


class TestFlattenPatchKeys:
    @given(patch=_PATCH_DICT)
    @settings(max_examples=100)
    def test_paths_navigate_to_leaves_and_cover_all(self, patch: dict[str, Any]) -> None:
        """Every dot-path resolves to a non-dict leaf, and no leaf is missed."""
        paths = flatten_patch_keys(patch)
        assert len(paths) == _leaf_count(patch)
        for path in paths:
            assert not isinstance(_navigate(patch, path), dict)

    @given(patch=_PATCH_DICT)
    @settings(max_examples=100)
    def test_flatten_rebuild_round_trip(self, patch: dict[str, Any]) -> None:
        """patch -> dot-paths -> rebuild == original structure.

        Empty nested dicts are assumed away: ``{"a": {}}`` contributes no
        dot-path (a known, intended flatten semantic), so it cannot round-trip.
        """
        assume(not _contains_empty_dict(patch))
        rebuilt: dict[str, Any] = {}
        for path in flatten_patch_keys(patch):
            node = rebuilt
            parts = path.split(".")
            for part in parts[:-1]:
                nxt = node.setdefault(part, {})
                assert isinstance(nxt, dict)
                node = nxt
            node[parts[-1]] = _navigate(patch, path)
        assert rebuilt == patch


class TestApplyConfigPatch:
    @given(base=_CONFIG_PATCH, patch=_CONFIG_PATCH)
    @settings(max_examples=30, deadline=None)
    def test_deep_merge_matches_reference_and_preserves_siblings(
        self, base: dict[str, Any], patch: dict[str, Any]
    ) -> None:
        hive_dir = _fresh_hive_dir()
        if base:
            (hive_dir / "config.yaml").write_text(yaml.dump(base))

        data, reload_status = apply_config_patch(hive_dir, copy.deepcopy(patch))

        assert data == _reference_merge(base, patch)
        assert set(reload_status) == flatten_patch_keys(patch)
        assert set(reload_status.values()) <= {"applied", "restart_required"}
        # Sibling preservation: any base leaf the patch did not touch survives.
        for path in flatten_patch_keys(base) - flatten_patch_keys(patch):
            assert _navigate(data, path) == _navigate(base, path)

    @given(
        key=_KEY.filter(lambda k: k not in HiveConfig.model_fields),
        value=_LEAF,
    )
    @settings(max_examples=50, deadline=None)
    def test_unknown_top_level_key_rejected(self, key: str, value: Any) -> None:
        with pytest.raises(ValueError, match="unknown config key"):
            apply_config_patch(_fresh_hive_dir(), {key: value})

    @given(
        section=st.sampled_from(sorted(_SECTION_MODELS)),
        key=_KEY,
        value=_LEAF,
    )
    @settings(max_examples=50, deadline=None)
    def test_unknown_nested_key_rejected(self, section: str, key: str, value: Any) -> None:
        assume(key not in _SECTION_MODELS[section])
        with pytest.raises(ValueError, match="unknown config key"):
            apply_config_patch(_fresh_hive_dir(), {section: {key: value}})
