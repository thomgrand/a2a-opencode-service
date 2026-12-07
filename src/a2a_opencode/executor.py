"""The A2A <-> OpenCode translation core.

One executor per published OpenCode agent. It translates A2A messages into
OpenCode prompts and OpenCode events into A2A task updates.
"""

import asyncio
import fnmatch
import hashlib
import logging
import secrets
import shutil
import time
from collections.abc import Callable
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlparse

from a2a.helpers.proto_helpers import new_data_part, new_text_part
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.events.event_queue import EventQueue
from a2a.server.tasks.task_manager import TaskManager
from a2a.server.tasks.task_store import TaskStore
from a2a.server.tasks.task_updater import TaskUpdater
from a2a.types import (
    Artifact,
    ContentTypeNotSupportedError,
    InvalidParamsError,
    Message,
    Role,
    Task,
    TaskNotFoundError,
    TaskState,
    TaskStatus,
    UnsupportedOperationError,
)
from google.protobuf.json_format import MessageToDict
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from a2a.server.agent_execution.active_task_registry import ActiveTaskRegistry

from .config import Config, PublishMode
from .oc.client import SESSION_TIME_UNIT_MS, OcClient, OcError
from .oc.eventbus import OcEventBus
from .persistence import Persistence, _StoreEventQueue
from .registry import TERMINAL_STATES, TaskBinding, TaskRegistry, TaskStateValue
from .urls import fetch_url_file, make_push_url_validator

logger = logging.getLogger(__name__)

#: The directory the persisted files live in, relative to the session cwd.
FILES_DIR_NAME = ".a2a-files"

#: The OpenCode decision values of a permission reply.
OcDecision = Literal["once", "always", "reject"]

#: How a client encodes its permission decision.
_DECISION_VALUES = {
    "allow-once": "once",
    "once": "once",
    "allow-always": "always",
    "always": "always",
    "reject": "reject",
    "deny": "reject",
}

#: The text keywords a client may use instead of a decision data part.
_DECISION_KEYWORDS = {
    "allow": "once",
    "allow-once": "once",
    "once": "once",
    "always": "always",
    "allow-always": "always",
    "reject": "reject",
    "deny": "reject",
}

#: How the outcome of a turn maps to an A2A state - the same table the live
#: path applies to the session events.
_OUTCOME_STATES = {
    "succeeded": TaskState.TASK_STATE_COMPLETED,
    "failed": TaskState.TASK_STATE_FAILED,
    "interrupted": TaskState.TASK_STATE_CANCELED,
}


class Action(str, Enum):
    """What an incoming A2A message means for the OpenCode side."""

    NEW_TASK = "new_task"
    RESUME_PERMISSION = "resume_permission"
    CONTINUE_TASK = "continue_task"


class Update(BaseModel):
    """One instruction the executor applies to the A2A task."""

    model_config = ConfigDict(extra="forbid")

    op: str
    text: str = ""
    state: TaskStateValue | None = None
    #: A complete, mode-filtered DataPart - never the raw OpenCode payload.
    data: dict[str, Any] | None = None
    request_id: str = ""


OP_ACTIVATE = "activate"
OP_ANSWER = "answer"
OP_NARRATION = "narration"
OP_STATUS = "status"
OP_TERMINAL = "terminal"
OP_PERMISSION_ASKED = "permission_asked"

#: The updates that put something on the wire - they reset the heartbeat.
_EMITTING_OPS = frozenset({OP_ACTIVATE, OP_NARRATION, OP_STATUS, OP_TERMINAL, OP_PERMISSION_ASKED})

#: The key of the answer buffer. One turn has one answer: its last finished
#: assistant text block.
ANSWER_KEY = "answer"

#: Events that belong to whichever task currently owns the session.
SESSION_SCOPED = {
    "session.status",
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
    "permission.asked",
}


def _answer_artifact_id(task_id: str) -> str:
    """The stable id of the one answer artifact of a task."""
    return f"{task_id}:answer"


def _map_decision(value: Any) -> str | None:
    """Map a decision value to the OpenCode decision, or None if unknown."""
    return _DECISION_VALUES.get(str(value).strip().lower())


def check_media_types(message: Message, modes: tuple[str, ...]) -> None:
    """Refuse a file part whose media type the card never advertised.

    Only ``raw``/``url`` file parts are checked: a text or data part keeps
    its pre-existing behavior, whatever ``mediaType`` it carries. A file
    part without a media type is skipped here and refused by the intake.
    The modes are wildcards (``image/*``), so the match is an fnmatch, not
    an exact membership test.
    """
    declared = [m.split(";", 1)[0].strip().lower() for m in modes]
    for part in message.parts:
        if part.WhichOneof("content") not in ("raw", "url"):
            continue
        essence = (part.media_type or "").split(";", 1)[0].strip().lower()
        if essence and not any(fnmatch.fnmatchcase(essence, m) for m in declared):
            raise ContentTypeNotSupportedError(f"Media type {part.media_type!r} is not supported")


def _parts_and_decision(
    message: Message,
) -> tuple[str, tuple[str, str | None] | None]:
    """Split a message into its text and its decision; reject other part types.

    A raw or url part carries a file, not text: the file intake reads it
    from the message parts itself.
    """
    text_parts: list[str] = []
    decision: tuple[str, str | None] | None = None
    for part in message.parts:
        which = part.WhichOneof("content")
        if which == "text":
            text_parts.append(part.text)
            continue
        if which in ("raw", "url"):
            continue
        if which == "data":
            data = MessageToDict(part.data)
            if isinstance(data, dict) and "decision" in data:
                mapped = _map_decision(data["decision"])
                if mapped is not None:
                    note = data.get("message")
                    decision = (mapped, str(note) if note else None)
                    continue
        raise ContentTypeNotSupportedError(f"unsupported message part type: {which or 'empty'}")
    return "\n".join(text_parts), decision


def _decision_from_text(text: str) -> tuple[str, str | None] | None:
    """Recognize a decision keyword in a plain text message."""
    key = text.strip().lower()
    if key in _DECISION_KEYWORDS:
        return _DECISION_KEYWORDS[key], None
    return None


def decide_action(message: Message, current_task: Task | None, binding: TaskBinding | None) -> Action:
    """Classify an incoming message.

    ``current_task`` is the task the SDK found for this request: it is
    ``None`` for a fresh task and the stored task for a task the client
    referenced (or resumed). The SDK always stamps a task id on the
    message, so the message's task id alone cannot tell the two apart.

    Raises ``ContentTypeNotSupportedError`` for unsupported parts,
    ``TaskNotFoundError`` for a referenced task the sidecar does not know
    and ``UnsupportedOperationError`` for a task that already reached a
    terminal state.
    """
    text, decision = _parts_and_decision(message)
    if decision is None:
        decision = _decision_from_text(text)

    if binding is None:
        if current_task is not None:
            raise TaskNotFoundError(f"Task {current_task.id} not found")
        return Action.NEW_TASK
    if binding.state in TERMINAL_STATES:
        raise UnsupportedOperationError(f"Task {binding.task_id} is in a terminal state")
    if current_task is not None and current_task.status.state in TERMINAL_STATES:
        raise UnsupportedOperationError(f"Task {current_task.id} is in a terminal state")
    if decision is not None and binding.pending_permission:
        return Action.RESUME_PERMISSION
    return Action.CONTINUE_TASK


def parse_permission_decision(message: Message) -> tuple[OcDecision, str | None]:
    """Read the client's permission decision.

    A data part with a ``decision`` field wins; a plain keyword is the
    fallback; anything else is a rejection.
    """
    text, decision = _parts_and_decision(message)
    if decision is not None:
        return decision  # type: ignore[return-value]
    from_text = _decision_from_text(text)
    if from_text is not None:
        return from_text  # type: ignore[return-value]
    return "reject", "unrecognized decision"


def _final_text(accumulated: dict[str, str]) -> str:
    """The full text of the last finished assistant message."""
    if not accumulated:
        return ""
    return next(reversed(accumulated.values()))


def oc_event_to_update(
    event: dict[str, Any],
    binding: TaskBinding,
    accumulated: dict[str, str],
    tool_names: dict[str, str],
    mode: PublishMode,
) -> list[Update]:
    """Map one OpenCode event to the task updates it implies.

    The progress DataParts are already filtered for ``mode``: the executor
    never decides disclosure again.
    """
    event_type = str(event.get("type", ""))
    data = event.get("data") or {}

    if event_type == "session.inbox.delivered":
        if data.get("inboxID") != binding.inbox_id:
            return []
        return [Update(op=OP_ACTIVATE)]
    if event_type == "session.text.ended":
        # The last finished block is the answer; every earlier one is
        # narration, flushed when the next block ends.
        previous = _final_text(accumulated)
        narration = [Update(op=OP_NARRATION, text=previous)] if mode != "opaque" and previous else []
        return narration + [Update(op=OP_ANSWER, text=str(data.get("text", "")))]
    if event_type in ("session.reasoning.started", "session.reasoning.ended"):
        if mode == "opaque":
            return []
        phase = "started" if event_type.endswith(".started") else "ended"
        part: dict[str, Any] = {"type": "reasoning", "phase": phase}
        if phase == "ended" and mode == "full":
            part["text"] = str(data.get("text", ""))
        return [Update(op=OP_STATUS, data=part)]
    if event_type == "session.tool.input.started":
        # The only event that carries the tool name - correlate it by call id.
        tool_names[str(data.get("id", ""))] = str(data.get("name", ""))
        return []
    if event_type == "session.tool.called":
        if mode == "opaque":
            return []
        part = {
            "type": "tool",
            "name": tool_names.get(str(data.get("id", "")), ""),
            "phase": "started",
        }
        if mode == "full":
            part["input"] = data.get("input", {})
        return [Update(op=OP_STATUS, data=part)]
    if event_type in ("session.tool.success", "session.tool.failed"):
        if mode == "opaque":
            return []
        part = {
            "type": "tool",
            "name": tool_names.get(str(data.get("id", "")), ""),
            "phase": "ended",
        }
        if mode == "full":
            part["output"] = data.get("content") or data.get("error") or {}
        return [Update(op=OP_STATUS, data=part)]
    if event_type == "session.execution.succeeded":
        return [
            Update(
                op=OP_TERMINAL,
                state=TaskState.TASK_STATE_COMPLETED,
                text=_final_text(accumulated),
            )
        ]
    if event_type == "session.execution.failed":
        error = data.get("error")
        message = str(error.get("message")) if isinstance(error, dict) else str(error or "")
        return [
            Update(
                op=OP_TERMINAL,
                state=TaskState.TASK_STATE_FAILED,
                text=message or "session execution failed",
            )
        ]
    if event_type == "session.execution.interrupted":
        return [
            Update(
                op=OP_TERMINAL,
                state=TaskState.TASK_STATE_CANCELED,
                text="session execution interrupted",
            )
        ]
    if event_type == "permission.asked":
        question = data.get("message")
        if not question:
            resources = data.get("resources") or []
            question = f"{data.get('action', 'permission')} {resources}".strip()
        return [
            Update(
                op=OP_PERMISSION_ASKED,
                request_id=str(data.get("id", "")),
                text=str(question),
            )
        ]
    return []


class OcAgentExecutor(AgentExecutor):
    """Exposes one OpenCode agent as an A2A agent."""

    def __init__(
        self,
        agent_id: str,
        oc: OcClient,
        bus: OcEventBus,
        registry: TaskRegistry,
        cfg: Config,
        *,
        input_modes: tuple[str, ...] = ("text/plain",),
        tck_sut: bool = False,
        tck_hold_seconds: float = 4.0,
        store: TaskStore | None = None,
        persistence: Persistence | None = None,
        heartbeat_clock: Callable[[], float] | None = None,
    ) -> None:
        self.agent_id = agent_id
        self.oc = oc
        self.bus = bus
        self.registry = registry
        self.cfg = cfg
        #: The monotonic clock of the heartbeat - injectable for tests.
        self._clock = heartbeat_clock or time.monotonic
        #: The truthful input modes the card advertises - the same list.
        self._input_modes = input_modes
        #: The outbound-URL policy of the ``url`` file parts.
        self._url_validator = make_push_url_validator(frozenset(t.lower() for t in cfg.files.allow_targets))
        #: The durable task store - set only when persistence is on.
        self.store = store
        self._persistence = persistence
        #: The SDK's per-agent active-task registry - injected by the server
        #: after the request handler exists. Recovered bindings get a parked
        #: entry there so their cancels route through this executor.
        self._active_tasks: ActiveTaskRegistry | None = None
        #: The background consumers of resumed turns.
        self._resume_tasks: set[asyncio.Task[None]] = set()
        #: The scripted TCK scenarios - only there in a conformance run. The
        #: module is imported inside the branch: a production process never
        #: loads the conformance code.
        self._tck: TckSut | None = None
        if tck_sut:
            from .tck_sut import TckSut

            self._tck = TckSut(tck_hold_seconds)

    # -- A2A entry points --------------------------------------------------

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Run one A2A turn."""
        message = context.message
        if message is None:
            raise ContentTypeNotSupportedError("message without content")
        check_media_types(message, self._input_modes)
        task_id = str(context.task_id or "")
        context_id = str(context.context_id or "")

        updater = TaskUpdater(event_queue=event_queue, task_id=task_id, context_id=context_id)

        # The caller the task belongs to: the scope the SDK's task store and
        # the context binding are keyed by.
        owner = context.call_context.user.user_name

        # The scripted scenarios bypass OpenCode entirely: they answer with
        # canned updates and never touch the registry. A follow-up on an open
        # scripted task belongs to the scenario too - its message id is its own.
        if self._tck is not None and (self._tck.handles(message) or self._tck.owns(context.current_task)):
            # The content types are checked like on the normal path: a
            # scripted turn refuses what a real turn refuses.
            _parts_and_decision(message)
            await self._tck.run(message, context, updater)
            return

        # The SDK stamps a task id on every message, so only the task the
        # store knows tells a new task from a referenced one.
        current_task = context.current_task
        binding = self.registry.find(task_id, owner) if current_task is not None else None
        action = decide_action(message, current_task, binding)

        if action is Action.NEW_TASK:
            await self._start_new_task(context, updater, task_id, context_id, owner)
            return
        if action is Action.RESUME_PERMISSION:
            assert binding is not None
            await self._resume_permission(message, updater, binding)
            return
        assert binding is not None
        await self._continue_task(message, updater, binding)

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        """Cancel a running or queued turn."""
        task_id = str(context.task_id or "")
        owner = context.call_context.user.user_name
        updater = TaskUpdater(
            event_queue=event_queue,
            task_id=task_id,
            context_id=str(context.context_id or ""),
        )
        # A scripted task is not in the registry - the TCK cancels it anyway.
        if self._tck is not None and await self._tck.cancel(task_id, updater):
            return
        try:
            binding = self.registry.get(task_id, owner)
        except KeyError:
            raise TaskNotFoundError(f"Task {task_id} not found") from None

        interrupted = await self.oc.interrupt(binding.session_id)
        if not interrupted and binding.inbox_id:
            await self.oc.inbox_cancel(binding.session_id, binding.inbox_id)
        await updater.cancel()
        await self.registry.set_state(task_id, TaskState.TASK_STATE_CANCELED)
        self._cleanup_files(task_id)
        await self._prune()

    # -- turn implementations ----------------------------------------------

    async def _start_new_task(
        self,
        context: RequestContext,
        updater: TaskUpdater,
        task_id: str,
        context_id: str,
        owner: str,
    ) -> None:
        """Publish a new task and send its first prompt."""
        message = context.message
        files = await self._persist_files(message, task_id)
        status = TaskStatus(state=TaskState.TASK_STATE_SUBMITTED)
        status.timestamp.FromDatetime(datetime.now(timezone.utc))
        await updater.event_queue.enqueue_event(
            Task(
                id=task_id,
                context_id=context_id,
                status=status,
                history=[message] if message is not None else [],
            )
        )
        await updater.submit()

        try:
            # A context id of another caller resolves to nothing here - a
            # fresh session is created silently. An error would tell the
            # caller that the context id exists under another key.
            session_id = self.registry.context_session(owner, context_id)
            if session_id is None:
                session = await self.oc.session_create(directory=self.cfg.sessions.cwd, agent=self.agent_id)
                session_id = str(session["id"])
                self.registry.bind_context(owner, context_id, session_id)
            binding = await self.registry.create(task_id, session_id, self.agent_id, context_id, owner)
            queue = self.bus.subscribe(session_id)
            try:
                item = await self.oc.prompt(
                    session_id,
                    context.get_user_input(),
                    delivery="queue",
                    metadata={"a2a_task_id": task_id},
                    files=files or None,
                )
                await self.registry.set_inbox(task_id, str(item["id"]))
                await self._consume(binding, queue, updater)
            finally:
                self.bus.unsubscribe(session_id, queue)
        except OcError as exc:
            logger.warning("OpenCode call failed: %s", exc)
            await _fail_turn(updater, str(exc))
        finally:
            self._cleanup_files(task_id)

    async def _resume_permission(
        self,
        message: Message,
        updater: TaskUpdater,
        binding: TaskBinding,
    ) -> None:
        """Answer a pending permission request and continue the turn."""
        decision, note = parse_permission_decision(message)
        await self.registry.set_state(binding.task_id, TaskState.TASK_STATE_WORKING)
        await updater.start_work()
        # The reply can end the turn on its own: the queue must be in place
        # before it, or the terminal event falls into the gap between the
        # reply and the subscribe.
        queue = self.bus.subscribe(binding.session_id)
        try:
            try:
                await self.oc.permission_reply(
                    binding.session_id,
                    str(binding.pending_permission),
                    decision,
                    note,
                )
            except OcError as exc:
                logger.warning("OpenCode permission reply failed: %s", exc)
                await _fail_turn(updater, str(exc))
                return
            await self.registry.clear_permission(binding.task_id)
            await self._consume(binding, queue, updater)
        finally:
            self.bus.unsubscribe(binding.session_id, queue)
            self._cleanup_files(binding.task_id)

    async def _continue_task(self, message: Message, updater: TaskUpdater, binding: TaskBinding) -> None:
        """Send another prompt to a known, non-terminal task."""
        files = await self._persist_files(message, binding.task_id)
        queue = self.bus.subscribe(binding.session_id)
        try:
            item = await self.oc.prompt(
                binding.session_id,
                _message_text(message),
                delivery="queue",
                metadata={"a2a_task_id": binding.task_id},
                files=files or None,
            )
            await self.registry.set_inbox(binding.task_id, str(item["id"]))
            await self._consume(binding, queue, updater)
        except OcError as exc:
            logger.warning("OpenCode call failed: %s", exc)
            await _fail_turn(updater, str(exc))
        finally:
            self.bus.unsubscribe(binding.session_id, queue)
            self._cleanup_files(binding.task_id)

    # -- file intake --------------------------------------------------------

    def _task_dir(self, task_id: str) -> Path:
        """The directory the files of one task live in.

        The client-controlled task id never becomes a path segment: the
        directory is named after its hash.
        """
        digest = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]
        return files_base_dir(self.cfg) / digest

    async def _persist_files(self, message: Message | None, task_id: str) -> list[dict[str, Any]]:
        """Persist the file parts of a message and describe them for OpenCode.

        A ``raw`` part carries the bytes, a ``url`` part is fetched behind
        the outbound policy and the size cap. The file name is random - only
        the label of the attachment carries the name the client sent.
        """
        attachments: list[dict[str, Any]] = []
        for part in message.parts if message is not None else []:
            which = part.WhichOneof("content")
            if which not in ("raw", "url"):
                continue
            if not self.cfg.files.enabled:
                raise ContentTypeNotSupportedError("file parts are disabled")
            if not part.media_type:
                raise ContentTypeNotSupportedError(f"a {which} part needs a mediaType")
            if which == "raw":
                data = part.raw
                name = Path(part.filename).name or "attachment"
                if len(data) > self.cfg.files.max_bytes:
                    raise InvalidParamsError(f"the file exceeds {self.cfg.files.max_bytes} bytes")
            else:
                if not self.cfg.files.url:
                    raise ContentTypeNotSupportedError("url file parts are disabled")
                data = await fetch_url_file(
                    part.url,
                    allowed=self._url_validator,
                    max_bytes=self.cfg.files.max_bytes,
                )
                name = Path(part.filename or urlparse(part.url).path).name or "attachment"
            directory = self._task_dir(task_id)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / secrets.token_hex(16)
            path.write_bytes(data)
            attachments.append({"uri": path.as_uri(), "name": name})
        return attachments

    def _cleanup_files(self, task_id: str) -> None:
        """Remove the persisted files of one task."""
        shutil.rmtree(self._task_dir(task_id), ignore_errors=True)

    # -- event consumption -------------------------------------------------

    def _resolve_target(self, event_type: str, data: dict[str, Any], session_id: str) -> TaskBinding | None:
        """The task an event belongs to."""
        if event_type == "session.inbox.delivered":
            return self.registry.binding_for_inbox(session_id, str(data.get("inboxID", "")))
        if event_type in SESSION_SCOPED:
            return self.registry.active_for(session_id)
        return None

    async def _consume(
        self,
        binding: TaskBinding,
        queue: asyncio.Queue,
        updater: TaskUpdater,
    ) -> None:
        """Consume session events until the turn ends.

        A turn that runs longer than ``server.blocking_timeout_seconds`` is
        interrupted and fails - a blocking request never hangs forever. A
        timeout of 0 disables the deadline.
        """
        timeout = self.cfg.server.blocking_timeout_seconds
        finished = False
        try:
            async with asyncio.timeout(timeout if timeout > 0 else None):
                finished = await self._consume_events(binding, queue, updater)
        except TimeoutError:
            logger.warning("the turn of task %s timed out", binding.task_id)
            try:
                await self.oc.interrupt(binding.session_id)
            except OcError as exc:
                logger.warning("cannot interrupt the OpenCode session: %s", exc)
            await _fail_turn(updater, "the turn timed out")
            await self.registry.set_state(binding.task_id, TaskState.TASK_STATE_FAILED)
            self.registry.clear_active(binding.task_id)
            await self._prune()
            return
        if not finished:
            # The queue closed under the turn: the event stream is gone.
            logger.warning("the OpenCode event stream of task %s went away", binding.task_id)
            await _fail_turn(updater, "the OpenCode event stream went away")
            await self.registry.set_state(binding.task_id, TaskState.TASK_STATE_FAILED)
            self.registry.clear_active(binding.task_id)
            await self._prune()

    async def _prune(self) -> None:
        """Run the retention after a terminal transition."""
        if self._persistence is not None:
            await self._persistence.prune()

    async def _consume_events(
        self,
        binding: TaskBinding,
        queue: asyncio.Queue,
        updater: TaskUpdater,
    ) -> bool:
        """Consume session events until the turn ends.

        Returns True when the turn reached a terminal update and False when
        the queue closed under it - the ``None`` sentinel means the event
        stream is gone.

        While the task is WORKING, wire silence longer than
        ``publish.heartbeat_seconds`` emits a state-only WORKING status, so a
        client sees liveness without the status growing ``task.history``.
        """
        accumulated: dict[str, str] = {}
        tool_names: dict[str, str] = {}
        heartbeat = self.cfg.publish.heartbeat_seconds
        last_output = self._clock()
        while True:
            timed_out = False
            event: Any = None
            if heartbeat == 0:
                event = await queue.get()
            else:
                timeout = max(0.0, heartbeat - (self._clock() - last_output))
                if timeout > 0:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=timeout)
                    except TimeoutError:
                        timed_out = True
                else:
                    # A jumped clock must not swallow a queued event: take it
                    # without waiting, and only a real silence is a heartbeat.
                    try:
                        event = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        timed_out = True
            if timed_out:
                if binding.state == TaskState.TASK_STATE_WORKING:
                    await updater.start_work(message=None)
                last_output = self._clock()
                continue
            if event is None:
                return False
            event_type = str(event.get("type", ""))
            data = event.get("data") or {}
            target = self._resolve_target(event_type, data, binding.session_id)
            if target is None or target.task_id != binding.task_id:
                continue
            applied: list[Update] = []
            for update in oc_event_to_update(event, binding, accumulated, tool_names, self.cfg.publish.mode):
                applied.append(update)
                if await self._apply(update, binding, updater, accumulated):
                    return True
            if any(update.op in _EMITTING_OPS for update in applied):
                last_output = self._clock()

    async def _apply(
        self,
        update: Update,
        binding: TaskBinding,
        updater: TaskUpdater,
        accumulated: dict[str, str],
    ) -> bool:
        """Apply one update; returns True when the turn is over."""
        task_id = binding.task_id
        if update.op == OP_ACTIVATE:
            self.registry.activate(task_id)
            await self.registry.set_delivered(task_id, time.time())
            if binding.state != TaskState.TASK_STATE_WORKING:
                await self.registry.set_state(task_id, TaskState.TASK_STATE_WORKING)
                await updater.start_work()
            return False

        if update.op == OP_ANSWER:
            accumulated[ANSWER_KEY] = update.text
            return False

        if update.op == OP_NARRATION:
            message = updater.new_agent_message(parts=[new_text_part(update.text)])
            await updater.start_work(message)
            return False

        if update.op == OP_STATUS:
            message = updater.new_agent_message(parts=[new_data_part(update.data or {})])
            await updater.start_work(message)
            return False

        if update.op == OP_TERMINAL:
            state = update.state or TaskState.TASK_STATE_COMPLETED
            if state == TaskState.TASK_STATE_COMPLETED:
                # The one deliverable of the task, whole at completion in
                # every mode. A stable id with append=False is latest-wins on
                # a continued task.
                await updater.add_artifact(
                    parts=[new_text_part(update.text)],
                    artifact_id=_answer_artifact_id(task_id),
                    append=False,
                    last_chunk=True,
                )
                await updater.complete(message=None)
            else:
                if self.cfg.publish.mode == "full":
                    text = update.text
                else:
                    logger.warning("turn %s failed: %s", task_id, update.text)
                    text = "the turn failed" if state == TaskState.TASK_STATE_FAILED else "the turn was interrupted"
                message = updater.new_agent_message(parts=[new_text_part(text)])
                if state == TaskState.TASK_STATE_FAILED:
                    await updater.failed(message)
                else:
                    await updater.cancel(message)
            await self.registry.set_state(task_id, state)
            self.registry.clear_active(task_id)
            await self._prune()
            return True

        if update.op == OP_PERMISSION_ASKED:
            await self.registry.set_permission(task_id, update.request_id)
            if self.cfg.permissions.mode == "deny":
                await self.oc.permission_reply(binding.session_id, update.request_id, "reject")
                return False
            message = updater.new_agent_message(parts=[new_text_part(update.text)])
            await updater.requires_input(message)
            await self.registry.set_state(task_id, TaskState.TASK_STATE_INPUT_REQUIRED)
            return True

        return False

    # -- reconciliation ----------------------------------------------------

    async def reconcile(self) -> None:
        """Recover state that was missed while the event stream was down."""
        for binding in self.registry.all_bindings():
            if binding.state in TERMINAL_STATES:
                continue
            try:
                await self._reconcile_terminal(binding)
                await self._reconcile_permission(binding)
            except OcError as exc:
                logger.warning("Reconcile failed for task %s: %s", binding.task_id, exc)

    async def _reconcile_terminal(self, binding: TaskBinding) -> None:
        """Synthesize a missing execution terminal."""
        if binding.delivered_at is None:
            return
        session = await self.oc.session_get(binding.session_id)
        idle = (session.get("time") or {}).get("idle")
        # OpenCode reports the session time in epoch milliseconds, the
        # binding's own timestamp in epoch seconds.
        if idle is None or float(idle) <= binding.delivered_at * SESSION_TIME_UNIT_MS:
            return
        self.bus.publish_synthetic(
            binding.session_id,
            {"type": "session.execution.succeeded", "data": {"sessionID": binding.session_id}},
        )

    async def _reconcile_permission(self, binding: TaskBinding) -> None:
        """Synthesize a missing permission.asked."""
        active = self.registry.active_for(binding.session_id)
        if active is None or active.task_id != binding.task_id:
            return
        requests = await self.oc.permission_list(binding.session_id)
        for request in requests:
            if str(request.get("id", "")) == str(binding.pending_permission or ""):
                continue
            self.bus.publish_synthetic(
                binding.session_id,
                {
                    "type": "permission.asked",
                    "data": {
                        "id": request.get("id"),
                        "sessionID": binding.session_id,
                        "action": request.get("action"),
                        "resources": request.get("resources") or [],
                        "message": request.get("message"),
                    },
                },
            )
            break

    # -- boot reconciliation and the resume consumer ------------------------

    async def reconcile_startup(self) -> None:
        """Repair the recovered bindings against the state OpenCode reports.

        One observation per non-terminal binding - nothing is re-sent, nothing
        interrupted, nothing discarded. The binding becomes what its turn
        became while the sidecar was down: terminal with the recovered final
        text, permission-pending, or still running under a background consumer.
        """
        if self.store is None or self._persistence is None:
            return
        for binding in self.registry.all_bindings():
            if binding.state in TERMINAL_STATES:
                continue
            try:
                session = await self.oc.session_get(binding.session_id)
                requests = await self.oc.permission_list(binding.session_id)
            except OcError as exc:
                # Nothing is observed, so nothing is decided - the reconnect
                # reconciler retries on every (re)connect of the stream.
                logger.warning("startup observation of task %s failed: %s", binding.task_id, exc)
                continue
            idle = (session.get("time") or {}).get("idle")
            finished = (
                binding.delivered_at is not None
                and idle is not None
                and float(idle) > binding.delivered_at * SESSION_TIME_UNIT_MS
            )
            if requests:
                await self._restore_permission(binding, requests[0])
            elif finished:
                await self._synthesize_completion(binding)
            else:
                await self.resume(binding)

    async def _synthesize_completion(self, binding: TaskBinding) -> None:
        """Write the outcome of a turn that finished during the outage."""
        assert self.store is not None and self._persistence is not None
        text, outcome = await self._final_turn_text(binding.session_id)
        state = _OUTCOME_STATES.get(outcome)
        if state is None:
            # The history holds no terminal marker: a success would invent a
            # verdict. The binding stays non-terminal for the reconciler.
            logger.warning("task %s ended without a terminal marker in the history", binding.task_id)
            return
        ctx = self._persistence.owner_context(binding.owner)
        task = await self.store.get(binding.task_id, ctx)
        if task is None:
            # The task row was pruned - the binding follows it into the
            # terminal state without a task.
            logger.warning("task %s has no task row - marking the binding terminal", binding.task_id)
            await self.registry.set_state(binding.task_id, state)
            return
        task.status.state = state
        if state == TaskState.TASK_STATE_COMPLETED:
            # The answer is the one artifact - never status text.
            task.status.ClearField("message")
            answer_id = _answer_artifact_id(binding.task_id)
            for index in range(len(task.artifacts) - 1, -1, -1):
                if task.artifacts[index].artifact_id == answer_id:
                    del task.artifacts[index]
            task.artifacts.append(Artifact(artifact_id=answer_id, parts=[new_text_part(text)]))
        else:
            if state == TaskState.TASK_STATE_FAILED:
                logger.warning("task %s failed during the outage: %s", binding.task_id, text)
                generic = "the turn failed"
            else:
                logger.warning("task %s was interrupted during the outage: %s", binding.task_id, text)
                generic = "the turn was interrupted"
            task.status.message.CopyFrom(
                Message(
                    role=Role.ROLE_AGENT,
                    task_id=binding.task_id,
                    context_id=binding.context_id,
                    message_id=f"recovered-{binding.task_id}",
                    parts=[new_text_part(generic)],
                )
            )
        task.status.timestamp.FromDatetime(datetime.now(timezone.utc))
        await self.store.save(task, ctx)
        await self.registry.set_state(binding.task_id, state)

    async def _final_turn_text(self, session_id: str) -> tuple[str, str]:
        """The final assistant text of the last turn and how it ended.

        The newest-first message tail is walked down to the newest ``user``
        item: the first ``assistant`` item above it is the turn's answer, the
        newest ``idle`` item carries its outcome. ``unknown`` means the
        history holds no terminal marker - the caller must not guess one.
        """
        messages = await self.oc.session_messages(session_id, limit=100)
        outcome = "unknown"
        for message in messages:
            if message.get("type") == "idle":
                value = str(message.get("outcome", ""))
                if value in _OUTCOME_STATES:
                    outcome = value
                break
        text = ""
        for message in messages:
            if message.get("type") == "user":
                break
            if message.get("type") != "assistant":
                continue
            text = "".join(str(part.get("text", "")) for part in message.get("content") or [] if part.get("type") == "text")
            # An errored assistant message is a failure signal the idle
            # marker may not carry.
            if outcome not in ("failed", "interrupted") and (message.get("finish") == "error" or message.get("error")):
                outcome = "failed"
            break
        return text, outcome

    async def _restore_permission(self, binding: TaskBinding, request: dict[str, Any]) -> None:
        """Restore a permission request that outlived the restart."""
        assert self.store is not None and self._persistence is not None
        ctx = self._persistence.owner_context(binding.owner)
        task = await self.store.get(binding.task_id, ctx)
        if task is not None:
            task.status.state = TaskState.TASK_STATE_INPUT_REQUIRED
            task.status.message.CopyFrom(
                Message(
                    role=Role.ROLE_AGENT,
                    task_id=binding.task_id,
                    context_id=binding.context_id,
                    message_id=f"recovered-permission-{binding.task_id}",
                    parts=[new_text_part(str(request.get("message") or ""))],
                )
            )
            task.status.timestamp.FromDatetime(datetime.now(timezone.utc))
            await self.store.save(task, ctx)
        await self.registry.set_permission(binding.task_id, str(request.get("id", "")))
        await self.registry.set_state(binding.task_id, TaskState.TASK_STATE_INPUT_REQUIRED)
        # No consumer: the client's decision starts the existing resume flow.
        self.registry.activate(binding.task_id)
        await self._register_active_task(binding)

    async def _register_active_task(self, binding: TaskBinding) -> None:
        """Park an active-task entry for a recovered binding.

        The SDK's request handler routes CancelTask through its per-agent
        active-task registry. Without an entry a recovered binding looks like
        a remote replica: the handler writes CANCELED itself and never calls
        this executor, so OpenCode keeps running. A parked entry is inert -
        no request is ever enqueued into it - it only routes a later cancel
        through the executor, with the canceller's own context.
        """
        if self._active_tasks is None:
            return
        assert self._persistence is not None
        try:
            await self._active_tasks.get_or_create(
                binding.task_id,
                call_context=self._persistence.owner_context(binding.owner),
                context_id=binding.context_id,
            )
        except (TaskNotFoundError, UnsupportedOperationError) as exc:
            # The task row is gone or terminal: nothing to route a cancel
            # to, and the boot must not fail over it.
            logger.warning("cannot route cancels of task %s: %s", binding.task_id, exc)

    async def resume(self, binding: TaskBinding) -> None:
        """Watch the session of a still-running turn, with no client attached.

        The queue is registered before the bus starts its stream; the events
        of the remaining turn stream into the store through their own task
        manager, so ``tasks/get`` sees the true state without a consumer.
        """
        assert self.store is not None and self._persistence is not None
        await self._register_active_task(binding)
        queue = self.bus.subscribe(binding.session_id)
        manager = TaskManager(
            task_store=self.store,
            context=self._persistence.owner_context(binding.owner),
            task_id=binding.task_id,
            context_id=binding.context_id,
            initial_message=None,
        )
        updater = TaskUpdater(
            event_queue=_StoreEventQueue(manager),
            task_id=binding.task_id,
            context_id=binding.context_id,
        )
        self.registry.activate(binding.task_id)
        self._resume_tasks.add(asyncio.create_task(self._resume_loop(binding, queue, updater)))

    async def _resume_loop(self, binding: TaskBinding, queue: asyncio.Queue, updater: TaskUpdater) -> None:
        """Consume the remaining events of a resumed turn into the store."""
        try:
            # Not _consume: the blocking timeout guards a client that waits -
            # a background mirror may run as long as the turn runs.
            await self._consume_events(binding, queue, updater)
        except Exception:
            logger.exception("the resume consumer of task %s failed", binding.task_id)
        finally:
            self.bus.unsubscribe(binding.session_id, queue)

    async def aclose(self) -> None:
        """Stop the resume consumers of a shutting-down sidecar."""
        for task in self._resume_tasks:
            task.cancel()
        await asyncio.gather(*self._resume_tasks, return_exceptions=True)
        self._resume_tasks.clear()


def _message_text(message: Message) -> str:
    """The text of a message, joined with newlines."""
    text, _ = _parts_and_decision(message)
    return text


def files_base_dir(cfg: Config) -> Path:
    """The directory the persisted task files live in.

    A relative path is read below the directory the sidecar runs in; an
    absolute path is used as it is. The result is absolute - the file uris
    the clients get need one.
    """
    directory = Path(cfg.files.dir or FILES_DIR_NAME)
    if directory.is_absolute():
        return directory
    return Path.cwd() / directory


def sweep_orphaned_files(cfg: Config, live_task_ids: set[str]) -> int:
    """Remove the task directories no live binding owns; return the count.

    A directory is named after the hash of its task id. With persistence on,
    the bindings recovered from the database still own theirs - a non-terminal
    binding may hold the files of an open turn. Everything else - and with
    persistence off, everything - is what a crashed run left behind. A
    directory that cannot be removed is left alone: it must not block the
    startup.
    """
    base = files_base_dir(cfg)
    if not base.is_dir():
        return 0
    live = {hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16] for task_id in live_task_ids}
    removed = 0
    for child in base.iterdir():
        if child.name in live:
            continue
        shutil.rmtree(child, ignore_errors=True)
        if not child.exists():
            removed += 1
    return removed


async def _fail_turn(updater: TaskUpdater, text: str) -> None:
    """End the turn with a FAILED status carrying ``text``."""
    await updater.failed(updater.new_agent_message(parts=[new_text_part(text)]))
