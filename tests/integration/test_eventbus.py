"""The event bus against a mock OpenCode server.

The bus owns the health of the event stream: a stream that ends is
resubscribed and the reconcile recovers the state the dead stream missed.
"""

import asyncio
import logging
import time
from typing import Any

import pytest

from a2a_opencode.oc.client import OcClient
from a2a_opencode.oc.eventbus import BACKLOG_WARN_LIMIT, OcEventBus
from tests.conftest import Sidecar, make_sidecar, serve, wait_for
from tests.mock_oc.app import Scenario, create_mock_app, hold_turn

AGENTS = [{"id": "build", "name": "Build", "mode": "all"}]

#: An idle timestamp far in the future - newer than any delivery of a test.
#: OpenCode reports the session time in epoch milliseconds.
FUTURE_IDLE = 4_000_000_000_000.0


def _message(text: str) -> dict[str, Any]:
    return {"role": "ROLE_USER", "parts": [{"text": text}], "messageId": "msg-client-1"}


def _task_of(result: dict[str, Any]) -> dict[str, Any]:
    """The task of a SendMessage result (the SDK wraps it in ``task``)."""
    if "task" in result:
        return result["task"]
    return result


async def _wait_for_task_state(sidecar: Sidecar, state: str, timeout: float = 20.0) -> dict[str, Any]:
    """The first task of the agent that reached ``state``."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        listed = await sidecar.result("ListTasks", {})
        for task in listed.get("tasks", []):
            if (task.get("status") or {}).get("state") == state:
                return task
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError(f"no task reached {state}")
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_a_closed_event_stream_is_resubscribed_and_the_task_still_completes() -> None:
    scenario = Scenario(
        agents=AGENTS,
        default_agent="build",
        turns=[hold_turn()],
        session_idle=FUTURE_IDLE,
    )
    async with make_sidecar(scenario) as sidecar:
        await sidecar.mock.wait_for_stream()
        send = asyncio.create_task(sidecar.result("SendMessage", {"message": _message("hi")}))
        try:
            await _wait_for_task_state(sidecar, "TASK_STATE_WORKING")
            # The scripted turn never ends on its own - only the reconcile
            # can end it, after the dead stream was replaced.
            await sidecar.mock.close_streams()
            task = _task_of(await asyncio.wait_for(send, timeout=30))
        finally:
            send.cancel()
        assert task["status"]["state"] == "TASK_STATE_COMPLETED"
        assert sidecar.mock.state.streams_opened == 2


@pytest.mark.asyncio
async def test_a_closed_event_stream_recovers_a_missed_permission_request() -> None:
    scenario = Scenario(agents=AGENTS, default_agent="build", turns=[hold_turn()])
    async with make_sidecar(scenario) as sidecar:
        await sidecar.mock.wait_for_stream()
        send = asyncio.create_task(sidecar.result("SendMessage", {"message": _message("run ls")}))
        try:
            await _wait_for_task_state(sidecar, "TASK_STATE_WORKING")
            session_id = sidecar.mock.state.prompts[0]["session_id"]
            # A permission request the closed stream never delivered.
            sidecar.mock.state.permission_requests[session_id] = {
                "id": "perm_late",
                "sessionID": session_id,
                "action": "shell",
                "resources": ["ls"],
                "message": "Run ls?",
            }
            await sidecar.mock.close_streams()
            task = _task_of(await asyncio.wait_for(send, timeout=30))
        finally:
            send.cancel()
        assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
        assert "Run ls?" in str(task["status"])


class _OneShotClock:
    """A clock that jumps forward exactly once.

    The jump is what the watcher sees as a stale stream; every later reading
    is the normal time again, so the watchdog never reaches its fatal second
    tick (which would exit the whole test process).
    """

    def __init__(self) -> None:
        self.now = time.time()
        self._jump = 0.0

    def __call__(self) -> float:
        if self._jump:
            jump, self._jump = self._jump, 0.0
            return self.now + jump
        return self.now

    def jump(self, seconds: float) -> None:
        self._jump = seconds


class _StuckClock:
    """A clock that jumps forward and stays there.

    Every reading after the jump is the jumped one, so the watchdog reaches
    its fatal second tick.
    """

    def __init__(self) -> None:
        self.now = time.time()
        self._jump = 0.0

    def __call__(self) -> float:
        return self.now + self._jump

    def jump(self, seconds: float) -> None:
        self._jump = seconds


@pytest.mark.asyncio
async def test_the_bus_holds_a_single_stream_open() -> None:
    """A live subscription is never replaced by a second one."""
    app = create_mock_app(Scenario(agents=AGENTS))
    async with serve(app) as url:
        state = app.state.oc
        client = OcClient(url, "test-password")
        bus = OcEventBus(client)
        await bus.start()
        try:
            await wait_for(lambda: state.streams_opened >= 1)
            # A resubscribe opens the second stream at once (the backoff
            # starts at zero), so the poll below must expire without one.
            with pytest.raises(TimeoutError):
                await wait_for(lambda: state.streams_opened >= 2, timeout=3)
            assert state.streams_opened == 1
        finally:
            await bus.stop()
            await client.aclose()


@pytest.mark.asyncio
async def test_a_stale_event_stream_is_resubscribed() -> None:
    app = create_mock_app(Scenario(agents=AGENTS, heartbeats=False))
    async with serve(app) as url:
        state = app.state.oc
        clock = _OneShotClock()
        client = OcClient(url, "test-password")
        bus = OcEventBus(client, heartbeat_timeout=0.3, clock=clock)
        await bus.start()
        try:
            await wait_for(lambda: state.streams_opened >= 1)
            clock.jump(100)
            await wait_for(lambda: state.streams_opened >= 2, timeout=20)
        finally:
            await bus.stop()
            await client.aclose()


# -- the bounded queue ------------------------------------------------------


@pytest.mark.asyncio
async def test_a_full_queue_drops_the_oldest_event_and_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    """The queue never grows past its bound - the freshest event wins, and the overflow warns once."""
    app = create_mock_app(Scenario(agents=AGENTS))
    async with serve(app) as url:
        client = OcClient(url, "test-password")
        bus = OcEventBus(client, queue_bound=BACKLOG_WARN_LIMIT + 2)
        try:
            queue = bus.subscribe("session-1")
            with caplog.at_level(logging.WARNING):
                for index in range(BACKLOG_WARN_LIMIT + 3):
                    bus.publish_synthetic("session-1", {"type": "session.execution.succeeded", "data": {"index": index}})
            warnings = [record for record in caplog.records if "backlog" in record.getMessage()]
            assert len(warnings) == 1
            # The queue is full - the oldest event went, the freshest stayed.
            assert queue.qsize() == BACKLOG_WARN_LIMIT + 2
            drained = [queue.get_nowait() for _ in range(queue.qsize())]
            assert drained[0]["data"]["index"] == 1
            assert drained[-1]["data"]["index"] == BACKLOG_WARN_LIMIT + 2
        finally:
            await client.aclose()


# -- the fatal drain --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_dead_event_stream_drains_the_subscribers() -> None:
    """A stream that stays stale and one that refuses the credentials end the subscriptions."""
    # The second stale tick ends the subscriptions instead of killing the process.
    app = create_mock_app(Scenario(agents=AGENTS, heartbeats=False))
    async with serve(app) as url:
        state = app.state.oc
        clock = _StuckClock()
        client = OcClient(url, "test-password")
        bus = OcEventBus(client, heartbeat_timeout=0.3, clock=clock)
        fatal: list[str] = []
        bus.on_fatal = fatal.append
        queue = bus.subscribe("session-1")
        await bus.start()
        try:
            await wait_for(lambda: state.streams_opened >= 1)
            clock.jump(100)
            await wait_for(lambda: bool(fatal), timeout=20)
            assert "stale" in fatal[0]
            assert await asyncio.wait_for(queue.get(), timeout=5) is None
            # The bus gave up: it never opens a third stream.
            await asyncio.sleep(0.5)
            assert state.streams_opened <= 2
            assert len(fatal) == 1
        finally:
            await bus.stop()
            await client.aclose()

    # Wrong credentials end the subscriptions like a stale stream does.
    app = create_mock_app(Scenario(agents=AGENTS))
    async with serve(app) as url:
        client = OcClient(url, "wrong-password")
        bus = OcEventBus(client)
        fatal: list[str] = []
        bus.on_fatal = fatal.append
        queue = bus.subscribe("session-1")
        await bus.start()
        try:
            await wait_for(lambda: bool(fatal), timeout=20)
            assert "credentials" in fatal[0]
            assert len(fatal) == 1
            assert await asyncio.wait_for(queue.get(), timeout=5) is None
        finally:
            await bus.stop()
            await client.aclose()


@pytest.mark.asyncio
async def test_a_fatal_drain_fails_the_in_flight_task() -> None:
    """A turn that waits for a dead stream fails cleanly."""
    scenario = Scenario(agents=AGENTS, default_agent="build", turns=[hold_turn()])
    async with make_sidecar(scenario) as sidecar:
        await sidecar.mock.wait_for_stream()
        send = asyncio.create_task(sidecar.result("SendMessage", {"message": _message("hi")}))
        try:
            await _wait_for_task_state(sidecar, "TASK_STATE_WORKING")
            sidecar.bus.fatal("test drain")
            task = _task_of(await asyncio.wait_for(send, timeout=30))
        finally:
            send.cancel()
        assert task["status"]["state"] == "TASK_STATE_FAILED"
        assert "went away" in str(task["status"])
