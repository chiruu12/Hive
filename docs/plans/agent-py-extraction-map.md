# agent.py extraction map (0.6.3-e prep for 0.7.0)

**Status:** prep only — no code moved. This map plus the characterization tests in
`tests/runtime/test_agent_characterization.py` are the safety harness for the 0.7.0 split.

`src/hive/runtime/agent.py` is 1362 lines (waiver: <1400 in `tests/test_solid_validation.py`).
It contains one public class (`Agent`) and one private module-level helper (`_coerce_tools`).
All behavior below is locked by the suites listed under *Coverage*.

## 1. Current module structure

Line spans are inclusive, from a full read of the file; counts exclude inter-section blanks.

| Span | Section | ~Lines | Public? |
|---|---|---|---|
| 1–36 | Module docstring, imports, `logger` | 36 | — |
| 39–49 | `_coerce_tools` (Tool/callable → Tool) | 11 | private |
| 52–159 | `Agent` docstring + `__init__` (toolkit bind/rebind, instructions/persona resolution) | 108 | **public** |
| 161–176 | `_assemble_prompt` (static; base + toolkit instr + response_model schema) | 16 | private |
| 178–185 | `__repr__` / `__str__` | 8 | **public** |
| 187–193 | `observe_tools` (register/clear `on_tool` callback) | 7 | **public** |
| 195–198 | `last_conversation_messages` property | 4 | **public** |
| 200–215 | `get_tools` (extra + toolkit tools, duplicate-name warning) | 16 | **public** |
| 217–275 | `_prepare_conversation` (memory recall, resume path, task/context folding) | 59 | private |
| 277–449 | `_execute_tool_calls` (`_run_one` inner: unknown/approval/timeout/error; sequential vs `asyncio.gather`; `AwaitingApprovalSignal`) | 173 | private |
| 451–528 | `_generate_message` (streaming vs plain, partial-text fallback) | 78 | private |
| 530–546 | `_synthesize_stream_result` (interrupted-stream usage estimate) | 17 | private |
| 548–569 | `run` (thin wrapper: stamps cost/token totals onto `TaskResult`) | 22 | **public** |
| 571–751 | `_run_loop` (ReAct loop: budget reset, input guardrails, generate, tools, max-steps) | 181 | private |
| 753–775 | `_apply_input_guardrail` → `(block_reason, text)` | 23 | private |
| 777–794 | `_apply_output_guardrail` → sanitized text | 18 | private |
| 796–826 | `_sanitize_structured_output` (guardrails × schema re-validation) | 31 | private |
| 828–921 | `run_structured` | 94 | **public** |
| 923–1122 | `run_once` (inline tool loop: approval, timeout, budget, wrap-up generation) | 200 | **public** |
| 1124–1141 | `run_once_sync` | 18 | **public** |
| 1143–1203 | `run_once_structured` | 61 | **public** |
| 1205–1224 | `run_once_structured_sync` | 20 | **public** |
| 1226–1266 | `_write_conversation_log` (JSON transcript, fail-silent) | 41 | private |
| 1268–1281 | `_check_budget` | 14 | private |
| 1283–1304 | `_check_budget_warning` (80% warn-once per budget type) | 22 | private |
| 1306–1323 | `_log_decision` | 18 | private |
| 1325–1337 | `_log_decision_failure` | 13 | private |
| 1339–1362 | `_log_tool` | 24 | private |

## 2. Public API surface (import contract)

`Agent` is re-exported via `hive/runtime/__init__.py`. Importers use both
`from hive.runtime import Agent` (daemon, server) and `from hive.runtime.agent import Agent`
(cli, serve, evals, most tests). No other symbol is imported from the module — `_coerce_tools`
is module-private. After the split, `hive.runtime.agent` must keep re-exporting `Agent`
(and `hive.runtime` must keep working) so all call sites survive unchanged.

Public methods whose signatures must not change:

- `__init__(name, model, instructions, system_prompt, toolkits, tools, memory, max_steps, temperature, log_writer, agent_id, max_cost_usd, max_tokens, response_model, persona, conversation_log_dir, on_text, on_tool, tool_timeout, approval_gate, guardrails, goal_id)`
- `run(task, *, resume_messages, continuation_context, conversation_max_messages) -> TaskResult`
- `run_structured(task, output_type) -> StructuredTaskResult`
- `run_once(message, context=None, max_tool_rounds=5) -> str`
- `run_once_sync(...)` / `run_once_structured(...)` / `run_once_structured_sync(...)`
- `observe_tools(callback | None)`, `get_tools()`, `last_conversation_messages`, `__repr__`, `__str__`

## 3. Proposed module boundaries

Recommended shape: **mixin classes** for the stateful seams (they keep `self._` access and
require zero call-site changes) and **plain functions** for the near-stateless seams.
`Agent` keeps `__init__`, `_assemble_prompt`, dunders, and inherits the mixins.

| New module | Contents | ~Lines | Rationale |
|---|---|---|---|
| `agent_observability.py` | `_write_conversation_log`, `_log_decision`, `_log_decision_failure`, `_log_tool` (mixin) | ~95 | Leaf seam: only reads agent state, never feeds back into control flow. Name avoids clash with the `hive.logging` package. |
| `agent_budget.py` | `_check_budget`, `_check_budget_warning`, shared `_reset_totals()` (mixin or functions over 6 scalar fields) | ~50 | Pure functions of `_total_cost/_total_tokens/_max_*` + warn-once flags. The reset-then-run prelude is duplicated in 4 entry points; extracting forces one definition. |
| `agent_guardrails.py` | `_apply_input_guardrail`, `_apply_output_guardrail` (functions taking `pipeline, agent_name, text`) | ~45 | Stateless over the pipeline; already callable-shape. `_sanitize_structured_output` moves with structured output (it also re-parses). |
| `agent_structured.py` | `run_structured`, `run_once_structured`, `run_once_structured_sync`, `_sanitize_structured_output` (mixin) | ~205 | Self-contained: no tools, no approval gate, no ReAct loop. Depends only on guardrails + budget + provider `generate_structured`. |
| `agent_tools.py` | `_execute_tool_calls`, `get_tools`, `_coerce_tools`, `observe_tools` (mixin) | ~210 | The execution engine: approval gating, concurrency, timeout, error isolation, tool logging. Largest single seam but deeply covered by tests. |
| `agent_once.py` | `run_once`, `run_once_sync` (mixin) | ~220 | One-shot family. **Note:** `run_once` re-implements tool execution inline (approval/timeout/error) instead of calling `_execute_tool_calls`; keep that duplication byte-identical during the split — unifying it is a separate behavior decision, not a mechanical move. |
| `agent_loop.py` | `run`, `_run_loop`, `_prepare_conversation`, `_generate_message`, `_synthesize_stream_result`, `last_conversation_messages` (mixin) | ~490 | The ReAct core; extract last, once every seam it calls has landed. |
| `agent.py` | `Agent` class shell: `__init__`, `_assemble_prompt`, dunders, mixin inheritance; re-exports | ~150 | Construction and prompt assembly stay; everything else is inherited. |

### Cross-cutting dependencies (what the seams share)

| Shared state | Used by |
|---|---|
| `_guardrails` | `_run_loop`, `run_structured`, `run_once`, `run_once_structured`, `_sanitize_structured_output` |
| `_approval_gate` | `_execute_tool_calls`, `run_once` (inline copy) |
| `_total_cost` / `_total_tokens` / `_check_budget*` | `_run_loop`, `run_structured`, `run_once`, `run_once_structured`, `_write_conversation_log` |
| `_log_writer` (`_log_*`) | `_run_loop`, `_execute_tool_calls` |
| `_write_conversation_log` | `_run_loop`, `run_once` (asymmetry: `run_structured` never logs — preserve as-is) |
| `_memory` recall | `_prepare_conversation` only |
| `_tool_timeout` | `_execute_tool_calls`, `run_once` (inline copy) |
| `_on_tool` | `_execute_tool_calls` only |

Because everything flows through `self`, mixins preserve semantics exactly; function-style
extraction (guardrails/budget) needs the fields passed explicitly — do that second, if at all.

## 4. Coverage per seam (gap analysis)

| Seam | Covering tests | Gaps closed by 0.6.3-e |
|---|---|---|
| Construction, instructions/persona, prompt assembly | `test_instructions.py`, `test_persona.py`, `test_toolkit_binding.py`, `test_standalone_agent.py` | `TypeError` on invalid `tools=` entry; `__repr__`/`__str__` |
| ReAct loop (`_run_loop`, `run`) | `test_agent.py::TestReActLoop`, `TestContinuationContextGuardrail`, `TestMemoryRecallFailure`; `test_memory_unification.py` | `run()` cost/token stamping + reset between runs; `task.context` folding into the user message; `last_conversation_messages` property |
| Tool execution (`_execute_tool_calls`) | `test_agent.py::TestParallelToolExecution`, `TestPerToolTimeout`; `test_approval.py::TestRuntimeGating` | `observe_tools` register/clear + callback firing; `get_tools()` duplicate warning |
| Streaming / provider adapter (`_generate_message`, `_synthesize_stream_result`) | `test_agent.py::TestStreaming` | none |
| Guardrail helpers | `test_guardrails.py::TestAgentIntegration`, `test_run_once.py::TestRunOnceGuardrails`, `test_structured.py` guardrail cases | none |
| Structured output | `test_structured.py::TestAgentRunStructured`, `test_run_once.py::TestRunOnceStructured` | none |
| `run_once` family | `test_run_once.py` (all classes), `test_robustness.py` budget wrap-up cases | negative `max_tool_rounds` → `ValueError` |
| Budget | `test_robustness.py::TestBudgetEnforcement`, `TestBudgetWarning`; `test_budget.py` (daemon side) | `run()`-level totals stamping (see above) |
| Conversation/decision/tool logging | `test_conversation_log.py`; `_log_*` via `log_writer` fakes in daemon suites | none |

Pre-existing gaps deliberately **not** closed here (out of scope for prep): no-agent-level
test for `_log_decision*` shapes; no test that `run_structured` skips conversation logging;
no direct test of `conversation_max_messages` capping (only the resume-path default via
`TestContinuationContextGuardrail`). Note them in the 0.7.0 plan if the seams change shape.

## 5. Recommended extraction order (lowest risk first)

1. **`agent_observability.py`** — leaf seam, no control-flow influence. Gate: `test_conversation_log.py`, daemon logging suites.
2. **`agent_budget.py`** — pure functions over scalars; also unifies the 4× duplicated reset prelude. Gate: `test_robustness.py`, `test_run_once.py` budget cases, `test_structured.py` budget cases.
3. **`agent_guardrails.py`** — two stateless helpers. Gate: `test_guardrails.py`, guardrail cases in run_once/structured suites.
4. **`agent_structured.py`** — self-contained public pair. Gate: `test_structured.py`, `TestRunOnceStructured`.
5. **`agent_tools.py`** — execution engine. Gate: `test_agent.py`, `test_approval.py`, `TestRunOnceApprovalGate` (shares semantics via the inline copy).
6. **`agent_once.py`** — run_once family. Gate: `test_run_once.py` in full, `test_robustness.py` wrap-up cases.
7. **`agent_loop.py`** — ReAct core last, when every seam it calls is already a stable import. Gate: full `tests/runtime/` + `tests/integration/` + `test_agent_characterization.py`.

Each step is one commit moving one seam; `Agent` inherits the mixin; no call site changes;
`hive.runtime.agent.Agent` keeps importing.

## 6. Rollback strategy

- **Per-step revert.** Each extraction is an isolated commit; a regression in step *N* reverts
  that commit only — earlier extracted modules stay.
- **Characterization gate.** `tests/runtime/test_agent_characterization.py` + the full
  runtime/structured/run_once/robustness suites must pass before and after each step; these
  tests assert only public behavior, so they must need **zero edits** across the split.
- **Import contract check.** `from hive.runtime.agent import Agent` and
  `from hive.runtime import Agent` both keep working; add an import assertion to the first
  extraction PR if any `__init__` wiring changes.
- **Waiver bookkeeping.** The 1400-line waiver in `test_solid_validation.py` stays green as
  `agent.py` shrinks; once the split lands, replace the size waiver with a layout assertion
  (agent.py under ~200 lines, mixins present) so the module can't silently regrow.
- **Behavioral tripwires.** If a regression escapes CI, the highest-risk seams are
  `_execute_tool_calls` (approval/timeout/concurrency) and `run_once`'s inline duplication —
  bisect those first; both have dedicated suites that run in seconds.
