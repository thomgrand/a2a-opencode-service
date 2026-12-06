"""The push-URL policy of the sidecar.

The validator is the seam between the operator's allowlist and the SDK's
SSRF screening: an allowlisted host is accepted as it is, every other URL is
screened - and no URL may make the validator raise.
"""

import pytest

from a2a_opencode.server import make_push_url_validator


@pytest.mark.asyncio
async def test_an_allowlisted_loopback_literal_is_accepted() -> None:
    """The allowlist bypasses the SDK screening - a loopback host included."""
    validate = make_push_url_validator(frozenset({"127.0.0.1"}))
    assert await validate("http://127.0.0.1:9/webhook") is True


@pytest.mark.asyncio
async def test_an_allowlisted_hostname_is_accepted_without_dns() -> None:
    """An allowlisted hostname is accepted as it is - it is never resolved."""
    validate = make_push_url_validator(frozenset({"host.docker.internal"}))
    assert await validate("https://host.docker.internal:9/webhook") is True


@pytest.mark.asyncio
async def test_a_loopback_literal_without_the_allowlist_is_refused() -> None:
    """Without the allowlist the SDK screening refuses the loopback."""
    validate = make_push_url_validator(frozenset())
    assert await validate("http://127.0.0.1:9/webhook") is False


@pytest.mark.asyncio
async def test_a_public_address_without_the_allowlist_is_accepted() -> None:
    """The delegation returns the SDK's verdict - not a blanket refusal."""
    validate = make_push_url_validator(frozenset())
    assert await validate("http://8.8.8.8:9/webhook") is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        pytest.param("ftp://127.0.0.1/webhook", id="scheme"),
        pytest.param("http://127.0.0.1:notaport/webhook", id="port"),
        pytest.param("http://[::1/webhook", id="unparseable"),
    ],
)
async def test_a_malformed_url_is_refused_even_when_its_host_is_allowed(url: str) -> None:
    """A bad scheme, port or url is refused before the allowlist is read."""
    validate = make_push_url_validator(frozenset({"127.0.0.1"}))
    assert await validate(url) is False
