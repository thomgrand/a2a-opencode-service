"""The shape of the agent card.

The card is the client's map of the sidecar: it names the bindings the
sidecar serves and the capabilities it offers.
"""

from typing import Any

from a2a.server.request_handlers.response_helpers import agent_card_to_dict

from a2a_opencode.cards import build_card
from a2a_opencode.config import CardConfig, ProviderConfig

AGENT = {"id": "build", "name": "Build", "description": "The build agent", "mode": "all"}


def _card(*, push_enabled: bool, metadata: CardConfig | None = None) -> Any:
    """The card of the build agent."""
    return build_card(
        AGENT,
        public_url="http://testserver",
        agent_path="/a2a/build",
        auth_enabled=False,
        v03_compat=False,
        server_version="0.0.0",
        push_enabled=push_enabled,
        card_metadata=metadata,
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


def test_the_card_omits_empty_metadata() -> None:
    """The defaults leave the metadata keys out - no empty strings render."""
    rendered = agent_card_to_dict(_card(push_enabled=False))
    assert "provider" not in rendered
    assert "documentationUrl" not in rendered
    assert "iconUrl" not in rendered


def test_the_card_renders_the_configured_metadata() -> None:
    """The configured metadata renders under the A2A names; the modes stay untouched."""
    rendered = agent_card_to_dict(
        _card(
            push_enabled=False,
            metadata=CardConfig(
                provider=ProviderConfig(organization="Acme", url="https://acme.example"),
                documentation_url="https://docs.example",
                icon_url="https://icon.example",
            ),
        )
    )
    assert rendered["provider"] == {"organization": "Acme", "url": "https://acme.example"}
    assert rendered["documentationUrl"] == "https://docs.example"
    assert rendered["iconUrl"] == "https://icon.example"
    assert rendered["defaultInputModes"] == ["text/plain"]
    assert rendered["defaultOutputModes"] == ["text/plain"]


def test_explicitly_empty_metadata_is_omitted() -> None:
    """An explicit empty string maps to None, so no empty-string key renders."""
    rendered = agent_card_to_dict(_card(push_enabled=False, metadata=CardConfig(documentation_url="", icon_url="")))
    assert "documentationUrl" not in rendered
    assert "iconUrl" not in rendered
