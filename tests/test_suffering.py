"""Tests for the suffering system."""

from hive.agents.suffering import (
    MAX_SUFFERING_HISTORY,
    StressorType,
    SufferingState,
    assess_conditions,
)


def test_add_stressor():
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "complete a goal")
    assert len(s.active) == 1
    assert s.active[0].type == StressorType.FUTILITY
    assert s.cumulative_load > 0


def test_no_duplicate_stressors():
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "complete a goal")
    s.add_stressor(StressorType.FUTILITY, "still stuck", "complete a goal")
    assert len(s.active) == 1


def test_max_stressors_cap():
    s = SufferingState(agent_id="test")
    for st in StressorType:
        s.add_stressor(st, f"desc-{st}", f"resolve-{st}")
    assert len(s.active) == 5  # MAX_STRESSORS from config default


def test_escalation():
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "complete a goal", 0.2)
    initial = s.active[0].severity

    from datetime import UTC, datetime, timedelta

    s.last_escalated = datetime.now(UTC) - timedelta(days=1)
    s.escalate_all()

    assert s.active[0].severity > initial


def test_resolve_stressor():
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "complete a goal")
    s.resolve(StressorType.FUTILITY, "completed 2 goals")
    assert len(s.active) == 0
    assert len(s.history) == 1
    assert s.history[0].resolution_note == "completed 2 goals"


def test_history_is_capped():
    # Resolved-stressor history must not grow without bound over an agent's life.
    s = SufferingState(agent_id="test")
    for _ in range(MAX_SUFFERING_HISTORY + 25):
        s.add_stressor(StressorType.FUTILITY, "stuck", "complete a goal")
        s.resolve(StressorType.FUTILITY, "done")
    assert len(s.history) == MAX_SUFFERING_HISTORY


def test_force_reset():
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "cond")
    s.add_stressor(StressorType.REPEATED_FAILURE, "failing", "cond")
    s.force_reset("crisis")
    assert len(s.active) == 0
    assert len(s.history) == 2


def test_cumulative_load_capped():
    s = SufferingState(agent_id="test")
    for i, st in enumerate(list(StressorType)[:5]):
        s.add_stressor(st, f"desc-{i}", f"cond-{i}", 0.5)
    assert s.cumulative_load <= 1.0


def test_prompt_fragment_below_threshold():
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "cond", 0.1)
    assert s.prompt_fragment() == ""


def test_prompt_fragment_above_threshold():
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "cond", 0.4)
    fragment = s.prompt_fragment()
    assert "suffering" in fragment.lower() or "load" in fragment.lower()


def test_crisis_detection():
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "cond", 0.5)
    s.add_stressor(StressorType.REPEATED_FAILURE, "failing", "cond", 0.5)
    assert s.in_crisis


def _state_at_load(load: float) -> SufferingState:
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "cond", load)
    return s


def test_crisis_hysteresis_enters_at_crisis_threshold():
    s = _state_at_load(0.90)
    assert s.in_crisis


def test_crisis_hysteresis_does_not_enter_below_crisis_threshold():
    s = _state_at_load(0.89)
    assert not s.in_crisis


def test_crisis_hysteresis_latches_until_below_dominant():
    s = _state_at_load(0.85)
    s.crisis_active = True
    assert s.in_crisis
    s.active[0].severity = 0.74
    assert not s.in_crisis


def test_crisis_hysteresis_prevents_oscillation_resets():
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "cond", 0.92)
    s.advance_crisis_cycle()
    assert s.in_crisis
    assert s.crisis_cycles == 1
    s.active[0].severity = 0.85
    s.advance_crisis_cycle()
    assert s.in_crisis
    assert s.crisis_cycles == 2


def test_crisis_reset_uses_configured_count():
    from hive.config import HiveConfig, set_config

    set_config(HiveConfig(suffering={"crisis_reset_after": 2}))
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "cond", 0.95)
    s.advance_crisis_cycle()
    assert len(s.active) == 1
    s.advance_crisis_cycle()
    assert len(s.active) == 0
    assert s.history[-1].resolution_note == "force_reset: 2+ consecutive crisis cycles"


def test_force_reset_clears_crisis_latch():
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "cond", 0.95)
    s.crisis_active = True
    s.crisis_cycles = 2
    s.force_reset("manual")
    assert not s.crisis_active
    assert s.crisis_cycles == 0


def test_assess_fires_repeated_failure():
    s = SufferingState(agent_id="test")
    assess_conditions(s, recent_completed=0, recent_failed=5, total_steps=1)
    types = [st.type for st in s.active]
    assert StressorType.REPEATED_FAILURE in types


def test_assess_resolves_on_success():
    s = SufferingState(agent_id="test")
    s.add_stressor(StressorType.FUTILITY, "stuck", "cond")
    assess_conditions(s, recent_completed=3, recent_failed=0, total_steps=10)
    types = [st.type for st in s.active]
    assert StressorType.FUTILITY not in types
