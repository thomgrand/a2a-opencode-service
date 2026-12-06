"""The shape of the agent card.

The card is the client's map of the sidecar: it names the bindings the
sidecar serves and the capabilities it offers.
"""

from a2a_opencode.cards import build_card

AGENT = {"id": "build", "name": "Build", "description": "The build agent", "mode": "all"}


def _card(*, push_enabled: bool):
    """The card of the build agent."""
    return build_card(
        AGENT,
        public_url="http://testserver",
        agent_path="/a2a/build",
        auth_enabled=False,
        v03_compat=False,
        server_version="0.0.0",
        push_enabled=push_enabled,
    )


def test_the_card_carries_both_bindings() -> None:
    """The JSON-RPC and the HTTP+JSON interface are advertised."""
    card = _card(push_enabled=False)
    interfaces = [(item.protocol_binding, item.protocol_version) for item in card.supported_interfaces]
    assert ("JSONRPC", "1.0") in interfaces
    assert ("HTTP+JSON", "1.0") in interfaces
    rest = [item for item in card.supported_interfaces if item.protocol_binding == "HTTP+JSON"]
    assert len(rest) == 1
    assert rest[0].url
    assert card.capabilities.streaming is True


def test_the_push_capability_follows_the_configuration() -> None:
    """Only the push capability depends on the configuration."""
    assert _card(push_enabled=False).capabilities.push_notifications is False
    assert _card(push_enabled=True).capabilities.push_notifications is True
