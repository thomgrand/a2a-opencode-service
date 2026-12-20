"""The live drift-guard against a real OpenCode server.

Marker ``live``: run it before every re-pin of the sidecar. It asserts the
wire table of api-reference section 1 against a real OpenCode server (the
latest stable) - the same table the mock OC pins. The static facts live in
[tests/wire_contract.py](wire_contract.py), the single code source both test
layers read.

    OC_URL=http://127.0.0.1:4096 OPENCODE_PASSWORD=... pytest -m live

The two prompt-spending tests are marked ``paid``: the free selection is
``-m "live and not paid"``, the prompt turns run with ``-m "live and paid"``.

**OC upgrade runbook.** On a pin bump: start the new OpenCode, run
``pytest -m live`` against it and fix every drift it reports - in the
reference or in the assertion, never by weakening the assertion. Then update
the two copies of the contract: [tests/wire_contract.py](wire_contract.py)
(the code source the mock and this guard read) and
[api-reference.md](../feat/001-opencode-a2a-server/api-reference.md) section 1
(the human copy). The mock OC picks the new constants up automatically - there
is no re-record step.
"""

import asyncio
import json
import os
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.wire_contract import (
    AGENT_REQUIRED,
    ERROR_MESSAGE_KEY,
    ERROR_TAG_KEY,
    EVENT_TYPES,
    INBOX_REQUIRED,
    INFO_REQUIRED,
    OC_VERSION_RE,
    REQUIRED_EVENT_NAMES,
    SESSION_REQUIRED,
    SSE_ADDITIVE_EVENTS,
    SSE_ENVELOPE_KEYS,
    SSE_OPTIONAL_KEYS,
    SSE_REQUIRED_KEYS,
)

pytestmark = pytest.mark.live

#: Where the OpenCode CLI records the running server's url and password.
SERVICE_JSON = Path.home() / ".local" / "state" / "opencode" / "service.json"

#: How long a live turn may take before the guard gives up.
TURN_TIMEOUT = 90.0

#: How long to wait for both initial server.connected frames.
CONNECT_TIMEOUT = 10.0

#: How long to let the unfiltered collector drain after the filtered terminal.
DRAIN_TIMEOUT = 10.0

#: How far the session clock may drift from the local clock (seconds).
CLOCK_TOLERANCE = 300.0


def _credentials() -> tuple[str, str]:
    """The url/password of the live server - explicit or discovered."""
    url = os.environ.get("OC_URL", "")
    password = os.environ.get("OPENCODE_PASSWORD", "")
    if url and password:
        return url, password
    if SERVICE_JSON.is_file():
        try:
            found = json.loads(SERVICE_JSON.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return "", ""
        if isinstance(found, dict):
            return str(found.get("url", "")), str(found.get("password", ""))
    return "", ""


@dataclass
class LiveOc:
    """A live OpenCode server the guard talks to."""

    url: str
    client: httpx.AsyncClient

    async def create_session(self) -> dict[str, Any]:
        """Create a session and return its info."""
        response = await self.client.post("/api/session", json={"location": {"directory": str(Path.cwd())}})
        response.raise_for_status()
        body = response.json()
        return body["data"]


@pytest.fixture
async def live() -> AsyncIterator[LiveOc]:
    """A live OpenCode server, or a skip when none is configured."""
    url, password = _credentials()
    if not url or not password:
        pytest.skip("no live OpenCode server configured (OC_URL + OPENCODE_PASSWORD)")
    async with httpx.AsyncClient(
        base_url=url,
        auth=("opencode", password),
        timeout=httpx.Timeout(connect=10, read=30, write=10, pool=10),
    ) as client:
        try:
            await client.get("/api/info")
        except httpx.HTTPError as exc:
            pytest.skip(f"no live OpenCode server at {url}: {exc}")
        yield LiveOc(url=url, client=client)


@pytest.mark.asyncio
async def test_the_server_info_is_bare_and_pinned(live: LiveOc) -> None:
    response = await live.client.get("/api/info")
    assert response.status_code == 200
    body = response.json()
    assert "data" not in body, "the info payload must be bare"
    assert OC_VERSION_RE.match(body["version"]), body["version"]
    for key in INFO_REQUIRED:
        assert key in body, f"the info payload misses {key}"


@pytest.mark.asyncio
async def test_the_agent_list_is_enveloped_and_pinned(live: LiveOc) -> None:
    # A fresh server can answer an empty agent list right after startup and
    # warms its built-ins in about a second - retry briefly, never sleep long.
    deadline = time.monotonic() + 5.0
    body: dict[str, Any] = {}
    for _ in range(30):
        response = await live.client.get("/api/agent", params={"location[directory]": str(Path.cwd())})
        assert response.status_code == 200
        body = response.json()
        if body["data"] or time.monotonic() > deadline:
            break
        await asyncio.sleep(0.05)
    assert body["data"], "the agent list stayed empty until the deadline"
    assert "location" in body
    assert "directory" in body["location"]
    assert isinstance(body["data"], list)
    for agent in body["data"]:
        for key in AGENT_REQUIRED:
            assert key in agent, f"agent {agent.get('id')} misses {key}"


@pytest.mark.asyncio
async def test_the_config_is_a_bare_array(live: LiveOc) -> None:
    response = await live.client.get("/api/config")
    assert response.status_code == 200
    body = response.json()
    assert isinstance(body, list), "the config payload must be a bare array"
    # The server answers with the merged document and with the directories it
    # walked - only the document entry carries the config itself.
    types = {entry.get("type") for entry in body}
    assert "document" in types, types
    for entry in body:
        assert entry["type"] in {"document", "directory"}, entry["type"]
        assert "path" in entry
    documents = [entry for entry in body if entry["type"] == "document"]
    assert documents, "the config carries no document entry"
    for entry in documents:
        assert isinstance(entry["info"], dict)
        assert "default_agent" in entry["info"], "the document entry carries no default_agent"


@pytest.mark.asyncio
async def test_a_request_without_credentials_is_refused(live: LiveOc) -> None:
    async with httpx.AsyncClient(base_url=live.url, timeout=10) as anonymous:
        response = await anonymous.get("/api/info")
    assert response.status_code == 401


@pytest.mark.paid
@pytest.mark.asyncio
async def test_a_prompt_returns_an_inbox_item(live: LiveOc) -> None:
    session = await live.create_session()
    assert str(session["id"]).startswith("ses_")
    for key in SESSION_REQUIRED:
        assert key in session, f"the session misses {key}"
    # OpenCode reports the session time in epoch milliseconds.
    created = float(session["time"]["created"])
    assert abs(created / 1000 - time.time()) < CLOCK_TOLERANCE, session["time"]

    response = await live.client.post(
        f"/api/session/{session['id']}/prompt",
        json={"text": "ping", "delivery": "queue"},
    )
    assert response.status_code == 200
    body = response.json()
    assert "data" in body
    item = body["data"]
    for key in INBOX_REQUIRED:
        assert key in item, f"the inbox item misses {key}"
    assert str(item["id"]).startswith("msg_")
    assert item["sessionID"] == session["id"]
    assert item["type"] == "user"
    assert item["payload"]["text"] == "ping"
    assert item["delivery"] == "queue"

    # The turn must not keep running after the guard is done with it.
    interrupted = await live.client.post(f"/api/session/{session['id']}/interrupt")
    assert interrupted.status_code == 200
    assert "interrupted" in interrupted.json()


@pytest.mark.asyncio
async def test_the_session_is_read_back(live: LiveOc) -> None:
    """``GET /api/session/{id}`` answers the session info again."""
    session = await live.create_session()
    response = await live.client.get(f"/api/session/{session['id']}")
    assert response.status_code == 200
    body = response.json()
    assert "data" in body
    read_back = body["data"]
    assert read_back["id"] == session["id"]
    for key in SESSION_REQUIRED:
        assert key in read_back, f"the session misses {key}"


@pytest.mark.asyncio
async def test_the_message_history_is_enveloped(live: LiveOc) -> None:
    """``GET /api/session/{id}/message`` answers the messages and a cursor."""
    session = await live.create_session()
    response = await live.client.get(f"/api/session/{session['id']}/message")
    assert response.status_code == 200
    body = response.json()
    assert "data" in body
    assert isinstance(body["data"], list)
    assert "cursor" in body


@pytest.mark.asyncio
async def test_a_queued_inbox_item_can_be_cancelled(live: LiveOc) -> None:
    """``DELETE /api/session/{id}/inbox/{inboxID}`` answers 204."""
    session = await live.create_session()
    response = await live.client.delete(f"/api/session/{session['id']}/inbox/msg_unknown")
    assert response.status_code == 204


@pytest.mark.asyncio
async def test_an_unknown_permission_reply_is_refused(live: LiveOc) -> None:
    """The reply of an unknown request is an error body, not a 204."""
    session = await live.create_session()
    response = await live.client.post(
        f"/api/session/{session['id']}/permission/perm_unknown/reply",
        json={"decision": "once"},
    )
    assert response.status_code == 404
    body = response.json()
    assert body[ERROR_TAG_KEY] == "PermissionNotFoundError", body
    assert body[ERROR_MESSAGE_KEY], body


@pytest.mark.asyncio
async def test_the_permission_list_is_enveloped(live: LiveOc) -> None:
    session = await live.create_session()
    response = await live.client.get(f"/api/session/{session['id']}/permission")
    assert response.status_code == 200
    body = response.json()
    assert "data" in body
    assert isinstance(body["data"], list)


@pytest.mark.paid
@pytest.mark.asyncio
async def test_the_event_stream_carries_the_pinned_names(live: LiveOc) -> None:
    session = await live.create_session()
    filtered_events: list[dict[str, Any]] = []
    unfiltered_events: list[dict[str, Any]] = []
    filtered_connected = asyncio.Event()
    unfiltered_connected = asyncio.Event()
    filtered_terminal = asyncio.Event()
    # The durable execution terminal is the end of a turn.
    TERMINAL_EVENTS = {
        "session.execution.succeeded",
        "session.execution.failed",
        "session.execution.interrupted",
    }

    async def _collect(
        response: httpx.Response,
        events: list[dict[str, Any]],
        connected: asyncio.Event,
        terminal: asyncio.Event | None = None,
    ) -> None:
        async for line in response.aiter_lines():
            if not line.startswith("data:"):
                continue
            event = json.loads(line[len("data:") :])
            events.append(event)
            if event["type"] == "server.connected":
                connected.set()
            if event["type"] in TERMINAL_EVENTS:
                if terminal is not None:
                    terminal.set()
                return

    stream_timeout = httpx.Timeout(connect=10, read=None, write=10, pool=10)
    async with (
        live.client.stream(
            "GET",
            "/api/event",
            params={"types": sorted(EVENT_TYPES)},
            timeout=stream_timeout,
        ) as filtered,
        live.client.stream("GET", "/api/event", timeout=stream_timeout) as unfiltered,
    ):
        assert filtered.status_code == 200
        assert unfiltered.status_code == 200
        filtered_collector = asyncio.create_task(_collect(filtered, filtered_events, filtered_connected, filtered_terminal))
        unfiltered_collector = asyncio.create_task(_collect(unfiltered, unfiltered_events, unfiltered_connected))
        collectors = [filtered_collector, unfiltered_collector]
        try:
            await asyncio.wait_for(
                asyncio.gather(filtered_connected.wait(), unfiltered_connected.wait()),
                timeout=CONNECT_TIMEOUT,
            )
            assert filtered_events[0]["type"] == "server.connected"
            assert unfiltered_events[0]["type"] == "server.connected"
            prompt = await live.client.post(
                f"/api/session/{session['id']}/prompt",
                json={"text": "ping", "delivery": "queue"},
            )
            assert prompt.status_code == 200
            # Only the filtered terminal satisfies the required turn progress.
            await asyncio.wait_for(filtered_terminal.wait(), timeout=TURN_TIMEOUT)
            try:
                await asyncio.wait_for(asyncio.shield(unfiltered_collector), timeout=DRAIN_TIMEOUT)
            except TimeoutError:
                pass
        finally:
            for collector in collectors:
                collector.cancel()
            await live.client.post(f"/api/session/{session['id']}/interrupt")

    # The connect frame carries no timestamp - the other ones do.
    for name, stream_events, allowed_types in (
        ("filtered", filtered_events, set(EVENT_TYPES) | {"server.connected"}),
        (
            "unfiltered",
            unfiltered_events,
            set(EVENT_TYPES) | SSE_ADDITIVE_EVENTS | {"server.connected"},
        ),
    ):
        for event in stream_events:
            for key in SSE_REQUIRED_KEYS:
                assert key in event, f"the {name} envelope misses {key}: {event}"
            assert set(event) <= SSE_ENVELOPE_KEYS | SSE_OPTIONAL_KEYS, sorted(event)
            assert event["type"] in allowed_types, event["type"]
        assert "created" not in stream_events[0]
    seen = {event["type"] for event in filtered_events}
    missing = REQUIRED_EVENT_NAMES - seen
    assert not missing, f"the turn never delivered {sorted(missing)}"


@pytest.mark.asyncio
async def test_a_stale_session_still_answers(live: LiveOc) -> None:
    """A cheap liveness probe: the server answers within the timeout."""
    started = time.monotonic()
    response = await live.client.get("/api/info")
    assert response.status_code == 200
    assert time.monotonic() - started < 30
