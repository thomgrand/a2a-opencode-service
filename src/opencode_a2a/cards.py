"""Agent card building.

Turns an OpenCode ``Agent.Info`` into an A2A v1.0 agent card and builds the
non-standard agent index served at ``GET /``.
"""

from typing import Any

from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)

#: Where the root card lives in the multi-agent layout.
ROOT_CARD_PATH = "/.well-known/agent-card.json"


def build_card(
    agent: dict[str, Any],
    *,
    public_url: str,
    agent_path: str,
    auth_enabled: bool,
    v03_compat: bool,
    server_version: str,
) -> AgentCard:
    """Build the A2A agent card of one OpenCode agent.

    ``agent_path`` is the mount path of the agent without a trailing slash
    (e.g. ``/a2a/build``); the builder appends the RPC path itself. In the
    root layout the agent is mounted at the root, so ``agent_path`` is empty.
    """
    agent_id = str(agent.get("id", ""))
    name = str(agent.get("name") or agent_id)
    description = str(agent.get("description") or name)
    mode = str(agent.get("mode") or "all")

    interfaces = [
        AgentInterface(
            protocol_binding="JSONRPC",
            protocol_version="1.0",
            url=f"{public_url}{agent_path}/",
        )
    ]
    if v03_compat:
        interfaces.append(
            AgentInterface(
                protocol_binding="JSONRPC",
                protocol_version="0.3",
                url=f"{public_url}{agent_path}/",
            )
        )

    card = AgentCard(
        name=name,
        description=description,
        version=server_version,
        capabilities=AgentCapabilities(streaming=True, push_notifications=False, extended_agent_card=False),
        default_input_modes=["text"],
        default_output_modes=["text"],
        skills=[
            AgentSkill(
                id=agent_id,
                name=name,
                description=description,
                tags=["opencode", mode],
            )
        ],
        supported_interfaces=interfaces,
    )
    if auth_enabled:
        card.security_schemes["bearerAuth"].CopyFrom(
            SecurityScheme(http_auth_security_scheme=HTTPAuthSecurityScheme(scheme="bearer"))
        )
        card.security_requirements.append(SecurityRequirement(schemes={"bearerAuth": StringList(list=[])}))
    return card


def index_payload(cards: dict[str, AgentCard], *, public_url: str, root: bool = False) -> dict[str, Any]:
    """The non-standard agent index served at ``GET /``.

    In the root layout the single agent is mounted at the root, so its URLs
    point at the root paths instead of the per-agent ones.
    """
    return {
        "agents": [
            {
                "id": agent_id,
                "name": card.name,
                "description": card.description,
                "card_url": f"{public_url}{ROOT_CARD_PATH}"
                if root
                else f"{public_url}/a2a/{agent_id}/.well-known/agent-card.json",
                "rpc_url": f"{public_url}/" if root else f"{public_url}/a2a/{agent_id}/",
            }
            for agent_id, card in sorted(cards.items())
        ]
    }
