"""Tests for the SSE streaming bridge, incl. the guardrail-leak fix."""

from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("fastapi")

import hive.server.streaming as streaming  # noqa: E402
from hive.config import HiveConfig  # noqa: E402
from hive.runtime.types import TaskResult, TaskStatus  # noqa: E402


class _FakeAgent:
    """Pushes a raw (unredacted) token via on_text, returns a redacted result."""

    def __init__(self, on_text: Any, result: TaskResult | None = None) -> None:
        self._on_text = on_text
        self._result = result or TaskResult(
            task_id="t", status=TaskStatus.COMPLETED, output="contact [REDACTED:email]"
        )

    async def run(self, task: Any) -> TaskResult:
        if self._on_text is not None:
            self._on_text("contact leak@corp.com")  # raw delta
        return self._result


def _patch_build(
    monkeypatch: pytest.MonkeyPatch,
    captured: dict[str, Any],
    result: TaskResult | None = None,
) -> None:
    def fake_build(ctx: Any, agent: Any, session_id: str, on_text: Any = None) -> _FakeAgent:
        captured["on_text"] = on_text
        return _FakeAgent(on_text, result=result)

    monkeypatch.setattr("hive.server.runner.build_oneshot_agent", fake_build)


async def _collect(ctx: Any) -> list[dict[str, str]]:
    return [e async for e in streaming.stream_task(ctx, None, "hi", "sess", 5)]


@pytest.mark.asyncio
async def test_tokens_suppressed_when_guardrails_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    _patch_build(monkeypatch, captured)
    cfg = HiveConfig()
    cfg.guardrails.enabled = True
    events = await _collect(SimpleNamespace(config=cfg))

    assert captured["on_text"] is None  # no raw token deltas forwarded
    assert [e for e in events if e["event"] == "token"] == []
    # An up-front info event signals the intentional suppression to the client.
    assert events[0]["event"] == "info" and "suppressed" in events[0]["data"]
    done = next(e for e in events if e["event"] == "done")
    assert "leak@corp.com" not in done["data"]  # only the redacted final output


@pytest.mark.asyncio
async def test_tokens_streamed_when_guardrails_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    _patch_build(monkeypatch, captured)
    cfg = HiveConfig()
    cfg.guardrails.enabled = False
    events = await _collect(SimpleNamespace(config=cfg))

    assert captured["on_text"] is not None  # streaming preserved when no guardrails
    assert any(e["event"] == "token" for e in events)
    assert not any(e["event"] == "info" for e in events)  # no suppression notice


@pytest.mark.asyncio
async def test_done_event_includes_approval_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """Streaming done payload must match sync TaskResponse (incl. approval_ids)."""
    captured: dict[str, Any] = {}
    waiting = TaskResult(
        task_id="t",
        status=TaskStatus.WAITING_APPROVAL,
        output="Awaiting human approval: ap-1",
        approval_ids=["ap-1", "ap-2"],
    )
    _patch_build(monkeypatch, captured, result=waiting)
    cfg = HiveConfig()
    cfg.guardrails.enabled = False
    events = await _collect(SimpleNamespace(config=cfg))

    done = next(e for e in events if e["event"] == "done")
    payload = json.loads(done["data"])
    assert payload["status"] == TaskStatus.WAITING_APPROVAL
    assert payload["approval_ids"] == ["ap-1", "ap-2"]
    assert "output" in payload


class _ExplodingAgent:
    async def run(self, task: Any) -> TaskResult:
        raise RuntimeError("secret path /tmp/hive-secret leaked")


@pytest.mark.asyncio
async def test_error_event_sanitizes_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_build(ctx: Any, agent: Any, session_id: str, on_text: Any = None) -> _ExplodingAgent:
        return _ExplodingAgent()

    monkeypatch.setattr("hive.server.runner.build_oneshot_agent", fake_build)
    cfg = HiveConfig()
    cfg.guardrails.enabled = False
    events = await _collect(SimpleNamespace(config=cfg))

    err = next(e for e in events if e["event"] == "error")
    assert "secret" not in err["data"]
    assert "/tmp/" not in err["data"]
    assert err["data"] == "An internal error occurred"


@pytest.mark.asyncio
async def test_aclose_cancels_background_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Client disconnect (generator aclose) must cancel the in-flight agent run."""
    started = asyncio.Event()
    cancelled = asyncio.Event()

    class _HangingAgent:
        async def run(self, task: Any) -> TaskResult:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            return TaskResult(task_id="t", status=TaskStatus.COMPLETED, output="unreachable")

    monkeypatch.setattr(
        "hive.server.runner.build_oneshot_agent",
        lambda *a, **k: _HangingAgent(),
    )
    cfg = HiveConfig()
    cfg.guardrails.enabled = False
    gen = streaming.stream_task(SimpleNamespace(config=cfg), None, "hi", "sess", 5)

    # Drive the generator far enough to start _run, then hang on queue.get().
    # aclose() cannot run while __anext__ is in flight -- cancel the waiter first.
    waiter = asyncio.create_task(gen.__anext__())
    await asyncio.wait_for(started.wait(), timeout=1.0)
    waiter.cancel()
    with suppress(asyncio.CancelledError):
        await waiter
    await gen.aclose()
    await asyncio.wait_for(cancelled.wait(), timeout=1.0)
