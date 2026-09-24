"""Contracts keeping operator docs aligned with CLI/config truth."""

from __future__ import annotations

from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]


def test_cli_quickstart_orders_safe_production_path_before_demos() -> None:
    text = (_ROOT / "docs/getting-started/cli-quickstart.md").read_text()

    positions = [
        text.index("hive init"),
        text.index("hive config --apply-secure"),
        text.index("hive config --validate"),
        text.index("hive doctor"),
        text.index("hive start -p coder"),
        text.index("## Simulations and demos"),
    ]
    assert positions == sorted(positions)
    assert "hive config --secure-template" in text
    assert "hive serve --with-daemon" in text
    assert "\N{EM DASH}" not in text


def test_config_truth_docs_name_all_three_views_and_restart_scope() -> None:
    cli = (_ROOT / "docs/guide/cli-reference.md").read_text()
    rest = (_ROOT / "docs/guide/rest-api.md").read_text()

    for flag in ("--persisted", "--effective", "--live", "--explain"):
        assert flag in cli
    assert "reload_class" in cli
    assert "live_source" in rest
    assert "pending_restart_fields" in rest
    assert "standalone daemon's memory" in rest
    assert "\N{EM DASH}" not in cli
