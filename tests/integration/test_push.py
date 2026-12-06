"""The opt-in outbound push notifications of the sidecar against a mock OpenCode server.

One test per behavior: the capability gate, the URL screening of the config
methods and of the inline config, the silent no-op when push is off, and the
delivery itself against a local webhook receiver.
"""

from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import Response

from a2a_opencode.config import PushConfig
from tests.conftest import make_sidecar, serve, wait_for
from tests.mock_oc.app import Scenario, text_turn

AGENTS = [
    {"id": "build", "name": "Build", "description": "The build agent", "mode": "all"},
    {"id": "plan", "name": "Plan", "description": "The plan agent", "mode": "all"},
]

#: A private numeric literal - never allowlisted, no DNS needed to reject it.
BAD_URL = "http://10.0.0.1:9/webhook"

#: The event keys a camelCase ``StreamResponse`` body can carry.
STREAM_KEYS = {"task", "statusUpdate", "artifactUpdate", "message"}


def _scenario(**kwargs: Any) -> Scenario:
    defaults: dict[str, Any] = {
        "agents": AGENTS,
        "default_agent": "build",
        "turns": [text_turn()],
    }
    defaults.update(kwargs)
    return Scenario(**defaults)


def _message(text: str) -> dict[str, Any]:
    return {
        "role": "ROLE_USER",
        "parts": [{"text": text}],
        "messageId": "msg-client-1",
    }


def _task_of(result: dict[str, Any]) -> dict[str, Any]:
    """The task of a SendMessage result (the SDK wraps it in ``task``)."""
    if "task" in result:
        return result["task"]
    return result


def _send_with_inline_push(message: dict[str, Any], url: str, token: str = "t") -> dict[str, Any]:
    """The ``SendMessage`` params of a send whose inline config registers a push webhook."""
    return {"message": message, "configuration": {"taskPushNotificationConfig": {"url": url, "token": token}}}


def create_webhook_app(captured: list[dict[str, Any]]) -> FastAPI:
    """A webhook receiver that records every POST (headers + parsed body)."""
    app = FastAPI(title="mock-webhook")

    @app.post("/webhook")
    async def webhook(request: Request) -> Response:
        captured.append(
            {
                "headers": {key.lower(): value for key, value in request.headers.items()},
                "body": await request.json(),
            }
        )
        return Response(status_code=200)

    return app


# -- capability gating -----------------------------------------------------


@pytest.mark.asyncio
async def test_push_is_off_by_default_and_an_ordinary_send_still_completes() -> None:
    """Without the flag the card denies push, the config methods are refused and sends work."""
    async with make_sidecar(_scenario()) as sidecar:
        card = await sidecar.client.get("/a2a/build/.well-known/agent-card.json")
        assert card.status_code == 200
        assert card.json()["capabilities"]["pushNotifications"] is False

        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
        assert task["status"]["state"] == "TASK_STATE_COMPLETED"

        response = await sidecar.rpc(
            "CreateTaskPushNotificationConfig",
            {"taskId": task["id"], "url": "http://127.0.0.1:9/webhook", "token": "t"},
        )
        body = response.json()
        assert "error" in body, body


# -- URL screening ---------------------------------------------------------


@pytest.mark.asyncio
async def test_a_push_config_url_outside_the_allowlist_is_rejected() -> None:
    """With push on, the REST create-config route refuses a non-allowlisted url with an error."""
    async with make_sidecar(_scenario(), push=PushConfig(enabled=True, allow_targets=["127.0.0.1"])) as sidecar:
        card = await sidecar.client.get("/a2a/build/.well-known/agent-card.json")
        assert card.status_code == 200
        assert card.json()["capabilities"]["pushNotifications"] is True

        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))

        response = await sidecar.client.post(
            f"/a2a/build/tasks/{task['id']}/pushNotificationConfigs",
            json={"url": BAD_URL, "token": "t"},
            headers={"A2A-Version": "1.0"},
        )
        assert response.status_code == 400, response.text
        error = response.json()["error"]
        assert {"code", "status", "message"} <= set(error), error


@pytest.mark.asyncio
async def test_an_inline_push_config_outside_the_allowlist_is_rejected() -> None:
    """With push on, the inline config of a message:send hits the same validator."""
    async with make_sidecar(_scenario(), push=PushConfig(enabled=True, allow_targets=["127.0.0.1"])) as sidecar:
        await sidecar.mock.wait_for_stream()
        response = await sidecar.rpc("SendMessage", _send_with_inline_push(_message("hi"), BAD_URL))
        body = response.json()
        assert "error" in body, body
        assert body["error"]["code"] == -32602, body


# -- the off path ----------------------------------------------------------


@pytest.mark.asyncio
async def test_an_inline_push_config_is_silently_ignored_when_push_is_disabled() -> None:
    """With push off the inline config is a no-op: the send completes and no webhook is called."""
    captured: list[dict[str, Any]] = []
    async with serve(create_webhook_app(captured)) as webhook_url:
        async with make_sidecar(_scenario()) as sidecar:
            card = await sidecar.client.get("/a2a/build/.well-known/agent-card.json")
            assert card.status_code == 200
            assert card.json()["capabilities"]["pushNotifications"] is False

            await sidecar.mock.wait_for_stream()
            params = _send_with_inline_push(_message("hi"), f"{webhook_url}/webhook")
            task = _task_of(await sidecar.result("SendMessage", params))
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"
            assert captured == []


# -- delivery --------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_push_notification_is_delivered_to_the_webhook() -> None:
    """A send with an inline config POSTs the task events to the webhook with the token header."""
    captured: list[dict[str, Any]] = []
    async with serve(create_webhook_app(captured)) as webhook_url:
        async with make_sidecar(_scenario(), push=PushConfig(enabled=True, allow_targets=["127.0.0.1"])) as sidecar:
            await sidecar.mock.wait_for_stream()
            params = _send_with_inline_push(_message("hi"), f"{webhook_url}/webhook")
            task = _task_of(await sidecar.result("SendMessage", params))
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"

            await wait_for(lambda: captured)
            request = captured[0]
            assert request["headers"]["x-a2a-notification-token"] == "t"
            body = request["body"]
            assert STREAM_KEYS & set(body), body
