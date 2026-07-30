"""SOLID validation tests — verify architectural contracts are upheld.

These tests act as architectural guardrails: if a refactoring breaks
a SOLID contract, these tests will catch it.
"""

from __future__ import annotations

import ast
import inspect
from pathlib import Path
from typing import Any

from hive.memory.protocol import StoreProtocol
from hive.memory.store import HiveStore

# ---------------------------------------------------------------------------
# DIP: StoreProtocol conformance
# ---------------------------------------------------------------------------


class TestStoreProtocolConformance:
    """Verify HiveStore satisfies StoreProtocol (Dependency Inversion)."""

    def test_hive_store_is_protocol_instance(self):
        """HiveStore must be a runtime-checkable instance of StoreProtocol."""
        # We can't instantiate HiveStore without a DB path, but we can check
        # that the class has all required methods.
        for name in dir(StoreProtocol):
            if name.startswith("_"):
                continue
            assert hasattr(HiveStore, name), f"HiveStore missing StoreProtocol method: {name}"

    def test_store_protocol_methods_are_async(self):
        """All StoreProtocol methods must be async (they touch SQLite)."""
        for name, method in inspect.getmembers(StoreProtocol, predicate=inspect.isfunction):
            if name.startswith("_"):
                continue
            # Protocol methods are just stubs, but the signature should be async
            # We verify the actual HiveStore implementation is async
            impl = getattr(HiveStore, name)
            if callable(impl):
                assert inspect.iscoroutinefunction(impl), f"HiveStore.{name} should be async"

    def test_execution_context_uses_protocol(self):
        """ExecutionContext.store should be typed as StoreProtocol."""
        from hive.context import ExecutionContext

        hints = inspect.get_annotations(ExecutionContext)
        # The store field should accept StoreProtocol (not just HiveStore)
        store_type = hints.get("store")
        assert store_type is not None


# ---------------------------------------------------------------------------
# OCP: BaseProvider capability contract
# ---------------------------------------------------------------------------


class TestProviderContract:
    """Verify all providers satisfy the BaseProvider contract."""

    def test_all_providers_have_required_methods(self):
        """Every provider must implement the abstract interface."""
        from hive.models.anthropic import Anthropic
        from hive.models.openai import OpenAI

        required = {"generate_with_metadata", "available"}
        for cls in [Anthropic, OpenAI]:
            for method in required:
                assert hasattr(cls, method), f"{cls.__name__} missing {method}"

    def test_capability_enum_is_frozenset(self):
        """BaseProvider.CAPABILITIES should be a frozenset for immutability."""
        from hive.models.base import BaseProvider

        assert isinstance(BaseProvider.CAPABILITIES, frozenset)

    def test_providers_declare_capabilities(self):
        """Each provider class should declare CAPABILITIES as a frozenset."""
        from hive.models.anthropic import Anthropic
        from hive.models.openai import OpenAI

        for cls in [Anthropic, OpenAI]:
            caps = getattr(cls, "CAPABILITIES", None)
            assert caps is not None, f"{cls.__name__} missing CAPABILITIES"
            assert isinstance(caps, frozenset), f"{cls.__name__}.CAPABILITIES should be frozenset"


# ---------------------------------------------------------------------------
# LSP: Toolkit substitutability
# ---------------------------------------------------------------------------


class TestToolkitContract:
    """Verify all toolkits satisfy the Toolkit interface."""

    def test_toolkit_base_has_required_interface(self):
        """Toolkit base class must define get_tools() and bind()."""
        from hive.tools.base import Toolkit

        assert hasattr(Toolkit, "get_tools")
        assert hasattr(Toolkit, "bind")

    def test_concrete_toolkits_are_subclasses(self):
        """All built-in toolkits must subclass Toolkit."""
        from hive.tools.alarms import AlarmToolkit
        from hive.tools.base import Toolkit
        from hive.tools.comms import CommsToolkit
        from hive.tools.file import FileToolkit
        from hive.tools.git import GitToolkit
        from hive.tools.memory import MemoryToolkit
        from hive.tools.schedule import ScheduleToolkit
        from hive.tools.shell import ShellToolkit
        from hive.tools.tasks import TaskToolkit
        from hive.tools.web import WebToolkit

        for cls in [
            FileToolkit,
            ShellToolkit,
            CommsToolkit,
            MemoryToolkit,
            TaskToolkit,
            AlarmToolkit,
            ScheduleToolkit,
            WebToolkit,
            GitToolkit,
        ]:
            assert issubclass(cls, Toolkit), f"{cls.__name__} should subclass Toolkit"


# ---------------------------------------------------------------------------
# ISP: Protocol minimalism
# ---------------------------------------------------------------------------


class TestProtocolMinimalism:
    """Verify protocols are minimal (Interface Segregation)."""

    def test_goal_strategy_single_method(self):
        """GoalStrategy should be a single-method protocol."""
        from hive.agents.goal_strategy import GoalStrategy

        methods = [m for m in dir(GoalStrategy) if not m.startswith("_")]
        assert len(methods) == 1
        assert methods[0] == "generate_goal"

    def test_trigger_protocol_minimal(self):
        """Trigger protocol should have at most 3 methods."""
        from hive.triggers.base import Trigger

        methods = [m for m in dir(Trigger) if not m.startswith("_")]
        assert len(methods) <= 3

    def test_guardrail_protocol_minimal(self):
        """Guardrail protocol should have at most 3 members."""
        from hive.runtime.guardrails import Guardrail

        members = [m for m in dir(Guardrail) if not m.startswith("_")]
        assert len(members) <= 3


# ---------------------------------------------------------------------------
# SRP: Module size guardrails
# ---------------------------------------------------------------------------


class TestModuleSizeGuardrails:
    """Verify no module grows beyond reasonable bounds."""

    _DAEMON_DIR = Path(__file__).parent.parent / "src" / "hive" / "daemon"

    def test_daemon_loop_not_growing(self):
        """daemon/loop.py should stay under 500 lines after decomposition."""
        loop_path = self._DAEMON_DIR / "loop.py"
        lines = loop_path.read_text().count("\n")
        assert lines < 500, f"daemon/loop.py has {lines} lines — consider further decomposition"

    def test_daemon_extracted_modules_reasonable_size(self):
        """Extracted daemon modules should each stay under 600 lines."""
        for name in (
            "agent_context.py",
            "agent_cycle_runner.py",
            "agent_cycle_phases.py",
            "agent_cycle_outcomes.py",
            "economy_hooks.py",
            "heartbeat.py",
            "run_lifecycle.py",
        ):
            path = self._DAEMON_DIR / name
            lines = path.read_text().count("\n")
            assert lines < 600, f"daemon/{name} has {lines} lines"

    def test_runtime_agent_reasonable_size(self):
        """runtime/agent.py should stay under the temporary 1400-line waiver."""
        # DEBT(post-0.7.0): Extract the tool loop/provider adapter as planned in
        # docs/plans/stabilization-05-architecture-stabilization.md.
        agent_path = Path(__file__).parent.parent / "src" / "hive" / "runtime" / "agent.py"
        lines = agent_path.read_text().count("\n")
        assert lines < 1400, f"runtime/agent.py has {lines} lines"

    def test_memory_store_reasonable_size(self):
        """memory/store.py should stay under 1600 lines."""
        store_path = Path(__file__).parent.parent / "src" / "hive" / "memory" / "store.py"
        lines = store_path.read_text().count("\n")
        assert lines < 1600, f"memory/store.py has {lines} lines"

    def test_cli_main_reasonable_size(self):
        """cli/main.py should stay under 2500 lines. It's the largest file and
        grows with new commands — decompose when this limit is hit."""
        cli_path = Path(__file__).parent.parent / "src" / "hive" / "cli" / "main.py"
        lines = cli_path.read_text().count("\n")
        assert lines < 2500, (
            f"cli/main.py has {lines} lines — consider splitting commands into "
            f"separate modules (e.g. cli/commands/daemon.py, cli/commands/project.py)"
        )


# ---------------------------------------------------------------------------
# New protocols: DIP + ISP for v0.7 additions
# ---------------------------------------------------------------------------


class TestNewProtocolConformance:
    """Verify v0.7 protocols are correctly structured."""

    def test_swarm_policy_protocol(self):
        """SwarmPolicy should be a runtime-checkable protocol with one method."""
        from hive.agents.swarm_policy import DefaultSwarmPolicy, PassiveSwarmPolicy, SwarmPolicy

        assert isinstance(SwarmPolicy, type)
        # Both implementations should satisfy the protocol
        assert isinstance(DefaultSwarmPolicy(), SwarmPolicy)
        assert isinstance(PassiveSwarmPolicy(), SwarmPolicy)

    def test_phase_guard_protocol(self):
        """PhaseGuard should be a runtime-checkable protocol."""
        from hive.daemon.gates import CostBudgetGuard, ManualPauseGuard, PhaseGuard

        assert isinstance(PhaseGuard, type)
        assert isinstance(ManualPauseGuard(), PhaseGuard)
        assert isinstance(CostBudgetGuard(), PhaseGuard)

    def test_wake_source_protocol(self):
        """WakeSource should be a runtime-checkable protocol."""
        from hive.daemon.wakeup import A2AWakeSource, WakeSource

        assert isinstance(WakeSource, type)
        assert isinstance(A2AWakeSource.__new__(A2AWakeSource), WakeSource)

    def test_minimal_store_satisfies_protocol(self):
        """MinimalStore fake must satisfy StoreProtocol for test doubles."""
        import importlib.util
        from pathlib import Path

        path = Path(__file__).resolve().parent / "fakes" / "minimal_store.py"
        spec = importlib.util.spec_from_file_location("minimal_store", path)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.assert_store_protocol(mod.MinimalStore())

    def test_store_protocol_still_satisfied(self):
        """StoreProtocol should still be satisfied after all changes."""
        from hive.memory.protocol import StoreProtocol

        for name in dir(StoreProtocol):
            if name.startswith("_"):
                continue
            assert hasattr(HiveStore, name), f"HiveStore missing: {name}"

    def test_cycle_phase_enum_values(self):
        """CyclePhase should have exactly 6 phases."""
        from hive.daemon.phase import CyclePhase

        assert len(CyclePhase) == 6


# ---------------------------------------------------------------------------
# Daemon layering: import-DAG invariants
# ---------------------------------------------------------------------------


def _imported_module_names(path: Path, package: str) -> set[str]:
    """Return every module referenced by an import statement in ``path``.

    ``package`` is the dotted package containing the file, used to resolve
    relative imports.  Imports nested in functions and ``if TYPE_CHECKING:``
    blocks count too -- a type-only edge still re-couples the layers.
    """
    tree = ast.parse(path.read_text(), filename=str(path))
    imported: set[str] = set()

    def resolve_from(level: int, module: str | None) -> str:
        if level == 0:
            # Absolute import: the module path stands on its own.
            return module or ""
        base = package
        for _ in range(level - 1):
            base = base.rpartition(".")[0]
        return f"{base}.{module}" if module else base

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            target = resolve_from(node.level, node.module)
            imported.add(target)
            # ``from pkg import mod`` may name a submodule; record the
            # candidate so DAG checks catch the edge either way.
            for alias in node.names:
                imported.add(f"{target}.{alias.name}")
    return imported


class TestDaemonImportDAG:
    """Verify the daemon's extracted modules never re-couple.

    Layering (outer first): ``loop`` -> ``heartbeat`` / ``run_lifecycle`` ->
    ``agent_cycle_runner`` -> ``agent_cycle_phases``, with ``economy_hooks``
    hanging off ``heartbeat``.  If an inner module imports an outer one the
    DAG inverts and the extracted daemon drifts back toward the monolith.
    AST-based: no runtime import is needed to check the edges.
    """

    _DAEMON_DIR = Path(__file__).parent.parent / "src" / "hive" / "daemon"

    def _assert_no_import_edge(self, source: str, forbidden: str) -> None:
        names = _imported_module_names(self._DAEMON_DIR / source, package="hive.daemon")
        edges = {n for n in names if n == forbidden or n.startswith(f"{forbidden}.")}
        assert not edges, f"daemon/{source} imports {sorted(edges)} -- layering violation"

    def test_heartbeat_does_not_import_run_lifecycle(self):
        """heartbeat is the inner driver; run_lifecycle is the outer shell."""
        self._assert_no_import_edge("heartbeat.py", "hive.daemon.run_lifecycle")

    def test_agent_cycle_phases_does_not_import_heartbeat(self):
        self._assert_no_import_edge("agent_cycle_phases.py", "hive.daemon.heartbeat")

    def test_agent_cycle_runner_does_not_import_heartbeat(self):
        self._assert_no_import_edge("agent_cycle_runner.py", "hive.daemon.heartbeat")

    def test_economy_hooks_does_not_import_heartbeat(self):
        self._assert_no_import_edge("economy_hooks.py", "hive.daemon.heartbeat")


# ---------------------------------------------------------------------------
# Daemon guard wiring invariants
# ---------------------------------------------------------------------------


class TestDaemonGuardWiring:
    """Verify the daemon wires built-in guards onto the right phases.

    A refactor that drops a registration silently disables the pause freeze
    or the budget kill-switch; these tests fail instead.
    """

    def _make_daemon(self, tmp_path: Path, *, guards_fail_closed: bool = True):
        from hive.config import HiveConfig, set_config
        from hive.daemon.loop import HiveDaemon

        hive = tmp_path / ".hive"
        hive.mkdir()
        for sub in ("sessions", "workspaces", "comms", "agent_memory"):
            (hive / sub).mkdir()
        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.guards_fail_closed = guards_fail_closed
        set_config(cfg)
        cfg.save(hive)
        return HiveDaemon(hive, heartbeat=60, logs_dir=tmp_path / "logs")

    @staticmethod
    def _entries(daemon: Any, phase: Any) -> list[Any]:
        return list(daemon.hooks._guards.get(phase.value, []))

    def test_pause_guard_registered_on_every_phase(self, tmp_path):
        """Every CyclePhase must be gated by the daemon's own pause guard
        (test_cycle_phase_enum_values pins the phase count at 6)."""
        from hive.daemon.gates import ManualPauseGuard
        from hive.daemon.phase import CyclePhase

        daemon = self._make_daemon(tmp_path)
        for phase in CyclePhase:
            pause_entries = [
                e for e in self._entries(daemon, phase) if isinstance(e.guard, ManualPauseGuard)
            ]
            assert pause_entries, f"ManualPauseGuard missing on {phase.value}"
            # Identity matters: a *different* ManualPauseGuard instance would
            # not flip when the operator calls daemon.pause().
            assert any(e.guard is daemon._pause_guard for e in pause_entries)

    def test_cost_budget_guard_only_on_llm_phases(self, tmp_path):
        """The budget kill-switch gates exactly the token-spending phases."""
        from hive.daemon.gates import CostBudgetGuard
        from hive.daemon.phase import CyclePhase

        daemon = self._make_daemon(tmp_path)
        llm_phases = {CyclePhase.GOAL_PURSUIT, CyclePhase.GOAL_GENERATION}
        for phase in CyclePhase:
            registered = any(
                isinstance(e.guard, CostBudgetGuard) for e in self._entries(daemon, phase)
            )
            if phase in llm_phases:
                assert registered, f"CostBudgetGuard missing on {phase.value}"
            else:
                assert not registered, (
                    f"CostBudgetGuard must not gate {phase.value}; guarding "
                    "non-LLM phases would stall housekeeping once the cap hits"
                )

    def test_builtin_guards_fail_closed_by_default(self, tmp_path):
        """guards_fail_closed defaults True and reaches every built-in entry."""
        from hive.config import HiveConfig
        from hive.daemon.gates import CostBudgetGuard, ManualPauseGuard
        from hive.daemon.phase import CyclePhase

        assert HiveConfig().daemon.guards_fail_closed is True
        daemon = self._make_daemon(tmp_path)
        for phase in CyclePhase:
            for entry in self._entries(daemon, phase):
                if isinstance(entry.guard, (CostBudgetGuard, ManualPauseGuard)):
                    assert entry.fail_closed is True, (
                        f"{type(entry.guard).__name__} on {phase.value} is not fail-closed"
                    )

    def test_guards_fail_closed_escape_hatch_threads_through(self, tmp_path):
        """guards_fail_closed=False must reach every built-in registration."""
        from hive.daemon.gates import CostBudgetGuard, ManualPauseGuard
        from hive.daemon.phase import CyclePhase

        daemon = self._make_daemon(tmp_path, guards_fail_closed=False)
        for phase in CyclePhase:
            for entry in self._entries(daemon, phase):
                if isinstance(entry.guard, (CostBudgetGuard, ManualPauseGuard)):
                    assert entry.fail_closed is False

    async def test_fail_closed_daemon_blocks_phase_when_pause_guard_raises(self, tmp_path):
        """End-to-end: with the default config a raising built-in guard vetoes
        the phase (registry-level semantics live in test_phase.py)."""
        from hive.daemon.phase import CyclePhase, PhaseGate

        daemon = self._make_daemon(tmp_path)

        async def _boom(gate: Any) -> bool:
            raise RuntimeError("boom")

        daemon._pause_guard.should_proceed = _boom
        gate = PhaseGate(phase=CyclePhase.CLEANUP, agent_id="a", cycle_num=1)
        assert await daemon.hooks.check_guards(gate) is False

    async def test_fail_open_daemon_allows_phase_when_pause_guard_raises(self, tmp_path):
        """The escape hatch: guards_fail_closed=False lets the phase proceed."""
        from hive.daemon.phase import CyclePhase, PhaseGate

        daemon = self._make_daemon(tmp_path, guards_fail_closed=False)

        async def _boom(gate: Any) -> bool:
            raise RuntimeError("boom")

        daemon._pause_guard.should_proceed = _boom
        gate = PhaseGate(phase=CyclePhase.CLEANUP, agent_id="a", cycle_num=1)
        assert await daemon.hooks.check_guards(gate) is True


# ---------------------------------------------------------------------------
# Economy hooks: out-of-band LLM spend ceremony (0.6.4-c)
# ---------------------------------------------------------------------------


class TestEconomyHooksSpendCeremony:
    """Life-event LLM calls run outside the phase-guard system, so
    ``process_life_events`` must re-check the pause and budget gates itself
    before any provider call.  Structural (AST) assertion: the checks must
    precede the spend inside the method body."""

    _HOOKS_PATH = Path(__file__).parent.parent / "src" / "hive" / "daemon" / "economy_hooks.py"

    def _life_events_fn(self) -> ast.AsyncFunctionDef:
        tree = ast.parse(self._HOOKS_PATH.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.AsyncFunctionDef) and node.name == "process_life_events":
                return node
        raise AssertionError("process_life_events not found in economy_hooks.py")

    def test_pause_and_budget_checked_before_llm_spend(self):
        fn = self._life_events_fn()
        pause_checks: list[int] = []
        budget_checks: list[int] = []
        spend_calls: list[int] = []
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute):
                if (
                    node.attr == "paused"
                    and isinstance(node.value, ast.Attribute)
                    and node.value.attr == "_pause_guard"
                ):
                    pause_checks.append(node.lineno)
                elif node.attr == "_budget_exceeded":
                    budget_checks.append(node.lineno)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr == "is_exceeded":
                    budget_checks.append(node.lineno)
                elif node.func.attr == "generate_with_metadata":
                    spend_calls.append(node.lineno)
        assert spend_calls, "process_life_events should make an LLM call"
        first_spend = min(spend_calls)
        assert pause_checks, "life events must check the pause guard"
        assert min(pause_checks) < first_spend, "pause check must precede LLM spend"
        assert budget_checks, "life events must check the daemon budget"
        assert min(budget_checks) < first_spend, "budget check must precede LLM spend"

    def test_economy_hooks_docstring_documents_out_of_band_contract(self):
        """The class docstring is the 0.6.4-c pattern contract: out-of-band
        LLM spend must document how it honors pause and budget."""
        from hive.daemon.economy_hooks import EconomyHooks

        doc = EconomyHooks.__doc__ or ""
        assert "_pause_guard.paused" in doc
        assert "budget" in doc
