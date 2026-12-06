"""The A2A HTTP+JSON (REST) binding of the sidecar against a mock OpenCode server.

One authoritative check per behavior: the prefixed routes with the version
header and media type, the AIP-193 refusal of an unsupported version, the
auth split between the REST routes and the public paths (both layouts), and
the SDK client driving both protocol bindings.
"""

from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from a2a.client import A2ACardResolver, ClientCallContext, ClientConfig, ClientFactory
from a2a.types.a2a_pb2 import (
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    TaskState,
)

from tests.conftest import Sidecar, make_sidecar, wait_for
from tests.mock_oc.app import Scenario, hold_turn, text_turn

AGENTS = [
    {"id": "build", "name": "Build", "description": "The build agent", "mode": "all"},
    {"id": "plan", "name": "Plan", "description": "The plan agent", "mode": "all"},
]

#: The header every REST call must carry.
VERSION = {"A2A-Version": "1.0"}

#: The media type of every REST answer, success or error.
A2A_MEDIA_TYPE = "application/a2a+json"


def _scenario(**kwargs: Any) -> Scenario:
    defaults: dict[str, Any] = {
        "agents": AGENTS,
        "default_agent": "build",
        "turns": [text_turn()],
    }
    defaults.update(kwargs)
    return Scenario(**defaults)


def _send_body(text: str = "hi") -> dict[str, Any]:
    """A camelCase ``SendMessageRequest`` body for the raw REST calls."""
    return {"message": {"role": "ROLE_USER", "parts": [{"text": text}], "messageId": "msg-client-1"}}


def _send_request(text: str = "hi") -> SendMessageRequest:
    """The same send as an SDK request for the client tests."""
    return SendMessageRequest(message=Message(role=Role.ROLE_USER, parts=[Part(text=text)], message_id="msg-client-1"))


def _assert_a2a_json(response: httpx.Response) -> None:
    assert response.headers["content-type"].startswith(A2A_MEDIA_TYPE), response.headers["content-type"]


@asynccontextmanager
async def _sdk_client(sidecar: Sidecar, *, binding: str, streaming: bool):
    """An SDK client for one protocol binding against the live sidecar.

    The card advertises the configured public url (``http://testserver``),
    so every interface url is rewritten to the test server first.
    """
    async with httpx.AsyncClient(timeout=30) as http:
        resolver = A2ACardResolver(http, f"{sidecar.url}/a2a/build/")
        card = await resolver.get_agent_card()
        for interface in card.supported_interfaces:
            interface.url = f"{sidecar.url}/a2a/build/"
        config = ClientConfig(streaming=streaming, supported_protocol_bindings=[binding], httpx_client=http)
        async with ClientFactory(config).create(card) as client:
            yield client


# -- the REST send journey -------------------------------------------------


@pytest.mark.asyncio
async def test_a_rest_send_completes_and_the_task_can_be_read_back() -> None:
    """The prefixed route completes a turn and GET serves the same task."""
    async with make_sidecar(_scenario()) as sidecar:
        await sidecar.mock.wait_for_stream()
        response = await sidecar.client.post("/a2a/build/message:send", json=_send_body(), headers=VERSION)
        assert response.status_code == 200
        _assert_a2a_json(response)
        task_id = response.json()["task"]["id"]
        assert task_id

        final: dict[str, Any] = {}

        async def _completed() -> bool:
            nonlocal final
            read = await sidecar.client.get(f"/a2a/build/tasks/{task_id}", headers=VERSION)
            assert read.status_code == 200, read.text
            _assert_a2a_json(read)
            final = read.json()
            return final["status"]["state"] == "TASK_STATE_COMPLETED"

        await wait_for(_completed)
        assert final["id"] == task_id


# -- the version header ----------------------------------------------------


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({}, id="missing"),
        pytest.param({"A2A-Version": "0.3"}, id="v0-3"),
    ],
)
@pytest.mark.asyncio
async def test_a_rest_send_without_a_supported_version_is_refused_with_the_aip_193_body(headers: dict) -> None:
    async with make_sidecar(_scenario()) as sidecar:
        response = await sidecar.client.post("/a2a/build/message:send", json=_send_body(), headers=headers)
        _assert_a2a_json(response)
        error = response.json()["error"]
        assert {"code", "status", "message", "details"} <= set(error), error
        assert isinstance(error["code"], int)
        assert error["status"]
        assert error["message"]
        assert isinstance(error["details"], list)
        # AIP-193: the HTTP status mirrors the google.rpc code of the body.
        assert response.status_code == error["code"]


# -- auth ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_rest_routes_need_a_key_and_the_public_paths_stay_open() -> None:
    async with make_sidecar(_scenario(), api_keys=["secret"]) as sidecar:
        await sidecar.mock.wait_for_stream()
        refused = await sidecar.client.post("/a2a/build/message:send", json=_send_body(), headers=VERSION)
        assert refused.status_code == 401
        assert refused.headers["WWW-Authenticate"] == "Bearer"

        accepted = await sidecar.client.post(
            "/a2a/build/message:send",
            json=_send_body(),
            headers={**VERSION, "Authorization": "Bearer secret"},
        )
        assert accepted.status_code == 200

        card = await sidecar.client.get("/a2a/build/.well-known/agent-card.json")
        assert card.status_code == 200
        index = await sidecar.client.get("/")
        assert index.status_code == 200
        health = await sidecar.client.get("/healthz")
        assert health.status_code == 200

        # The SDK's /{tenant} mount is dropped: the duplicate route under an
        # arbitrary prefix must not be reachable.
        evil = await sidecar.client.post("/eviltenant/message:send", json=_send_body(), headers=VERSION)
        assert evil.status_code != 200


# -- the root layout -------------------------------------------------------


@pytest.mark.asyncio
async def test_the_root_layout_serves_the_rest_routes_at_the_root() -> None:
    """The root prefix serves REST, keeps the public paths open and the JSON-RPC endpoint guarded."""
    scenario = _scenario(agents=[AGENTS[0]])
    async with make_sidecar(scenario, root=True, api_keys=["secret"]) as sidecar:
        await sidecar.mock.wait_for_stream()
        auth = {"Authorization": "Bearer secret"}
        response = await sidecar.client.post("/message:send", json=_send_body(), headers={**VERSION, **auth})
        assert response.status_code == 200
        _assert_a2a_json(response)
        assert "task" in response.json()

        card = await sidecar.client.get("/.well-known/agent-card.json")
        assert card.status_code == 200
        index = await sidecar.client.get("/")
        assert index.status_code == 200
        health = await sidecar.client.get("/healthz")
        assert health.status_code == 200

        # POST / is the JSON-RPC endpoint of the root layout - protected.
        rpc = await sidecar.client.post("/", json={})
        assert rpc.status_code == 401
        assert rpc.headers["WWW-Authenticate"] == "Bearer"

        evil = await sidecar.client.post("/eviltenant/message:send", json=_send_body(), headers=VERSION)
        assert evil.status_code != 200


# -- the SDK client over both bindings -------------------------------------


@pytest.mark.parametrize("binding", ["JSONRPC", "HTTP+JSON"])
@pytest.mark.asyncio
async def test_the_sdk_client_sends_and_reads_back_over_a_binding(binding: str) -> None:
    """A blocking SDK send completes, and get_task returns the same final state."""
    async with make_sidecar(_scenario()) as sidecar:
        await sidecar.mock.wait_for_stream()
        context = ClientCallContext(service_parameters={"A2A-Version": "1.0"})
        async with _sdk_client(sidecar, binding=binding, streaming=False) as client:
            events = [event async for event in client.send_message(_send_request(), context=context)]
            assert len(events) == 1, events
            assert events[0].WhichOneof("payload") == "task"
            task = events[0].task
            assert task.status.state == TaskState.TASK_STATE_COMPLETED

            fetched = await client.get_task(GetTaskRequest(id=task.id), context=context)
            assert fetched.id == task.id
            assert fetched.status.state == TaskState.TASK_STATE_COMPLETED


@pytest.mark.parametrize("binding", ["JSONRPC", "HTTP+JSON"])
@pytest.mark.asyncio
async def test_the_sdk_client_streams_a_send_over_a_binding(binding: str) -> None:
    """A streaming SDK send yields events until the terminal status update."""
    async with make_sidecar(_scenario()) as sidecar:
        await sidecar.mock.wait_for_stream()
        context = ClientCallContext(service_parameters={"A2A-Version": "1.0"})
        async with _sdk_client(sidecar, binding=binding, streaming=True) as client:
            kinds: list[str] = []
            states: list[TaskState.ValueType] = []
            async for event in client.send_message(_send_request(), context=context):
                kind = event.WhichOneof("payload")
                kinds.append(kind or "")
                if kind == "status_update":
                    states.append(event.status_update.status.state)
            assert kinds, "the streaming send yielded no events"
            assert "status_update" in kinds
            assert states[-1] == TaskState.TASK_STATE_COMPLETED


@pytest.mark.parametrize("binding", ["JSONRPC", "HTTP+JSON"])
@pytest.mark.asyncio
async def test_the_sdk_client_cancels_a_running_task_over_a_binding(binding: str) -> None:
    """cancel_task acts on a task whose turn never ends."""
    scenario = _scenario(turns=[hold_turn()])
    async with make_sidecar(scenario) as sidecar:
        await sidecar.mock.wait_for_stream()
        context = ClientCallContext(service_parameters={"A2A-Version": "1.0"})
        async with _sdk_client(sidecar, binding=binding, streaming=True) as client:
            task_id = ""
            async for event in client.send_message(_send_request("hold"), context=context):
                if event.WhichOneof("payload") == "status_update" and event.status_update.task_id:
                    task_id = event.status_update.task_id
                    break
            assert task_id, "the held send produced no task"

            cancelled = await client.cancel_task(CancelTaskRequest(id=task_id), context=context)
            assert cancelled.id == task_id
            assert cancelled.status.state == TaskState.TASK_STATE_CANCELED
            assert sidecar.mock.state.interrupts or sidecar.mock.state.inbox_cancels
