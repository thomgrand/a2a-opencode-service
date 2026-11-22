"""The static wire facts of the OpenCode V2 API.

One code source for the facts the mock OC pins and the live drift-guard
asserts: an OpenCode upgrade edits this module (and api-reference section 1)
instead of two test files. Constants only - no IO, no runtime calls.
"""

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
    "session.tool.called",
    "session.tool.progress",
    "session.tool.success",
    "session.tool.failed",
    "session.idle",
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

#: The optional keys of a V2Event envelope.
SSE_OPTIONAL_KEYS: frozenset[str] = frozenset({"created", "location", "durable"})

#: The keys every V2Event envelope carries (``server.connected`` has no ``created``).
SSE_REQUIRED_KEYS: frozenset[str] = frozenset({"id", "type", "data"})

#: The OpenCode version prefix the sidecar is written against.
OC_VERSION_PREFIX: str = "2.3."

#: The unit of ``Session.Info.time`` - epoch milliseconds.
SESSION_TIME_UNIT_MS: int = 1000
