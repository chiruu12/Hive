"""Tests for SubAgentManager and SubAgentToolkit."""

import json
from pathlib import Path

import pytest

from hive.agents.state import AgentState, AgentStatus
from hive.memory.store import HiveStore
from hive.tools.notepad import NotepadManager
from hive.tools.sub_agents import MAX_CHILDREN, SubAgentManager
from hive.tools.sub_agents.toolkit import SubAgentToolkit


@pytest.fixture
async def store(tmp_path: Path) -> HiveStore:
    s = HiveStore(tmp_path / "hive.db")
    await s.initialize()
    return s


@pytest.fixture
async def manager(store: HiveStore, tmp_path: Path) -> SubAgentManager:
    return SubAgentManager(store, tmp_path)


@pytest.fixture
async def parent_agent(store: HiveStore, tmp_path: Path) -> AgentState:
    state = AgentState(
        agent_id="parent-001",
        name="coder",
        role="Write code",
        model="test-model",
        status=AgentStatus.IDLE,
        workspace=str(tmp_path / "workspaces" / "parent-001"),
    )
    await store.save_agent(state)
    return state


class TestSubAgentManager:
    @pytest.mark.asyncio
    async def test_spawn_creates_agent(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState
    ):
        child = await manager.spawn(
            parent_agent_id="parent-001",
            name="reviewer",
            role="Review code",
            task="Review sort.py",
        )
        assert child.agent_id.startswith("sub-reviewer-")
        assert child.spawned_by == "parent-001"
        assert child.max_cycles == 10

        stored = await store.get_agent(child.agent_id)
        assert stored is not None
        assert stored.spawned_by == "parent-001"

    @pytest.mark.asyncio
    async def test_spawn_sets_sub_agent_record(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState
    ):
        child = await manager.spawn(
            parent_agent_id="parent-001",
            name="reviewer",
            role="Review code",
            task="Review sort.py",
        )
        sub = await store.get_sub_agent(child.agent_id)
        assert sub is not None
        assert sub["parent_agent_id"] == "parent-001"
        assert sub["task"] == "Review sort.py"
        assert sub["status"] == "running"

    @pytest.mark.asyncio
    async def test_depth_limit(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState
    ):
        child1 = await manager.spawn(
            parent_agent_id="parent-001",
            name="sub1",
            role="helper",
            task="task 1",
        )
        child2 = await manager.spawn(
            parent_agent_id=child1.agent_id,
            name="sub2",
            role="helper",
            task="task 2",
        )
        assert child2.spawned_by == child1.agent_id

        with pytest.raises(ValueError, match="depth"):
            await manager.spawn(
                parent_agent_id=child2.agent_id,
                name="sub3",
                role="helper",
                task="task 3",
            )

    @pytest.mark.asyncio
    async def test_child_limit(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState
    ):
        for i in range(MAX_CHILDREN):
            await manager.spawn(
                parent_agent_id="parent-001",
                name=f"child-{i}",
                role="helper",
                task=f"task {i}",
            )

        with pytest.raises(ValueError, match="children"):
            await manager.spawn(
                parent_agent_id="parent-001",
                name="extra",
                role="helper",
                task="one too many",
            )

    @pytest.mark.asyncio
    async def test_auto_kill_expired(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState
    ):
        child = await manager.spawn(
            parent_agent_id="parent-001",
            name="temp",
            role="helper",
            task="short task",
            max_cycles=2,
        )
        await store.increment_cycles(child.agent_id)
        await store.increment_cycles(child.agent_id)

        killed = await manager.auto_kill_expired()
        assert child.agent_id in killed

        agent = await store.get_agent(child.agent_id)
        assert agent is not None
        assert agent.status == AgentStatus.DEAD

    @pytest.mark.asyncio
    async def test_terminate(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState
    ):
        child = await manager.spawn(
            parent_agent_id="parent-001",
            name="doomed",
            role="helper",
            task="will be killed",
        )
        result = await manager.terminate(child.agent_id, "parent-001")
        assert "terminated" in result.lower()

        agent = await store.get_agent(child.agent_id)
        assert agent is not None
        assert agent.status == AgentStatus.DEAD

    @pytest.mark.asyncio
    async def test_result_relay(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState
    ):
        child = await manager.spawn(
            parent_agent_id="parent-001",
            name="worker",
            role="helper",
            task="compute something",
        )
        await store.complete_sub_agent(child.agent_id, "The answer is 42.")
        result = await manager.get_result(child.agent_id)
        assert result == "The answer is 42."

    @pytest.mark.asyncio
    async def test_list_sub_agents(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState
    ):
        await manager.spawn(parent_agent_id="parent-001", name="a", role="r", task="t1")
        await manager.spawn(parent_agent_id="parent-001", name="b", role="r", task="t2")
        children = await store.list_sub_agents("parent-001")
        assert len(children) == 2

    @pytest.mark.asyncio
    async def test_inherits_parent_model(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState
    ):
        child = await manager.spawn(
            parent_agent_id="parent-001",
            name="kid",
            role="helper",
            task="something",
        )
        assert child.model == "test-model"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_name",
        [
            "",
            "   ",
            "../escape",
            "./../../plugins/x",
            "foo/bar",
            "foo\\bar",
            "has space",
            "evil@name",
            "..",
        ],
    )
    async def test_spawn_rejects_traversal_names(
        self,
        manager: SubAgentManager,
        store: HiveStore,
        parent_agent: AgentState,
        bad_name: str,
    ):
        with pytest.raises(ValueError, match="Invalid sub-agent name"):
            await manager.spawn(
                parent_agent_id="parent-001",
                name=bad_name,
                role="helper",
                task="should not spawn",
            )
        children = await store.list_sub_agents("parent-001")
        assert children == []

    @pytest.mark.asyncio
    async def test_spawn_workspace_stays_under_workspaces_root(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState, tmp_path: Path
    ):
        child = await manager.spawn(
            parent_agent_id="parent-001",
            name="safe-name",
            role="helper",
            task="ok",
        )
        workspace = Path(child.workspace).resolve()
        root = (tmp_path / "workspaces").resolve()
        assert workspace.relative_to(root)
        assert child.agent_id.startswith("sub-safe-name-")
        assert "/" not in child.agent_id
        assert ".." not in child.agent_id


class TestSubAgentReadIDOR:
    """Read tools must enforce the same parent ownership check as write/terminate."""

    @pytest.fixture
    async def peer_child(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState, tmp_path: Path
    ) -> str:
        peer = AgentState(
            agent_id="parent-peer",
            name="peer",
            role="Other parent",
            model="test-model",
            status=AgentStatus.IDLE,
            workspace=str(tmp_path / "workspaces" / "parent-peer"),
        )
        await store.save_agent(peer)
        child = await manager.spawn(
            parent_agent_id="parent-peer",
            name="secret",
            role="helper",
            task="peer-private task",
        )
        await store.complete_sub_agent(child.agent_id, "peer secret result")
        return child.agent_id

    @pytest.mark.asyncio
    async def test_status_denies_non_owner(
        self,
        manager: SubAgentManager,
        store: HiveStore,
        parent_agent: AgentState,
        peer_child: str,
    ) -> None:
        tk = SubAgentToolkit(manager, store, agent_id="parent-001")
        result = await tk.get_sub_agent_status(peer_child)
        assert "own sub-agents" in result
        assert "peer-private" not in result
        assert "peer secret" not in result

    @pytest.mark.asyncio
    async def test_result_denies_non_owner(
        self,
        manager: SubAgentManager,
        store: HiveStore,
        parent_agent: AgentState,
        peer_child: str,
    ) -> None:
        tk = SubAgentToolkit(manager, store, agent_id="parent-001")
        result = await tk.get_sub_agent_result(peer_child)
        assert "own sub-agents" in result
        assert "peer secret result" not in result

    @pytest.mark.asyncio
    async def test_journal_denies_non_owner(
        self,
        manager: SubAgentManager,
        store: HiveStore,
        parent_agent: AgentState,
        peer_child: str,
        tmp_path: Path,
    ) -> None:
        notepad = NotepadManager(tmp_path / "notepads")
        notepad.write(peer_child, "private journal thoughts")
        tk = SubAgentToolkit(manager, store, agent_id="parent-001", notepad_manager=notepad)
        result = await tk.read_sub_agent_journal(peer_child)
        assert "own sub-agents" in result
        assert "private journal" not in result

    @pytest.mark.asyncio
    async def test_owner_can_read_status_and_result(
        self,
        manager: SubAgentManager,
        store: HiveStore,
        parent_agent: AgentState,
    ) -> None:
        child = await manager.spawn(
            parent_agent_id="parent-001",
            name="mine",
            role="helper",
            task="owned task",
        )
        await store.complete_sub_agent(child.agent_id, "owned result")
        tk = SubAgentToolkit(manager, store, agent_id="parent-001")

        status = json.loads(await tk.get_sub_agent_status(child.agent_id))
        assert status["id"] == child.agent_id
        assert status["task"] == "owned task"
        assert status["result"] == "owned result"
        assert await tk.get_sub_agent_result(child.agent_id) == "owned result"

    @pytest.mark.asyncio
    async def test_missing_sub_agent_returns_not_found(
        self, manager: SubAgentManager, store: HiveStore, parent_agent: AgentState
    ) -> None:
        tk = SubAgentToolkit(manager, store, agent_id="parent-001")
        assert "not found" in await tk.get_sub_agent_status("sub-missing-00000000")
        assert "not found" in await tk.get_sub_agent_result("sub-missing-00000000")
        assert "not found" in await tk.read_sub_agent_journal("sub-missing-00000000")
