"""HTTP client for the OpenCode V2 API.

The only module that speaks OpenCode's wire format. Every call matches a row
of the api-reference contract table.
"""

import json
import logging
from collections.abc import AsyncIterator, Callable
from typing import Any, Literal
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

Delivery = Literal["steer", "queue"]

#: The unit of ``Session.Info.time`` (epoch milliseconds, as OpenCode reports it).
SESSION_TIME_UNIT_MS = 1000


class OcError(Exception):
    """An OpenCode API call failed."""

    def __init__(self, status: int, tag: str, message: str) -> None:
        super().__init__(f"OpenCode error {status} {tag}: {message}")
        self.status = status
        self.tag = tag
        self.message = message


class OcAuthError(OcError):
    """The OpenCode server rejected our Basic credentials."""

    def __init__(self, status: int = 401, message: str = "unauthorized") -> None:
        super().__init__(status, "Unauthorized", message)


def _unwrap(payload: Any) -> Any:
    """Unwrap the ``{"data": ...}`` envelope; bare payloads are returned as-is."""
    if isinstance(payload, dict) and "data" in payload:
        return payload["data"]
    return payload


class OcClient:
    """A thin, hand-rolled client for the OpenCode V2 API."""

    def __init__(self, base_url: str, password: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            auth=("opencode", password),
            timeout=httpx.Timeout(connect=10, read=30, write=10, pool=10),
        )

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    @staticmethod
    def _raise_for_status(response: httpx.Response) -> None:
        """Turn an error response into an :class:`OcError`."""
        if response.status_code == 401:
            raise OcAuthError(401, response.text[:200])
        tag = "HTTPError"
        message = response.text[:200]
        try:
            body = response.json()
        except ValueError:
            body = None
        if isinstance(body, dict) and "_tag" in body:
            tag = str(body.get("_tag"))
            message = str(body.get("message", ""))
        raise OcError(response.status_code, tag, message)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
    ) -> Any:
        """Perform one request and return the unwrapped payload (None for 204)."""
        try:
            response = await self._client.request(method, self._url(path), params=params, json=body)
        except (httpx.HTTPError, RuntimeError) as exc:
            # A RuntimeError means the transport belongs to another event loop
            # - a closed one, for instance. It is a transport failure like any
            # other and must not escape the client.
            raise OcError(0, "TransportError", str(exc)) from exc
        if response.status_code >= 400:
            self._raise_for_status(response)
        if not response.content:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        return _unwrap(payload)

    async def info_get(self) -> dict[str, Any]:
        """``GET /api/info`` - the bare server info."""
        return await self._request("GET", "/api/info")

    async def agent_list(self, directory: str) -> list[dict[str, Any]]:
        """``GET /api/agent`` for one directory."""
        payload = await self._request("GET", "/api/agent", params={"location[directory]": directory})
        return list(payload or [])

    async def model_list(self, directory: str) -> list[dict[str, Any]]:
        """``GET /api/model`` - the models of one directory.

        The location query is not optional in practice: without it the server
        answers an empty list.
        """
        payload = await self._request("GET", "/api/model", params={"location[directory]": directory})
        return list(payload or [])

    async def model_default(self, directory: str) -> dict[str, Any] | None:
        """``GET /api/model/default`` - the default model of one directory."""
        payload = await self._request("GET", "/api/model/default", params={"location[directory]": directory})
        return payload if isinstance(payload, dict) else None

    async def session_create(self, *, directory: str, agent: str, title: str | None = None) -> dict[str, Any]:
        """``POST /api/session`` - create a session for an agent."""
        body: dict[str, Any] = {
            "location": {"directory": directory},
            "agent": agent,
        }
        if title is not None:
            body["title"] = title
        return await self._request("POST", "/api/session", body=body)

    async def session_get(self, session_id: str) -> dict[str, Any]:
        """``GET /api/session/{id}``."""
        return await self._request("GET", f"/api/session/{quote(session_id, safe='')}")

    async def session_messages(self, session_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        """``GET /api/session/{id}/message`` - the session history, newest first.

        One newest-first page is enough for the walk-to-last-user extraction:
        the spec forbids combining ``cursor`` with ``order``, so the cursor
        the response carries is never followed.
        """
        payload = await self._request(
            "GET",
            f"/api/session/{quote(session_id, safe='')}/message",
            params={"order": "desc", "limit": str(limit)},
        )
        return list(payload or [])

    async def prompt(
        self,
        session_id: str,
        text: str,
        *,
        delivery: Delivery = "queue",
        metadata: dict[str, Any] | None = None,
        files: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """``POST /api/session/{id}/prompt`` - returns the inbox item."""
        body: dict[str, Any] = {"text": text, "delivery": delivery}
        if metadata is not None:
            body["metadata"] = metadata
        if files is not None:
            body["files"] = files
        return await self._request("POST", f"/api/session/{quote(session_id, safe='')}/prompt", body=body)

    async def interrupt(self, session_id: str) -> bool:
        """``POST /api/session/{id}/interrupt`` - bare ``{"interrupted": bool}``."""
        payload = await self._request("POST", f"/api/session/{quote(session_id, safe='')}/interrupt")
        return bool(payload.get("interrupted")) if isinstance(payload, dict) else False

    async def inbox_cancel(self, session_id: str, inbox_id: str) -> None:
        """``DELETE /api/session/{id}/inbox/{inboxID}`` - 204."""
        await self._request(
            "DELETE",
            f"/api/session/{quote(session_id, safe='')}/inbox/{quote(inbox_id, safe='')}",
        )

    async def permission_list(self, session_id: str) -> list[dict[str, Any]]:
        """``GET /api/session/{id}/permission``."""
        payload = await self._request("GET", f"/api/session/{quote(session_id, safe='')}/permission")
        return list(payload or [])

    async def permission_reply(
        self,
        session_id: str,
        request_id: str,
        decision: str,
        message: str | None = None,
    ) -> None:
        """``POST /api/session/{id}/permission/{requestID}/reply`` - 204."""
        body: dict[str, Any] = {"decision": decision}
        if message is not None:
            body["message"] = message
        await self._request(
            "POST",
            f"/api/session/{quote(session_id, safe='')}/permission/{quote(request_id, safe='')}/reply",
            body=body,
        )

    async def config_get(self) -> dict[str, Any]:
        """``GET /api/config`` - the merged document config."""
        payload = await self._request("GET", "/api/config")
        entries = payload if isinstance(payload, list) else []
        for entry in entries:
            if isinstance(entry, dict) and entry.get("type") == "document":
                info = entry.get("info")
                return info if isinstance(info, dict) else {}
        return {}

    async def config_agents(self) -> set[str]:
        """The agent ids the OpenCode configuration declares.

        OpenCode merges the global configuration into its agent list only
        after it loaded it, so the declared ids are the ones the startup
        has to wait for. A disabled agent is the exception: OpenCode
        removes it from its list instead of adding it, so waiting for it
        would never end.
        """
        info = await self.config_get()
        agents = info.get("agents")
        if not isinstance(agents, dict):
            return set()
        return {str(name) for name, item in agents.items() if not (isinstance(item, dict) and item.get("disabled"))}

    async def event_stream(
        self,
        types: list[str],
        *,
        on_connect: Callable[[], None] | None = None,
    ) -> AsyncIterator[dict[str, Any] | None]:
        """``GET /api/event`` - the SSE stream.

        Yields one parsed V2Event envelope per ``data:`` line; heartbeat
        comment lines are yielded as ``None``. ``on_connect`` is called once
        the response is established.
        """
        timeout = httpx.Timeout(connect=10, read=None, write=10, pool=10)
        buffer = ""
        try:
            async with self._client.stream(
                "GET",
                self._url("/api/event"),
                params={"types": types},
                timeout=timeout,
            ) as response:
                if response.status_code >= 400:
                    await response.aread()
                    self._raise_for_status(response)
                if on_connect is not None:
                    on_connect()
                async for line in response.aiter_lines():
                    if not line:
                        buffer = ""
                        continue
                    if line.startswith(":"):
                        yield None
                        continue
                    if not line.startswith("data:"):
                        continue
                    payload = line[len("data:") :].strip()
                    buffer = f"{buffer}\n{payload}" if buffer else payload
                    try:
                        envelope = json.loads(buffer)
                    except json.JSONDecodeError:
                        continue
                    buffer = ""
                    yield envelope
        except (httpx.HTTPError, RuntimeError) as exc:
            raise OcError(0, "TransportError", str(exc)) from exc

    async def aclose(self) -> None:
        """Close the underlying HTTP client."""
        await self._client.aclose()
