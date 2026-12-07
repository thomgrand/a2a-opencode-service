"""The publish modes on the A2A wire.

One answer artifact, identical in every mode, plus mode-filtered progress on
the status channel and a state-only heartbeat. The assertions drive whole
turns through the mock and read the public ``Task``/stream.
"""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from a2a_opencode.config import PublishConfig, PublishMode
from tests.conftest import (
    Sidecar,
    _answer_text,
    _message,
    _scenario,
    _status_text,
    _task_of,
    _wait_for_task_state,
    make_sidecar,
    wait_for,
)
from tests.integration.test_startup_reconciliation import (
    _finish_turn_during_the_outage,
    _resumed,
    _torn_down_mid_turn,
)
from tests.mock_oc.app import Step, Turn, hold_turn, multi_leg_turn, permission_turn, text_turn


def _agent_messages(task: dict[str, Any]) -> list[dict[str, Any]]:
    """The agent messages the task history holds."""
    return [message for message in task.get("history") or [] if message.get("role") == "ROLE_AGENT"]


def _data_parts(task: dict[str, Any]) -> list[dict[str, Any]]:
    """The DataPart payloads of the agent status messages."""
    return [part["data"] for message in _agent_messages(task) for part in message.get("parts") or [] if "data" in part]


def _text_parts(task: dict[str, Any]) -> list[str]:
    """The text parts of the agent status messages."""
    return [part["text"] for message in _agent_messages(task) for part in message.get("parts") or [] if "text" in part]


def _status_state(event: dict[str, Any]) -> str:
    """The state of a streamed status update, or an empty string."""
    update = (event.get("result") or {}).get("statusUpdate")
    return str(update["status"]["state"]) if update else ""


def _working_statuses(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The streamed WORKING status updates."""
    return [event["result"]["statusUpdate"] for event in events if _status_state(event) == "TASK_STATE_WORKING"]


class _JumpClock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def jump(self, seconds: float) -> None:
        self.now += seconds


async def _start_stream(sidecar: Sidecar) -> tuple[str, asyncio.Task[None], list[dict[str, Any]]]:
    """Start a streaming turn and collect its events; return the task id."""
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendStreamingMessage",
        "params": {"message": _message("hold")},
    }
    events: list[dict[str, Any]] = []
    found: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def _read() -> None:
        async with sidecar.client.stream(
            "POST",
            "/a2a/build/",
            json=payload,
            headers={"A2A-Version": "1.0"},
        ) as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[len("data:") :])
                events.append(event)
                if _status_state(event) and not found.done():
                    found.set_result(event["result"]["statusUpdate"]["taskId"])

    reader = asyncio.create_task(_read())
    task_id = await asyncio.wait_for(found, timeout=15)
    return task_id, reader, events


# -- the per-mode matrix ----------------------------------------------------


@pytest.mark.parametrize("mode", ["opaque", "redacted", "full"])
@pytest.mark.asyncio
async def test_the_mode_matrix(mode: PublishMode) -> None:
    """One turn, one answer artifact, and only the progress the mode allows."""
    async with make_sidecar(
        _scenario(turns=[multi_leg_turn()]),
        publish=PublishConfig(mode=mode),
        permissions_mode="deny",
    ) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))

    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert "message" not in task["status"]
    assert len(task["artifacts"]) == 1
    assert task["artifacts"][0]["artifactId"] == f"{task['id']}:answer"
    assert _answer_text(task) == "the final answer"

    data = _data_parts(task)
    texts = _text_parts(task)
    if mode == "opaque":
        assert data == []
        assert texts == []
    elif mode == "redacted":
        assert texts == ["I will check the file."]
        assert data == [
            {"type": "reasoning", "phase": "started"},
            {"type": "reasoning", "phase": "ended"},
            {"type": "tool", "name": "read", "phase": "started"},
            {"type": "tool", "name": "read", "phase": "ended"},
        ]
    else:
        assert texts == ["I will check the file."]
        assert data == [
            {"type": "reasoning", "phase": "started"},
            {"type": "reasoning", "phase": "ended", "text": "the user wants a file check"},
            {"type": "tool", "name": "read", "phase": "started", "input": {"path": "README.md"}},
            {"type": "tool", "name": "read", "phase": "ended", "output": [{"type": "text", "text": "file contents"}]},
        ]


# -- one artifact, last_chunk only at completion ---------------------------


@pytest.mark.asyncio
async def test_the_stream_has_one_answer_artifact_with_last_chunk() -> None:
    """No per-leg artifacts and no premature last_chunk."""
    async with make_sidecar(_scenario(turns=[multi_leg_turn()])) as sidecar:
        await sidecar.mock.wait_for_stream()
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "SendStreamingMessage",
            "params": {"message": _message("hi")},
        }
        events: list[dict[str, Any]] = []
        async with sidecar.client.stream(
            "POST",
            "/a2a/build/",
            json=payload,
            headers={"A2A-Version": "1.0"},
        ) as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    events.append(json.loads(line[len("data:") :]))

        updates = [
            event["result"]["artifactUpdate"] for event in events if (event.get("result") or {}).get("artifactUpdate")
        ]
        assert len(updates) == 1
        update = updates[0]
        assert update["lastChunk"] is True
        assert update.get("append") is not True
        assert update["artifact"]["parts"][0]["text"] == "the final answer"
        task_id = update["artifact"]["artifactId"].removesuffix(":answer")

        task = await sidecar.result("GetTask", {"id": task_id})
        assert len(task["artifacts"]) == 1
        assert task["artifacts"][0]["artifactId"] == f"{task_id}:answer"


@pytest.mark.asyncio
async def test_a_completed_task_without_text_has_an_empty_answer() -> None:
    """A turn that produced no assistant text fabricates no status text."""
    turn = Turn(steps=[Step(events=[{"type": "session.execution.succeeded", "data": {}}])])
    async with make_sidecar(_scenario(turns=[turn])) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))

    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert "message" not in task["status"]
    assert len(task["artifacts"]) == 1
    assert _answer_text(task) == ""


# -- the heartbeat ---------------------------------------------------------


@pytest.mark.parametrize("heartbeat_seconds", [20.0, 0.0])
@pytest.mark.asyncio
async def test_the_heartbeat_is_state_only_and_does_not_grow_history(heartbeat_seconds: float) -> None:
    """Wire silence emits a state-only WORKING status; 0 disables it."""
    clock = _JumpClock()
    scenario = _scenario(turns=[hold_turn(), text_turn("done")])
    publish = PublishConfig(mode="opaque", heartbeat_seconds=heartbeat_seconds)
    async with make_sidecar(
        scenario,
        publish=publish,
        permissions_mode="deny",
        heartbeat_clock=clock,
    ) as sidecar:
        await sidecar.mock.wait_for_stream()
        task_id, reader, events = await _start_stream(sidecar)
        try:
            await _wait_for_task_state(sidecar, task_id, "TASK_STATE_WORKING")
            session_id = sidecar.mock.state.prompts[0]["session_id"]
            await wait_for(lambda: bool(_working_statuses(events)))
            # A jumped clock plus one silent event makes the next heartbeat
            # deterministic: no real sleep, no queue peek race.
            clock.jump(21)
            sidecar.mock.state.emit(
                {
                    "id": "evt_silent",
                    "type": "session.text.delta",
                    "data": {"sessionID": session_id, "assistantMessageID": "am_x", "ordinal": 0, "delta": "x"},
                }
            )
            if heartbeat_seconds:
                await wait_for(lambda: len(_working_statuses(events)) >= 2)
            await sidecar.mock.prompt(session_id, "go")
            task = await _wait_for_task_state(sidecar, task_id, "TASK_STATE_COMPLETED")
        finally:
            reader.cancel()
            try:
                await reader
            except asyncio.CancelledError:
                pass

    assert _answer_text(task) == "done"
    assert len(task["artifacts"]) == 1
    assert [message for message in task["history"] if message.get("role") == "ROLE_AGENT"] == []
    working = _working_statuses(events)
    assert all("message" not in update["status"] for update in working)
    if heartbeat_seconds:
        assert len(working) >= 2
    else:
        assert len(working) == 1


# -- recovery and latest-wins ----------------------------------------------


@pytest.mark.asyncio
async def test_a_recovered_turn_writes_the_answer_as_the_artifact(tmp_path: Path) -> None:
    """A turn that finished during the outage recovers into the artifact."""
    scenario = _scenario(turns=[hold_turn(), text_turn("the answer")])
    async with _torn_down_mid_turn(tmp_path, scenario) as (mock, cfg, app1, task_id, session_id):
        await _finish_turn_during_the_outage(mock, session_id)
        async with _resumed(mock, cfg, app1) as (sidecar, _app):
            task = await sidecar.result("GetTask", {"id": task_id})

    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert "message" not in task["status"]
    assert len(task["artifacts"]) == 1
    assert task["artifacts"][0]["artifactId"] == f"{task_id}:answer"
    assert _answer_text(task) == "the answer"


@pytest.mark.asyncio
async def test_the_last_answer_wins_over_an_earlier_block() -> None:
    """A task with two finished blocks keeps only the last as its answer.

    This is the buffer the continued task shares: ``append=False`` on the
    stable artifact id replaces any earlier answer, so the artifact must
    never be a concatenation of the blocks.
    """
    turn = Turn(
        steps=[
            Step(
                events=[
                    {"type": "session.text.started", "data": {"assistantMessageID": "am_1", "ordinal": 0}},
                    {
                        "type": "session.text.delta",
                        "data": {"assistantMessageID": "am_1", "ordinal": 0, "delta": "first answer"},
                    },
                    {
                        "type": "session.text.ended",
                        "data": {"assistantMessageID": "am_1", "ordinal": 0, "text": "first answer"},
                    },
                    {"type": "session.text.started", "data": {"assistantMessageID": "am_2", "ordinal": 1}},
                    {
                        "type": "session.text.delta",
                        "data": {"assistantMessageID": "am_2", "ordinal": 1, "delta": "second answer"},
                    },
                    {
                        "type": "session.text.ended",
                        "data": {"assistantMessageID": "am_2", "ordinal": 1, "text": "second answer"},
                    },
                    {"type": "session.execution.succeeded", "data": {}},
                ]
            )
        ]
    )
    async with make_sidecar(_scenario(turns=[turn])) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))

    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    assert len(task["artifacts"]) == 1
    assert task["artifacts"][0]["artifactId"] == f"{task['id']}:answer"
    assert _answer_text(task) == "second answer"


# -- failure and permission disclosure -------------------------------------


@pytest.mark.parametrize(
    ("mode", "permissions_mode", "raw"),
    [
        pytest.param("opaque", "deny", False, id="opaque"),
        pytest.param("redacted", "deny", False, id="redacted"),
        pytest.param("full", "passthrough", True, id="full"),
    ],
)
@pytest.mark.asyncio
async def test_failure_disclosure(mode: PublishMode, permissions_mode: str, raw: bool) -> None:
    """The OC error is raw only in full; the redacting modes keep it server-side."""
    turn = Turn(
        steps=[
            Step(
                events=[
                    {
                        "type": "session.execution.failed",
                        "data": {"error": {"message": "secret tool detail"}},
                    }
                ]
            )
        ]
    )
    async with make_sidecar(
        _scenario(turns=[turn]),
        publish=PublishConfig(mode=mode),
        permissions_mode=permissions_mode,
    ) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))

    assert task["status"]["state"] == "TASK_STATE_FAILED"
    text = _status_text(task)
    if raw:
        assert "secret tool detail" in text
    else:
        assert text == "the turn failed"
        assert "secret tool detail" not in json.dumps(task)


@pytest.mark.asyncio
async def test_a_redacted_deny_turn_never_surfaces_the_permission_ask() -> None:
    """The validator's pairing leaves deny as the only redacted permission mode."""
    scenario = _scenario(turns=[permission_turn("Run ls?", fail_after=True)])
    async with make_sidecar(
        scenario,
        publish=PublishConfig(mode="redacted"),
        permissions_mode="deny",
    ) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("run ls")}))
        replies = list(sidecar.mock.state.permission_replies)

    assert task["status"]["state"] == "TASK_STATE_FAILED"
    assert "Run ls?" not in json.dumps(task)
    assert len(replies) == 1
    assert replies[0]["decision"] == "reject"
