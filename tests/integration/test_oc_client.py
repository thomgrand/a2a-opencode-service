"""The ``OcClient`` wire contract against a mock OpenCode server."""

import base64

import pytest

from a2a_opencode.oc.client import OcClient
from tests.conftest import MockOc, mock_oc, wait_for
from tests.mock_oc.app import OPENCODE_USER, Scenario, text_turn


def _basic(mock: MockOc) -> dict[str, str]:
    credentials = base64.b64encode(f"{OPENCODE_USER}:{mock.state.scenario.password}".encode()).decode()
    return {"Authorization": f"Basic {credentials}"}


@pytest.mark.asyncio
async def test_session_messages_returns_the_newest_first_page() -> None:
    """The session history arrives newest-first, with ``content`` and without V1 shapes.

    The request itself is pinned too: ``order=desc`` and ``limit`` are sent.
    """
    scenario = Scenario(
        agents=[{"id": "build", "name": "Build", "mode": "all"}], default_agent="build", turns=[text_turn("hello")]
    )
    async with mock_oc(scenario) as mock:
        created = await mock.client.post("/api/session", json={"title": "wire"}, headers=_basic(mock))
        session_id = created.json()["data"]["id"]
        await mock.prompt(session_id, "hi")
        await wait_for(lambda: mock.state.sessions[session_id]["time"].get("idle") is not None)

        client = OcClient(mock.url, "test-password")
        try:
            items = await client.session_messages(session_id)
            assert mock.state.message_requests == [{"order": "desc", "limit": "100"}]
            assert items[0]["type"] == "idle"
            assert items[1]["type"] == "assistant"
            assert items[-1]["type"] == "user"
            assert items[1]["content"] == [{"type": "text", "text": "hello"}]
            assert "role" not in items[1]
            assert "parts" not in items[1]
            assert "sessionID" not in items[1]
            assert len(await client.session_messages(session_id, limit=2)) == 2
            assert mock.state.message_requests[-1] == {"order": "desc", "limit": "2"}
            assert await client.session_messages("no-such") == []
        finally:
            await client.aclose()
