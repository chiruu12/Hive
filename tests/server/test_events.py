"""Tests for the daemon lifecycle SSE stream (GET /events/stream)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import socket
import threading
import time
from collections.abc import Iterator
from datetime import datetime
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("fastapi")

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from pydantic import BaseModel  # noqa: E402

import hive.server.routes.events as events_route  # noqa: E402
from hive.agents.suffering import SufferingState  # noqa: E402
from hive.daemon.hooks import HookRegistry  # noqa: E402
from hive.server.app import create_app  # noqa: E402
from hive.server.event_stream import (  # noqa: E402
    STREAMED_EVENTS,
    DaemonEvent,
    EventBus,
    _jsonable,
    attach_daemon_bridge,
)

_REPO_PROFILES = Path(__file__).resolve().parents[2] / "profiles"


def _fake_daemon() -> Any:
    return SimpleNamespace(hooks=HookRegistry())


def _read_sse_event(lines: Iterator[str]) -> dict[str, str]:
    """Read one full SSE message (event:/data: pair terminated by a blank line)."""
    event: str | None = None
    data = ""
    for line in lines:
        if line.startswith("event:"):
            event = line.split(":", 1)[1].strip()
        elif line.startswith("data:"):
            data = line.split(":", 1)[1].strip()
        elif line == "" and event is not None:
            return {"event": event, "data": data}
    raise AssertionError("stream ended before a full SSE event arrived")


class _LoopCapturingServer(uvicorn.Server):
    """Uvicorn server that exposes its event loop for thread-safe publishes."""

    loop: asyncio.AbstractEventLoop | None = None

    async def serve(self, sockets: list[socket.socket] | None = None) -> None:
        self.loop = asyncio.get_running_loop()
        await super().serve(sockets=sockets)


@contextlib.contextmanager
def _run_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config_yaml: str = ""
) -> Iterator[Any]:
    """Run the app under real uvicorn in a thread.

    Neither starlette's TestClient nor httpx's ASGITransport can drive an
    infinite SSE stream (both buffer the full response body), so live-HTTP
    tests go through a real server. The app runs in the server's own event
    loop thread; events must reach it via ``call_soon_threadsafe``.
    """
    shutil.copytree(_REPO_PROFILES, tmp_path / "profiles", dirs_exist_ok=True)
    monkeypatch.chdir(tmp_path)
    if config_yaml:
        (tmp_path / ".hive").mkdir(exist_ok=True)
        (tmp_path / ".hive" / "config.yaml").write_text(config_yaml)
    app = create_app(root=tmp_path)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = _LoopCapturingServer(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="error",
            timeout_graceful_shutdown=1,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError("live server did not start")
        time.sleep(0.02)
    handle = SimpleNamespace(url=f"http://127.0.0.1:{port}", app=app, server=server)
    try:
        yield handle
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def live_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    with _run_server(tmp_path, monkeypatch) as handle:
        yield handle


def _publish(handle: Any, event: DaemonEvent) -> None:
    """Publish into the server loop from the test thread (thread-safe hop)."""
    assert handle.server.loop is not None
    bus = handle.app.state.ctx.event_bus
    handle.server.loop.call_soon_threadsafe(bus.publish, event)


class TestDaemonEvent:
    def test_to_dict_schema(self) -> None:
        event = DaemonEvent.now("cycle_start", agent_id="a1", cycle_num=3)
        payload = event.to_dict()
        assert payload["event_type"] == "cycle_start"
        assert payload["agent_id"] == "a1"
        assert payload["cycle_num"] == 3
        # Timestamp must be present and ISO-8601 parseable.
        datetime.fromisoformat(payload["timestamp"])

    def test_daemon_wide_event_has_null_agent(self) -> None:
        payload = DaemonEvent.now("budget_exceeded", spent_usd=1.0).to_dict()
        assert payload["agent_id"] is None
        assert payload["spent_usd"] == 1.0


class TestJsonable:
    def test_enum_to_value(self) -> None:
        class Color(Enum):
            RED = "red"

        assert _jsonable(Color.RED) == "red"

    def test_pydantic_model_to_dict(self) -> None:
        class Model(BaseModel):
            x: int

        assert _jsonable(Model(x=1)) == {"x": 1}

    def test_nested_containers(self) -> None:
        assert _jsonable({"a": (1, 2), "b": [{"c": True}]}) == {"a": [1, 2], "b": [{"c": True}]}

    def test_unknown_object_falls_back_to_str(self) -> None:
        sentinel = object()
        assert _jsonable(sentinel) == str(sentinel)


class TestEventBus:
    @pytest.mark.asyncio
    async def test_publish_reaches_subscriber(self) -> None:
        bus = EventBus()
        queue = bus.subscribe()
        bus.publish(DaemonEvent.now("cycle_start", agent_id="a1", cycle_num=1))
        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert event.event_type == "cycle_start"
        assert event.agent_id == "a1"

    @pytest.mark.asyncio
    async def test_multiple_subscribers_independent_streams(self) -> None:
        bus = EventBus()
        q1, q2 = bus.subscribe(), bus.subscribe()
        bus.publish(DaemonEvent.now("agent_paused", agent_id="a1"))
        for q in (q1, q2):
            assert (await asyncio.wait_for(q.get(), timeout=1.0)).event_type == "agent_paused"

        bus.unsubscribe(q1)
        bus.publish(DaemonEvent.now("agent_resumed", agent_id="a1"))
        assert (await asyncio.wait_for(q2.get(), timeout=1.0)).event_type == "agent_resumed"
        assert q1.empty()
        assert bus.subscriber_count == 1

    def test_backpressure_drops_oldest(self) -> None:
        bus = EventBus(max_queue_size=3)
        queue = bus.subscribe()
        for i in range(6):
            bus.publish(DaemonEvent.now("cycle_end", agent_id="a", cycle_num=i))
        assert queue.qsize() == 3
        kept = [queue.get_nowait().data["cycle_num"] for _ in range(3)]
        assert kept == [3, 4, 5]

    def test_publish_without_subscribers_is_noop(self) -> None:
        EventBus().publish(DaemonEvent.now("cycle_start", agent_id="a1"))


class TestDaemonBridge:
    def test_subscribes_to_every_streamed_event(self) -> None:
        daemon = _fake_daemon()
        attach_daemon_bridge(daemon, EventBus())
        for name in STREAMED_EVENTS:
            assert daemon.hooks._handlers.get(name), name

    @pytest.mark.asyncio
    async def test_forwards_hook_payload(self) -> None:
        bus = EventBus()
        daemon = _fake_daemon()
        attach_daemon_bridge(daemon, bus)
        queue = bus.subscribe()

        await daemon.hooks.emit("goal_abandoned", agent_id="a1", goal_id="g-9")
        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert event.event_type == "goal_abandoned"
        assert event.agent_id == "a1"
        assert event.data == {"goal_id": "g-9"}

    @pytest.mark.asyncio
    async def test_suffering_state_serializes_to_json_safe_dict(self) -> None:
        bus = EventBus()
        daemon = _fake_daemon()
        attach_daemon_bridge(daemon, bus)
        queue = bus.subscribe()

        await daemon.hooks.emit(
            "suffering_changed",
            agent_id="a1",
            suffering_state=SufferingState(agent_id="a1"),
        )
        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        state = event.data["suffering_state"]
        assert isinstance(state, dict)
        assert state["crisis_active"] is False
        # The whole payload must round-trip through json.dumps (SSE data line).
        json.dumps(event.to_dict())

    @pytest.mark.asyncio
    async def test_slow_client_does_not_block_emit(self) -> None:
        """A lagging subscriber must not stall the daemon's emit path."""
        bus = EventBus(max_queue_size=2)
        daemon = _fake_daemon()
        attach_daemon_bridge(daemon, bus)
        queue = bus.subscribe()  # never drained

        for i in range(10):
            await asyncio.wait_for(
                daemon.hooks.emit("cycle_start", agent_id="a1", cycle_num=i), timeout=1.0
            )

        kept = [queue.get_nowait().data["cycle_num"] for _ in range(2)]
        assert kept == [8, 9]


class TestStreamGenerator:
    @pytest.mark.asyncio
    async def test_events_heartbeat_and_unsubscribe(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(events_route, "HEARTBEAT_SECONDS", 0.05)
        bus = EventBus()
        ctx = SimpleNamespace(event_bus=bus)
        gen = events_route._stream(ctx)  # type: ignore[arg-type]

        first = await gen.__anext__()
        assert first["event"] == "connected"

        bus.publish(DaemonEvent.now("goal_completed", agent_id="a1", goal_id="g1"))
        evt = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
        assert evt["event"] == "goal_completed"
        payload = json.loads(evt["data"])
        assert payload["event_type"] == "goal_completed"
        assert payload["agent_id"] == "a1"
        assert payload["goal_id"] == "g1"
        datetime.fromisoformat(payload["timestamp"])

        heartbeat = await asyncio.wait_for(gen.__anext__(), timeout=1.0)
        assert heartbeat["event"] == "heartbeat"
        datetime.fromisoformat(json.loads(heartbeat["data"])["timestamp"])

        assert bus.subscriber_count == 1
        await gen.aclose()
        assert bus.subscriber_count == 0


class TestHttpStream:
    def test_stream_flow_and_rest_lifecycle_events(self, live_server: Any) -> None:
        """End-to-end: hook-originated and REST lifecycle events over real HTTP."""
        handle = live_server
        assert handle.app.state.ctx.daemon is None  # API-only mode: stream still works
        with httpx.Client(base_url=handle.url, timeout=10.0) as client:
            with client.stream("GET", "/events/stream") as resp:
                assert resp.status_code == 200
                assert resp.headers["content-type"].startswith("text/event-stream")
                lines = resp.iter_lines()

                hello = _read_sse_event(lines)
                assert hello["event"] == "connected"

                _publish(handle, DaemonEvent.now("cycle_start", agent_id="a1", cycle_num=7))
                evt = _read_sse_event(lines)
                assert evt["event"] == "cycle_start"
                assert json.loads(evt["data"])["cycle_num"] == 7

                spawn = client.post("/agents", json={"preset": "coder"})
                assert spawn.status_code == 201
                agent_id = spawn.json()["agent_id"]
                evt = _read_sse_event(lines)
                assert evt["event"] == "agent_spawned"
                assert json.loads(evt["data"])["agent_id"] == agent_id

                assert client.post(f"/agents/{agent_id}/pause").status_code == 200
                assert _read_sse_event(lines)["event"] == "agent_paused"

                assert client.post(f"/agents/{agent_id}/resume").status_code == 200
                assert _read_sse_event(lines)["event"] == "agent_resumed"

                assert client.delete(f"/agents/{agent_id}").status_code == 204
                assert _read_sse_event(lines)["event"] == "agent_killed"

    def test_multiple_clients_independent_streams(self, live_server: Any) -> None:
        handle = live_server
        with (
            httpx.Client(base_url=handle.url, timeout=10.0) as c1,
            httpx.Client(base_url=handle.url, timeout=10.0) as c2,
        ):
            with c1.stream("GET", "/events/stream") as r1, c2.stream("GET", "/events/stream") as r2:
                l1, l2 = r1.iter_lines(), r2.iter_lines()
                assert _read_sse_event(l1)["event"] == "connected"
                assert _read_sse_event(l2)["event"] == "connected"

                _publish(
                    handle,
                    DaemonEvent.now("goal_generated", agent_id="a1", goal_id="g1"),
                )
                for lines in (l1, l2):
                    evt = _read_sse_event(lines)
                    assert evt["event"] == "goal_generated"
                    assert json.loads(evt["data"])["goal_id"] == "g1"

                # One client goes away; the other's stream keeps flowing.
                r1.close()
                _publish(handle, DaemonEvent.now("cycle_end", agent_id="a1", cycle_num=8))
                evt = _read_sse_event(l2)
                assert evt["event"] == "cycle_end"
                assert json.loads(evt["data"])["cycle_num"] == 8

    def test_auth_required_when_api_key_set(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        with _run_server(tmp_path, monkeypatch, "server:\n  api_key: testkey123\n") as handle:
            with httpx.Client(base_url=handle.url, timeout=10.0) as client:
                assert client.get("/events/stream").status_code == 401
                assert (
                    client.get("/events/stream", headers={"X-Hive-Key": "wrong"}).status_code == 401
                )
                with client.stream(
                    "GET", "/events/stream", headers={"X-Hive-Key": "testkey123"}
                ) as resp:
                    assert resp.status_code == 200
                    assert _read_sse_event(resp.iter_lines())["event"] == "connected"


class TestBudgetExceededHook:
    @pytest.mark.asyncio
    async def test_budget_kill_switch_emits_hook(self, tmp_path: Path) -> None:
        from hive.config import HiveConfig, set_config
        from hive.daemon.loop import HiveDaemon

        hive = tmp_path / ".hive"
        hive.mkdir()
        for sub in ("sessions", "workspaces", "comms", "agent_memory"):
            (hive / sub).mkdir()
        cfg = HiveConfig()
        cfg.economy.enabled = False
        cfg.daemon.budget_usd = 1.0
        set_config(cfg)
        cfg.save(hive)

        daemon = HiveDaemon(hive, heartbeat=0, logs_dir=tmp_path / "logs")
        bus = EventBus()
        attach_daemon_bridge(daemon, bus)
        queue = bus.subscribe()

        await daemon.budget.record(cost_usd=1.5)
        assert daemon.budget_exceeded is True

        event = await asyncio.wait_for(queue.get(), timeout=1.0)
        assert event.event_type == "budget_exceeded"
        assert event.agent_id is None
        assert event.data["budget_usd"] == 1.0
        assert event.data["spent_usd"] >= 1.0
