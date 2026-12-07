"""The OpenCode event bus.

One ``GET /api/event`` subscription for the whole process, fanned out to the
queues of the sessions that are currently in use. The bus also owns the
stream's health: a stale stream is resubscribed, a stream that stays stale
(or that refuses our credentials) is drained - every waiting turn fails
cleanly and the owner of the bus shuts the server down.
"""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable

from .client import OcAuthError, OcClient

logger = logging.getLogger(__name__)

#: Exactly the event types the sidecar subscribes to (api-reference section 1).
EVENT_TYPES = [
    "session.inbox.delivered",
    "session.inbox.cancelled",
    "session.execution.started",
    "session.execution.succeeded",
    "session.execution.failed",
    "session.execution.interrupted",
    "session.text.started",
    "session.text.delta",
    "session.text.ended",
    "session.reasoning.started",
    "session.reasoning.delta",
    "session.reasoning.ended",
    "session.tool.input.started",
    "session.tool.called",
    "session.tool.progress",
    "session.tool.success",
    "session.tool.failed",
    "session.status",
    "permission.asked",
    "permission.replied",
    "agent.updated",
    "config.updated",
]

#: A queue with more entries than this is a health problem worth a log line.
BACKLOG_WARN_LIMIT = 10_000

#: The hard ceiling of a subscriber queue. The oldest event is dropped when
#: the queue is full - the OpenCode stream is the source of truth, so the
#: freshest state wins.
QUEUE_MAX_SIZE = 2 * BACKLOG_WARN_LIMIT


class OcEventBus:
    """Fans one OpenCode event stream out to per-session queues."""

    def __init__(
        self,
        client: OcClient,
        *,
        heartbeat_timeout: float = 60.0,
        clock: Callable[[], float] = time.time,
        queue_bound: int = QUEUE_MAX_SIZE,
    ) -> None:
        self._client = client
        self._heartbeat_timeout = heartbeat_timeout
        self._clock = clock
        self._queue_bound = queue_bound
        self._queues: dict[str, list[asyncio.Queue]] = {}
        self._reconcilers: list[Callable[[], Awaitable[None]]] = []
        self._consume_task: asyncio.Task[None] | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._stream_task: asyncio.Task[None] | None = None
        self._stream_done: asyncio.Event | None = None
        self._connected: asyncio.Event | None = None
        self._last_heartbeat: float = clock()
        self._attempt = 0
        self._stale_ticks = 0
        self._stopping = False
        self._warned_backlog: set[int] = set()
        #: Called once when the stream is fatally dead - the app owner decides
        #: what happens (the entrypoint shuts the server down).
        self.on_fatal: Callable[[str], None] | None = None

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        """Open the event subscription and start the health watcher."""
        self._stopping = False
        self._last_heartbeat = self._clock()
        self._consume_task = asyncio.create_task(self._consume_loop(), name="oc-bus")
        self._watch_task = asyncio.create_task(self._watch_loop(), name="oc-bus-watch")

    async def stop(self) -> None:
        """Close the subscription and stop the watcher."""
        self._stopping = True
        for task in (self._consume_task, self._watch_task, self._stream_task):
            if task is not None and not task.done():
                task.cancel()
        for task in (self._consume_task, self._watch_task, self._stream_task):
            if task is not None:
                try:
                    await task
                except asyncio.CancelledError, Exception:  # noqa: B014
                    pass
        self._consume_task = None
        self._watch_task = None
        self._stream_task = None

    # -- session queues ----------------------------------------------------

    def subscribe(self, session_id: str) -> asyncio.Queue:
        """Return a fresh queue for a session and register it for delivery.

        Every subscriber gets its own queue: two tasks of the same session must
        not steal each other's events.
        """
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._queue_bound)
        self._queues.setdefault(session_id, []).append(queue)
        return queue

    def unsubscribe(self, session_id: str, queue: asyncio.Queue | None = None) -> None:
        """Wake the consumer of a session and drop its queue.

        Without a queue every subscription of the session is dropped.
        """
        queues = self._queues.get(session_id)
        if queues is None:
            return
        if queue is None:
            dropped = list(queues)
            self._queues.pop(session_id, None)
        else:
            dropped = [queue] if queue in queues else []
            queues.remove(queue)
            if not queues:
                self._queues.pop(session_id, None)
        for dropped_queue in dropped:
            self._warned_backlog.discard(id(dropped_queue))
            self._put(dropped_queue, None)

    def publish_synthetic(self, session_id: str, event: dict) -> None:
        """Publish a synthesized event into the queues of a session."""
        self._publish(session_id, event)

    def _put(self, queue: asyncio.Queue, event: dict | None) -> None:
        """Put one event into a queue, dropping the oldest one when it is full.

        The event loop is single-threaded and ``_publish`` has no await point,
        so the queue cannot change between the two operations.
        """
        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            queue.get_nowait()
            queue.put_nowait(event)

    def _publish(self, session_id: str, event: dict | None) -> None:
        for queue in self._queues.get(session_id, []):
            if queue.qsize() > BACKLOG_WARN_LIMIT and id(queue) not in self._warned_backlog:
                self._warned_backlog.add(id(queue))
                logger.warning(
                    "OpenCode event backlog for session %s exceeds %d entries",
                    session_id,
                    BACKLOG_WARN_LIMIT,
                )
            elif queue.qsize() <= BACKLOG_WARN_LIMIT:
                self._warned_backlog.discard(id(queue))
            self._put(queue, event)

    # -- the fatal drain ----------------------------------------------------

    def fatal(self, reason: str) -> None:
        """End every subscription and tell the owner that the stream is dead.

        The ``None`` sentinel reaches every waiting turn, so it fails cleanly
        instead of hanging. ``on_fatal`` decides what happens next - the
        entrypoint shuts the server down.
        """
        logger.error("%s", reason)
        self._stopping = True
        for queues in list(self._queues.values()):
            for queue in list(queues):
                self._put(queue, None)
        if self.on_fatal is not None:
            self.on_fatal(reason)

    # -- reconcilers -------------------------------------------------------

    def register_reconciler(self, fn: Callable[[], Awaitable[None]]) -> None:
        """Register a reconciler, called after every (re)subscribe."""
        self._reconcilers.append(fn)

    async def _reconcile_all(self) -> None:
        for reconciler in self._reconcilers:
            try:
                await reconciler()
            except Exception:
                logger.exception("Reconciler %r failed", reconciler)

    # -- stream ------------------------------------------------------------

    def _handle_envelope(self, envelope: dict | None) -> None:
        """Route one event envelope to its session queue."""
        self._last_heartbeat = self._clock()
        if not envelope:
            return
        data = envelope.get("data") or {}
        session_id = data.get("sessionID")
        if not session_id:
            return
        self._publish(str(session_id), envelope)

    async def _drain(self) -> None:
        """Consume the event stream until it ends."""
        try:
            async for envelope in self._client.event_stream(EVENT_TYPES, on_connect=self._signal_connected):
                self._handle_envelope(envelope)
        except asyncio.CancelledError:
            raise
        except OcAuthError:
            self.fatal("OpenCode rejected our credentials on the event stream")
        except Exception as exc:
            if not self._stopping:
                logger.warning("OpenCode event stream ended: %s", exc)
        finally:
            if self._stream_done is not None:
                self._stream_done.set()

    def _signal_connected(self) -> None:
        if self._connected is not None:
            self._connected.set()

    async def _run_stream(self) -> None:
        """Run one subscription until the stream ends."""
        self._stream_done = asyncio.Event()
        self._connected = asyncio.Event()
        started = self._clock()
        self._stream_task = asyncio.create_task(self._drain(), name="oc-stream")
        connected = asyncio.create_task(self._connected.wait())
        ended = asyncio.create_task(self._stream_done.wait())
        await asyncio.wait({connected, ended}, return_when=asyncio.FIRST_COMPLETED)
        if self._connected.is_set() and not self._stopping:
            # The subscription is live: recover whatever we missed before it.
            await self._reconcile_all()
            # A live subscription is never replaced - wait for its end, or
            # the process would hold one stream per second.
            await asyncio.wait({ended}, return_when=asyncio.FIRST_COMPLETED)
        if self._clock() - started > self._heartbeat_timeout:
            # The subscription was healthy: the next failure starts over.
            self._attempt = 0
        # The helper tasks are cancelled on purpose - gathering them with
        # ``return_exceptions`` keeps their cancellation out of this loop.
        connected.cancel()
        ended.cancel()
        await asyncio.gather(connected, ended, return_exceptions=True)

    async def _consume_loop(self) -> None:
        """Keep the subscription alive: resubscribe with backoff when it ends."""
        while not self._stopping:
            await self._run_stream()
            if self._stopping:
                break
            delay = min(30, 2**self._attempt)
            self._attempt += 1
            if delay:
                await asyncio.sleep(delay)

    async def _watch_loop(self) -> None:
        """Watch the heartbeat age; a stale stream is resubscribed, then drained.

        The second stale tick is fatal: the bus drains its queues and the
        owner of the bus shuts the server down.
        """
        interval = max(self._heartbeat_timeout / 3, 0.01)
        while not self._stopping:
            await asyncio.sleep(interval)
            if self._clock() - self._last_heartbeat > self._heartbeat_timeout:
                self._stale_ticks += 1
                logger.warning("OpenCode event stream is stale (%d ticks)", self._stale_ticks)
                if self._stale_ticks == 1:
                    self._force_resubscribe()
                else:
                    self.fatal("OpenCode event stream stays stale - draining")
                    return
            else:
                self._stale_ticks = 0

    def _force_resubscribe(self) -> None:
        """Drop the current stream so the consume loop resubscribes."""
        if self._stream_task is not None and not self._stream_task.done():
            self._stream_task.cancel()
