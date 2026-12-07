"""The publish/permission config coupling.

The validator is branching logic, so it is driven at the ``Config`` boundary:
a permission passthrough that the publish mode would hide is refused, every
coherent pair is accepted, and the defaults are a usable pair.
"""

import pytest
from pydantic import ValidationError

from a2a_opencode.config import Config, PublishConfig


@pytest.mark.parametrize("mode", ["redacted", "opaque"])
def test_a_hidden_permission_ask_is_refused(mode: str) -> None:
    """Passthrough only works when the status channel can carry the ask."""
    with pytest.raises(ValidationError):
        Config.model_validate({"publish": {"mode": mode}, "permissions": {"mode": "passthrough"}})


@pytest.mark.parametrize(
    ("publish_mode", "permissions_mode"),
    [
        ("opaque", "deny"),
        ("redacted", "deny"),
        ("full", "deny"),
        ("full", "passthrough"),
    ],
)
def test_a_coherent_pair_is_accepted(publish_mode: str, permissions_mode: str) -> None:
    """Deny works in every mode; passthrough is legal in full."""
    Config.model_validate({"publish": {"mode": publish_mode}, "permissions": {"mode": permissions_mode}})


def test_the_defaults_are_a_usable_pair() -> None:
    """A fresh config is valid and safe by default."""
    config = Config()
    assert config.publish.mode == "redacted"
    assert config.permissions.mode == "deny"


def test_the_heartbeat_bound() -> None:
    """Zero disables the heartbeat; a negative interval is refused."""
    assert PublishConfig(heartbeat_seconds=0).heartbeat_seconds == 0
    with pytest.raises(ValidationError):
        PublishConfig(heartbeat_seconds=-1)
