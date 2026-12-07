"""A scriptable OpenCode V2 server fixture.

Implements the routes the sidecar uses of the wire table of api-reference
section 1 row for row; the static facts live in [tests/wire_contract.py](../wire_contract.py).
The scenario installed through ``PUT /__scenario`` decides which events a
prompt replays, so the integration tests can drive every journey
deterministically.
"""

import asyncio
import base64
import json
import time
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse
from urllib.request import url2pathname

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict

from tests.wire_contract import (
    BARE_ROUTES,
    ENVELOPED_ROUTES,
    ERROR_MESSAGE_KEY,
    ERROR_TAG_KEY,
    SESSION_TIME_UNIT_MS,
    SSE_REQUIRED_KEYS,
)

#: The Basic-auth username every OpenCode request uses.
OPENCODE_USER = "opencode"

#: How often the mock keeps an idle event stream alive.
HEARTBEAT_SECONDS = 5.0


class Step(BaseModel):
    """One step of a scripted turn."""

    model_config = ConfigDict(extra="forbid")

    events: list[dict[str, Any]] = []
    wait: Literal["permission"] | None = None


class Turn(BaseModel):
    """What the mock replays when a prompt arrives."""

    model_config = ConfigDict(extra="forbid")

    steps: list[Step] = []
    interrupt: bool = False
    prompt_error: dict[str, Any] | None = None


class Scenario(BaseModel):
    """The whole script of one mock server."""

    model_config = ConfigDict(extra="forbid")

    version: str = "2.3.0"
    password: str = "test-password"
    agents: list[dict[str, Any]] = []
    default_agent: str | None = None
    #: How many ``/api/agent`` calls answer the warm-up list before the real one.
    empty_agent_calls: int = 0
    #: The agents served during the warm-up window - empty by default, the
    #: built-ins while OpenCode is still merging the configuration.
    warmup_agents: list[dict[str, Any]] = []
    #: The agents served once the empty warm-up answers are used up.
    agents_after_calls: list[dict[str, Any]] = []
    #: The agent ids the config document declares.
    config_agents: list[str] = []
    #: The agent ids the config document declares as disabled - OpenCode
    #: removes them from its agent list.
    disabled_agents: list[str] = []
    models: list[dict[str, Any]] = []
    default_model: dict[str, Any] | None = None
    turns: list[Turn] = []
    session_idle: float | None = None
    #: Whether an idle event stream keeps sending comment heartbeats.
    heartbeats: bool = True
    #: The error the interrupt route answers with, when set.
    interrupt_error: dict[str, Any] | None = None
    #: The ``outcome`` a session-idle history item reports.
    message_outcome: Literal["succeeded", "failed", "interrupted"] = "succeeded"
    #: Whether an idle event appends a ``Session.Message.Idle`` history item.
    idle_message: bool = True


DEFAULT_AGENT = {
    "id": "build",
    "name": "Build",
    "description": "The build agent",
    "mode": "all",
    "hidden": False,
    "request": "What do you want to build?",
    "permissions": {},
}


def text_turn(text: str = "Hello from OpenCode", *, assistant_message_id: str = "am_1") -> Turn:
    """A turn that answers with one text message and goes idle."""
    return Turn(
        steps=[
            Step(
                events=[
                    {
                        "type": "session.text.started",
                        "data": {"assistantMessageID": assistant_message_id, "ordinal": 0},
                    },
                    {
                        "type": "session.text.delta",
                        "data": {
                            "assistantMessageID": assistant_message_id,
                            "ordinal": 0,
                            "delta": text,
                        },
                    },
                    {
                        "type": "session.text.ended",
                        "data": {
                            "assistantMessageID": assistant_message_id,
                            "ordinal": 0,
                            "text": text,
                        },
                    },
                    {"type": "session.execution.succeeded", "data": {}},
                ]
            )
        ]
    )


def permission_turn(
    question: str = "Run ls?",
    *,
    request_id: str = "perm_1",
    fail_after: bool = False,
) -> Turn:
    """A turn that asks for permission and only continues after the reply."""
    after: dict[str, Any] = (
        {"type": "session.execution.failed", "data": {"error": {"message": "tool denied"}}}
        if fail_after
        else {"type": "session.execution.succeeded", "data": {}}
    )
    return Turn(
        steps=[
            Step(
                events=[
                    {
                        "type": "permission.asked",
                        "data": {
                            "id": request_id,
                            "action": "shell",
                            "resources": ["ls"],
                            "message": question,
                        },
                    }
                ]
            ),
            Step(wait="permission"),
            Step(events=[after]),
        ]
    )


def hold_turn() -> Turn:
    """A turn that never reaches a terminal event."""
    return Turn(steps=[Step(events=[])])


def multi_leg_turn(
    answer: str = "the final answer",
    *,
    narration: str = "I will check the file.",
    reasoning: str = "the user wants a file check",
    tool_name: str = "read",
    tool_input: dict[str, Any] | None = None,
    tool_output: list[dict[str, Any]] | None = None,
) -> Turn:
    """A turn with narration, a reasoning block, a tool call and a final answer."""
    call_id = "call_1"
    input_value = tool_input if tool_input is not None else {"path": "README.md"}
    output_value = tool_output if tool_output is not None else [{"type": "text", "text": "file contents"}]
    return Turn(
        steps=[
            Step(
                events=[
                    {
                        "type": "session.text.started",
                        "data": {"assistantMessageID": "am_1", "ordinal": 0},
                    },
                    {
                        "type": "session.text.delta",
                        "data": {"assistantMessageID": "am_1", "ordinal": 0, "delta": narration},
                    },
                    {
                        "type": "session.text.ended",
                        "data": {"assistantMessageID": "am_1", "ordinal": 0, "text": narration},
                    },
                    {
                        "type": "session.reasoning.started",
                        "data": {"assistantMessageID": "am_2", "ordinal": 0},
                    },
                    {
                        "type": "session.reasoning.delta",
                        "data": {"assistantMessageID": "am_2", "ordinal": 0, "delta": reasoning},
                    },
                    {
                        "type": "session.reasoning.ended",
                        "data": {"assistantMessageID": "am_2", "ordinal": 0, "text": reasoning},
                    },
                    {
                        "type": "session.tool.input.started",
                        "data": {"assistantMessageID": "am_2", "ordinal": 0, "id": call_id, "name": tool_name},
                    },
                    {
                        "type": "session.tool.called",
                        "data": {
                            "assistantMessageID": "am_2",
                            "ordinal": 0,
                            "id": call_id,
                            "input": input_value,
                            "executed": True,
                        },
                    },
                    {
                        "type": "session.tool.progress",
                        "data": {"assistantMessageID": "am_2", "ordinal": 0, "id": call_id, "metadata": {}},
                    },
                    {
                        "type": "session.tool.success",
                        "data": {
                            "assistantMessageID": "am_2",
                            "ordinal": 0,
                            "id": call_id,
                            "content": output_value,
                            "executed": True,
                        },
                    },
                    {
                        "type": "session.text.started",
                        "data": {"assistantMessageID": "am_3", "ordinal": 1},
                    },
                    {
                        "type": "session.text.delta",
                        "data": {"assistantMessageID": "am_3", "ordinal": 1, "delta": answer},
                    },
                    {
                        "type": "session.text.ended",
                        "data": {"assistantMessageID": "am_3", "ordinal": 1, "text": answer},
                    },
                    {"type": "session.execution.succeeded", "data": {}},
                ]
            )
        ]
    )


class MockOcState:
    """The mutable state of one mock server."""

    def __init__(self, scenario: Scenario) -> None:
        self.scenario = scenario
        self.subscribers: set[asyncio.Queue] = set()
        self.sessions: dict[str, dict[str, Any]] = {}
        #: The per-session message history, appended oldest-first.
        self.messages: dict[str, list[dict[str, Any]]] = {}
        self.prompts: list[dict[str, Any]] = []
        self.permission_replies: list[dict[str, Any]] = []
        self.interrupts: list[str] = []
        self.inbox_cancels: list[dict[str, str]] = []
        self.permission_requests: dict[str, dict[str, Any]] = {}
        self.permission_events: dict[str, asyncio.Event] = {}
        #: How many event streams were opened so far.
        self.streams_opened = 0
        #: How many ``/api/agent`` calls arrived so far.
        self.agent_calls = 0
        #: The directories the model routes were asked for.
        self.model_requests: list[str] = []
        #: The query parameters of every message-history request.
        self.message_requests: list[dict[str, str]] = []
        self._counter = 0

    # -- helpers -----------------------------------------------------------

    def next_id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}_{self._counter}"

    def turn_for(self, index: int) -> Turn:
        """The turn replayed for the n-th prompt (the last one repeats)."""
        if not self.scenario.turns:
            return Turn()
        return self.scenario.turns[min(index, len(self.scenario.turns) - 1)]

    def emit(self, envelope: dict[str, Any]) -> None:
        """Push one envelope to every open event stream."""
        for queue in list(self.subscribers):
            queue.put_nowait(envelope)

    def close_streams(self) -> None:
        """End every open event stream (a clean EOF for the client)."""
        for queue in list(self.subscribers):
            queue.put_nowait(None)


def _envelope(event_type: str, data: dict[str, Any], *, with_created: bool = True) -> dict[str, Any]:
    """One V2Event envelope - the keys come from the wire contract."""
    envelope: dict[str, Any] = dict.fromkeys(SSE_REQUIRED_KEYS)
    envelope["id"] = "evt_mock"
    envelope["type"] = event_type
    envelope["data"] = data
    if with_created:
        envelope["created"] = int(time.time() * SESSION_TIME_UNIT_MS)
    return envelope


def _success(route: str, payload: Any) -> Any:
    """The success body of a route - enveloped unless the route is bare."""
    if route in BARE_ROUTES:
        return payload
    if route in ENVELOPED_ROUTES:
        return {"data": payload}
    raise AssertionError(f"the route {route!r} has no envelope rule")


def _substitute(value: Any, session_id: str, inbox_id: str) -> Any:
    """Replace the ``$session``/``$inbox`` placeholders in a scenario event."""
    if isinstance(value, str):
        return value.replace("$session", session_id).replace("$inbox", inbox_id)
    if isinstance(value, dict):
        return {key: _substitute(item, session_id, inbox_id) for key, item in value.items()}
    if isinstance(value, list):
        return [_substitute(item, session_id, inbox_id) for item in value]
    return value


def _read_attachment(file: dict[str, Any]) -> bytes | None:
    """The bytes of a file attachment - OpenCode reads them server-side."""
    uri = str(file.get("uri", ""))
    if not uri.startswith("file://"):
        return None
    path = Path(url2pathname(urlparse(uri).path))
    try:
        return path.read_bytes()
    except OSError:
        return None


class UnauthorizedError(Exception):
    """The request carried no valid Basic credentials."""


def create_mock_app(scenario: Scenario | None = None) -> FastAPI:
    """Build the mock OpenCode application."""
    state = MockOcState(scenario or Scenario(agents=[dict(DEFAULT_AGENT)]))
    app = FastAPI(title="mock-opencode")
    app.state.oc = state

    @app.exception_handler(UnauthorizedError)
    async def unauthorized(_request: Request, _exc: UnauthorizedError) -> JSONResponse:
        """The OpenCode error shape of a refused request."""
        return JSONResponse(
            {ERROR_TAG_KEY: "UnauthorizedError", ERROR_MESSAGE_KEY: "unauthorized"},
            status_code=401,
        )

    def check_auth(request: Request) -> None:
        """HTTP Basic on every request; 401 otherwise."""
        auth = request.headers.get("authorization", "")
        scheme, _, token = auth.partition(" ")
        if scheme.lower() != "basic":
            raise UnauthorizedError()
        try:
            decoded = base64.b64decode(token).decode("utf-8")
        except ValueError, UnicodeDecodeError:
            raise UnauthorizedError() from None
        user, _, password = decoded.partition(":")
        if user != OPENCODE_USER or password != state.scenario.password:
            raise UnauthorizedError()

    @app.put("/__scenario")
    async def put_scenario(payload: dict[str, Any]) -> dict[str, Any]:
        """Install a new scenario."""
        state.scenario = Scenario.model_validate(payload)
        state.sessions.clear()
        state.prompts.clear()
        state.permission_replies.clear()
        state.interrupts.clear()
        state.inbox_cancels.clear()
        state.permission_requests.clear()
        state.messages.clear()
        state.message_requests.clear()
        state.agent_calls = 0
        return {"ok": True}

    @app.post("/__control/close-streams")
    async def close_streams() -> dict[str, Any]:
        """End every open event stream."""
        state.close_streams()
        return {"ok": True}

    @app.get("/api/info")
    async def info(request: Request) -> dict[str, Any]:
        """The bare server info."""
        check_auth(request)
        return _success(
            "info",
            {
                "version": state.scenario.version,
                "pid": 4242,
                "hostname": "mock",
                "urls": ["http://127.0.0.1:4096"],
                "paths": {"tmp": "/tmp/mock"},
            },
        )

    @app.get("/api/agent")
    async def agent_list(request: Request, location: str | None = None) -> dict[str, Any]:
        """The agent list for one directory."""
        check_auth(request)
        directory = request.query_params.get("location[directory]", "")
        state.agent_calls += 1
        agents: list[dict[str, Any]] = []
        if state.agent_calls > state.scenario.empty_agent_calls:
            # The warm-up answers are used up: serve the real list.
            agents = state.scenario.agents_after_calls or state.scenario.agents
        else:
            # The pre-merge list: empty by default, the built-ins while
            # OpenCode loads the configuration.
            agents = state.scenario.warmup_agents
        # The agent route carries the location next to the enveloped agents.
        return {"location": {"directory": directory}, **_success("agent", agents)}

    @app.get("/api/model")
    async def model_list(request: Request, location: str | None = None) -> dict[str, Any]:
        """The model list for one directory."""
        check_auth(request)
        directory = request.query_params.get("location[directory]", "")
        state.model_requests.append(directory)
        return {"location": {"directory": directory}, "data": state.scenario.models}

    @app.get("/api/model/default")
    async def model_default(request: Request, location: str | None = None) -> dict[str, Any]:
        """The default model for one directory."""
        check_auth(request)
        directory = request.query_params.get("location[directory]", "")
        state.model_requests.append(directory)
        return {"location": {"directory": directory}, "data": state.scenario.default_model}

    @app.get("/api/config")
    async def config(request: Request) -> list[dict[str, Any]]:
        """The bare config array."""
        check_auth(request)
        info_doc: dict[str, Any] = {}
        if state.scenario.default_agent:
            info_doc["default_agent"] = state.scenario.default_agent
        agents: dict[str, Any] = {name: {} for name in state.scenario.config_agents}
        for name in state.scenario.disabled_agents:
            agents[name] = {"disabled": True}
        if agents:
            info_doc["agents"] = agents
        return _success("config", [{"type": "document", "path": "/mock/opencode.json", "info": info_doc}])

    @app.post("/api/session")
    async def session_create(request: Request, body: dict[str, Any]) -> dict[str, Any]:
        """Create a session."""
        check_auth(request)
        session_id = state.next_id("ses")
        directory = (body.get("location") or {}).get("directory", "")
        now = int(time.time() * SESSION_TIME_UNIT_MS)
        session = {
            "id": session_id,
            "projectID": "prj_mock",
            "cost": 0,
            "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}},
            # OpenCode reports the session time in epoch milliseconds.
            "time": {"created": now, "updated": now},
            "location": {"directory": directory},
            "title": body.get("title"),
        }
        state.sessions[session_id] = session
        return _success("session", session)

    @app.get("/api/session/{session_id}")
    async def session_get(request: Request, session_id: str) -> Any:
        """Read one session."""
        check_auth(request)
        session = state.sessions.get(session_id)
        if session is None:
            return JSONResponse(
                {ERROR_TAG_KEY: "SessionNotFoundError", ERROR_MESSAGE_KEY: "no such session"},
                status_code=404,
            )
        if state.scenario.session_idle is not None:
            session = {**session, "time": {**session["time"], "idle": state.scenario.session_idle}}
        return _success("session_item", session)

    @app.get("/api/session/{session_id}/message")
    async def session_messages(request: Request, session_id: str, order: str = "desc", limit: int = 100) -> dict[str, Any]:
        """The message history of a session - newest-first by default."""
        check_auth(request)
        # The wire test pins the parameters the sidecar sends.
        state.message_requests.append(dict(request.query_params))
        items = list(state.messages.get(session_id, []))
        if order != "asc":
            items.reverse()
        items = items[:limit]
        return {"data": items, "cursor": {"previous": None, "next": None}}

    @app.post("/api/session/{session_id}/prompt")
    async def prompt(request: Request, session_id: str, body: dict[str, Any]) -> Any:
        """Accept a prompt and replay the scripted turn."""
        check_auth(request)
        turn = state.turn_for(len(state.prompts))
        files = body.get("files") or []
        state.prompts.append(
            {
                "session_id": session_id,
                "text": body.get("text", ""),
                "delivery": body.get("delivery"),
                "metadata": body.get("metadata"),
                "files": files,
                # OpenCode reads the bytes of a file attachment server-side.
                "file_contents": [_read_attachment(file) for file in files],
            }
        )
        if turn.prompt_error is not None:
            error = dict(turn.prompt_error)
            status = int(error.pop("status", 500))
            error.setdefault(ERROR_TAG_KEY, "InternalError")
            error.setdefault(ERROR_MESSAGE_KEY, "mock failure")
            return JSONResponse(error, status_code=status)

        inbox_id = state.next_id("msg")
        item = {
            "id": inbox_id,
            "sessionID": session_id,
            "time": {"created": int(time.time() * SESSION_TIME_UNIT_MS)},
            "type": "user",
            "payload": {"text": body.get("text", "")},
            "delivery": body.get("delivery", "queue"),
        }
        state.messages.setdefault(session_id, []).append(
            {
                "id": state.next_id("msg"),
                "type": "user",
                "time": {"created": int(time.time() * SESSION_TIME_UNIT_MS)},
                "text": str(body.get("text", "")),
            }
        )
        asyncio.create_task(_replay(state, turn, session_id, inbox_id))
        return _success("prompt", item)

    @app.post("/api/session/{session_id}/interrupt")
    async def interrupt(request: Request, session_id: str) -> Any:
        """Interrupt a running turn."""
        check_auth(request)
        state.interrupts.append(session_id)
        if state.scenario.interrupt_error is not None:
            error = dict(state.scenario.interrupt_error)
            status = int(error.pop("status", 500))
            error.setdefault(ERROR_TAG_KEY, "InternalError")
            error.setdefault(ERROR_MESSAGE_KEY, "mock failure")
            return JSONResponse(error, status_code=status)
        turn = state.turn_for(len(state.prompts) - 1)
        return _success("interrupt", {"interrupted": turn.interrupt})

    @app.delete("/api/session/{session_id}/inbox/{inbox_id}")
    async def inbox_cancel(request: Request, session_id: str, inbox_id: str) -> Response:
        """Cancel a queued prompt."""
        check_auth(request)
        state.inbox_cancels.append({"session_id": session_id, "inbox_id": inbox_id})
        return Response(status_code=204)

    @app.get("/api/session/{session_id}/permission")
    async def permission_list(request: Request, session_id: str) -> dict[str, Any]:
        """The pending permission requests of a session."""
        check_auth(request)
        request_ = state.permission_requests.get(session_id)
        return _success("permission", [request_] if request_ else [])

    @app.post("/api/session/{session_id}/permission/{request_id}/reply")
    async def permission_reply(request: Request, session_id: str, request_id: str, body: dict[str, Any]) -> Response:
        """Answer a permission request."""
        check_auth(request)
        state.permission_replies.append(
            {
                "session_id": session_id,
                "request_id": request_id,
                "decision": body.get("decision"),
                "message": body.get("message"),
            }
        )
        state.permission_requests.pop(session_id, None)
        state.permission_events.setdefault(session_id, asyncio.Event()).set()
        return Response(status_code=204)

    @app.get("/api/event")
    async def event_stream(request: Request, types: list[str] = Query(default=[])) -> StreamingResponse:
        """The SSE event stream."""
        check_auth(request)
        wanted = set(types)
        queue: asyncio.Queue = asyncio.Queue()
        state.subscribers.add(queue)
        state.streams_opened += 1

        async def generator():
            try:
                # The real server sends `server.connected` without a `created`.
                yield f"data: {json.dumps(_envelope('server.connected', {}, with_created=False))}\n\n"
                while True:
                    timeout = HEARTBEAT_SECONDS if state.scenario.heartbeats else None
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=timeout)
                    except asyncio.TimeoutError:
                        # The real server keeps the stream alive with comment
                        # lines; the sidecar's watchdog expects them.
                        yield ": heartbeat\n\n"
                        continue
                    if item is None:
                        break
                    if wanted and item["type"] not in wanted:
                        continue
                    yield f"data: {json.dumps(item)}\n\n"
            finally:
                state.subscribers.discard(queue)

        return StreamingResponse(generator(), media_type="text/event-stream")

    return app


async def _replay(state: MockOcState, turn: Turn, session_id: str, inbox_id: str) -> None:
    """Replay the scripted steps of one turn."""
    delivered = _envelope("session.inbox.delivered", {"sessionID": session_id, "inboxID": inbox_id})
    state.emit(delivered)
    for step in turn.steps:
        for event in step.events:
            data = _substitute(event.get("data") or {}, session_id, inbox_id)
            data.setdefault("sessionID", session_id)
            envelope = _envelope(str(event.get("type", "")), data)
            if envelope["type"] == "permission.asked":
                state.permission_requests[session_id] = {
                    "id": data.get("id", "perm_1"),
                    "sessionID": session_id,
                    "action": data.get("action", "shell"),
                    "resources": data.get("resources") or [],
                    "message": data.get("message"),
                }
            state.emit(envelope)
            created = int(envelope["created"])
            if envelope["type"] == "session.text.ended":
                item: dict[str, Any] = {
                    "id": state.next_id("msg"),
                    "type": "assistant",
                    "time": {"created": created},
                    "agent": "build",
                    "model": {},
                    "content": [{"type": "text", "text": str(data.get("text", ""))}],
                }
                if data.get("finish") is not None:
                    item["finish"] = data["finish"]
                if data.get("error") is not None:
                    item["error"] = data["error"]
                state.messages.setdefault(session_id, []).append(item)
            elif envelope["type"] in (
                "session.execution.succeeded",
                "session.execution.failed",
                "session.execution.interrupted",
            ):
                if state.scenario.idle_message:
                    state.messages.setdefault(session_id, []).append(
                        {
                            "id": state.next_id("msg"),
                            "type": "idle",
                            "time": {"created": created},
                            "outcome": state.scenario.message_outcome,
                        }
                    )
                # OpenCode stamps the session record even without a history item.
                if session_id in state.sessions:
                    state.sessions[session_id]["time"]["idle"] = created
        if step.wait == "permission":
            event = state.permission_events.setdefault(session_id, asyncio.Event())
            await event.wait()
