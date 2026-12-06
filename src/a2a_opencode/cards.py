"""Agent card building.

Turns an OpenCode ``Agent.Info`` into an A2A v1.0 agent card and builds the
non-standard agent index served at ``GET /``.
"""

import logging
from typing import Any

from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)

from .config import CardConfig
from .oc.client import OcClient, OcError

logger = logging.getLogger(__name__)

#: Where the root card lives in the multi-agent layout.
ROOT_CARD_PATH = "/.well-known/agent-card.json"

#: The media type an OpenCode model capability stands for.
CAPABILITY_MEDIA_TYPES: dict[str, str] = {
    "text": "text/plain",
    "image": "image/*",
    "video": "video/*",
    "audio": "audio/*",
    "pdf": "application/pdf",
}

#: The modes of an agent whose model the server does not know.
FALLBACK_MODES: tuple[str, ...] = ("text/plain",)


def _capability_modes(values: Any) -> list[str]:
    """The media types of one capability list, in order."""
    modes: list[str] = []
    for value in values or []:
        media_type = CAPABILITY_MEDIA_TYPES.get(str(value))
        if media_type and media_type not in modes:
            modes.append(media_type)
    return modes


def model_modes(model: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """The input/output media types of an OpenCode model.

    An unknown model advertises ``text/plain`` - the one mode every agent
    supports.
    """
    if model is None:
        return list(FALLBACK_MODES), list(FALLBACK_MODES)
    capabilities = model.get("capabilities") or {}
    inputs = _capability_modes(capabilities.get("input"))
    outputs = _capability_modes(capabilities.get("output"))
    return inputs or list(FALLBACK_MODES), outputs or list(FALLBACK_MODES)


def truthful_input_modes(model_modes: list[str], *, files_enabled: bool) -> list[str]:
    """The input modes the card and the executor share.

    File parts are the only capability-derived modes; with the intake off the
    agent supports text alone. ``text/plain`` stays first so a client that
    reads only the first mode still offers text.
    """
    if not files_enabled:
        return list(FALLBACK_MODES)
    return list(dict.fromkeys([FALLBACK_MODES[0], *model_modes]))


async def resolve_modes(
    oc: OcClient,
    agents: list[dict[str, Any]],
    cwd: str,
) -> dict[str, tuple[list[str], list[str]]]:
    """The card modes of every agent, from the capabilities of its model.

    The model list is read once for all agents and the default model only
    when an agent names none. A model the server does not know falls back to
    ``text/plain``.
    """
    try:
        models = await oc.model_list(cwd)
    except OcError as exc:
        logger.warning("cannot read the OpenCode models: %s", exc)
        models = []
    by_id = {str(model.get("id", "")): model for model in models}

    default_model: dict[str, Any] | None = None
    default_loaded = False
    modes: dict[str, tuple[list[str], list[str]]] = {}
    for agent in agents:
        reference = agent.get("model")
        if isinstance(reference, dict):
            model = by_id.get(str(reference.get("id", "")))
        else:
            if not default_loaded:
                try:
                    default_model = await oc.model_default(cwd)
                except OcError as exc:
                    logger.warning("cannot read the default OpenCode model: %s", exc)
                default_loaded = True
            model = default_model
        modes[str(agent.get("id", ""))] = model_modes(model)
    return modes


def build_card(
    agent: dict[str, Any],
    *,
    public_url: str,
    agent_path: str,
    auth_enabled: bool,
    v03_compat: bool,
    server_version: str,
    push_enabled: bool = False,
    input_modes: list[str] | None = None,
    output_modes: list[str] | None = None,
    card_metadata: CardConfig | None = None,
) -> AgentCard:
    """Build the A2A agent card of one OpenCode agent.

    ``agent_path`` is the mount path of the agent without a trailing slash
    (e.g. ``/a2a/build``); the builder appends the RPC path itself. In the
    root layout the agent is mounted at the root, so ``agent_path`` is empty.

    The card carries the JSON-RPC and the HTTP+JSON binding of the 1.0
    protocol - the sidecar serves both. Only the push capability depends on
    the configuration.

    The JSON-RPC interface url keeps the trailing slash of the RPC path; the
    REST interface url has none, so a client that appends the REST path to
    it does not build a double slash.
    """
    agent_id = str(agent.get("id", ""))
    name = str(agent.get("name") or agent_id)
    description = str(agent.get("description") or name)
    mode = str(agent.get("mode") or "all")
    metadata = card_metadata or CardConfig()

    interfaces = [
        AgentInterface(
            protocol_binding="JSONRPC",
            protocol_version="1.0",
            url=f"{public_url}{agent_path}/",
        ),
        AgentInterface(
            protocol_binding="HTTP+JSON",
            protocol_version="1.0",
            # No trailing slash: a REST client that appends the path to the
            # interface url (the common join) would otherwise request
            # "<prefix>//message:send", which no route matches.
            url=f"{public_url}{agent_path}",
        ),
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
        capabilities=AgentCapabilities(
            streaming=True,
            push_notifications=push_enabled,
            extended_agent_card=False,
        ),
        default_input_modes=list(input_modes) if input_modes else list(FALLBACK_MODES),
        default_output_modes=list(output_modes) if output_modes else list(FALLBACK_MODES),
        skills=[
            AgentSkill(
                id=agent_id,
                name=name,
                description=description,
                tags=["opencode", mode],
            )
        ],
        supported_interfaces=interfaces,
        documentation_url=metadata.documentation_url or None,
        icon_url=metadata.icon_url or None,
    )
    if metadata.provider.organization or metadata.provider.url:
        card.provider.CopyFrom(AgentProvider(organization=metadata.provider.organization, url=metadata.provider.url))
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
