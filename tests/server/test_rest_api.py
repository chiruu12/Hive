"""Integration tests for the Hive REST API (skipped without the [api] extra)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from hive.server.app import create_app  # noqa: E402

_REPO_PROFILES = Path(__file__).resolve().parents[2] / "profiles"


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    import shutil

    # default_profiles_dir() looks in CWD/profiles first; provide them there so
    # spawn works in the isolated tmp project (dev installs don't package them).
    shutil.copytree(_REPO_PROFILES, tmp_path / "profiles")
    monkeypatch.chdir(tmp_path)
    app = create_app(root=tmp_path)
    with TestClient(app) as c:
        yield c


def test_healthz(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json()["database"] is True


def test_control_plane_ui_served(client: TestClient) -> None:
    resp = client.get("/")
    assert resp.status_code == 200
    assert "text/html" in resp.headers["content-type"]
    assert "Hive" in resp.text and "Pending Approvals" in resp.text
    # XSS hardening: ids are not interpolated into inline JS; clicks are delegated.
    assert 'onclick="decide(' not in resp.text
    assert "data-decision" in resp.text


def test_spawn_list_get_kill(client: TestClient) -> None:
    resp = client.post("/agents", json={"preset": "coder"})
    assert resp.status_code == 201
    agent_id = resp.json()["agent_id"]

    listing = client.get("/agents").json()
    assert any(a["agent_id"] == agent_id for a in listing)

    detail = client.get(f"/agents/{agent_id}")
    assert detail.status_code == 200
    assert detail.json()["status"] == "idle"

    assert client.delete(f"/agents/{agent_id}").status_code == 204
    assert client.get(f"/agents/{agent_id}").json()["status"] == "dead"


def test_clone_agent(client: TestClient) -> None:
    spawned = client.post("/agents", json={"preset": "coder"})
    assert spawned.status_code == 201
    source_id = spawned.json()["agent_id"]

    resp = client.post(
        f"/agents/{source_id}/clone",
        json={"name": "cloned", "with_memory": False, "with_goals": False},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["source_id"] == source_id
    assert body["name"] == "cloned"
    assert body["agent_id"].startswith("cloned-")
    assert "profile" in body["copied"]

    detail = client.get(f"/agents/{body['agent_id']}")
    assert detail.status_code == 200
    assert detail.json()["name"] == "cloned"


def test_get_unknown_agent_404(client: TestClient) -> None:
    assert client.get("/agents/nope").status_code == 404


def test_ambiguous_agent_name_400(client: TestClient) -> None:
    """Two agents sharing a name must 400 AmbiguousAgentError on name lookup."""
    a = client.post("/agents", json={"preset": "coder"})
    b = client.post("/agents", json={"preset": "coder"})
    assert a.status_code == 201
    assert b.status_code == 201
    assert a.json()["agent_id"] != b.json()["agent_id"]

    resp = client.get("/agents/coder")
    assert resp.status_code == 400
    assert "Ambiguous" in resp.json()["detail"]


def test_get_unknown_run_404(client: TestClient) -> None:
    # A missing run must 404, not return 200 + {} (which is indistinguishable
    # from an empty run).
    assert client.get("/runs/does-not-exist").status_code == 404


def test_get_unknown_trace_404(client: TestClient) -> None:
    assert client.get("/runs/does-not-exist/trace").status_code == 404


def test_metrics_exposition(client: TestClient) -> None:
    client.post("/agents", json={"preset": "coder"})
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert 'hive_agents{status="idle"} 1' in resp.text
    assert "hive_goals_completed 0" in resp.text


def test_healthz_ok_when_db_reachable(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "database": True}


def test_healthz_503_when_db_unreachable(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Make the readiness probe's DB call fail; the endpoint must report 503 so a
    # container HEALTHCHECK detects the degraded instance.
    async def boom() -> list[object]:
        raise RuntimeError("database is unreachable")

    monkeypatch.setattr(client.app.state.ctx.store, "list_agents", boom)
    resp = client.get("/healthz")
    assert resp.status_code == 503
    assert resp.json() == {"status": "degraded", "database": False}


def test_nudge(client: TestClient) -> None:
    agent_id = client.post("/agents", json={"preset": "coder"}).json()["agent_id"]
    resp = client.post(f"/agents/{agent_id}/nudge", json={"message": "hi"})
    assert resp.status_code == 202
    assert "nudge_id" in resp.json()


def test_session_isolation(client: TestClient) -> None:
    agent_id = client.post("/agents", json={"preset": "coder"}).json()["agent_id"]
    # Create a session as alice.
    resp = client.post(
        "/sessions",
        json={"agent_id": agent_id, "session_key": "chat-1"},
        headers={"X-Hive-User": "alice"},
    )
    assert resp.status_code == 201
    session_id = resp.json()["session_id"]

    # alice sees it; bob does not (404 cross-tenant).
    alice = {"X-Hive-User": "alice"}
    bob = {"X-Hive-User": "bob"}
    assert client.get(f"/sessions/{session_id}", headers=alice).status_code == 200
    assert client.get(f"/sessions/{session_id}", headers=bob).status_code == 404

    alice_sessions = client.get("/sessions", headers={"X-Hive-User": "alice"}).json()
    assert [s["session_id"] for s in alice_sessions] == [session_id]
    assert client.get("/sessions", headers={"X-Hive-User": "bob"}).json() == []


def test_spawn_unknown_preset_404(client: TestClient) -> None:
    """Missing profile must surface as 404 via ProfileNotFoundError handler."""
    resp = client.post("/agents", json={"preset": "ghost-does-not-exist"})
    assert resp.status_code == 404
    assert "preset" in resp.json()["detail"].lower() or "not found" in resp.json()["detail"].lower()


def test_task_unknown_agent_404(client: TestClient) -> None:
    resp = client.post("/agents/nope/tasks", json={"instruction": "do a thing"})
    assert resp.status_code == 404


def test_task_stream_unknown_agent_404(client: TestClient) -> None:
    resp = client.post("/agents/nope/tasks/stream", json={"instruction": "do a thing"})
    assert resp.status_code == 404


def test_task_empty_instruction_422(client: TestClient) -> None:
    agent_id = client.post("/agents", json={"preset": "coder"}).json()["agent_id"]
    resp = client.post(f"/agents/{agent_id}/tasks", json={"instruction": ""})
    assert resp.status_code == 422


def test_task_stream_empty_instruction_422(client: TestClient) -> None:
    """Stream path shares TaskRequest -- empty instruction must 422 before SSE."""
    agent_id = client.post("/agents", json={"preset": "coder"}).json()["agent_id"]
    resp = client.post(f"/agents/{agent_id}/tasks/stream", json={"instruction": ""})
    assert resp.status_code == 422


def test_task_max_steps_bounds_422(client: TestClient) -> None:
    agent_id = client.post("/agents", json={"preset": "coder"}).json()["agent_id"]
    for bad in (0, -1, 501):
        resp = client.post(
            f"/agents/{agent_id}/tasks",
            json={"instruction": "ok", "max_steps": bad},
        )
        assert resp.status_code == 422, bad


def test_task_stream_max_steps_bounds_422(client: TestClient) -> None:
    """Stream path shares TaskRequest -- max_steps bounds match sync /tasks."""
    agent_id = client.post("/agents", json={"preset": "coder"}).json()["agent_id"]
    for bad in (0, -1, 501):
        resp = client.post(
            f"/agents/{agent_id}/tasks/stream",
            json={"instruction": "ok", "max_steps": bad},
        )
        assert resp.status_code == 422, bad


def test_task_run_mocked_oneshot(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    """Sync task path returns TaskResponse without a real LLM."""
    from hive.runtime.types import TaskResult, TaskStatus

    agent_id = client.post("/agents", json={"preset": "coder"}).json()["agent_id"]
    captured: dict[str, object] = {}

    class _FakeRuntime:
        async def run(self, task: object) -> TaskResult:
            captured["task"] = task
            return TaskResult(
                task_id="task-test01",
                status=TaskStatus.COMPLETED,
                output="done without llm",
                steps_taken=2,
                tool_calls_made=1,
                approval_ids=["ap-x"],
            )

    monkeypatch.setattr(
        "hive.server.routes.tasks.build_oneshot_agent",
        lambda *a, **k: _FakeRuntime(),
    )
    resp = client.post(
        f"/agents/{agent_id}/tasks",
        json={"instruction": "summarize README", "max_steps": 7},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["task_id"] == "task-test01"
    assert body["status"] == "completed"
    assert body["output"] == "done without llm"
    assert body["steps_taken"] == 2
    assert body["tool_calls_made"] == 1
    assert body["approval_ids"] == ["ap-x"]
    assert body["session_id"]
    task = captured["task"]
    assert getattr(task, "instruction") == "summarize README"
    assert getattr(task, "max_steps") == 7


def test_close_session_cross_tenant_404(client: TestClient) -> None:
    """Bob must not close Alice's session (fail closed as 404, not 403)."""
    agent_id = client.post("/agents", json={"preset": "coder"}).json()["agent_id"]
    created = client.post(
        "/sessions",
        json={"agent_id": agent_id, "session_key": "chat-acl"},
        headers={"X-Hive-User": "alice"},
    )
    assert created.status_code == 201
    session_id = created.json()["session_id"]

    assert (
        client.delete(f"/sessions/{session_id}", headers={"X-Hive-User": "bob"}).status_code == 404
    )
    # Alice's session is untouched.
    assert (
        client.get(f"/sessions/{session_id}", headers={"X-Hive-User": "alice"}).status_code == 200
    )
    assert (
        client.delete(f"/sessions/{session_id}", headers={"X-Hive-User": "alice"}).status_code
        == 204
    )


def test_resume_idle_agent_409(client: TestClient) -> None:
    agent_id = client.post("/agents", json={"preset": "coder"}).json()["agent_id"]
    resp = client.post(f"/agents/{agent_id}/resume")
    assert resp.status_code == 409
    assert "not paused" in resp.json()["detail"]


def test_approval_queue_and_resolution(client: TestClient, tmp_path: Path) -> None:
    import asyncio

    from hive.memory.store import HiveStore

    agent_id = client.post("/agents", json={"preset": "coder"}).json()["agent_id"]
    # Seed a pending approval via a fresh store on the same DB (its own connection),
    # so we don't reach into the app's running event loop from the test thread.
    store = HiveStore(tmp_path / ".hive" / "hive.db")
    asyncio.run(store.create_approval("ap-1", agent_id, "shell_exec", '{"cmd":"ls"}', "h1"))

    queue = client.get("/approvals").json()
    assert any(a["approval_id"] == "ap-1" for a in queue)

    # Resolving under a different agent's path must NOT succeed (cross-agent guard).
    other = client.post("/agents", json={"preset": "coder"}).json()["agent_id"]
    assert (
        client.post(f"/agents/{other}/approvals/ap-1", json={"decision": "approve"}).status_code
        == 409
    )
    # Correct agent succeeds.
    resp = client.post(f"/agents/{agent_id}/approvals/ap-1", json={"decision": "approve"})
    assert resp.status_code == 200
    assert resp.json()["status"] == "approved"
    # Second resolution is a conflict.
    assert (
        client.post(f"/agents/{agent_id}/approvals/ap-1", json={"decision": "deny"}).status_code
        == 409
    )
