"""The A2A JSON-RPC flows of the sidecar against a mock OpenCode server.

One test per user journey: a journey that needs the same sidecar twice (the
card and the index, the send and the read-back) stays one test instead of two
- the setup is the expensive part.
"""

import asyncio
import base64
import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from urllib.request import url2pathname

import pytest
from fastapi import FastAPI
from starlette.responses import Response

from a2a_opencode.config import FilesConfig
from tests.conftest import Sidecar, _answer_text, make_sidecar, serve, wait_for
from tests.mock_oc.app import Scenario, hold_turn, permission_turn, text_turn

AGENTS = [
    {"id": "build", "name": "Build", "description": "The build agent", "mode": "all"},
    {"id": "plan", "name": "Plan", "description": "The plan agent", "mode": "all"},
]


def _scenario(**kwargs) -> Scenario:
    defaults: dict[str, Any] = {
        "agents": AGENTS,
        "default_agent": "build",
        "turns": [text_turn()],
        # An image-capable model: the file-intake tests send image/png parts
        # and the media-type check must accept them.
        "default_model": {"id": "m1", "capabilities": {"input": ["text", "image"], "output": ["text"]}},
    }
    defaults.update(kwargs)
    return Scenario(**defaults)


def _message(text: str, *, task_id: str | None = None, context_id: str | None = None) -> dict:
    message: dict[str, Any] = {
        "role": "ROLE_USER",
        "parts": [{"text": text}],
        "messageId": "msg-client-1",
    }
    if task_id:
        message["taskId"] = task_id
    if context_id:
        message["contextId"] = context_id
    return message


def _status_text(task: dict) -> str:
    """The text of the final status message of a task."""
    parts = (task.get("status") or {}).get("message", {}).get("parts") or []
    return "\n".join(part.get("text", "") for part in parts)


def _task_of(result: dict) -> dict:
    """The task of a SendMessage result (the SDK wraps it in ``task``)."""
    if "task" in result:
        return result["task"]
    return result


#: The event kinds of the A2A v1.0 streaming envelope.
_STREAM_KINDS = {
    "task": "task",
    "statusUpdate": "status-update",
    "artifactUpdate": "artifact-update",
    "message": "message",
}


def _kind(event: dict) -> str:
    """The kind of a streamed A2A event."""
    result = event.get("result") or {}
    for key, name in _STREAM_KINDS.items():
        if key in result:
            return name
    return ""


def _states(events: list[dict]) -> list[str]:
    """The task states of the streamed status updates."""
    return [event["result"]["statusUpdate"]["status"]["state"] for event in events if _kind(event) == "status-update"]


# -- the README journey ---------------------------------------------------


@pytest.mark.asyncio
async def test_the_readme_journey_index_card_and_send() -> None:
    """The quickstart of the README, walked the way a client walks it.

    Three calls in a row: the agent index, the card of one agent and a raw
    JSON-RPC ``SendMessage`` against its endpoint - the exact requests of the
    quickstart, so a change that breaks the documented journey breaks here.
    """
    async with make_sidecar(_scenario()) as sidecar:
        index = await sidecar.client.get("/")
        assert index.status_code == 200
        entry = next(item for item in index.json()["agents"] if item["id"] == "build")
        assert entry["card_url"].endswith("/a2a/build/.well-known/agent-card.json")
        assert entry["rpc_url"].endswith("/a2a/build/")

        card = await sidecar.client.get("/a2a/build/.well-known/agent-card.json")
        assert card.status_code == 200
        assert card.json()["name"] == "Build"
        interface = card.json()["supportedInterfaces"][0]
        assert interface["protocolVersion"] == "1.0"
        assert interface["url"].endswith("/a2a/build/")

        await sidecar.mock.wait_for_stream()
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "SendMessage",
            "params": {
                "message": {
                    "role": "ROLE_USER",
                    "parts": [{"text": "hello"}],
                    "messageId": "m1",
                }
            },
        }
        response = await sidecar.client.post(
            "/a2a/build/",
            json=payload,
            headers={"Content-Type": "application/json", "A2A-Version": "1.0"},
        )
        assert response.status_code == 200
        body = response.json()
        assert "error" not in body, body
        task = _task_of(body["result"])
        assert task["status"]["state"] == "TASK_STATE_COMPLETED"
        assert _answer_text(task) == "Hello from OpenCode"


# -- discovery ------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_agent_card_is_public_and_an_unknown_agent_has_none() -> None:
    async with make_sidecar(_scenario()) as sidecar:
        response = await sidecar.client.get("/a2a/build/.well-known/agent-card.json")
        assert response.status_code == 200
        card = response.json()
        assert card["name"] == "Build"
        assert card["description"] == "The build agent"
        assert card["capabilities"]["streaming"] is True
        assert card["capabilities"]["pushNotifications"] is False

        unknown = await sidecar.client.get("/a2a/nope/.well-known/agent-card.json")
        assert unknown.status_code == 404


@pytest.mark.asyncio
async def test_the_index_lists_the_published_agents() -> None:
    async with make_sidecar(_scenario()) as sidecar:
        response = await sidecar.client.get("/")
        assert response.status_code == 200
        payload = response.json()
        assert [entry["id"] for entry in payload["agents"]] == ["build", "plan"]
        assert payload["agents"][0]["rpc_url"].endswith("/a2a/build/")
        assert (await sidecar.client.post("/")).status_code == 404


@pytest.mark.asyncio
async def test_the_health_check_reports_the_opencode_version() -> None:
    async with make_sidecar(_scenario()) as sidecar:
        response = await sidecar.client.get("/healthz")
        assert response.status_code == 200
        assert response.json()["opencode"]["version"] == "2.3.0"


@pytest.mark.parametrize(
    ("overrides", "status", "name"),
    [
        pytest.param({}, 200, "Build", id="default-agent"),
        pytest.param({"default_agent": "not-published"}, 200, "Build", id="fallback"),
        pytest.param({"agents": []}, 404, None, id="no-agent"),
    ],
)
@pytest.mark.asyncio
async def test_the_root_card_serves_the_published_agent(overrides: dict, status: int, name: str | None) -> None:
    async with make_sidecar(_scenario(**overrides)) as sidecar:
        response = await sidecar.client.get("/.well-known/agent-card.json")
        assert response.status_code == status
        if name is not None:
            assert response.json()["name"] == name


# -- the root layout ------------------------------------------------------


@pytest.mark.asyncio
async def test_the_root_layout_publishes_the_agent_at_the_root() -> None:
    scenario = _scenario(agents=[AGENTS[0]])
    async with make_sidecar(scenario, root=True) as sidecar:
        card = await sidecar.client.get("/.well-known/agent-card.json")
        assert card.status_code == 200
        assert card.json()["name"] == "Build"
        interface = card.json()["supportedInterfaces"][0]
        assert interface["url"] == "http://testserver/", interface["url"]

        index = (await sidecar.client.get("/")).json()
        entry = index["agents"][0]
        assert entry["rpc_url"] == "http://testserver/", entry["rpc_url"]
        assert entry["card_url"] == "http://testserver/.well-known/agent-card.json", entry["card_url"]

        await sidecar.mock.wait_for_stream()
        response = await sidecar.rpc("SendMessage", {"message": _message("hi")}, path="/")
        assert response.status_code == 200
        assert "error" not in response.json()


# -- auth -----------------------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param(None, id="missing"),
        pytest.param({"Authorization": "Bearer wrong"}, id="wrong"),
    ],
)
@pytest.mark.asyncio
async def test_a_rejected_key_is_refused(headers: dict | None) -> None:
    async with make_sidecar(_scenario(), api_keys=["secret"]) as sidecar:
        response = await sidecar.rpc("SendMessage", {"message": _message("hi")}, headers=headers)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_with_a_key_the_rpc_answers_and_the_cards_stay_public() -> None:
    async with make_sidecar(_scenario(), api_keys=["secret"]) as sidecar:
        response = await sidecar.rpc(
            "SendMessage",
            {"message": _message("hi")},
            headers={"Authorization": "Bearer secret"},
        )
        assert response.status_code == 200
        assert "error" not in response.json()

        card = await sidecar.client.get("/a2a/build/.well-known/agent-card.json")
        assert card.status_code == 200


# -- blocking send --------------------------------------------------------


@pytest.mark.asyncio
async def test_a_blocking_send_completes_and_reuses_the_session() -> None:
    async with make_sidecar(_scenario()) as sidecar:
        await sidecar.mock.wait_for_stream()
        first = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
        assert first["status"]["state"] == "TASK_STATE_COMPLETED"
        assert _answer_text(first) == "Hello from OpenCode"
        assert first["id"]
        assert first["contextId"]

        second = _task_of(
            await sidecar.result(
                "SendMessage",
                {"message": _message("again", context_id=first["contextId"])},
            )
        )
        assert second["contextId"] == first["contextId"]
        prompts = sidecar.mock.state.prompts
        assert len(prompts) == 2
        assert prompts[0]["session_id"] == prompts[1]["session_id"]
        assert prompts[0]["delivery"] == "queue"
        assert prompts[0]["metadata"] == {"a2a_task_id": first["id"]}


# -- streaming send -------------------------------------------------------


@pytest.mark.asyncio
async def test_a_streaming_send_yields_the_whole_journey() -> None:
    async with make_sidecar(_scenario()) as sidecar:
        await sidecar.mock.wait_for_stream()
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "SendStreamingMessage",
            "params": {"message": _message("hi")},
        }
        events: list[dict] = []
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
                events.append(json.loads(line[len("data:") :]))
        kinds = [_kind(event) for event in events]
        assert "status-update" in kinds
        assert "artifact-update" in kinds
        states = _states(events)
        assert "TASK_STATE_WORKING" in states
        assert states[-1] == "TASK_STATE_COMPLETED"
        artifacts = [
            event["result"]["artifactUpdate"]["artifact"]["parts"][0]["text"]
            for event in events
            if _kind(event) == "artifact-update"
        ]
        assert artifacts[-1] == "Hello from OpenCode"


# -- permission -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_permission_request_pauses_the_task_and_the_client_resumes_it() -> None:
    scenario = _scenario(turns=[permission_turn("Run ls?")])
    async with make_sidecar(scenario) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("run ls")}))
        assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
        assert "Run ls?" in _status_text(task)

        resumed = _task_of(
            await sidecar.result(
                "SendMessage",
                {
                    "message": {
                        "role": "ROLE_USER",
                        "messageId": "msg-client-2",
                        "taskId": task["id"],
                        "parts": [{"data": {"decision": "allow-once"}}],
                    }
                },
            )
        )
        assert resumed["status"]["state"] == "TASK_STATE_COMPLETED"
        replies = sidecar.mock.state.permission_replies
        assert len(replies) == 1
        assert replies[0]["decision"] == "once"
        assert replies[0]["request_id"] == "perm_1"


@pytest.mark.asyncio
async def test_the_deny_mode_rejects_the_permission_automatically() -> None:
    scenario = _scenario(turns=[permission_turn("Run ls?", fail_after=True)])
    async with make_sidecar(scenario, permissions_mode="deny") as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("run ls")}))
        assert task["status"]["state"] == "TASK_STATE_FAILED"
        replies = sidecar.mock.state.permission_replies
        assert len(replies) == 1
        assert replies[0]["decision"] == "reject"


# -- cancel ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancelling_a_running_task_interrupts_the_session() -> None:
    scenario = _scenario(turns=[hold_turn()])
    scenario.turns[0].interrupt = True
    async with make_sidecar(scenario) as sidecar:
        await sidecar.mock.wait_for_stream()
        task_id, reader = await _start_a_held_task(sidecar)
        try:
            response = await sidecar.rpc("CancelTask", {"id": task_id})
            body = response.json()
            assert "error" not in body, body
            assert _task_of(body["result"])["status"]["state"] == "TASK_STATE_CANCELED"
            assert sidecar.mock.state.interrupts
        finally:
            reader.cancel()


@pytest.mark.asyncio
async def test_cancelling_a_queued_task_deletes_the_inbox_item() -> None:
    scenario = _scenario(turns=[hold_turn()])
    async with make_sidecar(scenario) as sidecar:
        await sidecar.mock.wait_for_stream()
        task_id, reader = await _start_a_held_task(sidecar)
        try:
            response = await sidecar.rpc("CancelTask", {"id": task_id})
            body = response.json()
            assert "error" not in body, body
            assert _task_of(body["result"])["status"]["state"] == "TASK_STATE_CANCELED"
            assert len(sidecar.mock.state.inbox_cancels) == 1
        finally:
            reader.cancel()


@pytest.mark.asyncio
async def test_cancelling_a_task_removes_its_files(tmp_path: Path) -> None:
    """A cancelled turn leaves no file behind."""
    files_dir = tmp_path / "files"
    scenario = _scenario(turns=[hold_turn()])
    async with make_sidecar(scenario, files=FilesConfig(enabled=True, dir=str(files_dir))) as sidecar:
        await sidecar.mock.wait_for_stream()
        message = {
            "role": "ROLE_USER",
            "messageId": "msg-client-cancel",
            "parts": [{"text": "hold"}, _raw_part(b"bytes")],
        }
        task_id, reader = await _start_a_held_task(sidecar, message)
        try:
            task_dir = files_dir / hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]
            await wait_for(task_dir.exists)
            response = await sidecar.rpc("CancelTask", {"id": task_id})
            body = response.json()
            assert "error" not in body, body
            assert _task_of(body["result"])["status"]["state"] == "TASK_STATE_CANCELED"
            assert not task_dir.exists()
        finally:
            reader.cancel()


@pytest.mark.asyncio
async def test_cancelling_a_finished_task_is_refused() -> None:
    async with make_sidecar(_scenario()) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
        response = await sidecar.rpc("CancelTask", {"id": task["id"]})
        body = response.json()
        assert body["error"]["code"] == -32002


# -- get / list -----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_finished_task_can_be_read_back_and_an_unknown_task_is_not_found() -> None:
    async with make_sidecar(_scenario()) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
        read_back = await sidecar.result("GetTask", {"id": task["id"]})
        assert read_back["id"] == task["id"]
        assert read_back["status"]["state"] == "TASK_STATE_COMPLETED"
        assert read_back["history"]

        response = await sidecar.rpc("GetTask", {"id": "does-not-exist"})
        assert response.json()["error"]["code"] == -32001


@pytest.mark.asyncio
async def test_the_task_list_carries_the_pagination_fields() -> None:
    async with make_sidecar(_scenario()) as sidecar:
        await sidecar.mock.wait_for_stream()
        await sidecar.result("SendMessage", {"message": _message("hi")})
        listed = await sidecar.result("ListTasks", {})
        assert len(listed["tasks"]) == 1
        assert "nextPageToken" in listed
        assert "totalSize" in listed


# -- upstream failures ----------------------------------------------------


@pytest.mark.parametrize(
    ("error", "text"),
    [
        pytest.param({"status": 500, "_tag": "InternalError", "message": "boom"}, "boom", id="server-error"),
        pytest.param({"status": 401, "_tag": "Unauthorized", "message": "nope"}, "", id="auth-error"),
    ],
)
@pytest.mark.asyncio
async def test_an_opencode_error_fails_the_task(error: dict, text: str) -> None:
    scenario = _scenario(turns=[{"prompt_error": error}])
    async with make_sidecar(scenario) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
        assert task["status"]["state"] == "TASK_STATE_FAILED"
        if text:
            assert text in _status_text(task)


# -- file parts ------------------------------------------------------------


def _raw_part(payload: bytes, *, media_type: str = "image/png", filename: str = "circle.png") -> dict[str, Any]:
    """An inline file part in the JSON-RPC wire shape."""
    return {
        "raw": base64.b64encode(payload).decode("ascii"),
        "mediaType": media_type,
        "filename": filename,
    }


def _file_path(uri: str) -> Path:
    """The local path of a ``file://`` uri."""
    return Path(url2pathname(urlparse(uri).path))


@pytest.mark.asyncio
async def test_a_raw_part_is_persisted_and_relayed_to_opencode(tmp_path: Path) -> None:
    """The bytes reach OpenCode through the ``files`` field of the prompt."""
    files_dir = tmp_path / "files"
    payload = b"\x89PNG\r\n\x1a\nfake-image-bytes"
    async with make_sidecar(_scenario(), files=FilesConfig(enabled=True, dir=str(files_dir))) as sidecar:
        await sidecar.mock.wait_for_stream()
        message = {
            "role": "ROLE_USER",
            "messageId": "msg-client-files",
            "parts": [{"text": "what is this?"}, _raw_part(payload)],
        }
        task = _task_of(await sidecar.result("SendMessage", {"message": message}))
        assert task["status"]["state"] == "TASK_STATE_COMPLETED"

        prompt = sidecar.mock.state.prompts[0]
        assert len(prompt["files"]) == 1
        attachment = prompt["files"][0]
        assert attachment["name"] == "circle.png"
        assert prompt["file_contents"] == [payload]

        # The path is random and carries neither the task id nor the name.
        path = _file_path(attachment["uri"])
        assert path.parent.parent == files_dir
        assert len(path.parent.name) == 16
        assert int(path.parent.name, 16) >= 0
        assert len(path.name) == 32
        assert int(path.name, 16) >= 0
        assert task["id"] not in str(path)
        assert "circle.png" not in str(path)

        # The files of a finished turn are gone.
        digest = hashlib.sha256(task["id"].encode("utf-8")).hexdigest()[:16]
        assert not (files_dir / digest).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("part", "files_enabled", "max_bytes", "expected_code"),
    [
        pytest.param(
            {"url": "http://example.com/x.png", "mediaType": "image/png"},
            True,
            10485760,
            -32005,
            id="url",
        ),
        pytest.param(
            {"raw": base64.b64encode(b"bytes").decode("ascii")},
            True,
            10485760,
            -32005,
            id="no-media-type",
        ),
        pytest.param(_raw_part(b"far too many bytes"), True, 4, -32602, id="oversized"),
        pytest.param(
            _raw_part(b"bytes", media_type="text/plain"),
            False,
            10485760,
            -32005,
            id="disabled",
        ),
    ],
)
async def test_a_file_part_is_refused(
    tmp_path: Path,
    part: dict[str, Any],
    files_enabled: bool,
    max_bytes: int,
    expected_code: int,
) -> None:
    """A url part, a missing media type, an oversized file and a disabled feature are all refused."""
    files_dir = tmp_path / "files"
    async with make_sidecar(
        _scenario(),
        files=FilesConfig(enabled=files_enabled, dir=str(files_dir), max_bytes=max_bytes),
    ) as sidecar:
        message = {
            "role": "ROLE_USER",
            "messageId": "msg-client-files",
            "parts": [{"text": "look"}, part],
        }
        response = await sidecar.rpc("SendMessage", {"message": message})
        body = response.json()
        assert body["error"]["code"] == expected_code, body
        assert not files_dir.exists()


@pytest.mark.asyncio
async def test_a_url_part_is_refused_even_with_advertised_media_type() -> None:
    """The dedicated files.url flag is the gate, not the media-type check."""
    async with make_sidecar(_scenario(), files=FilesConfig(enabled=True, url=False)) as sidecar:
        message = {
            "role": "ROLE_USER",
            "messageId": "msg-client-url",
            "parts": [
                {"text": "look"},
                {"url": "http://example.com/x.png", "mediaType": "image/png", "filename": "x.png"},
            ],
        }
        response = await sidecar.rpc("SendMessage", {"message": message})
        assert response.json()["error"]["code"] == -32005, response.json()
        assert sidecar.mock.state.prompts == []


@pytest.mark.asyncio
async def test_a_url_part_round_trips_when_enabled(tmp_path: Path) -> None:
    """The fetched bytes are persisted as a file:// attachment and cleaned up after the turn."""
    files_dir = tmp_path / "files"
    payload = b"\x89PNG\r\n\x1a\nfetched-image-bytes"
    app = FastAPI()

    @app.get("/x.png")
    async def x() -> Response:
        return Response(content=payload, media_type="image/png")

    async with serve(app) as app_url:
        async with make_sidecar(
            _scenario(),
            files=FilesConfig(
                enabled=True,
                url=True,
                allow_targets=["127.0.0.1"],
                dir=str(files_dir),
            ),
        ) as sidecar:
            await sidecar.mock.wait_for_stream()
            message = {
                "role": "ROLE_USER",
                "messageId": "msg-client-url",
                "parts": [
                    {"text": "what is this?"},
                    {"url": f"{app_url}/x.png", "mediaType": "image/png", "filename": "fetched.png"},
                ],
            }
            task = _task_of(await sidecar.result("SendMessage", {"message": message}))
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"

            prompt = sidecar.mock.state.prompts[0]
            assert len(prompt["files"]) == 1
            attachment = prompt["files"][0]
            assert attachment["uri"].startswith("file://")
            assert attachment["name"] == "fetched.png"
            assert prompt["file_contents"] == [payload]

            # The files of a finished turn are gone.
            digest = hashlib.sha256(task["id"].encode("utf-8")).hexdigest()[:16]
            assert not (files_dir / digest).exists()


@pytest.mark.asyncio
async def test_a_url_part_is_refused_for_a_non_allowlisted_host() -> None:
    """The SSRF screen refuses a screened host before any bytes are relayed."""
    async with make_sidecar(_scenario(), files=FilesConfig(enabled=True, url=True)) as sidecar:
        message = {
            "role": "ROLE_USER",
            "messageId": "msg-client-url",
            "parts": [
                {"text": "look"},
                {"url": "http://127.0.0.1:9/x.png", "mediaType": "image/png", "filename": "x.png"},
            ],
        }
        response = await sidecar.rpc("SendMessage", {"message": message})
        assert response.json()["error"]["code"] == -32602, response.json()
        assert sidecar.mock.state.prompts == []


@pytest.mark.asyncio
async def test_a_file_part_with_an_unadvertised_media_type_is_refused() -> None:
    """The media-type check runs at the top of execute, before the file intake."""
    async with make_sidecar(_scenario(), files=FilesConfig(enabled=True)) as sidecar:
        message = {
            "role": "ROLE_USER",
            "messageId": "msg-client-media",
            "parts": [{"text": "look"}, _raw_part(b"tck", media_type="application/x-unsupported-tck-type")],
        }
        response = await sidecar.rpc("SendMessage", {"message": message})
        assert response.json()["error"]["code"] == -32005, response.json()
        assert sidecar.mock.state.prompts == []


# -- the turn timeout -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_stalled_turn_fails_when_the_timeout_expires() -> None:
    """A turn that never ends is interrupted and fails."""
    scenario = _scenario(turns=[hold_turn()])
    async with make_sidecar(scenario, blocking_timeout_seconds=0.01) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hold")}))
        assert task["status"]["state"] == "TASK_STATE_FAILED"
        assert sidecar.mock.state.interrupts


@pytest.mark.asyncio
async def test_a_failing_interrupt_does_not_break_the_timeout() -> None:
    """The interrupt may fail - the task still ends as failed."""
    scenario = _scenario(turns=[hold_turn()])
    scenario.interrupt_error = {"status": 500, "_tag": "InternalError", "message": "boom"}
    async with make_sidecar(scenario, blocking_timeout_seconds=0.01) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hold")}))
        assert task["status"]["state"] == "TASK_STATE_FAILED"


@pytest.mark.asyncio
async def test_without_a_timeout_the_turn_may_run_as_long_as_it_wants() -> None:
    """A timeout of 0 disables the deadline."""
    async with make_sidecar(_scenario(), blocking_timeout_seconds=0.0) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
        assert task["status"]["state"] == "TASK_STATE_COMPLETED"


# -- helpers --------------------------------------------------------------


async def _start_a_held_task(sidecar: Sidecar, message: dict | None = None) -> tuple[str, asyncio.Task]:
    """Start a turn that never terminates.

    Returns the task id and the reader task that keeps the event stream
    open - the caller closes it. A message with a raw part persists files
    that a cancel must remove.
    """
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendStreamingMessage",
        "params": {"message": message if message is not None else _message("hold")},
    }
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
                if _kind(event) == "status-update" and not found.done():
                    found.set_result(event["result"]["statusUpdate"]["taskId"])

    reader = asyncio.create_task(_read())
    task_id = await asyncio.wait_for(found, timeout=15)
    return task_id, reader
