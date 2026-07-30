"""Daemon lifecycle event stream: ``GET /events/stream`` (SSE).

Operators point dashboards at this endpoint to watch goal/cycle/agent lifecycle
events live. Distinct from ``POST /agents/{id}/tasks/stream`` (token deltas for
one task run) -- this is a daemon-wide, long-lived feed.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends
from sse_starlette.sse import EventSourceResponse

from hive.server.deps import ServerContext, get_context
from hive.server.event_stream import HEARTBEAT_SECONDS

router = APIRouter(prefix="/events", tags=["events"])


@router.get("/stream")
async def stream_daemon_events(
    ctx: ServerContext = Depends(get_context),
) -> EventSourceResponse:
    """Stream daemon lifecycle events over Server-Sent Events.

    Works with or without an in-process daemon: in API-only mode (no daemon)
    the stream still delivers REST lifecycle events (agent spawn/kill/pause/
    resume) and heartbeats.
    """
    return EventSourceResponse(_stream(ctx))


async def _stream(ctx: ServerContext) -> AsyncIterator[dict[str, Any]]:
    queue = ctx.event_bus.subscribe()
    try:
        # Tell the client the feed is live; also gives consumers a deterministic
        # point after which published events are guaranteed to be delivered.
        yield {"event": "connected", "data": json.dumps({"timestamp": _utc_iso()})}
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
            except TimeoutError:
                yield {"event": "heartbeat", "data": json.dumps({"timestamp": _utc_iso()})}
                continue
            yield {"event": event.event_type, "data": json.dumps(event.to_dict())}
    finally:
        ctx.event_bus.unsubscribe(queue)


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat()
