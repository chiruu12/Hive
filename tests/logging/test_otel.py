"""Tests for the OpenTelemetry exporter (mock backend -- no real OTLP server)."""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from hive.config import HiveConfig, ObservabilityConfig, classify_config_reload
from hive.daemon.hooks import HookRegistry
from hive.daemon.phase import CyclePhase
from hive.logging.otel import HOOK_EVENTS, OTelExporter
from hive.logging.trace import Span


class FakeSpan:
    """Duck-typed OTEL span recording every interaction."""

    def __init__(
        self,
        name: str,
        attributes: dict[str, Any] | None = None,
        context: Any = None,
        start_time: int | None = None,
    ) -> None:
        self.name = name
        self.attributes = dict(attributes or {})
        self.context = context
        self.start_time = start_time
        self.status: Any = None
        self.end_time: int | None = None
        self.ended = False
        self.fail_on_end = False

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[key] = value

    def set_status(self, status: Any) -> None:
        self.status = status

    def end(self, end_time: int | None = None) -> None:
        if self.fail_on_end:
            raise RuntimeError("span end blew up")
        self.ended = True
        self.end_time = end_time


class FakeTracer:
    """Duck-typed tracer; the mock backend spans are asserted against."""

    def __init__(self, *, fail: bool = False) -> None:
        self.spans: list[FakeSpan] = []
        self.fail = fail

    def start_span(self, name: str, **kwargs: Any) -> FakeSpan:
        if self.fail:
            raise RuntimeError("OTLP backend unreachable")
        span = FakeSpan(
            name,
            attributes=kwargs.get("attributes"),
            context=kwargs.get("context"),
            start_time=kwargs.get("start_time"),
        )
        self.spans.append(span)
        return span


class FakeInstrument:
    def __init__(self) -> None:
        self.calls: list[tuple[float, dict[str, Any]]] = []

    def add(self, value: float, attributes: dict[str, Any]) -> None:
        self.calls.append((value, attributes))

    def record(self, value: float, attributes: dict[str, Any]) -> None:
        self.calls.append((value, attributes))


class FakeMeter:
    def __init__(self) -> None:
        self.instruments: dict[str, FakeInstrument] = {}

    def _get(self, name: str, **_: Any) -> FakeInstrument:
        return self.instruments.setdefault(name, FakeInstrument())

    create_counter = _get
    create_histogram = _get


class FakeProvider:
    """Duck-typed tracer/meter provider that can be told to fail."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.flushed = 0
        self.shut_down = False

    def force_flush(self) -> None:
        if self.fail:
            raise RuntimeError("export timeout")
        self.flushed += 1

    def shutdown(self) -> None:
        if self.fail:
            raise RuntimeError("export timeout")
        self.shut_down = True


def _enabled_exporter(
    tracer: FakeTracer | None = None, meter: FakeMeter | None = None
) -> OTelExporter:
    """An enabled exporter wired to fakes (bypasses SDK construction)."""
    exporter = OTelExporter(
        ObservabilityConfig(otel_enabled=True),
        tracer=tracer or FakeTracer(),
        meter=meter,
    )
    exporter.start()
    assert exporter.enabled
    return exporter


# --- Config -----------------------------------------------------------------


def test_default_config_values() -> None:
    cfg = ObservabilityConfig()
    assert cfg.otel_enabled is False
    assert cfg.otel_endpoint == "http://localhost:4317"
    assert cfg.otel_service_name == "hive-daemon"
    assert cfg.otel_export_interval_s == 30.0


@pytest.mark.parametrize("bad", [0.0, -1.0, -0.001])
def test_interval_must_be_positive(bad: float) -> None:
    with pytest.raises(ValidationError, match="otel_export_interval_s"):
        ObservabilityConfig(otel_export_interval_s=bad)


def test_hive_config_observability_section_from_yaml(tmp_dir: Path) -> None:
    (tmp_dir / "config.yaml").write_text(
        "observability:\n"
        "  otel_enabled: true\n"
        "  otel_endpoint: http://collector:4317\n"
        "  otel_service_name: hive-prod\n"
        "  otel_export_interval_s: 5.0\n"
    )
    cfg = HiveConfig.load(tmp_dir)
    assert cfg.observability.otel_enabled is True
    assert cfg.observability.otel_endpoint == "http://collector:4317"
    assert cfg.observability.otel_service_name == "hive-prod"
    assert cfg.observability.otel_export_interval_s == 5.0


def test_env_overrides(tmp_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HIVE_OTEL_ENABLED", "true")
    monkeypatch.setenv("HIVE_OTEL_ENDPOINT", "http://otel:4317")
    monkeypatch.setenv("HIVE_OTEL_SERVICE_NAME", "hive-staging")
    monkeypatch.setenv("HIVE_OTEL_EXPORT_INTERVAL_S", "2.5")
    cfg = HiveConfig.load(tmp_dir)
    assert cfg.observability.otel_enabled is True
    assert cfg.observability.otel_endpoint == "http://otel:4317"
    assert cfg.observability.otel_service_name == "hive-staging"
    assert cfg.observability.otel_export_interval_s == 2.5


def test_observability_changes_require_restart() -> None:
    status = classify_config_reload({"observability.otel_enabled", "observability.otel_endpoint"})
    assert status["observability.otel_enabled"] == "restart_required"
    assert status["observability.otel_endpoint"] == "restart_required"


# --- Graceful degradation ----------------------------------------------------


def test_missing_sdk_disables_gracefully(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Without opentelemetry-sdk: one warning, exporter disabled, no raise."""

    def _no_sdk(self: OTelExporter) -> None:
        raise ImportError("No module named 'opentelemetry'", name="opentelemetry")

    monkeypatch.setattr(OTelExporter, "_build_sdk_pipeline", _no_sdk)
    exporter = OTelExporter(ObservabilityConfig(otel_enabled=True))
    with caplog.at_level(logging.WARNING, logger="hive.logging.otel"):
        exporter.start()  # must not raise
    assert exporter.enabled is False
    assert "hive-agent[otel]" in caplog.text


async def test_missing_sdk_hook_events_are_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    def _no_sdk(self: OTelExporter) -> None:
        raise ImportError("No module named 'opentelemetry'", name="opentelemetry")

    monkeypatch.setattr(OTelExporter, "_build_sdk_pipeline", _no_sdk)
    exporter = OTelExporter(ObservabilityConfig(otel_enabled=True))
    hooks = HookRegistry()
    exporter.attach(hooks)
    exporter.start()
    # Emitting through the registry never raises even with the SDK absent.
    await hooks.emit("cycle_start", agent_id="a", cycle_num=1)
    await hooks.emit("cycle_end", agent_id="a", cycle_num=1, result="ok")


def test_disabled_config_never_attaches() -> None:
    exporter = OTelExporter(ObservabilityConfig())  # otel_enabled=False
    hooks = HookRegistry()
    exporter.attach(hooks)
    exporter.start()
    assert exporter.enabled is False
    for event in HOOK_EVENTS:
        assert hooks._handlers.get(event, []) == []


# --- Span export (mock backend) ----------------------------------------------


async def test_cycle_lifecycle_spans() -> None:
    tracer = FakeTracer()
    exporter = _enabled_exporter(tracer)
    hooks = HookRegistry()
    exporter.attach(hooks)

    await hooks.emit("cycle_start", agent_id="alice", cycle_num=3)
    await hooks.emit("phase_enter", phase=CyclePhase.GOAL_PURSUIT, agent_id="alice", cycle_num=3)
    await hooks.emit("phase_exit", phase=CyclePhase.GOAL_PURSUIT, agent_id="alice", cycle_num=3)
    await hooks.emit("cycle_end", agent_id="alice", cycle_num=3, result="ok")

    assert [s.name for s in tracer.spans] == [
        "hive.daemon.cycle",
        "hive.daemon.phase.goal_pursuit",
    ]
    cycle, phase = tracer.spans
    assert cycle.attributes["hive.agent_id"] == "alice"
    assert cycle.attributes["hive.cycle_num"] == 3
    assert cycle.ended and cycle.attributes["hive.status"] == "ok"
    assert isinstance(cycle.start_time, int) and isinstance(cycle.end_time, int)
    # Phase span is parented to the cycle span and carries phase metadata.
    assert phase.context is not None
    assert phase.attributes["hive.phase"] == "goal_pursuit"
    assert phase.ended and phase.attributes["hive.status"] == "ok"


async def test_cycle_error_marks_span_and_closes_stranded_phases() -> None:
    tracer = FakeTracer()
    exporter = _enabled_exporter(tracer)
    hooks = HookRegistry()
    exporter.attach(hooks)

    await hooks.emit("cycle_start", agent_id="bob", cycle_num=7)
    await hooks.emit("phase_enter", phase=CyclePhase.GOAL_PURSUIT, agent_id="bob", cycle_num=7)
    # Cycle fails before phase_exit fires.
    await hooks.emit("cycle_end", agent_id="bob", cycle_num=7, result="error")

    cycle, phase = tracer.spans
    assert cycle.attributes["hive.status"] == "error" and cycle.ended
    # The stranded phase span is closed (as error) instead of leaking.
    assert phase.ended and phase.attributes["hive.status"] == "error"


async def test_goal_events_exported_with_parentage() -> None:
    tracer = FakeTracer()
    exporter = _enabled_exporter(tracer)
    hooks = HookRegistry()
    exporter.attach(hooks)

    await hooks.emit("cycle_start", agent_id="alice", cycle_num=1)
    await hooks.emit("goal_generated", agent_id="alice", goal_id="g-1", objective="Write docs")
    await hooks.emit("goal_completed", agent_id="alice", goal_id="g-1")
    await hooks.emit("goal_abandoned", agent_id="alice", goal_id="g-2")
    await hooks.emit("cycle_end", agent_id="alice", cycle_num=1, result="ok")

    generated, completed, abandoned = tracer.spans[1:4]
    assert generated.name == "hive.goal.generated"
    assert generated.attributes["hive.goal_id"] == "g-1"
    assert generated.attributes["hive.goal_objective"] == "Write docs"
    assert generated.attributes["hive.status"] == "ok"
    assert completed.name == "hive.goal.completed"
    assert completed.attributes["hive.status"] == "ok"
    assert abandoned.name == "hive.goal.abandoned"
    assert abandoned.attributes["hive.status"] == "error"
    # Goal spans are zero-duration children of the active cycle span.
    for span in (generated, completed, abandoned):
        assert span.ended and span.context is not None


async def test_goal_objective_is_truncated() -> None:
    tracer = FakeTracer()
    exporter = _enabled_exporter(tracer)
    hooks = HookRegistry()
    exporter.attach(hooks)

    await hooks.emit("goal_generated", agent_id="a", goal_id="g-9", objective="x" * 500)
    assert len(tracer.spans[0].attributes["hive.goal_objective"]) == 200


async def test_suffering_changed_span_attributes() -> None:
    tracer = FakeTracer()
    meter = FakeMeter()
    exporter = _enabled_exporter(tracer, meter)
    hooks = HookRegistry()
    exporter.attach(hooks)

    state = SimpleNamespace(cumulative_load=0.62, active=["s1", "s2"], crisis_active=False)
    await hooks.emit("suffering_changed", agent_id="alice", suffering_state=state)

    (span,) = tracer.spans
    assert span.name == "hive.agent.suffering"
    assert span.attributes["hive.suffering_load"] == pytest.approx(0.62)
    assert span.attributes["hive.suffering_stressors"] == 2
    assert span.attributes["hive.suffering_crisis"] is False
    # Histogram observation recorded with the agent tag.
    (recorded,) = meter.instruments["hive.agent.suffering_load"].calls
    assert recorded[0] == pytest.approx(0.62)
    assert recorded[1] == {"hive.agent_id": "alice"}


async def test_guard_failed_span_is_error() -> None:
    tracer = FakeTracer()
    exporter = _enabled_exporter(tracer)
    hooks = HookRegistry()
    exporter.attach(hooks)

    await hooks.emit(
        "guard_failed",
        guard="CostBudgetGuard",
        phase=CyclePhase.GOAL_PURSUIT,
        agent_id="alice",
        cycle_num=4,
    )
    (span,) = tracer.spans
    assert span.name == "hive.daemon.guard_failed"
    assert span.attributes["hive.guard"] == "CostBudgetGuard"
    assert span.attributes["hive.phase"] == "goal_pursuit"
    assert span.attributes["hive.status"] == "error"


async def test_metric_counters_incremented() -> None:
    meter = FakeMeter()
    exporter = _enabled_exporter(FakeTracer(), meter)
    hooks = HookRegistry()
    exporter.attach(hooks)

    await hooks.emit("cycle_end", agent_id="a", cycle_num=1, result="ok")
    await hooks.emit("goal_completed", agent_id="a", goal_id="g-1")
    await hooks.emit("goal_abandoned", agent_id="a", goal_id="g-2")

    assert meter.instruments["hive.daemon.cycles"].calls == [
        (1, {"hive.agent_id": "a", "hive.result": "ok"})
    ]
    assert meter.instruments["hive.daemon.goals"].calls == [
        (1, {"hive.agent_id": "a", "hive.event": "completed"}),
        (1, {"hive.agent_id": "a", "hive.event": "abandoned"}),
    ]


# --- Fire-and-forget failure handling -----------------------------------------


async def test_tracer_failure_does_not_break_daemon_hooks() -> None:
    """A failing backend on span start: hook emit still completes cleanly."""
    exporter = _enabled_exporter(FakeTracer(fail=True))
    hooks = HookRegistry()
    exporter.attach(hooks)

    for event in HOOK_EVENTS:
        await hooks.emit(
            event,
            agent_id="a",
            cycle_num=1,
            result="ok",
            phase=CyclePhase.GOAL_PURSUIT,
            goal_id="g-1",
            objective="obj",
            suffering_state=None,
            guard="G",
        )


def test_span_end_failure_swallowed() -> None:
    tracer = FakeTracer()
    exporter = _enabled_exporter(tracer)
    hooks = HookRegistry()
    exporter.attach(hooks)

    exporter._on_cycle_start(agent_id="a", cycle_num=1)
    tracer.spans[0].fail_on_end = True
    exporter._on_cycle_end(agent_id="a", cycle_num=1, result="ok")  # must not raise


def test_flush_and_shutdown_never_raise_on_export_failure() -> None:
    tracer_provider = FakeProvider(fail=True)
    meter_provider = FakeProvider(fail=True)
    exporter = OTelExporter(
        ObservabilityConfig(otel_enabled=True),
        tracer=FakeTracer(),
        meter=FakeMeter(),
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
    )
    exporter.start()
    exporter.flush()  # export raises inside -> swallowed
    exporter.shutdown()  # export raises inside -> swallowed
    assert exporter.enabled is False


def test_shutdown_flushes_and_closes_providers() -> None:
    tracer_provider = FakeProvider()
    meter_provider = FakeProvider()
    exporter = OTelExporter(
        ObservabilityConfig(otel_enabled=True),
        tracer=FakeTracer(),
        meter=FakeMeter(),
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
    )
    exporter.start()
    exporter.shutdown()
    assert tracer_provider.flushed == 1 and tracer_provider.shut_down
    assert meter_provider.flushed == 1 and meter_provider.shut_down


async def test_detach_unsubscribes_handlers() -> None:
    tracer = FakeTracer()
    exporter = _enabled_exporter(tracer)
    hooks = HookRegistry()
    exporter.attach(hooks)
    exporter.detach(hooks)
    await hooks.emit("cycle_start", agent_id="a", cycle_num=1)
    assert tracer.spans == []


# --- Trace-tree export ---------------------------------------------------------


def test_export_span_tree_preserves_structure_and_timestamps() -> None:
    tracer = FakeTracer()
    exporter = _enabled_exporter(tracer)

    root = Span(
        span_id="run-1",
        parent_id=None,
        name="Run 1",
        kind="run",
        start_time="2026-07-31T10:00:00+00:00",
        end_time="2026-07-31T10:01:00+00:00",
    )
    goal = Span(
        span_id="goal-g1",
        parent_id="run-1",
        name="Goal: Write docs",
        kind="goal",
        start_time="2026-07-31T10:00:10+00:00",
        end_time="2026-07-31T10:00:50+00:00",
        status="error",
        attributes={"goal_id": "g1", "outcome_summary": None},
    )
    root.children.append(goal)

    exported = exporter.export_span_tree(root)

    def _ns(iso: str) -> int:
        return int(datetime.fromisoformat(iso).timestamp() * 1_000_000_000)

    assert exported == 2
    run_span, goal_span = tracer.spans
    assert run_span.name == "Run 1"
    # Timestamps come from the recorded ISO times, not from "now".
    assert run_span.start_time == _ns("2026-07-31T10:00:00+00:00")
    assert run_span.end_time == _ns("2026-07-31T10:01:00+00:00")
    assert goal_span.name == "Goal: Write docs"
    assert goal_span.attributes["hive.status"] == "error"
    assert goal_span.attributes["hive.span_kind"] == "goal"
    assert goal_span.context is not None
    # None attribute values are dropped (OTEL rejects them).
    assert "outcome_summary" not in goal_span.attributes


# --- Daemon wiring --------------------------------------------------------------


@pytest.fixture
def hive_dir(tmp_path: Path) -> Path:
    hive = tmp_path / ".hive"
    hive.mkdir()
    (hive / "sessions").mkdir()
    (hive / "workspaces").mkdir()
    (hive / "comms").mkdir()
    (hive / "agent_memory").mkdir()
    return hive


def _save_config(hive: Path, *, otel_enabled: bool) -> None:
    cfg = HiveConfig()
    cfg.economy.enabled = False
    cfg.observability.otel_enabled = otel_enabled
    cfg.save(hive)


def test_daemon_constructs_disabled_exporter(hive_dir: Path) -> None:
    from hive.daemon.loop import HiveDaemon

    _save_config(hive_dir, otel_enabled=False)
    daemon = HiveDaemon(hive_dir, heartbeat=1, logs_dir=hive_dir.parent / "logs")
    assert daemon.otel.enabled is False
    for event in HOOK_EVENTS:
        assert daemon.hooks._handlers.get(event, []) == []


async def test_daemon_wires_exporter_and_flushes_on_shutdown(
    hive_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hive.daemon.loop import HiveDaemon

    def _fake_pipeline(self: OTelExporter) -> None:
        self._tracer = FakeTracer()
        self._meter = FakeMeter()
        self._tracer_provider = FakeProvider()
        self._meter_provider = FakeProvider()

    monkeypatch.setattr(OTelExporter, "_build_sdk_pipeline", _fake_pipeline)
    _save_config(hive_dir, otel_enabled=True)
    daemon = HiveDaemon(hive_dir, heartbeat=1, logs_dir=hive_dir.parent / "logs")

    assert daemon.otel.enabled
    # Hook events flow through the daemon registry into spans.
    await daemon.hooks.emit("cycle_start", agent_id="a", cycle_num=1)
    await daemon.hooks.emit("cycle_end", agent_id="a", cycle_num=1, result="ok")
    tracer = daemon.otel._tracer
    assert [s.name for s in tracer.spans] == ["hive.daemon.cycle"]

    # Daemon shutdown flushes + closes the providers (and never raises).
    await daemon._shutdown()
    assert daemon.otel._tracer_provider.shut_down
    assert daemon.otel._meter_provider.shut_down
    assert daemon.otel.enabled is False
