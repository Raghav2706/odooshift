"""In-process event bus backing the SSE stream.

The frontend connects *after* ``POST /api/jobs`` returns, so a subscriber that
only received live events would miss the first stage transitions. Every job
therefore keeps a bounded replay buffer: a new subscriber is handed the history
first, then joins the live feed.

``publish`` is safe to call from a worker thread (the Docker validator blocks,
so it runs in an executor) -- the loop that owns each subscriber queue is
captured at subscribe time and woken with ``call_soon_threadsafe``.
"""

from __future__ import annotations

import asyncio
import json
import threading
from collections import deque
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any, Literal

#: Per-job replay buffer size. Install logs are the chattiest producer; 2000
#: lines comfortably covers a full Odoo boot plus three correction rounds.
MAX_REPLAY_EVENTS = 2000

EventKind = Literal[
    "stage",  # job status transition
    "log",  # one line of install / pipeline output
    "finding",  # analyzer found something
    "change",  # a file was edited
    "attempt",  # a validate / self-correct round concluded
    "validation",  # validation outcome (passed / failed / skipped)
    "done",  # terminal: job finished (possibly partial)
    "error",  # terminal: job failed
]

LogLevel = Literal["info", "warn", "error", "success"]


@dataclass(frozen=True)
class Event:
    """One thing that happened to a job, as seen by the frontend."""

    kind: EventKind
    job_id: str
    #: Monotonic per-job sequence number, used by the client to de-duplicate.
    seq: int
    at: str
    message: str = ""
    level: LogLevel = "info"
    #: Kind-specific payload (status name, file path, exit code, ...).
    data: dict[str, Any] = field(default_factory=dict)

    def to_sse(self) -> str:
        """Render as a Server-Sent Events frame."""
        payload = json.dumps(asdict(self), separators=(",", ":"))
        return f"id: {self.seq}\nevent: {self.kind}\ndata: {payload}\n\n"


class _JobChannel:
    """Replay buffer plus live subscriber queues for a single job."""

    def __init__(self) -> None:
        self.history: deque[Event] = deque(maxlen=MAX_REPLAY_EVENTS)
        self.subscribers: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue[Event | None]]] = []
        self.seq = 0
        self.closed = False


class EventBus:
    """Fan-out event bus with per-job replay.

    Deliberately in-process: v1 runs the pipeline as asyncio background tasks in
    the same worker as the API. Moving to Celery means swapping this for Redis
    pub/sub behind the same two methods.
    """

    def __init__(self) -> None:
        self._channels: dict[str, _JobChannel] = {}
        self._lock = threading.Lock()

    def _channel(self, job_id: str) -> _JobChannel:
        channel = self._channels.get(job_id)
        if channel is None:
            channel = _JobChannel()
            self._channels[job_id] = channel
        return channel

    def publish(
        self,
        job_id: str,
        kind: EventKind,
        message: str = "",
        *,
        level: LogLevel = "info",
        **data: Any,
    ) -> Event:
        """Append an event to a job's stream and wake every subscriber."""
        with self._lock:
            channel = self._channel(job_id)
            channel.seq += 1
            event = Event(
                kind=kind,
                job_id=job_id,
                seq=channel.seq,
                at=datetime.now(timezone.utc).isoformat(),
                message=message,
                level=level,
                data=dict(data),
            )
            channel.history.append(event)
            targets = list(channel.subscribers)
            terminal = kind in ("done", "error")
            if terminal:
                channel.closed = True

        for loop, queue in targets:
            self._deliver(loop, queue, event)
            if terminal:
                # ``None`` is the sentinel that ends a subscriber's iteration.
                self._deliver(loop, queue, None)
        return event

    @staticmethod
    def _deliver(
        loop: asyncio.AbstractEventLoop,
        queue: asyncio.Queue[Event | None],
        item: Event | None,
    ) -> None:
        """Push ``item`` onto ``queue``, crossing threads when necessary."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            queue.put_nowait(item)
        else:
            try:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            except RuntimeError:
                # Subscriber's loop is gone; its queue will be garbage collected.
                pass

    def history(self, job_id: str) -> list[Event]:
        """Return the retained events for a job, oldest first."""
        with self._lock:
            channel = self._channels.get(job_id)
            return list(channel.history) if channel else []

    def is_closed(self, job_id: str) -> bool:
        """True once a terminal event has been published for a job."""
        with self._lock:
            channel = self._channels.get(job_id)
            return bool(channel and channel.closed)

    async def subscribe(
        self, job_id: str, *, after_seq: int = 0
    ) -> AsyncIterator[Event]:
        """Yield replayed events after ``after_seq``, then live events.

        Terminates once a ``done`` or ``error`` event has been delivered, so the
        HTTP response closes cleanly instead of hanging the connection.
        """
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Event | None] = asyncio.Queue()

        with self._lock:
            channel = self._channel(job_id)
            backlog = [e for e in channel.history if e.seq > after_seq]
            already_closed = channel.closed
            if not already_closed:
                channel.subscribers.append((loop, queue))

        for event in backlog:
            yield event
        if already_closed:
            return

        try:
            while True:
                item = await queue.get()
                if item is None:
                    return
                yield item
        finally:
            with self._lock:
                survivors = [
                    entry
                    for entry in self._channels.get(job_id, _JobChannel()).subscribers
                    if entry[1] is not queue
                ]
                if job_id in self._channels:
                    self._channels[job_id].subscribers = survivors

    def forget(self, job_id: str) -> None:
        """Drop a job's channel, ending any remaining subscribers."""
        with self._lock:
            channel = self._channels.pop(job_id, None)
            targets = list(channel.subscribers) if channel else []
        for loop, queue in targets:
            self._deliver(loop, queue, None)


#: Process-wide bus. The orchestrator publishes to it; the SSE route reads it.
bus = EventBus()
