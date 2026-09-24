"""Tests for A2A protocol — messaging, threading, toolkit, patterns."""

from pathlib import Path

import pytest

from hive.agents.state import AgentState, AgentStatus
from hive.interactions.a2a import REPLY_TYPE_MAP, A2AMessage, A2AMessageType, A2AStore
from hive.interactions.a2a_patterns import ReviewPattern, SwarmTaskPattern
from hive.memory.store import HiveStore
from hive.tools.a2a import A2AToolkit


@pytest.fixture
def a2a_store(tmp_path: Path) -> A2AStore:
    return A2AStore(tmp_path)


@pytest.fixture
async def hive_store(tmp_path: Path) -> HiveStore:
    s = HiveStore(tmp_path / "hive.db")
    await s.initialize()
    agent_a = AgentState(
        agent_id="agent-a",
        name="coder",
        role="Write code",
        model="test",
        status=AgentStatus.IDLE,
    )
    agent_b = AgentState(
        agent_id="agent-b",
        name="reviewer",
        role="Review code",
        model="test",
        status=AgentStatus.IDLE,
    )
    await s.save_agent(agent_a)
    await s.save_agent(agent_b)
    return s


class TestA2AStore:
    @pytest.mark.asyncio
    async def test_send_and_receive(self, a2a_store: A2AStore):
        msg = A2AMessage(
            type=A2AMessageType.REQUEST,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="Help needed",
            body="Please review my code.",
            expects_reply=True,
        )
        await a2a_store.send(msg)

        inbox = await a2a_store.get_inbox("agent-b")
        assert len(inbox) == 1
        assert inbox[0].from_agent == "agent-a"
        assert inbox[0].subject == "Help needed"

        outbox = await a2a_store.get_outbox("agent-a")
        assert len(outbox) == 1

    @pytest.mark.asyncio
    async def test_unread_filter(self, a2a_store: A2AStore):
        msg = A2AMessage(
            type=A2AMessageType.QUERY,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="Question",
            body="What do you think?",
        )
        await a2a_store.send(msg)

        inbox = await a2a_store.get_inbox("agent-b", unread_only=True)
        assert len(inbox) == 1

        await a2a_store.mark_read("agent-b", msg.message_id)

        inbox_after = await a2a_store.get_inbox("agent-b", unread_only=True)
        assert len(inbox_after) == 0

    @pytest.mark.asyncio
    async def test_mark_read_exact_message_id_not_substring(self, a2a_store: A2AStore):
        """mark_read must match message_id exactly -- not a substring of the line."""
        msg_short = A2AMessage(
            message_id="msg-abcd",
            type=A2AMessageType.QUERY,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="short",
            body="one",
        )
        msg_long = A2AMessage(
            message_id="msg-abcdefgh",
            type=A2AMessageType.QUERY,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="long",
            body="two",
        )
        await a2a_store.send(msg_short)
        await a2a_store.send(msg_long)

        await a2a_store.mark_read("agent-b", "msg-abcd")

        inbox = await a2a_store.get_inbox("agent-b", unread_only=False)
        by_id = {m.message_id: m for m in inbox}
        assert by_id["msg-abcd"].read is True
        assert by_id["msg-abcdefgh"].read is False

    @pytest.mark.asyncio
    async def test_mark_read_rejects_empty_message_id(self, a2a_store: A2AStore):
        with pytest.raises(ValueError, match="non-empty"):
            await a2a_store.mark_read("agent-b", "")
        with pytest.raises(ValueError, match="non-empty"):
            await a2a_store.mark_read("agent-b", "   ")

    @pytest.mark.asyncio
    async def test_thread_retrieval(self, a2a_store: A2AStore):
        msg1 = A2AMessage(
            type=A2AMessageType.REQUEST,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="Review code",
            body="Please look at sort.py",
        )
        await a2a_store.send(msg1)

        msg2 = A2AMessage(
            type=A2AMessageType.RESPONSE,
            from_agent="agent-b",
            to_agent="agent-a",
            subject="Re: Review code",
            body="Looks good, minor issues.",
            reply_to=msg1.message_id,
        )
        await a2a_store.send(msg2)

        msg3 = A2AMessage(
            type=A2AMessageType.RESPONSE,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="Re: Re: Review code",
            body="Fixed the issues.",
            reply_to=msg2.message_id,
        )
        await a2a_store.send(msg3)

        thread = await a2a_store.get_thread("agent-a", msg1.message_id)
        assert len(thread) == 3
        assert thread[0].message_id == msg1.message_id
        assert thread[-1].message_id == msg3.message_id

    @pytest.mark.asyncio
    async def test_get_message(self, a2a_store: A2AStore):
        msg = A2AMessage(
            type=A2AMessageType.QUERY,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="Test",
            body="Hello",
        )
        await a2a_store.send(msg)

        found = await a2a_store.get_message("agent-b", msg.message_id)
        assert found is not None
        assert found.body == "Hello"

    @pytest.mark.asyncio
    async def test_pending_requests(self, a2a_store: A2AStore):
        msg = A2AMessage(
            type=A2AMessageType.REQUEST,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="Do this",
            body="Task details",
            expects_reply=True,
        )
        await a2a_store.send(msg)

        pending = await a2a_store.get_pending_requests("agent-b")
        assert len(pending) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "bad_id",
        [
            "../etc",
            "..\\windows",
            "foo/bar",
            "foo\\bar",
            "../../tmp",
            "a/../../b",
            "",
            "has\x00null",
        ],
    )
    async def test_rejects_path_traversal_agent_ids(
        self, a2a_store: A2AStore, bad_id: str, tmp_path: Path
    ):
        """PoC-style ids must not escape the a2a jail."""
        msg = A2AMessage(
            type=A2AMessageType.REQUEST,
            from_agent="agent-a",
            to_agent=bad_id,
            subject="pwn",
            body="traversal",
        )
        with pytest.raises(ValueError, match="Invalid agent id"):
            await a2a_store.send(msg)

        with pytest.raises(ValueError, match="Invalid agent id"):
            await a2a_store.get_inbox(bad_id)

        # Classic PoC: ../etc must not create a sibling of a2a/.
        assert not (tmp_path / "etc").exists()
        assert not (tmp_path / "windows").exists()

    @pytest.mark.asyncio
    async def test_existence_acl_when_store_configured(self, tmp_path: Path, hive_store: HiveStore):
        from hive.errors import AgentNotFoundError

        store = A2AStore(tmp_path, store=hive_store)
        msg = A2AMessage(
            type=A2AMessageType.REQUEST,
            from_agent="agent-a",
            to_agent="ghost-999",
            subject="nope",
            body="missing target",
        )
        with pytest.raises(AgentNotFoundError, match="Agent not found"):
            await store.send(msg)

        ok = A2AMessage(
            type=A2AMessageType.REQUEST,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="ok",
            body="exists",
        )
        await store.send(ok)
        inbox = await store.get_inbox("agent-b")
        assert len(inbox) == 1


class TestA2AToolkit:
    @pytest.mark.asyncio
    async def test_tool_discovery(self, a2a_store: A2AStore, hive_store: HiveStore):
        tk = A2AToolkit(a2a_store, hive_store, agent_id="agent-a")
        tools = tk.get_tools()
        names = {t.name for t in tools}
        assert "send_request" in names
        assert "check_inbox" in names
        assert "reply" in names
        assert "reject_request" in names
        assert "find_agent" in names

    @pytest.mark.asyncio
    async def test_send_and_check_inbox(self, a2a_store: A2AStore, hive_store: HiveStore):
        tk_a = A2AToolkit(a2a_store, hive_store, agent_id="agent-a")
        tk_b = A2AToolkit(a2a_store, hive_store, agent_id="agent-b")

        result = await tk_a.send_request(
            to_agent="agent-b",
            subject="Need review",
            body="Review sort.py please",
        )
        assert "sent" in result

        inbox = await tk_b.check_inbox(unread_only=True)
        assert "agent-a" in inbox
        assert "Need review" in inbox

    @pytest.mark.asyncio
    async def test_reply_auto_selects_type(self, a2a_store: A2AStore, hive_store: HiveStore):
        msg = A2AMessage(
            type=A2AMessageType.QUERY,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="Question",
            body="How does this work?",
        )
        await a2a_store.send(msg)

        tk_b = A2AToolkit(a2a_store, hive_store, agent_id="agent-b")
        result = await tk_b.reply(msg.message_id, "It works like this...")
        assert '"answer"' in result

    @pytest.mark.asyncio
    async def test_reject_request(self, a2a_store: A2AStore, hive_store: HiveStore):
        msg = A2AMessage(
            type=A2AMessageType.REQUEST,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="Big task",
            body="Do everything",
        )
        await a2a_store.send(msg)

        tk_b = A2AToolkit(a2a_store, hive_store, agent_id="agent-b")
        result = await tk_b.reject_request(msg.message_id, "Too busy")
        assert "rejected" in result

        inbox_a = await a2a_store.get_inbox("agent-a")
        reject_msgs = [m for m in inbox_a if m.type == A2AMessageType.REJECT]
        assert len(reject_msgs) == 1

    @pytest.mark.asyncio
    async def test_accept_request(self, a2a_store: A2AStore, hive_store: HiveStore):
        msg = A2AMessage(
            type=A2AMessageType.DELEGATE,
            from_agent="agent-a",
            to_agent="agent-b",
            subject="Take this task",
            body="Review the PR",
        )
        await a2a_store.send(msg)

        tk_b = A2AToolkit(a2a_store, hive_store, agent_id="agent-b")
        result = await tk_b.accept_request(msg.message_id, "On it!")
        assert "accepted" in result

    @pytest.mark.asyncio
    async def test_list_agents(self, a2a_store: A2AStore, hive_store: HiveStore):
        tk_a = A2AToolkit(a2a_store, hive_store, agent_id="agent-a")
        result = await tk_a.list_agents()
        assert "agent-b" in result
        assert "reviewer" in result

    @pytest.mark.asyncio
    async def test_send_resolves_unique_name_when_acl_on(
        self, tmp_path: Path, hive_store: HiveStore
    ):
        """Name-based sends must land in the agent's id inbox when ACL is on."""
        a2a = A2AStore(tmp_path, store=hive_store)
        tk_a = A2AToolkit(a2a, hive_store, agent_id="agent-a")
        tk_b = A2AToolkit(a2a, hive_store, agent_id="agent-b")

        result = await tk_a.send_request(
            to_agent="reviewer",
            subject="Need review",
            body="Please review",
        )
        assert '"status": "sent"' in result
        assert '"to": "agent-b"' in result

        inbox = await tk_b.check_inbox(unread_only=True)
        assert "agent-a" in inbox
        assert "Need review" in inbox
        # Must write under agent_id, not the display name.
        assert (tmp_path / "a2a" / "agent-b" / "inbox.jsonl").exists()
        assert not (tmp_path / "a2a" / "reviewer").exists()

    @pytest.mark.asyncio
    async def test_send_rejects_unknown_and_ambiguous_names(
        self, tmp_path: Path, hive_store: HiveStore
    ):
        await hive_store.save_agent(
            AgentState(
                agent_id="agent-c",
                name="reviewer",
                role="Also reviews",
                model="test",
                status=AgentStatus.IDLE,
            )
        )
        a2a = A2AStore(tmp_path, store=hive_store)
        tk = A2AToolkit(a2a, hive_store, agent_id="agent-a")

        missing = await tk.send_query(to_agent="ghost", question="anyone home?")
        assert missing == "Agent not found: ghost"

        ambiguous = await tk.send_review_request(
            to_agent="reviewer",
            subject="review",
            body="which one?",
        )
        assert ambiguous.startswith("Ambiguous target agent:")
        assert list((tmp_path / "a2a").glob("*/inbox.jsonl")) == []

    @pytest.mark.asyncio
    async def test_send_without_acl_still_accepts_raw_ids(
        self, a2a_store: A2AStore, hive_store: HiveStore
    ):
        """Demos omit A2AStore.store; toolkit must not force ACL resolution."""
        tk = A2AToolkit(a2a_store, hive_store, agent_id="agent-a")
        result = await tk.send_request(
            to_agent="writer-demo",
            subject="demo",
            body="no hive ACL",
        )
        assert '"status": "sent"' in result
        assert '"to": "writer-demo"' in result


class TestA2APatterns:
    @pytest.mark.asyncio
    async def test_review_pattern(self, a2a_store: A2AStore):
        pattern = ReviewPattern(max_rounds=3)
        result = await pattern.execute(
            a2a_store, "agent-a", ["agent-b"], "Review my sort implementation"
        )
        assert result["status"] == "review_requested"
        assert result["reviewer"] == "agent-b"

        inbox = await a2a_store.get_inbox("agent-b")
        assert len(inbox) == 1
        assert inbox[0].type == A2AMessageType.REVIEW

    @pytest.mark.asyncio
    async def test_swarm_pattern(self, a2a_store: A2AStore):
        pattern = SwarmTaskPattern()
        result = await pattern.execute(
            a2a_store,
            "agent-a",
            ["agent-b", "agent-c"],
            "Solve this problem",
        )
        assert result["status"] == "broadcast_sent"
        assert len(result["message_ids"]) == 2

        inbox_b = await a2a_store.get_inbox("agent-b")
        inbox_c = await a2a_store.get_inbox("agent-c")
        assert len(inbox_b) == 1
        assert len(inbox_c) == 1


class TestReplyTypeMap:
    def test_request_maps_to_response(self):
        assert REPLY_TYPE_MAP[A2AMessageType.REQUEST] == A2AMessageType.RESPONSE

    def test_query_maps_to_answer(self):
        assert REPLY_TYPE_MAP[A2AMessageType.QUERY] == A2AMessageType.ANSWER

    def test_review_maps_to_feedback(self):
        assert REPLY_TYPE_MAP[A2AMessageType.REVIEW] == A2AMessageType.FEEDBACK

    def test_delegate_maps_to_ack(self):
        assert REPLY_TYPE_MAP[A2AMessageType.DELEGATE] == A2AMessageType.ACK


class TestDaemonA2AWiring:
    @pytest.mark.asyncio
    async def test_daemon_a2a_store_receives_hive_store(self, tmp_path: Path) -> None:
        """Daemon path must enable A2A existence ACL (same as Comms)."""
        from hive.config import HiveConfig, set_config
        from hive.daemon.loop import HiveDaemon

        hive_dir = tmp_path / ".hive"
        hive_dir.mkdir()
        for sub in ("sessions", "workspaces", "comms", "agent_memory"):
            (hive_dir / sub).mkdir()

        cfg = HiveConfig()
        cfg.economy.enabled = False
        set_config(cfg)
        cfg.save(hive_dir)

        daemon = HiveDaemon(hive_dir, heartbeat=0, logs_dir=tmp_path / "logs")
        assert daemon._a2a_store._store is daemon._store  # noqa: SLF001
        assert daemon._delegation._a2a_store is daemon._a2a_store  # noqa: SLF001
