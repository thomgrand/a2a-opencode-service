"""The fetch of ``url`` file parts.

Every fetch runs behind the outbound policy and the size cap: a refused
url never opens a connection, redirects are refused, oversized bodies are
cut off while streaming and every transport failure becomes an
``InvalidParamsError``.
"""

from collections.abc import Callable

import httpx
import pytest
from a2a.types import InvalidParamsError

from a2a_opencode.urls import fetch_url_file


async def _allowed(_: str) -> bool:
    """A trivially permissive policy."""
    return True


def _client(counts: list[str], handler: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    """An injected client around a counting mock transport."""

    def counted(request: httpx.Request) -> httpx.Response:
        counts.append(request.method)
        return handler(request)

    return httpx.AsyncClient(transport=httpx.MockTransport(counted))


@pytest.mark.asyncio
async def test_a_small_body_is_returned_verbatim_via_a_single_get() -> None:
    """The happy path: one GET whose body comes back as is."""
    counts: list[str] = []
    client = _client(counts, lambda _: httpx.Response(200, content=b"payload"))
    fetched = await fetch_url_file("http://example.com/x", allowed=_allowed, max_bytes=1024, client=client)
    assert fetched == b"payload"
    assert counts == ["GET"]


@pytest.mark.asyncio
async def test_a_body_over_the_cap_is_refused_while_streaming() -> None:
    """A body larger than the cap never comes back whole."""
    counts: list[str] = []
    client = _client(counts, lambda _: httpx.Response(200, content=b"too many bytes"))
    with pytest.raises(InvalidParamsError, match="exceeds 4 bytes"):
        await fetch_url_file("http://example.com/x", allowed=_allowed, max_bytes=4, client=client)


@pytest.mark.asyncio
async def test_a_declared_content_length_over_the_cap_is_refused() -> None:
    """A lying Content-Length header is caught by the early check."""
    counts: list[str] = []
    client = _client(counts, lambda _: httpx.Response(200, headers={"content-length": "999"}, content=b"x"))
    with pytest.raises(InvalidParamsError, match="exceeds 4 bytes"):
        await fetch_url_file("http://example.com/x", allowed=_allowed, max_bytes=4, client=client)


@pytest.mark.asyncio
async def test_a_redirect_is_refused_without_following_it() -> None:
    """A 3xx response is refused - the target is never fetched."""
    counts: list[str] = []
    client = _client(counts, lambda _: httpx.Response(302, headers={"location": "http://example.com/x"}))
    with pytest.raises(InvalidParamsError, match="redirects are not followed"):
        await fetch_url_file("http://example.com/x", allowed=_allowed, max_bytes=1024, client=client)
    assert len(counts) == 1


@pytest.mark.asyncio
async def test_a_refused_url_never_opens_a_connection() -> None:
    """The SSRF screen runs before any request is made."""
    counts: list[str] = []

    async def refused(_: str) -> bool:
        return False

    client = _client(counts, lambda _: httpx.Response(200, content=b"payload"))
    with pytest.raises(InvalidParamsError):
        await fetch_url_file("http://127.0.0.1/x", allowed=refused, max_bytes=1024, client=client)
    assert counts == []


@pytest.mark.asyncio
async def test_a_server_error_becomes_an_invalid_params_error() -> None:
    """A non-2xx status is not passed through as-is."""
    counts: list[str] = []
    client = _client(counts, lambda _: httpx.Response(500))
    with pytest.raises(InvalidParamsError):
        await fetch_url_file("http://example.com/x", allowed=_allowed, max_bytes=1024, client=client)


@pytest.mark.asyncio
async def test_a_transport_failure_becomes_an_invalid_params_error() -> None:
    """No raw httpx error escapes the fetch."""

    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    counts: list[str] = []
    client = _client(counts, boom)
    with pytest.raises(InvalidParamsError, match="cannot fetch url"):
        await fetch_url_file("http://example.com/x", allowed=_allowed, max_bytes=1024, client=client)


@pytest.mark.asyncio
async def test_an_injected_client_stays_open_for_its_owner() -> None:
    """The fetch never closes a client it does not own."""
    counts: list[str] = []
    client = _client(counts, lambda _: httpx.Response(200, content=b"payload"))
    try:
        await fetch_url_file("http://example.com/x", allowed=_allowed, max_bytes=1024, client=client)
        assert client.is_closed is False
    finally:
        await client.aclose()
