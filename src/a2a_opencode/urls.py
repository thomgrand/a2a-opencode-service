"""URL policy and fetching for the outbound urls of the sidecar.

The push notifications and the ``url`` file parts share one allowlist and
SSRF screen. The file intake fetches the bytes itself because OpenCode
accepts only ``file:``, ``data:`` and ``media:`` attachment uris.
"""

from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

import httpx
from a2a.types import InvalidParamsError
from a2a.utils.push_url_validator import validate_push_notification_url


def make_push_url_validator(allow_targets: frozenset[str]) -> Callable[[str], Awaitable[bool]]:
    """The outbound-URL policy of the sidecar: the allowlist first, then the SDK.

    The allowlist holds exact, lowercased hostnames - no wildcards, ports or
    paths. An allowlisted host is accepted without the DNS screening the SDK
    does (a host like ``host.docker.internal`` resolves to a private address
    the SDK would refuse). Every other URL is screened by the SDK validator.

    The callable never raises: the request handler does not catch a raising
    validator, so an error would become a 500 instead of a refused config.
    """

    async def validate(url: str) -> bool:
        try:
            parsed = urlparse(url)
            _ = parsed.port  # ValueError on a malformed port
            host = (parsed.hostname or "").lower()
        except Exception:  # fail closed; never raise into _reject_unsafe_push_url
            return False
        if parsed.scheme in ("http", "https") and host in allow_targets:
            return True
        try:
            return await validate_push_notification_url(url)
        except Exception:  # a non-OSError (e.g. IDNA/UnicodeError) must not become a 500
            return False

    return validate


async def fetch_url_file(
    url: str,
    *,
    allowed: Callable[[str], Awaitable[bool]],
    max_bytes: int,
    client: httpx.AsyncClient | None = None,
) -> bytes:
    """Fetch a ``url`` file part behind the outbound policy and the size cap.

    The url is validated before a connection is opened, redirects are
    refused and the body is bounded while streaming - a lying
    ``Content-Length`` cannot exceed the cap. Every failure becomes an
    ``InvalidParamsError``; no raw ``httpx`` error escapes.
    """
    if not await allowed(url):
        raise InvalidParamsError("the url is not allowed by the file-intake policy")
    owns_client = client is None
    if owns_client:
        client = httpx.AsyncClient(timeout=httpx.Timeout(connect=5.0, read=30.0, write=5.0, pool=5.0))
    assert client is not None
    try:
        async with client.stream("GET", url, follow_redirects=False) as response:
            if 300 <= response.status_code < 400:
                raise InvalidParamsError("redirects are not followed for url file parts")
            response.raise_for_status()
            declared = response.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > max_bytes:
                raise InvalidParamsError(f"the fetched file exceeds {max_bytes} bytes")
            buf = bytearray()
            async for chunk in response.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise InvalidParamsError(f"the fetched file exceeds {max_bytes} bytes")
            return bytes(buf)
    except httpx.HTTPError as exc:
        raise InvalidParamsError(f"cannot fetch url: {exc}") from exc
    finally:
        if owns_client:
            await client.aclose()
