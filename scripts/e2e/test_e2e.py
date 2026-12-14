"""The docker end-to-end suite of the sidecar.

Marker ``e2e``: it needs a running container with a real OpenCode and a real
model. ``scripts/e2e/run_e2e.py`` owns the container and runs this file
against it.
"""

import base64
import json
import os
from typing import Any

import httpx
import pytest

pytestmark = pytest.mark.e2e

#: Where the container is published.
BASE_URL = os.environ.get("E2E_BASE_URL", "http://127.0.0.1:8080")

#: The agent the demo config publishes.
AGENT = os.environ.get("E2E_AGENT", "a2a-demo")

#: The JSON-RPC endpoint of the agent.
RPC_URL = f"{BASE_URL}/a2a/{AGENT}/"

#: The card of the agent.
CARD_URL = f"{BASE_URL}/a2a/{AGENT}/.well-known/agent-card.json"

#: How long a turn may take against a real model.
TURN_TIMEOUT = 180.0

#: A 64x64 RGBA PNG of a filled circle - the model has to read it.
CIRCLE_PNG_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAAtElEQVR42u3awQ2EMAxFwV9L+u+RbSFAwmIzlijgzQnFzvHxCQAAAAAAAADgkRljTH"
    "2tAGaj/4WRN0Y/iZEq8bsQUiV8F0Qqxq9ESNX4VQipHL8CIdXj7yKkQ/wdhHSJv4oAoFP8FYR0iz+LAABAw/gzCAAANI2fRQAAAAAAAAAAAADgVxgAAA8iAAB4FrcY"
    "AWA5aj3uQMKJjCMpZ3IOJZ3KvgRj9ziXPz4+AAAAAAAAwIfnB0dcgpBjr6xwAAAAAElFTkSuQmCC"
)


def _message(text: str, *, task_id: str | None = None, extra_parts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """A user message; ``extra_parts`` adds file parts next to the text."""
    parts: list[dict[str, Any]] = [{"text": text}]
    if extra_parts:
        parts += extra_parts
    message: dict[str, Any] = {
        "role": "ROLE_USER",
        "parts": parts,
        "messageId": "msg-e2e-1",
    }
    if task_id:
        message["taskId"] = task_id
    return message


async def _rpc(client: httpx.AsyncClient, method: str, params: dict[str, Any]) -> dict[str, Any]:
    response = await client.post(
        RPC_URL,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        headers={"A2A-Version": "1.0"},
        timeout=TURN_TIMEOUT,
    )
    body = response.json()
    assert "error" not in body, body
    return body["result"]


def _reply_text(task: dict[str, Any]) -> str:
    """The text of the answer artifact of a finished task."""
    artifacts = task.get("artifacts") or []
    if not artifacts:
        return ""
    parts = artifacts[-1].get("parts") or []
    return "\n".join(part.get("text", "") for part in parts if "text" in part)


@pytest.fixture
async def client() -> Any:
    async with httpx.AsyncClient(timeout=TURN_TIMEOUT) as http_client:
        yield http_client


@pytest.mark.asyncio
async def test_the_agent_card_is_published(client: httpx.AsyncClient) -> None:
    response = await client.get(CARD_URL)
    assert response.status_code == 200
    card = response.json()
    assert card["name"]
    assert card["capabilities"]["streaming"] is True
    assert card["supportedInterfaces"]


@pytest.mark.asyncio
async def test_a_blocking_send_completes_with_a_reply(client: httpx.AsyncClient) -> None:
    result = await _rpc(client, "SendMessage", {"message": _message("Answer with the word pong.")})
    task = result["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    text = _reply_text(task)
    assert text.strip(), "the completed task carries no reply text"


@pytest.mark.asyncio
async def test_a_streaming_send_reports_the_status_updates(client: httpx.AsyncClient) -> None:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendStreamingMessage",
        "params": {"message": _message("Answer with the word pong.")},
    }
    states: list[str] = []
    async with client.stream(
        "POST",
        RPC_URL,
        json=payload,
        headers={"A2A-Version": "1.0"},
        timeout=TURN_TIMEOUT,
    ) as response:
        assert response.status_code == 200
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line[len("data:") :])
            update = (event.get("result") or {}).get("statusUpdate")
            if update:
                states.append(update["status"]["state"])
    assert "TASK_STATE_WORKING" in states
    assert states[-1] == "TASK_STATE_COMPLETED"


@pytest.mark.asyncio
async def test_the_permission_journey_pauses_and_resumes(client: httpx.AsyncClient) -> None:
    result = await _rpc(
        client,
        "SendMessage",
        {"message": _message("Run the shell command `ls -la` and report what you see.")},
    )
    task = result["task"]
    assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"

    resumed = await _rpc(
        client,
        "SendMessage",
        {
            "message": {
                "role": "ROLE_USER",
                "messageId": "msg-e2e-2",
                "taskId": task["id"],
                "parts": [{"data": {"decision": "allow-once"}}],
            }
        },
    )
    assert resumed["task"]["status"]["state"] == "TASK_STATE_COMPLETED"


@pytest.mark.asyncio
async def test_an_image_part_reaches_the_model(client: httpx.AsyncClient) -> None:
    """The model reads an inline image part."""
    raw = base64.b64decode(CIRCLE_PNG_B64)
    assert raw[:8] == b"\x89PNG\r\n\x1a\n", "the circle PNG literal is corrupt"
    result = await _rpc(
        client,
        "SendMessage",
        {
            "message": _message(
                "What simple geometric shape is shown in the attached image? Answer with a single word.",
                extra_parts=[
                    {
                        "raw": CIRCLE_PNG_B64,
                        "mediaType": "image/png",
                        "filename": "circle.png",
                    }
                ],
            )
        },
    )
    task = result["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    reply = _reply_text(task)
    assert "circle" in reply.lower(), reply


@pytest.mark.asyncio
async def test_a_text_file_part_reaches_the_model(client: httpx.AsyncClient) -> None:
    """The model reads an inline text file part."""
    payload = base64.b64encode(b"BANANA").decode("ascii")
    result = await _rpc(
        client,
        "SendMessage",
        {
            "message": _message(
                "What single word is in the attached text file? Answer with that word only.",
                extra_parts=[
                    {
                        "raw": payload,
                        "mediaType": "text/plain",
                        "filename": "word.txt",
                    }
                ],
            )
        },
    )
    task = result["task"]
    # The model reads the file with shell commands; the demo config asks for
    # shell permissions, so answer every ask and resume. `allow-once` grants
    # one execution - a multi-command read asks more than once.
    for round_ in range(3):
        if task["status"]["state"] != "TASK_STATE_INPUT_REQUIRED":
            break
        resumed = await _rpc(
            client,
            "SendMessage",
            {
                "message": {
                    "role": "ROLE_USER",
                    "messageId": f"msg-e2e-2-{round_}",
                    "taskId": task["id"],
                    "parts": [{"data": {"decision": "allow-once"}}],
                }
            },
        )
        task = resumed["task"]
    assert task["status"]["state"] == "TASK_STATE_COMPLETED"
    reply = _reply_text(task)
    assert "banana" in reply.lower(), reply
