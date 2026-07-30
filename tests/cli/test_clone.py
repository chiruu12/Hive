"""Tests for ``hive clone`` and shared clone helpers (T2-12)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hive.agents.identity import AgentIdentity, IdentityManager
from hive.agents.state import AgentState, AgentStatus
from hive.cli.clone import CloneOptions, clone_agent
from hive.cli.main import app
from hive.memory.store import HiveStore

runner = CliRunner()


@pytest.fixture
def in_tmp_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _init(cwd: Path) -> Path:
    result = runner.invoke(app, ["init", "--yes"])
    assert result.exit_code == 0
    profile_dir = cwd / "profiles"
    profile_dir.mkdir(exist_ok=True)
    (profile_dir / "coder.yaml").write_text(
        'name: coder\nrole: "Test agent"\nmodel: claude-haiku-4-5\n'
        "autonomy: high\nmax_steps: 5\n"
    )
    return cwd / ".hive"


async def _seed_agent(hive_dir: Path) -> str:
    store = HiveStore(hive_dir / "hive.db")
    await store.initialize()
    agent_id = "coder-aaaaaaaa"
    await store.save_agent(
        AgentState(
            agent_id=agent_id,
            name="coder",
            role="Test agent",
            model="claude-haiku-4-5",
            status=AgentStatus.IDLE,
            workspace=str(hive_dir / "workspaces" / agent_id),
        )
    )
    # Write raw notepad so clone can copy byte-for-byte (NotepadManager.write appends stamps).
    path = hive_dir / "journals" / agent_id
    path.mkdir(parents=True, exist_ok=True)
    (path / "notepad.md").write_text("# source notes\n")
    await store.save_goal("goal-src-1", agent_id, "Ship clone", priority=2)
    IdentityManager(hive_dir).save(
        AgentIdentity(
            agent_id=agent_id,
            display_name="Atlas",
            traits=["curious"],
            domains=["code"],
            narrative="Once upon a hive",
        )
    )
    mem_dir = hive_dir / "memory" / agent_id
    mem_dir.mkdir(parents=True)
    (mem_dir / "memories.jsonl").write_text(
        json.dumps(
            {
                "memory_id": "m1",
                "agent_id": agent_id,
                "thought": "remember this",
                "metadata": {},
                "ts": "2026-01-01T00:00:00+00:00",
                "access_count": 0,
                "last_accessed": None,
            }
        )
        + "\n"
    )
    return agent_id


class TestCloneHelpers:
    def test_default_copies_profile_and_notepad(self, in_tmp_cwd: Path) -> None:
        hive = _init(in_tmp_cwd)
        source_id = asyncio.run(_seed_agent(hive))
        result = asyncio.run(clone_agent(hive, source_id, "bob"))
        assert result.name == "bob"
        assert result.agent_id.startswith("bob-")
        assert "profile" in result.copied
        assert "notepad" in result.copied
        assert "memory" not in result.copied
        assert "goals" not in result.copied
        assert "identity" not in result.copied
        dest_pad = hive / "journals" / result.agent_id / "notepad.md"
        assert dest_pad.read_text() == "# source notes\n"

    def test_with_flags_copy_optional_state(self, in_tmp_cwd: Path) -> None:
        hive = _init(in_tmp_cwd)
        source_id = asyncio.run(_seed_agent(hive))
        result = asyncio.run(
            clone_agent(
                hive,
                source_id,
                "carol",
                CloneOptions(with_memory=True, with_goals=True, with_identity=True),
            )
        )
        assert set(result.copied) >= {"profile", "notepad", "memory", "goals", "identity"}
        mem = (hive / "memory" / result.agent_id / "memories.jsonl").read_text()
        assert result.agent_id in mem
        assert source_id not in mem
        store = HiveStore(hive / "hive.db")
        goals = asyncio.run(store.list_agent_goals(result.agent_id, limit=10))
        assert len(goals) == 1
        assert goals[0]["objective"] == "Ship clone"
        identity = IdentityManager(hive).load(result.agent_id)
        assert identity is not None
        assert identity.narrative == "Once upon a hive"
        assert identity.display_name in {"Atlas", "Atlas-clone"}


class TestCloneCLI:
    def test_clone_json(self, in_tmp_cwd: Path) -> None:
        hive = _init(in_tmp_cwd)
        source_id = asyncio.run(_seed_agent(hive))
        result = runner.invoke(app, ["clone", source_id, "dave", "--json"])
        assert result.exit_code == 0, result.output
        payload = json.loads(result.output)
        assert payload["ok"] is True
        assert payload["action"] == "clone"
        assert payload["name"] == "dave"
        assert "profile" in payload["copied"]

    def test_clone_missing_source(self, in_tmp_cwd: Path) -> None:
        _init(in_tmp_cwd)
        result = runner.invoke(app, ["clone", "nope", "x", "--json"])
        assert result.exit_code == 1

    def test_clone_requires_init(self, in_tmp_cwd: Path) -> None:
        result = runner.invoke(app, ["clone", "a", "b"])
        assert result.exit_code == 1
        assert "init" in result.output.lower()
