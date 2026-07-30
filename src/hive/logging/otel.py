"""OpenTelemetry export -- stream daemon lifecycle spans and metrics to OTLP.

``OTelExporter`` subscribes to daemon lifecycle hooks (cycle start/end, phase
enter/exit, goal events, suffering changes, guard failures) and converts them
into OTEL spans on a tracer backed by an OTLP exporter, so operators can plug
in Grafana, Datadog, Jaeger, or any OTLP-compatible backend. It can also
export a finished run's :class:`~hive.logging.trace.Span` tree.

Two layers of defence keep observability from ever affecting the daemon:

- The ``opentelemetry`` SDK is only imported inside :meth:`OTelExporter.start`.
  When the ``otel`` extra is not installed, the exporter logs once and
  disables itself (same install hint as
  :class:`~hive.errors.MissingDependencyError`).
- Every span/metric/export call is wrapped: failures are logged at debug
  level and swallowed. Export is fire-and-forget -- a down backend never
  breaks a daemon cycle.

Span buffering and interval export are delegated to the SDK's
``BatchSpanProcessor`` / ``PeriodicExportingMetricReader``, whose
``schedule_delay_millis`` / ``export_interval_millis`` come from
``observability.otel_export_interval_s``.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import TYPE_CHECKING, Any

from hive.config import ObservabilityConfig

if TYPE_CHECKING:
    from hive.daemon.hooks import HookRegistry
    from hive.logging.trace import Span

logger = logging.getLogger(__name__)

#: Daemon hook events the exporter subscribes to.
HOOK_EVENTS: tuple[str, ...] = (
    "cycle_start",
    "cycle_end",
    "phase_enter",
    "phase_exit",
    "goal_generated",
    "goal_completed",
    "goal_abandoned",
    "suffering_changed",
    "guard_failed",
)

_OTEL_INSTALL_HINT = "pip install 'hive-agent[otel]'"


def _phase_value(phase: Any) -> str:
    """Render a CyclePhase (or raw string) as a plain attribute value."""
    return str(getattr(phase, "value", phase))


def _as_context(span: Any) -> Any:
    """Wrap a span as a parent Context; without the API package, pass the span.

    Tests inject duck-typed fakes that accept the span directly, so the
    SDK-free path keeps working.
    """
    try:
        from opentelemetry import trace as otel_trace

        return otel_trace.set_span_in_context(span)
    except ImportError:
        return span


def _iso_to_ns(value: str) -> int | None:
    """Parse an ISO-8601 timestamp to nanoseconds; None when unparseable."""
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(value).timestamp() * 1_000_000_000)
    except ValueError:
        return None


class OTelExporter:
    """Convert daemon hook events into OTEL spans/metrics and export to OTLP.

    All public methods are no-raise: construction, hook handling, flushing,
    and shutdown swallow and log every failure so the daemon is never
    affected by the observability backend.
    """

    def __init__(
        self,
        config: ObservabilityConfig | None = None,
        *,
        tracer: Any | None = None,
        meter: Any | None = None,
        tracer_provider: Any | None = None,
        meter_provider: Any | None = None,
    ) -> None:
        self._config = config or ObservabilityConfig()
        # Injected tracer/meter (tests, custom pipelines) bypass SDK construction.
        self._tracer = tracer
        self._meter = meter
        self._tracer_provider = tracer_provider
        self._meter_provider = meter_provider
        self._enabled = False
        self._started = False
        self._attached = False
        self._active_cycles: dict[tuple[str, int], Any] = {}
        self._active_phases: dict[tuple[str, str], Any] = {}
        self._cycles_counter: Any | None = None
        self._goals_counter: Any | None = None
        self._suffering_histogram: Any | None = None
        self._hook_handlers: dict[str, Any] = {
            "cycle_start": self._on_cycle_start,
            "cycle_end": self._on_cycle_end,
            "phase_enter": self._on_phase_enter,
            "phase_exit": self._on_phase_exit,
            "goal_generated": self._on_goal_generated,
            "goal_completed": self._on_goal_completed,
            "goal_abandoned": self._on_goal_abandoned,
            "suffering_changed": self._on_suffering_changed,
            "guard_failed": self._on_guard_failed,
        }

    @property
    def enabled(self) -> bool:
        """True when spans/metrics are actually being produced."""
        return self._enabled

    @property
    def config(self) -> ObservabilityConfig:
        return self._config

    def start(self) -> None:
        """Build the SDK pipeline (unless injected) and enable export. Never raises.

        Idempotent. When the ``otel`` extra is missing, logs one warning with
        the install hint and leaves the exporter disabled.
        """
        if self._started or not self._config.otel_enabled:
            return
        self._started = True
        try:
            if self._tracer is None and self._tracer_provider is None:
                self._build_sdk_pipeline()
        except ImportError as e:
            logger.warning(
                "observability.otel_enabled is set but the OpenTelemetry SDK is not "
                "installed (%s). Install it with: %s. Continuing without OTEL export.",
                getattr(e, "name", None) or e,
                _OTEL_INSTALL_HINT,
            )
            return
        except Exception:
            logger.warning("Failed to initialize OpenTelemetry export; disabling", exc_info=True)
            return
        if self._tracer is None and self._tracer_provider is not None:
            try:
                self._tracer = self._tracer_provider.get_tracer("hive.daemon")
            except Exception:
                logger.warning("Failed to acquire OTEL tracer; disabling export", exc_info=True)
                return
        if self._meter is None and self._meter_provider is not None:
            try:
                self._meter = self._meter_provider.get_meter("hive.daemon")
            except Exception:
                logger.debug("Failed to acquire OTEL meter; metrics disabled", exc_info=True)
        self._init_instruments()
        self._enabled = True
        logger.info(
            "OpenTelemetry export enabled: endpoint=%s service=%s interval=%ss",
            self._config.otel_endpoint,
            self._config.otel_service_name,
            self._config.otel_export_interval_s,
        )

    def attach(self, hooks: HookRegistry) -> None:
        """Subscribe to daemon lifecycle hooks. No-op when disabled in config."""
        if self._attached or not self._config.otel_enabled:
            return
        for event, handler in self._hook_handlers.items():
            hooks.on(event, handler)
        self._attached = True

    def detach(self, hooks: HookRegistry) -> None:
        """Unsubscribe from daemon lifecycle hooks."""
        if not self._attached:
            return
        for event, handler in self._hook_handlers.items():
            hooks.off(event, handler)
        self._attached = False

    def flush(self) -> None:
        """Force-flush buffered spans/metrics to the backend. Never raises."""
        for provider in (self._tracer_provider, self._meter_provider):
            if provider is None:
                continue
            try:
                provider.force_flush()
            except Exception:
                logger.debug("OTEL force_flush failed", exc_info=True)

    def shutdown(self) -> None:
        """Flush and shut down the providers. Never raises."""
        self.flush()
        for provider in (self._tracer_provider, self._meter_provider):
            if provider is None:
                continue
            try:
                provider.shutdown()
            except Exception:
                logger.debug("OTEL provider shutdown failed", exc_info=True)
        self._enabled = False

    def export_span_tree(self, root: Span) -> int:
        """Export a trace-tree (from ``TraceBuilder``) as OTLP spans.

        Spans are emitted depth-first with their recorded ISO timestamps and
        parented as in the tree. Returns the number of spans exported.
        """
        return self._export_tree_span(root, parent=None)

    # --- SDK construction -------------------------------------------------

    def _build_sdk_pipeline(self) -> None:
        """Construct TracerProvider/MeterProvider backed by OTLP gRPC exporters.

        Raises ImportError when the ``otel`` extra is not installed; the
        caller (``start``) converts that into a one-time warning + disable.
        """
        from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.metrics import MeterProvider
        from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        cfg = self._config
        interval_ms = max(1, int(cfg.otel_export_interval_s * 1000))
        resource = Resource.create({"service.name": cfg.otel_service_name})

        span_exporter = OTLPSpanExporter(endpoint=cfg.otel_endpoint)
        self._tracer_provider = TracerProvider(resource=resource)
        self._tracer_provider.add_span_processor(
            BatchSpanProcessor(span_exporter, schedule_delay_millis=interval_ms)
        )

        metric_exporter = OTLPMetricExporter(endpoint=cfg.otel_endpoint)
        reader = PeriodicExportingMetricReader(
            metric_exporter, export_interval_millis=float(interval_ms)
        )
        self._meter_provider = MeterProvider(resource=resource, metric_readers=[reader])

    def _init_instruments(self) -> None:
        if self._meter is None:
            return
        try:
            self._cycles_counter = self._meter.create_counter(
                "hive.daemon.cycles",
                description="Agent cycles completed, tagged by result",
            )
            self._goals_counter = self._meter.create_counter(
                "hive.daemon.goals",
                description="Goal lifecycle events (generated/completed/abandoned)",
            )
            self._suffering_histogram = self._meter.create_histogram(
                "hive.agent.suffering_load",
                description="Cumulative suffering load observed after each cycle",
            )
        except Exception:
            logger.debug("OTEL instrument creation failed", exc_info=True)

    # --- Span primitives (all fire-and-forget) -----------------------------

    def _start_span(
        self,
        name: str,
        attributes: dict[str, Any] | None = None,
        *,
        parent: Any = None,
        start_ns: int | None = None,
    ) -> Any | None:
        if not self._enabled or self._tracer is None:
            return None
        try:
            kwargs: dict[str, Any] = {"start_time": start_ns or time.time_ns()}
            if attributes:
                kwargs["attributes"] = attributes
            if parent is not None:
                kwargs["context"] = parent
            return self._tracer.start_span(name, **kwargs)
        except Exception:
            logger.debug("OTEL span start failed for %s", name, exc_info=True)
            return None

    def _end_span(self, span: Any, *, error: bool = False, end_ns: int | None = None) -> None:
        try:
            # Uniform, backend-agnostic status marker (assertable in tests
            # regardless of whether the SDK is installed).
            span.set_attribute("hive.status", "error" if error else "ok")
            try:
                from opentelemetry.trace import StatusCode

                span.set_status(StatusCode.ERROR if error else StatusCode.OK)
            except ImportError:
                pass
            span.end(end_ns or time.time_ns())
        except Exception:
            logger.debug("OTEL span end failed", exc_info=True)

    def _latest_cycle_context(self, agent_id: str, cycle_num: int | None = None) -> Any | None:
        """Parent context for the agent's active cycle span, if any."""
        span: Any | None = None
        for (aid, cnum), candidate in self._active_cycles.items():
            if aid == agent_id and (cycle_num is None or cnum == cycle_num):
                span = candidate
        return _as_context(span) if span is not None else None

    # --- Hook handlers (sync, never raise) ----------------------------------

    def _on_cycle_start(self, *, agent_id: str, cycle_num: int, **_: Any) -> None:
        span = self._start_span(
            "hive.daemon.cycle",
            {"hive.agent_id": agent_id, "hive.cycle_num": cycle_num},
        )
        if span is not None:
            self._active_cycles[(agent_id, cycle_num)] = span

    def _on_cycle_end(
        self, *, agent_id: str, cycle_num: int, result: str = "unknown", **_: Any
    ) -> None:
        error = result == "error"
        span = self._active_cycles.pop((agent_id, cycle_num), None)
        if span is not None:
            self._end_span(span, error=error)
        # A failed cycle can strand phase spans (phase_exit never fired) --
        # close them so they don't leak into the next cycle's parentage.
        for key in [k for k in self._active_phases if k[0] == agent_id]:
            self._end_span(self._active_phases.pop(key), error=error)
        if self._cycles_counter is not None:
            try:
                self._cycles_counter.add(1, {"hive.agent_id": agent_id, "hive.result": result})
            except Exception:
                logger.debug("OTEL cycle counter failed", exc_info=True)

    def _on_phase_enter(self, *, phase: Any, agent_id: str, cycle_num: int, **_: Any) -> None:
        phase_name = _phase_value(phase)
        span = self._start_span(
            f"hive.daemon.phase.{phase_name}",
            {
                "hive.agent_id": agent_id,
                "hive.cycle_num": cycle_num,
                "hive.phase": phase_name,
            },
            parent=self._latest_cycle_context(agent_id, cycle_num),
        )
        if span is not None:
            self._active_phases[(agent_id, phase_name)] = span

    def _on_phase_exit(self, *, phase: Any, agent_id: str, cycle_num: int, **_: Any) -> None:
        phase_name = _phase_value(phase)
        span = self._active_phases.pop((agent_id, phase_name), None)
        if span is not None:
            self._end_span(span)

    def _on_goal_generated(
        self, *, agent_id: str, goal_id: str, objective: str = "", **_: Any
    ) -> None:
        self._record_goal_event(
            "generated", agent_id=agent_id, goal_id=goal_id, objective=objective
        )

    def _on_goal_completed(self, *, agent_id: str, goal_id: str, **_: Any) -> None:
        self._record_goal_event("completed", agent_id=agent_id, goal_id=goal_id)

    def _on_goal_abandoned(self, *, agent_id: str, goal_id: str, **_: Any) -> None:
        self._record_goal_event("abandoned", agent_id=agent_id, goal_id=goal_id)

    def _on_suffering_changed(
        self, *, agent_id: str, suffering_state: Any = None, **_: Any
    ) -> None:
        load = getattr(suffering_state, "cumulative_load", None)
        attrs: dict[str, Any] = {"hive.agent_id": agent_id}
        if isinstance(load, int | float):
            attrs["hive.suffering_load"] = float(load)
        stressors = getattr(suffering_state, "active", None)
        if isinstance(stressors, list):
            attrs["hive.suffering_stressors"] = len(stressors)
        crisis = getattr(suffering_state, "crisis_active", None)
        if isinstance(crisis, bool):
            attrs["hive.suffering_crisis"] = crisis
        span = self._start_span(
            "hive.agent.suffering",
            attrs,
            parent=self._latest_cycle_context(agent_id),
        )
        if span is not None:
            self._end_span(span)
        if self._suffering_histogram is not None and isinstance(load, int | float):
            try:
                self._suffering_histogram.record(float(load), {"hive.agent_id": agent_id})
            except Exception:
                logger.debug("OTEL suffering histogram failed", exc_info=True)

    def _on_guard_failed(
        self,
        *,
        guard: str = "",
        phase: Any = "",
        agent_id: str = "",
        cycle_num: int = -1,
        **_: Any,
    ) -> None:
        span = self._start_span(
            "hive.daemon.guard_failed",
            {
                "hive.agent_id": agent_id,
                "hive.cycle_num": cycle_num,
                "hive.guard": str(guard),
                "hive.phase": _phase_value(phase),
            },
            parent=self._latest_cycle_context(agent_id, cycle_num if cycle_num >= 0 else None),
        )
        if span is not None:
            self._end_span(span, error=True)

    def _record_goal_event(
        self,
        event: str,
        *,
        agent_id: str,
        goal_id: str,
        objective: str = "",
    ) -> None:
        attrs: dict[str, Any] = {
            "hive.agent_id": agent_id,
            "hive.goal_id": goal_id,
            "hive.goal_event": event,
        }
        if objective:
            # Objectives are free text -- cap length so a huge objective
            # can't blow up an attribute size limit at the collector.
            attrs["hive.goal_objective"] = objective[:200]
        span = self._start_span(
            f"hive.goal.{event}",
            attrs,
            parent=self._latest_cycle_context(agent_id),
        )
        if span is not None:
            self._end_span(span, error=(event == "abandoned"))
        if self._goals_counter is not None:
            try:
                self._goals_counter.add(1, {"hive.agent_id": agent_id, "hive.event": event})
            except Exception:
                logger.debug("OTEL goal counter failed", exc_info=True)

    # --- Trace-tree export ---------------------------------------------------

    def _export_tree_span(self, node: Span, *, parent: Any) -> int:
        try:
            start_ns = _iso_to_ns(node.start_time)
            end_ns = _iso_to_ns(node.end_time or "")
            # Trace-tree attributes may carry None (e.g. an unset error field),
            # which OTEL rejects -- drop them.
            attrs: dict[str, Any] = {
                "hive.span_kind": node.kind,
                **{k: v for k, v in node.attributes.items() if v is not None},
            }
            span = self._start_span(
                node.name,
                attrs,
                parent=parent,
                start_ns=start_ns,
            )
            if span is None:
                return 0
            self._end_span(span, error=(node.status != "ok"), end_ns=end_ns)
            count = 1
            context = _as_context(span)
            for child in node.children:
                count += self._export_tree_span(child, parent=context)
            return count
        except Exception:
            logger.debug("OTEL trace-tree export failed for %s", node.span_id, exc_info=True)
            return 0
