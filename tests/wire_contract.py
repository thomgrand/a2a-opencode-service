"""The static wire facts of the OpenCode V2 API.

One code source for the facts the mock OC pins and the live drift-guard
asserts: an OpenCode upgrade edits this module (and api-reference section 1)
instead of two test files. Constants only - no IO, no runtime calls.
"""

import re

#: The event types the sidecar subscribes to (api-reference section 1).
EVENT_TYPES: tuple[str, ...] = (
    "session.inbox.delivered",
    "session.inbox.cancelled",
    "session.execution.started",
    "session.execution.succeeded",
    "session.execution.failed",
    "session.execution.interrupted",
    "session.text.started",
    "session.text.delta",
    "session.text.ended",
    "session.reasoning.started",
    "session.reasoning.delta",
    "session.reasoning.ended",
    "session.tool.input.started",
    "session.tool.called",
    "session.tool.progress",
    "session.tool.success",
    "session.tool.failed",
    "session.status",
    "permission.asked",
    "permission.replied",
    "agent.updated",
    "config.updated",
)

#: The event names a turn cannot be tracked without.
REQUIRED_EVENT_NAMES: frozenset[str] = frozenset({"session.inbox.delivered"})

#: The routes whose success payload is bare - not wrapped in ``{"data": ...}``.
BARE_ROUTES: frozenset[str] = frozenset({"info", "config", "interrupt"})

#: The routes whose success payload is wrapped in ``{"data": ...}``.
ENVELOPED_ROUTES: frozenset[str] = frozenset(
    {
        "agent",
        "session",
        "session_item",
        "prompt",
        "message",
        "permission",
    }
)

#: The required fields of ``ServerInfo``.
INFO_REQUIRED: frozenset[str] = frozenset({"version", "pid", "urls", "paths"})

#: The required fields of ``Agent.Info``.
AGENT_REQUIRED: frozenset[str] = frozenset({"id", "name", "request", "mode", "hidden", "permissions"})

#: The required fields of ``Session.Info``.
SESSION_REQUIRED: frozenset[str] = frozenset({"id", "projectID", "cost", "tokens", "time", "location"})

#: The required fields of ``Session.Inbox.User``.
INBOX_REQUIRED: frozenset[str] = frozenset({"id", "sessionID", "time", "type", "payload", "delivery"})

#: The key of the error tag in an error body.
ERROR_TAG_KEY: str = "_tag"

#: The key of the error message in an error body.
ERROR_MESSAGE_KEY: str = "message"

#: The keys of a V2Event envelope - ``created``, ``location`` and ``durable`` are optional.
SSE_ENVELOPE_KEYS: frozenset[str] = frozenset({"id", "created", "type", "data"})

#: The optional keys of a V2Event envelope (``metadata`` is an additive 2.4.2 key).
SSE_OPTIONAL_KEYS: frozenset[str] = frozenset({"created", "location", "durable", "metadata"})

#: The keys every V2Event envelope carries (``server.connected`` has no ``created``).
SSE_REQUIRED_KEYS: frozenset[str] = frozenset({"id", "type", "data"})

#: Additive event names observed on the unfiltered stream - new, not replacing.
SSE_ADDITIVE_EVENTS: frozenset[str] = frozenset(
    {
        # OpenCode v2.0.4 / PR #48901 split catalog.updated into these empty, ephemeral events.
        "model.updated",
        "provider.updated",
        "session.inbox.enqueued",
        "session.instructions.updated",
        "session.usage.updated",
        "session.renamed",
        "session.step.started",
        "session.step.first-token",
        "session.step.streamed",
        "session.step.ended",
        # OpenCode 2.4.3 tells the client that the MCP servers changed state.
        # These are the only two MCP events the server publishes - they arrive
        # when the MCP servers of the machine connect, so they reach the
        # unfiltered stream whenever that happens to fall into the turn.
        "mcp.resources.changed",
        "mcp.status.changed",
    }
)

#: The shape of an OpenCode version string: a major.minor.patch triple.
OC_VERSION_RE: re.Pattern[str] = re.compile(r"^\d+\.\d+\.\d+")

#: The unit of ``Session.Info.time`` - epoch milliseconds.
SESSION_TIME_UNIT_MS: int = 1000
