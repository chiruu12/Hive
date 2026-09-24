"""Regression: lifecycle.spawn_agent wires the same safety knobs as daemon/server."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import hive.config as config_mod
from hive.config import ApprovalConfig, DaemonConfig, GuardrailConfig, HiveConfig
from hive.runtime.types import TaskResult, TaskStatus


def _patch_spawn_deps(
    monkeypatch: pytest.MonkeyPatch,
    *,
    cfg: HiveConfig,
    captured: dict[str, Any],
    run_status: TaskStatus = TaskStatus.COMPLETED,
) -> None:
    from hive.daemon import lifecycle

    monkeypatch.setattr(config_mod, "get_config", lambda: cfg)

    class FakeAgent:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured.update(kwargs)

        async def run(self, task: Any) -> TaskResult:
            return TaskResult(
                task_id=getattr(task, "id", "t"),
                status=run_status,
                output="ok" if run_status is TaskStatus.COMPLETED else "Awaiting approval",
                approval_ids=["ap-1"] if run_status is TaskStatus.WAITING_APPROVAL else [],
            )

    class FakeStore:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.saved: list[Any] = []
            captured["store"] = self

        async def save_agent(self, state: Any) -> None:
            self.saved.append(state)

    monkeypatch.setattr(lifecycle, "Agent", FakeAgent)
    monkeypatch.setattr(lifecycle, "HiveStore", FakeStore)
    monkeypatch.setattr(
        lifecycle,
        "create_runtime_provider",
        lambda model: MagicMock(name="provider"),
    )


class TestSpawnAgentSafetyWiring:
    def test_passes_guardrails_approval_and_timeout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from hive.agents.approval import StoreApprovalGate
        from hive.daemon import lifecycle
        from hive.runtime.guardrails import GuardrailPipeline

        monkeypatch.chdir(tmp_path)
        (tmp_path / ".hive").mkdir()

        cfg = HiveConfig(
            daemon=DaemonConfig(tool_timeout=12.5),
            approval=ApprovalConfig(enabled=True),
            guardrails=GuardrailConfig(enabled=True),
        )
        captured: dict[str, Any] = {}
        _patch_spawn_deps(monkeypatch, cfg=cfg, captured=captured)

        state = lifecycle.spawn_agent("coder", task="do a thing")
        assert state.name == "coder"
        assert captured.get("tool_timeout") == 12.5
        assert isinstance(captured.get("guardrails"), GuardrailPipeline)
        assert isinstance(captured.get("approval_gate"), StoreApprovalGate)
        assert captured.get("agent_id") == state.agent_id

    def test_disabled_safety_stays_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from hive.daemon import lifecycle

        monkeypatch.chdir(tmp_path)
        (tmp_path / ".hive").mkdir()

        cfg = HiveConfig(
            daemon=DaemonConfig(tool_timeout=60.0),
            approval=ApprovalConfig(enabled=False),
            guardrails=GuardrailConfig(enabled=False),
        )
        captured: dict[str, Any] = {}
        _patch_spawn_deps(monkeypatch, cfg=cfg, captured=captured)

        lifecycle.spawn_agent("coder", task="do a thing")
        assert captured.get("approval_gate") is None
        assert captured.get("tool_timeout") == 60.0

    def test_comms_toolkit_wired_with_store(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """spawn_agent must pass HiveStore into CommsToolkit (not demo None)."""
        from hive.daemon import lifecycle
        from hive.tools.comms import CommsToolkit

        monkeypatch.chdir(tmp_path)
        (tmp_path / ".hive").mkdir()

        cfg = HiveConfig(
            daemon=DaemonConfig(tool_timeout=60.0),
            approval=ApprovalConfig(enabled=False),
            guardrails=GuardrailConfig(enabled=False),
        )
        captured: dict[str, Any] = {}
        _patch_spawn_deps(monkeypatch, cfg=cfg, captured=captured)

        lifecycle.spawn_agent("coder", task="do a thing")
        toolkits = captured.get("toolkits") or []
        comms = [tk for tk in toolkits if isinstance(tk, CommsToolkit)]
        assert len(comms) == 1
        assert comms[0]._store is not None

    def test_waiting_approval_persists_waiting_status(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from hive.agents.state import AgentStatus
        from hive.daemon import lifecycle

        monkeypatch.chdir(tmp_path)
        (tmp_path / ".hive").mkdir()

        cfg = HiveConfig(
            daemon=DaemonConfig(tool_timeout=12.5),
            approval=ApprovalConfig(enabled=True),
            guardrails=GuardrailConfig(enabled=False),
        )
        captured: dict[str, Any] = {}
        _patch_spawn_deps(
            monkeypatch,
            cfg=cfg,
            captured=captured,
            run_status=TaskStatus.WAITING_APPROVAL,
        )

        state = lifecycle.spawn_agent("coder", task="gated work")
        assert state.status == AgentStatus.WAITING
        assert state.current_task == "gated work"
        store = captured["store"]
        assert store.saved
        assert store.saved[-1].status == AgentStatus.WAITING
        assert store.saved[-1].current_task == "gated work"
        # Residual: sync spawn parks WAITING but does not resume in-process;
        # daemon park gate + hive approve continue the work.
