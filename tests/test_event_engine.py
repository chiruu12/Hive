"""Tests for event engine, stats manager, and life summaries."""

from pathlib import Path
from unittest.mock import patch

from hive.world.event_catalog import EVENT_MAP, EVENTS
from hive.world.event_engine import EventEngine
from hive.world.events import Choice, EventOutcome, LifeEvent, StatEffect
from hive.world.state import WorldState
from hive.world.stats import StatsManager


def test_stats_apply_valid(tmp_dir):
    mgr = StatsManager(tmp_dir)
    s = mgr.get("agent-1")
    assert s.happiness == 0.5
    mgr.apply_effect("agent-1", "happiness", 0.1)
    assert mgr.get("agent-1").happiness == 0.6


def test_stats_apply_unknown_warns(tmp_dir):
    mgr = StatsManager(tmp_dir)
    result = mgr.apply_effect("agent-1", "telepathy", 0.5)
    assert result == 0.0


def test_stats_clamped(tmp_dir):
    mgr = StatsManager(tmp_dir)
    mgr.apply_effect("agent-1", "happiness", 10.0)
    assert mgr.get("agent-1").happiness == 1.0
    mgr.apply_effect("agent-1", "happiness", -20.0)
    assert mgr.get("agent-1").happiness == 0.0


def test_stats_tick(tmp_dir):
    mgr = StatsManager(tmp_dir)
    s = mgr.get("agent-1")
    s.energy = 0.5
    mgr.tick("agent-1")
    assert mgr.get("agent-1").energy == 0.55
    assert mgr.get("agent-1").cycles_alive == 1


def test_stats_persist(tmp_dir):
    mgr1 = StatsManager(tmp_dir)
    mgr1.apply_effect("agent-1", "health", -0.2)

    mgr2 = StatsManager(tmp_dir)
    assert abs(mgr2.get("agent-1").health - 0.6) < 0.001


def test_event_engine_roll(tmp_dir):
    stats = StatsManager(tmp_dir)
    world = WorldState(tmp_dir)
    engine = EventEngine(stats, world, tmp_dir)

    stats.get("agent-1").cycles_alive = 20
    events = engine.roll_events("agent-1", cycle=1)
    # May or may not fire (30% chance), but shouldn't crash
    assert isinstance(events, list)


def test_event_engine_apply_choice(tmp_dir):
    stats = StatsManager(tmp_dir)
    world = WorldState(tmp_dir)
    engine = EventEngine(stats, world, tmp_dir)

    event = LifeEvent(
        event_id="test_event",
        name="Test Event",
        description="A test",
        category="test",
        choices=[
            Choice(
                id="opt_a",
                description="Option A",
                stat_effects=[
                    StatEffect(stat="money", change=-100),
                    StatEffect(stat="happiness", change=0.1),
                ],
            ),
        ],
    )

    outcome = engine.apply_choice("agent-1", event, "opt_a", cycle=5)
    assert outcome.choice_id == "opt_a"
    assert -200 <= outcome.stat_changes["money"] <= -30
    assert 0.03 <= outcome.stat_changes["happiness"] <= 0.2

    fin = world.get_finances("agent-1")
    assert fin.balance < 100  # lost money (with luck variance)

    assert stats.get("agent-1").happiness > 0.5  # increased from base 0.5


def test_event_engine_invalid_choice_defaults(tmp_dir):
    stats = StatsManager(tmp_dir)
    world = WorldState(tmp_dir)
    engine = EventEngine(stats, world, tmp_dir)

    event = LifeEvent(
        event_id="test",
        name="Test",
        description="Test",
        category="test",
        choices=[
            Choice(id="only_option", description="The only way", stat_effects=[]),
        ],
    )

    outcome = engine.apply_choice("agent-1", event, "nonexistent", cycle=1)
    assert outcome.choice_id == "only_option"


def test_event_engine_history_persists(tmp_dir):
    stats = StatsManager(tmp_dir)
    world = WorldState(tmp_dir)
    engine1 = EventEngine(stats, world, tmp_dir)

    event = LifeEvent(
        event_id="persist_test",
        name="Persist Test",
        description="Test",
        category="test",
        choices=[Choice(id="go", description="Go", stat_effects=[])],
    )
    engine1.apply_choice("agent-1", event, "go", cycle=1)
    assert len(engine1.get_history("agent-1")) == 1

    engine2 = EventEngine(stats, world, tmp_dir)
    assert len(engine2.get_history("agent-1")) == 1


def test_event_engine_eligibility_cooldown_survives_reload(tmp_dir: Path) -> None:
    """Persisted history must keep cooling down an event after process restart."""
    stats = StatsManager(tmp_dir)
    world = WorldState(tmp_dir)
    engine1 = EventEngine(stats, world, tmp_dir)
    stats.get("agent-1").cycles_alive = 20

    event = EVENT_MAP["rent_increase"]
    engine1.apply_choice("agent-1", event, event.choices[0].id, cycle=1)
    blocked_before = {e.event_id for e in engine1._get_eligible("agent-1", stats.get("agent-1"))}
    assert event.event_id not in blocked_before

    engine2 = EventEngine(stats, world, tmp_dir)
    assert len(engine2.get_history("agent-1")) == 1
    blocked_after = {e.event_id for e in engine2._get_eligible("agent-1", stats.get("agent-1"))}
    assert event.event_id not in blocked_after


def test_event_engine_corrupt_history_skipped(tmp_dir: Path) -> None:
    """Malformed / blank JSONL lines must not poison load or block new outcomes."""
    good = EventOutcome(
        agent_id="agent-1",
        event_id="ok_event",
        event_name="OK",
        choice_id="go",
        choice_description="Go",
        cycle=1,
    )
    history = tmp_dir / "event_history.jsonl"
    history.write_text(
        "\n".join(
            [
                "{not json",
                "",
                "   ",
                good.model_dump_json(),
                '{"agent_id": "agent-2", "event_id": 123}',  # schema mismatch
                '{"torn":',
            ]
        )
        + "\n"
    )

    stats = StatsManager(tmp_dir)
    world = WorldState(tmp_dir)
    engine = EventEngine(stats, world, tmp_dir)

    loaded = engine.get_history()
    assert len(loaded) == 1
    assert loaded[0].event_id == "ok_event"
    assert loaded[0].agent_id == "agent-1"

    event = LifeEvent(
        event_id="after_corrupt",
        name="After",
        description="Still works",
        category="test",
        choices=[Choice(id="go", description="Go", stat_effects=[])],
    )
    engine.apply_choice("agent-2", event, "go", cycle=2)
    assert len(engine.get_history("agent-2")) == 1


def test_event_engine_persist_failure_keeps_in_memory(tmp_dir: Path) -> None:
    """Disk write failure must not crash apply_choice; in-memory outcome remains."""
    import builtins

    stats = StatsManager(tmp_dir)
    world = WorldState(tmp_dir)
    engine = EventEngine(stats, world, tmp_dir)
    event = LifeEvent(
        event_id="disk_full",
        name="Disk Full",
        description="Test",
        category="test",
        choices=[Choice(id="go", description="Go", stat_effects=[])],
    )
    history_path = engine._history_path
    assert history_path is not None
    real_open = builtins.open

    def _open(file: object, mode: str = "r", *args: object, **kwargs: object):
        if Path(file) == history_path and "a" in mode:
            raise OSError("disk full")
        return real_open(file, mode, *args, **kwargs)

    with patch("builtins.open", side_effect=_open):
        outcome = engine.apply_choice("agent-1", event, "go", cycle=1)

    assert outcome.event_id == "disk_full"
    assert len(engine.get_history("agent-1")) == 1
    # Failed write left nothing durable for the next process.
    engine2 = EventEngine(stats, world, tmp_dir)
    assert engine2.get_history("agent-1") == []


def test_event_catalog_valid():
    for event in EVENTS:
        assert event.event_id
        assert event.name
        assert len(event.choices) >= 1
        for choice in event.choices:
            assert choice.id
            assert choice.description


def test_eligibility_isolated_per_agent(tmp_dir):
    """Event fired for agent-1 should not block agent-2 from the same event."""
    stats = StatsManager(tmp_dir)
    world = WorldState(tmp_dir)
    engine = EventEngine(stats, world, tmp_dir)

    stats.get("agent-1").cycles_alive = 20
    stats.get("agent-2").cycles_alive = 20

    # Use rent_increase — a real catalog event with no prerequisites
    event = EVENT_MAP["rent_increase"]

    # Both agents should be eligible before any history
    a1_before = {e.event_id for e in engine._get_eligible("agent-1", stats.get("agent-1"))}
    a2_before = {e.event_id for e in engine._get_eligible("agent-2", stats.get("agent-2"))}
    assert event.event_id in a1_before, "agent-1 should be eligible initially"
    assert event.event_id in a2_before, "agent-2 should be eligible initially"

    # Fire the event for agent-1 only
    engine.apply_choice("agent-1", event, event.choices[0].id, cycle=1)

    a1_after = {e.event_id for e in engine._get_eligible("agent-1", stats.get("agent-1"))}
    a2_after = {e.event_id for e in engine._get_eligible("agent-2", stats.get("agent-2"))}

    assert event.event_id not in a1_after, "agent-1 should be blocked from its recent event"
    assert event.event_id in a2_after, "agent-2 should still be eligible for the same event"


def test_followup_delay_minimum():
    """All follow-ups should have delay_cycles >= 1."""
    for event in EVENTS:
        for choice in event.choices:
            for fu in choice.follow_up_events:
                assert fu.delay_cycles >= 1, (
                    f"Event {event.event_id} choice {choice.id} "
                    f"follow-up {fu.event_id} has delay_cycles={fu.delay_cycles}"
                )


def test_followup_events_exist():
    """All follow-up event_ids should reference existing events."""
    for event in EVENTS:
        for choice in event.choices:
            for fu in choice.follow_up_events:
                assert fu.event_id in EVENT_MAP, (
                    f"Event {event.event_id} references missing follow-up: {fu.event_id}"
                )
