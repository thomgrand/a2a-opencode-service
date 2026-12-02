"""The scripted SUT mode of the conformance TCK.

With the conformance switch on, the sidecar answers the TCK's scripted
message ids with canned task updates instead of calling OpenCode. The
exact strings are the TCK's contract and the conformance gate asserts them
against the real container; the tests here pin the wiring - which id gets
which answer, and that no prompt ever reaches a model.
"""

import asyncio
import json
from typing import Any

import pytest

from tests.conftest import Sidecar, make_sidecar, wait_for
from tests.mock_oc.app import Scenario, text_turn

AGENTS = [{"id": "build", "name": "Build", "mode": "all"}]


def _scenario(**kwargs: Any) -> Scenario:
    """A mock OpenCode that answers every prompt with one text message."""
    defaults: dict[str, Any] = {
        "agents": AGENTS,
        "default_agent": "build",
        "turns": [text_turn()],
    }
    defaults.update(kwargs)
    return Scenario(**defaults)


def _message(text: str, *, message_id: str) -> dict[str, Any]:
    """A client message with the id the TCK routes on."""
    return {
        "role": "ROLE_USER",
        "parts": [{"text": text}],
        "messageId": message_id,
    }


def _task_of(result: dict[str, Any]) -> dict[str, Any]:
    """The task of a SendMessage result (the SDK wraps it in ``task``)."""
    if "task" in result:
        return result["task"]
    return result


def _states(events: list[dict[str, Any]]) -> list[str]:
    """The task states of the streamed status updates."""
    return [
        event["result"]["statusUpdate"]["status"]["state"] for event in events if "statusUpdate" in event.get("result", {})
    ]


def _task_id_of(events: list[dict[str, Any]]) -> str:
    """The id of the task the stream opened."""
    for event in events:
        task = event.get("result", {}).get("task")
        if task:
            return task["id"]
    raise AssertionError("the stream carried no task")


async def _open_stream(
    sidecar: Sidecar, message_id: str, text: str = "hi"
) -> tuple[list[dict[str, Any]], asyncio.Task[None]]:
    """Open a streaming send and collect its events as they arrive."""
    events: list[dict[str, Any]] = []
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendStreamingMessage",
        "params": {"message": _message(text, message_id=message_id)},
    }

    async def _read() -> None:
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

    return events, asyncio.create_task(_read())


@pytest.mark.asyncio
async def test_the_scripted_scenarios_answer_the_tck_ids() -> None:
    """Every scripted id the TCK sends gets its scripted answer."""
    async with make_sidecar(_scenario(), tck_sut=True) as sidecar:
        # The completed task.
        result = await sidecar.result(
            "SendMessage",
            {"message": _message("hi", message_id="tck-complete-task-1a2b3c4d")},
        )
        task = _task_of(result)
        assert task["status"]["state"] == "TASK_STATE_COMPLETED"
        # The exact string is the TCK contract - nothing else asserts it.
        assert task["status"]["message"]["parts"][0]["text"] == "Hello from TCK"

        # The artifacts: text, file, file url and data.
        for prefix in ("tck-artifact-text", "tck-artifact-file", "tck-artifact-file-url", "tck-artifact-data"):
            result = await sidecar.result(
                "SendMessage",
                {"message": _message("hi", message_id=f"{prefix}-1a2b3c4d")},
            )
            task = _task_of(result)
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"
            assert task["artifacts"][0]["parts"]

        # The bare message response carries no task.
        result = await sidecar.result(
            "SendMessage",
            {"message": _message("hi", message_id="tck-message-response-1a2b3c4d")},
        )
        assert "task" not in result
        assert result["message"]["parts"]

        # The input-required task parks and waits for the client.
        result = await sidecar.result(
            "SendMessage",
            {"message": _message("hi", message_id="tck-input-required-1a2b3c4d")},
        )
        assert _task_of(result)["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"

        # The ordered stream carries its artifact with the canned text.
        events, reader = await _open_stream(sidecar, "tck-stream-ordering-001-1a2b3c4d")
        try:
            await asyncio.wait_for(reader, timeout=30)
        finally:
            reader.cancel()
        artifacts = [
            event["result"]["artifactUpdate"]["artifact"] for event in events if "artifactUpdate" in event.get("result", {})
        ]
        assert artifacts[0]["parts"][0]["text"] == "Ordered output"

        # The scripted path never calls OpenCode.
        assert sidecar.mock.state.prompts == []


@pytest.mark.asyncio
async def test_the_catch_all_and_the_follow_up_stay_scripted() -> None:
    """An unscripted TCK id, a follow-up and a cancel stay on the scripted path."""
    async with make_sidecar(_scenario(), tck_sut=True) as sidecar:
        # An id of the TCK's namespace that carries no canned content.
        result = await sidecar.result(
            "SendMessage",
            {"message": _message("hi", message_id="tck-jsonrpc-svc-002-ext-1a2b3c4d")},
        )
        assert _task_of(result)["status"]["state"] == "TASK_STATE_COMPLETED"

        # A follow-up carries its own id - only the task links it to the scenario.
        result = await sidecar.result(
            "SendMessage",
            {"message": _message("hi", message_id="tck-input-required-1a2b3c4d")},
        )
        task = _task_of(result)
        assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
        follow_up = await sidecar.result(
            "SendMessage",
            {
                "message": {
                    "role": "ROLE_USER",
                    "parts": [{"text": "Follow-up message"}],
                    "messageId": "tck-infer-ctx-1a2b3c4d",
                    "taskId": task["id"],
                }
            },
        )
        answered = _task_of(follow_up)
        assert answered["id"] == task["id"]
        assert answered["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"

        # The scripted task cancels without a model turn.
        response = await sidecar.rpc("CancelTask", {"id": task["id"]})
        body = response.json()
        assert "error" not in body, body
        assert _task_of(body["result"])["status"]["state"] == "TASK_STATE_CANCELED"
        assert sidecar.mock.state.prompts == []


@pytest.mark.asyncio
async def test_the_resubscribe_scenario_holds_the_task_working_and_then_completes() -> None:
    """The task stays open long enough for the client to resubscribe."""
    async with make_sidecar(_scenario(), tck_sut=True, tck_hold_seconds=0.5) as sidecar:
        events, reader = await _open_stream(sidecar, "test-resubscribe-message-id-1a2b3c4d", "hold")
        try:
            await wait_for(lambda: bool(_states(events)))
            task_id = _task_id_of(events)
            # The scenario holds the task: it is not terminal yet.
            task = await sidecar.result("GetTask", {"id": task_id})
            assert task["status"]["state"] == "TASK_STATE_WORKING"
            await asyncio.wait_for(reader, timeout=30)
        finally:
            reader.cancel()
        assert _states(events) == ["TASK_STATE_WORKING", "TASK_STATE_COMPLETED"]
        assert sidecar.mock.state.prompts == []


@pytest.mark.asyncio
async def test_the_scripted_scenarios_are_off_by_default() -> None:
    """Without the switch a scripted id is an ordinary prompt."""
    async with make_sidecar(_scenario()) as sidecar:
        result = await sidecar.result(
            "SendMessage",
            {"message": _message("hi", message_id="tck-complete-task-1a2b3c4d")},
        )
        task = _task_of(result)
        assert task["status"]["state"] == "TASK_STATE_COMPLETED"
        parts = task["status"]["message"]["parts"]
        assert parts[0]["text"] == "Hello from OpenCode"
        assert len(sidecar.mock.state.prompts) == 1
