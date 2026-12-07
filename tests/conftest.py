"""Shared test fixtures.

Every integration test gets its own mock OpenCode server and its own sidecar
app, so no state leaks between tests.
"""

import asyncio
import base64
import contextlib
import inspect
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
import uvicorn
from pydantic import SecretStr

from a2a_opencode.__main__ import _prepare
from a2a_opencode.config import (
    AgentsConfig,
    AppConfig,
    CardConfig,
    CompatConfig,
    Config,
    FilesConfig,
    OcConfig,
    PermissionsConfig,
    PersistenceConfig,
    PublishConfig,
    PublishMode,
    PushConfig,
    Secrets,
    ServerConfig,
    SessionsConfig,
)
from a2a_opencode.oc.eventbus import OcEventBus
from a2a_opencode.persistence import build_persistence
from a2a_opencode.server import build_app
from tests.mock_oc.app import OPENCODE_USER, MockOcState, Scenario, create_mock_app, text_turn

#: How long a readiness poll may take before the test gives up.
READY_TIMEOUT = 10.0


@contextlib.asynccontextmanager
async def serve(app: Any) -> AsyncIterator[str]:
    """Serve an ASGI app on an ephemeral port; yield its base url."""
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    try:
        deadline = asyncio.get_running_loop().time() + READY_TIMEOUT
        while not server.started:
            if asyncio.get_running_loop().time() > deadline:
                raise TimeoutError("the test server did not start")
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
            await asyncio.wait_for(task, timeout=READY_TIMEOUT)


async def wait_for(predicate, timeout: float = READY_TIMEOUT) -> None:
    """Poll until ``predicate`` is true; never sleep a fixed amount."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        result = predicate()
        if inspect.isawaitable(result):
            result = await result
        if result:
            return
        if asyncio.get_running_loop().time() > deadline:
            raise TimeoutError("condition not reached in time")
        await asyncio.sleep(0.01)


@dataclass
class MockOc:
    """A running mock OpenCode server."""

    url: str
    state: MockOcState
    client: httpx.AsyncClient

    async def wait_for_stream(self) -> None:
        """Wait until the sidecar's event subscription is live."""
        await wait_for(lambda: bool(self.state.subscribers))

    async def close_streams(self) -> None:
        """End every open event stream."""
        await self.client.post(f"{self.url}/__control/close-streams")

    async def prompt(self, session_id: str, text: str) -> httpx.Response:
        """POST one prompt directly - what a test does while the sidecar is down."""
        credentials = base64.b64encode(f"{OPENCODE_USER}:{self.state.scenario.password}".encode()).decode()
        return await self.client.post(
            f"/api/session/{session_id}/prompt",
            json={"text": text},
            headers={"Authorization": f"Basic {credentials}"},
        )


@dataclass
class Sidecar:
    """A running sidecar in front of a mock OpenCode server."""

    url: str
    client: httpx.AsyncClient
    mock: MockOc
    #: The event bus of the sidecar - the tests drive its fatal drain.
    bus: OcEventBus

    async def rpc(
        self,
        method: str,
        params: dict[str, Any],
        *,
        agent: str = "build",
        headers: dict[str, str] | None = None,
        request_id: int = 1,
        path: str | None = None,
    ) -> httpx.Response:
        """One JSON-RPC call against the agent's endpoint."""
        payload = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params,
        }
        request_headers = {"A2A-Version": "1.0"}
        if headers:
            request_headers.update(headers)
        url = path if path is not None else f"{self.url}/a2a/{agent}/"
        return await self.client.post(url, json=payload, headers=request_headers)

    async def result(self, method: str, params: dict[str, Any], **kwargs) -> dict[str, Any]:
        """One JSON-RPC call, asserting that it succeeded."""
        response = await self.rpc(method, params, **kwargs)
        body = response.json()
        assert "error" not in body, body
        return body["result"]


@contextlib.asynccontextmanager
async def mock_oc(scenario: Scenario) -> AsyncIterator[MockOc]:
    """Serve a mock OpenCode that outlives the sidecar restarts of a test."""
    app = create_mock_app(scenario)
    async with serve(app) as url:
        async with httpx.AsyncClient(base_url=url, timeout=10) as client:
            yield MockOc(url=url, state=app.state.oc, client=client)


@contextlib.asynccontextmanager
async def serving(app: Any, mock: MockOc) -> AsyncIterator[Sidecar]:
    """Serve one sidecar app in front of a running mock OpenCode."""
    async with serve(app) as url:
        async with httpx.AsyncClient(base_url=url, timeout=30) as client:
            yield Sidecar(url=url, client=client, mock=mock, bus=app.state.bus)


@contextlib.asynccontextmanager
async def make_sidecar(
    scenario: Scenario | None = None,
    *,
    empty_agent_calls: int = 0,
    agents_after_calls: list[dict[str, Any]] | None = None,
    heartbeat_clock: Callable[[], float] | None = None,
    **cfg_kwargs: Any,
) -> AsyncIterator[Sidecar]:
    """Start a mock OpenCode server and a sidecar in front of it."""
    scenario = (scenario or Scenario()).model_copy(
        update={"empty_agent_calls": empty_agent_calls, "agents_after_calls": agents_after_calls or []}
    )
    app = create_mock_app(scenario)
    async with serve(app) as mock_url:
        async with httpx.AsyncClient(base_url=mock_url, timeout=10) as mock_client:
            mock = MockOc(url=mock_url, state=app.state.oc, client=mock_client)
            cfg = make_config(mock_url, **cfg_kwargs)
            sidecar_app = await build_sidecar(cfg, heartbeat_clock=heartbeat_clock)
            async with serve(sidecar_app) as sidecar_url:
                async with httpx.AsyncClient(base_url=sidecar_url, timeout=30) as client:
                    yield Sidecar(url=sidecar_url, client=client, mock=mock, bus=sidecar_app.state.bus)


def make_config(
    oc_url: str,
    *,
    password: str = "test-password",
    api_keys: list[str] | None = None,
    root: bool = False,
    permissions_mode: Literal["passthrough", "deny"] = "passthrough",
    publish_mode: PublishMode = "full",
    publish: PublishConfig | None = None,
    patterns: list[str] | None = None,
    cwd: Path | None = None,
    files: FilesConfig | None = None,
    persistence: PersistenceConfig | None = None,
    push: PushConfig | None = None,
    card: CardConfig | None = None,
    blocking_timeout_seconds: float = 600.0,
    tck_sut: bool = False,
    tck_hold_seconds: float = 4.0,
) -> AppConfig:
    """Build the app config of a test sidecar."""
    files_config = files or FilesConfig()
    persistence_config = persistence or PersistenceConfig()
    return AppConfig(
        config=Config(
            server=ServerConfig(
                host="127.0.0.1",
                port=8080,
                public_url="http://testserver",
                blocking_timeout_seconds=blocking_timeout_seconds,
            ),
            sessions=SessionsConfig(cwd=str(cwd or Path.cwd())),
            agents=AgentsConfig(patterns=patterns or ["*"]),
            permissions=PermissionsConfig(mode=permissions_mode),
            publish=publish or PublishConfig(mode=publish_mode),
            compat=CompatConfig(v03=True),
            oc=OcConfig(url=oc_url),
            files=files_config,
            persistence=persistence_config,
            push=push or PushConfig(),
            card=card or CardConfig(),
        ),
        secrets=Secrets(oc_password=SecretStr(password), api_keys=api_keys or []),
        root=root,
        # The same persistence ``load_config`` would build for the path.
        persistence=(
            build_persistence(persistence_config.path, persistence_config.retention_seconds)
            if persistence_config.path is not None
            else None
        ),
        tck_sut=tck_sut,
        tck_hold_seconds=tck_hold_seconds,
    )


async def build_sidecar(cfg: AppConfig, *, heartbeat_clock: Callable[[], float] | None = None) -> Any:
    """Build the sidecar app the entrypoint would build."""
    # The mock OpenCode answers with a stable agent list - no settle wait.
    # The agent-list deadline is short: a test that publishes no agent at all
    # must not wait for the production timeout.
    cards, executors, bus, oc, root_card = await _prepare(
        cfg, agent_settle=0.02, agent_timeout=2.0, heartbeat_clock=heartbeat_clock
    )
    app = build_app(cfg, cards, executors, bus, oc, root_card=root_card)
    # The tests drive the fatal drain of the bus - the app hands it out.
    app.state.bus = bus
    return app


async def restart_sidecar(cfg: AppConfig, current_app: Any) -> Any:
    """Build the successor app of a restart against the same mock OpenCode.

    The first app must be shut down before this is called - exiting its
    ``serve()`` block runs the lifespan shutdown, which cancels the resume
    consumers and disposes the engine while the SQLite file stays. The second
    app gets a fresh config (and with it a fresh engine) for the same file.
    """
    assert cfg.persistence is not None, "a restart test needs a persistence_path"
    assert cfg.config.persistence.path, "a restart test needs a persistence_path"
    del current_app  # the shutdown of the served app is the caller's exit of serve()
    return await build_sidecar(
        make_config(
            cfg.config.oc.url or "",
            password=cfg.secrets.oc_password.get_secret_value(),
            api_keys=cfg.secrets.api_keys,
            root=cfg.root,
            permissions_mode=cfg.config.permissions.mode,
            publish=cfg.config.publish,
            patterns=cfg.config.agents.patterns,
            cwd=Path(cfg.config.sessions.cwd),
            files=cfg.config.files,
            card=cfg.config.card,
            blocking_timeout_seconds=cfg.config.server.blocking_timeout_seconds,
            tck_sut=cfg.tck_sut,
            tck_hold_seconds=cfg.tck_hold_seconds,
            persistence=cfg.config.persistence,
            push=cfg.config.push,
        )
    )


# -- shared A2A test helpers --------------------------------------------------


def _scenario(**kwargs: Any) -> Scenario:
    """The standard two-agent scenario of the integration tests."""
    defaults: dict[str, Any] = {
        "agents": [
            {"id": "build", "name": "Build", "description": "The build agent", "mode": "all"},
            {"id": "plan", "name": "Plan", "description": "The plan agent", "mode": "all"},
        ],
        "default_agent": "build",
        "turns": [text_turn()],
    }
    defaults.update(kwargs)
    return Scenario(**defaults)


def _message(text: str, *, task_id: str | None = None, context_id: str | None = None) -> dict[str, Any]:
    """A user message; ``task_id``/``context_id`` continue an existing task."""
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


def _task_of(result: dict[str, Any]) -> dict[str, Any]:
    """The task of a SendMessage result (the SDK wraps it in ``task``)."""
    if "task" in result:
        return result["task"]
    return result


def _bearer(key: str) -> dict[str, str]:
    """The auth headers of one API key."""
    return {"Authorization": f"Bearer {key}"}


def _status_text(task: dict[str, Any]) -> str:
    """The text of the final status message of a task."""
    parts = (task.get("status") or {}).get("message", {}).get("parts") or []
    return "\n".join(part.get("text", "") for part in parts)


def _answer_text(task: dict[str, Any]) -> str:
    """The text of the answer artifact of a finished task."""
    artifacts = task.get("artifacts") or []
    if not artifacts:
        return ""
    return "\n".join(part.get("text", "") for part in (artifacts[-1].get("parts") or []) if "text" in part)


#: The event kinds of the A2A v1.0 streaming envelope.
_STREAM_KINDS = {
    "task": "task",
    "statusUpdate": "status-update",
    "artifactUpdate": "artifact-update",
    "message": "message",
}


def _kind(event: dict[str, Any]) -> str:
    """The kind of a streamed A2A event."""
    result = event.get("result") or {}
    for key, name in _STREAM_KINDS.items():
        if key in result:
            return name
    return ""


async def _wait_for_task_state(sidecar: Sidecar, task_id: str, state: str, timeout: float = 20.0) -> dict[str, Any]:
    """Poll ``GetTask`` until the task reached ``state``."""
    task: dict[str, Any] = {}

    async def _poll() -> bool:
        nonlocal task
        task = await sidecar.result("GetTask", {"id": task_id})
        return (task.get("status") or {}).get("state") == state

    await wait_for(_poll, timeout=timeout)
    return task


async def _start_a_held_task(sidecar: Sidecar, *, headers: dict[str, str] | None = None) -> tuple[str, asyncio.Task]:
    """Start a turn that never terminates.

    Returns the task id and the reader task that keeps the event stream
    open - the caller closes it.
    """
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "SendStreamingMessage",
        "params": {"message": _message("hold")},
    }
    found: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def _read() -> None:
        request_headers = {"A2A-Version": "1.0"}
        if headers:
            request_headers.update(headers)
        async with sidecar.client.stream(
            "POST",
            "/a2a/build/",
            json=payload,
            headers=request_headers,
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
