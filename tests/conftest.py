"""Shared test fixtures.

Every integration test gets its own mock OpenCode server and its own sidecar
app, so no state leaks between tests.
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
import uvicorn
from pydantic import SecretStr

from opencode_a2a.__main__ import _prepare
from opencode_a2a.config import (
    AgentsConfig,
    AppConfig,
    CompatConfig,
    Config,
    OcConfig,
    PermissionsConfig,
    Secrets,
    ServerConfig,
    SessionsConfig,
)
from opencode_a2a.server import build_app
from tests.mock_oc.app import MockOcState, Scenario, create_mock_app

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
    while not predicate():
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


@dataclass
class Sidecar:
    """A running sidecar in front of a mock OpenCode server."""

    url: str
    client: httpx.AsyncClient
    mock: MockOc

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
async def make_sidecar(scenario: Scenario | None = None, **cfg_kwargs) -> AsyncIterator[Sidecar]:
    """Start a mock OpenCode server and a sidecar in front of it."""
    app = create_mock_app(scenario or Scenario())
    async with serve(app) as mock_url:
        async with httpx.AsyncClient(base_url=mock_url, timeout=10) as mock_client:
            mock = MockOc(url=mock_url, state=app.state.oc, client=mock_client)
            cfg = make_config(mock_url, **cfg_kwargs)
            sidecar_app = await build_sidecar(cfg)
            async with serve(sidecar_app) as sidecar_url:
                async with httpx.AsyncClient(base_url=sidecar_url, timeout=30) as client:
                    yield Sidecar(url=sidecar_url, client=client, mock=mock)


def make_config(
    oc_url: str,
    *,
    password: str = "test-password",
    api_keys: list[str] | None = None,
    root: bool = False,
    permissions_mode: Literal["passthrough", "deny"] = "passthrough",
    patterns: list[str] | None = None,
    cwd: Path | None = None,
) -> AppConfig:
    """Build the app config of a test sidecar."""
    return AppConfig(
        config=Config(
            server=ServerConfig(host="127.0.0.1", port=8080, public_url="http://testserver"),
            sessions=SessionsConfig(cwd=str(cwd or Path.cwd())),
            agents=AgentsConfig(patterns=patterns or ["*"]),
            permissions=PermissionsConfig(mode=permissions_mode),
            compat=CompatConfig(v03=True),
            oc=OcConfig(url=oc_url),
        ),
        secrets=Secrets(oc_password=SecretStr(password), api_keys=api_keys or []),
        root=root,
    )


async def build_sidecar(cfg: AppConfig) -> Any:
    """Build the sidecar app the entrypoint would build."""
    # The mock OpenCode answers with a stable agent list - no settle wait.
    cards, executors, bus, oc, root_card = await _prepare(cfg, agent_settle=0.02)
    return build_app(cfg, cards, executors, bus, oc, root_card=root_card)
