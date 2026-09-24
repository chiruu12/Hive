"""Tests for SessionManager."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hive.orchestrator.manager import SessionManager


def _mock_process(stdout: bytes = b"output", stderr: bytes = b"", returncode: int = 0):
    proc = AsyncMock()
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    proc.returncode = returncode
    proc.terminate = MagicMock()
    proc.kill = MagicMock()
    proc.wait = AsyncMock()
    return proc


class TestSessionManager:
    @pytest.fixture
    def manager(self, tmp_path: Path) -> SessionManager:
        hive_dir = tmp_path / ".hive"
        hive_dir.mkdir()
        return SessionManager(hive_dir, max_concurrent=2)

    @pytest.mark.asyncio
    @patch("hive.orchestrator.session.asyncio.create_subprocess_exec")
    async def test_create_returns_session_id(self, mock_exec, manager):
        mock_exec.return_value = _mock_process()

        sid = await manager.create("build api", "/workspace", tool="claude")
        assert sid.startswith("claude-")

    @pytest.mark.asyncio
    @patch("hive.orchestrator.session.asyncio.create_subprocess_exec")
    async def test_create_codex_session(self, mock_exec, manager):
        mock_exec.return_value = _mock_process()

        sid = await manager.create("write tests", "/w", tool="codex")
        assert sid.startswith("codex-")

    @pytest.mark.asyncio
    @patch("hive.orchestrator.session.asyncio.create_subprocess_exec")
    async def test_get_result_after_completion(self, mock_exec, manager):
        mock_exec.return_value = _mock_process(stdout=b"done")

        sid = await manager.create("task", "/w")
        await manager.await_session(sid)

        result = manager.get_result(sid)
        assert result is not None
        assert result.output == "done"
        assert result.exit_code == 0

    @pytest.mark.asyncio
    @patch("hive.orchestrator.session.asyncio.create_subprocess_exec")
    async def test_get_status(self, mock_exec, manager):
        mock_exec.return_value = _mock_process()

        sid = await manager.create("task", "/w")
        await manager.await_session(sid)

        status = manager.get_status(sid)
        assert status == "completed"

    @pytest.mark.asyncio
    async def test_get_status_not_found(self, manager):
        assert manager.get_status("nonexistent") == "not_found"

    @pytest.mark.asyncio
    @patch("hive.orchestrator.session.asyncio.create_subprocess_exec")
    async def test_list_sessions(self, mock_exec, manager):
        mock_exec.return_value = _mock_process()

        await manager.create("t1", "/w")
        await manager.create("t2", "/w", tool="codex")
        sessions = manager.list_sessions()
        assert len(sessions) == 2
        tools = {s["tool"] for s in sessions}
        assert tools == {"claude", "codex"}

    @pytest.mark.asyncio
    @patch("hive.orchestrator.session.asyncio.create_subprocess_exec")
    async def test_persistence(self, mock_exec, manager):
        mock_exec.return_value = _mock_process(stdout=b"result")

        sid = await manager.create("task", "/w")
        await manager.await_session(sid)

        json_path = manager._sessions_dir / f"{sid}.json"
        assert json_path.exists()

    @pytest.mark.asyncio
    @patch("hive.orchestrator.session.asyncio.create_subprocess_exec")
    async def test_semaphore_limits_concurrency(self, mock_exec, manager):
        started = []
        event = asyncio.Event()

        original_mock = _mock_process()

        async def slow_communicate():
            started.append(1)
            await event.wait()
            return (b"ok", b"")

        original_mock.communicate = slow_communicate
        mock_exec.return_value = original_mock

        await manager.create("t1", "/w")
        await manager.create("t2", "/w")
        await manager.create("t3", "/w")
        await asyncio.sleep(0.05)

        # Only 2 should have started (semaphore=2)
        assert len(started) == 2

        event.set()
        await asyncio.sleep(0.05)
        assert len(started) == 3

    @pytest.mark.asyncio
    @patch("hive.orchestrator.session.asyncio.create_subprocess_exec")
    async def test_session_timeout_status_persists(self, mock_exec, manager):
        """Timed-out sessions surface TIMEOUT status and persist the result."""
        proc = AsyncMock()
        proc.communicate = AsyncMock(side_effect=TimeoutError)
        proc.returncode = None
        proc.terminate = MagicMock()
        proc.kill = MagicMock()
        proc.wait = AsyncMock()
        mock_exec.return_value = proc

        sid = await manager.create("slow", "/w", timeout=1)
        await manager.await_session(sid)

        assert manager.get_status(sid) == "timeout"
        result = manager.get_result(sid)
        assert result is not None
        assert result.exit_code == -1
        assert "timed out" in result.output
        assert (manager._sessions_dir / f"{sid}.json").exists()
        proc.terminate.assert_called()

    @pytest.mark.asyncio
    @patch("hive.orchestrator.session.asyncio.create_subprocess_exec")
    async def test_cancel_fail_closed_terminates_process(self, mock_exec, manager):
        """Cancelling the runner stores a Cancelled result and kills the CLI."""
        started = asyncio.Event()
        proc = AsyncMock()
        proc.returncode = None
        proc.terminate = MagicMock()
        proc.kill = MagicMock()
        proc.wait = AsyncMock()

        async def hang_communicate():
            started.set()
            await asyncio.sleep(3600)
            return (b"", b"")

        proc.communicate = hang_communicate
        mock_exec.return_value = proc

        sid = await manager.create("hang", "/w")
        await started.wait()
        task = manager._tasks[sid]
        task.cancel()
        await manager.await_session(sid)

        result = manager.get_result(sid)
        assert result is not None
        assert result.output == "Cancelled"
        assert result.exit_code == -1
        # Cancelled path is fail-closed in memory but not written as success.
        assert not (manager._sessions_dir / f"{sid}.json").exists()
        proc.terminate.assert_called()

    @pytest.mark.asyncio
    @patch("hive.orchestrator.session.asyncio.create_subprocess_exec")
    async def test_cancel_survives_terminate_raising(self, mock_exec, manager):
        """Cleanup terminate() errors must not prevent storing Cancelled."""
        started = asyncio.Event()
        proc = AsyncMock()
        proc.returncode = None
        proc.terminate = MagicMock()
        proc.kill = MagicMock()
        proc.wait = AsyncMock()

        async def hang_communicate():
            started.set()
            await asyncio.sleep(3600)
            return (b"", b"")

        proc.communicate = hang_communicate
        mock_exec.return_value = proc

        sid = await manager.create("hang", "/w")
        await started.wait()
        session = manager._sessions[sid]
        session.terminate = AsyncMock(side_effect=RuntimeError("terminate boom"))

        task = manager._tasks[sid]
        task.cancel()
        await manager.await_session(sid)

        result = manager.get_result(sid)
        assert result is not None
        assert result.output == "Cancelled"
        assert result.exit_code == -1
        assert not (manager._sessions_dir / f"{sid}.json").exists()
        session.terminate.assert_awaited()

    @pytest.mark.asyncio
    @patch("hive.orchestrator.session.asyncio.create_subprocess_exec")
    async def test_terminate_api_cleans_up_process_and_task(self, mock_exec, manager):
        """Public terminate() kills the CLI and cancels the runner (vs raw task.cancel)."""
        started = asyncio.Event()
        proc = AsyncMock()
        proc.returncode = None
        proc.terminate = MagicMock()
        proc.kill = MagicMock()
        proc.wait = AsyncMock()

        async def hang_communicate():
            started.set()
            await asyncio.sleep(3600)
            return (b"", b"")

        proc.communicate = hang_communicate
        mock_exec.return_value = proc

        sid = await manager.create("hang", "/w")
        await started.wait()
        session = manager._sessions[sid]
        task = manager._tasks[sid]

        await manager.terminate(sid)
        await manager.await_session(sid)

        # API path tears down the subprocess before cancelling the runner task.
        proc.terminate.assert_called()
        assert task.done()
        assert session.status.value == "failed"
        result = manager.get_result(sid)
        assert result is not None
        assert result.output == "Cancelled"
        assert result.exit_code == -1
        assert not (manager._sessions_dir / f"{sid}.json").exists()

    @pytest.mark.asyncio
    async def test_terminate_unknown_session_is_noop(self, manager):
        await manager.terminate("missing-session-id")
