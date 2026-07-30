"""Daemon lifecycle event fan-out: HookRegistry bridge plus per-client queues.

The daemon emits lifecycle hooks (``cycle_start``, ``goal_completed``, ...) via
:class:`hive.daemon.hooks.HookRegistry`. This module bridges those emissions into
an in-process pub/sub bus so the SSE route (``GET /events/stream``) can fan them
out to any number of connected clients. ``EventBus.publish`` is synchronous and
never blocks the daemon: when a client's queue is full, the oldest buffered event
is dropped to make room for the new one.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from hive.daemon.loop import HiveDaemon

logger = logging.getLogger(__name__)

# Lifecycle events exposed on the SSE stream. The bridge subscribes to all of
# these on the daemon's HookRegistry; the REST lifecycle endpoints publish the
# ``agent_*`` ones directly to the bus so they also fire in API-only mode (no
# daemon -- and therefore no HookRegistry -- in the process).
STREAMED_EVENTS: tuple[str, ...] = (
    "cycle_start",
    "cycle_end",
    "goal_generated",
    "goal_completed",
    "goal_abandoned",
    "suffering_changed",
    "agent_spawned",
    "agent_killed",
    "agent_paused",
    "agent_resumed",
    "budget_exceeded",
)

# Per-client queue bound. A client that falls behind loses its oldest buffered
# events rather than slowing the daemon or growing memory without limit.
DEFAULT_MAX_QUEUE = 100

# Keepalive cadence for idle streams, so proxies don't reap the connection and
# clients can distinguish "quiet daemon" from "dead stream".
HEARTBEAT_SECONDS = 30.0


@dataclass(frozen=True)
class DaemonEvent:
    """One lifecycle event destined for SSE clients."""

    event_type: str
    agent_id: str | None
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(UTC))

    @classmethod
    def now(cls, event_type: str, agent_id: str | None = None, **data: Any) -> DaemonEvent:
        return cls(event_type=event_type, agent_id=agent_id, data=data)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "timestamp": self.timestamp.isoformat(),
            "event_type": self.event_type,
            "agent_id": self.agent_id,
        }
        payload.update(self.data)
        return payload


class EventBus:
    """Synchronous fan-out of daemon events to per-client subscriber queues.

    All methods are coroutine-free and must be called from the server's event
    loop thread. ``publish`` never raises on a slow consumer and never awaits,
    so hook handlers running inside the daemon's emit path cannot stall it.
    """

    def __init__(self, max_queue_size: int = DEFAULT_MAX_QUEUE) -> None:
        self._max_queue_size = max_queue_size
        self._subscribers: set[asyncio.Queue[DaemonEvent]] = set()

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def subscribe(self) -> asyncio.Queue[DaemonEvent]:
        queue: asyncio.Queue[DaemonEvent] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[DaemonEvent]) -> None:
        self._subscribers.discard(queue)

    def publish(self, event: DaemonEvent) -> None:
        for queue in list(self._subscribers):
            if queue.full():
                # Backpressure: drop the oldest buffered event so a lagging
                # client sees recent state instead of blocking producers.
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass


def attach_daemon_bridge(daemon: HiveDaemon, bus: EventBus) -> None:
    """Forward daemon hook emissions into ``bus``. Call once per daemon.

    The handlers are synchronous (publish is put-nowait/drop-oldest), so the
    daemon's ``hooks.emit`` path never awaits on client consumption.
    """
    for event_name in STREAMED_EVENTS:
        daemon.hooks.on(event_name, _make_hook_handler(event_name, bus))


def _make_hook_handler(event_type: str, bus: EventBus) -> Callable[..., None]:
    def _handler(**kwargs: Any) -> None:
        agent_id = kwargs.pop("agent_id", None)
        data = {key: _jsonable(value) for key, value in kwargs.items()}
        bus.publish(DaemonEvent.now(event_type, agent_id=agent_id, **data))

    return _handler


def _jsonable(value: Any) -> Any:
    """Best-effort conversion of hook payload values to JSON-safe data."""
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set):
        return [_jsonable(v) for v in value]
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _jsonable(model_dump(mode="json"))
        except Exception:
            logger.debug("model_dump failed for %s", type(value).__name__, exc_info=True)
    return str(value)
