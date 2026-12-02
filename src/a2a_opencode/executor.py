"""The A2A <-> OpenCode translation core.

One executor per published OpenCode agent. It translates A2A messages into
OpenCode prompts and OpenCode events into A2A task updates.
"""

import asyncio
import hashlib
import logging
import secrets
import shutil
import time
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from a2a.helpers.proto_helpers import new_data_part, new_text_part
from a2a.server.agent_execution.agent_executor import AgentExecutor
from a2a.server.agent_execution.context import RequestContext
from a2a.server.events.event_queue import EventQueue
from a2a.server.tasks.task_updater import TaskUpdater
from a2a.types import (
    ContentTypeNotSupportedError,
    InvalidParamsError,
    Message,
    Task,
    TaskNotFoundError,
    TaskState,
    TaskStatus,
    UnsupportedOperationError,
)
from google.protobuf.json_format import MessageToDict
from pydantic import BaseModel, ConfigDict

from .config import Config
from .oc.client import SESSION_TIME_UNIT_MS, OcClient, OcError
from .oc.eventbus import OcEventBus
from .registry import TaskBinding, TaskRegistry, TaskStateValue

logger = logging.getLogger(__name__)

TERMINAL_STATES = {
    TaskState.TASK_STATE_COMPLETED,
    TaskState.TASK_STATE_CANCELED,
    TaskState.TASK_STATE_FAILED,
    TaskState.TASK_STATE_REJECTED,
}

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


class Action(str, Enum):
    """What an incoming A2A message means for the OpenCode side."""

    NEW_TASK = "new_task"
    RESUME_PERMISSION = "resume_permission"
    CONTINUE_TASK = "continue_task"


class Update(BaseModel):
    """One instruction the executor applies to the A2A task."""

    model_config = ConfigDict(extra="forbid")

    op: str
    artifact_kind: str = ""
    text: str = ""
    state: TaskStateValue | None = None
    data: dict[str, Any] | None = None
    request_id: str = ""


OP_ACTIVATE = "activate"
OP_START_WORK = "start_work"
OP_ARTIFACT_DELTA = "artifact_delta"
OP_ARTIFACT_FINAL = "artifact_final"
OP_STATUS_WORKING = "status_working"
OP_TERMINAL = "terminal"
OP_PERMISSION_ASKED = "permission_asked"

#: Events that belong to whichever task currently owns the session.
SESSION_SCOPED = {
    "session.idle",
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
    "session.tool.called",
    "session.tool.progress",
    "session.tool.success",
    "session.tool.failed",
    "permission.asked",
}


def _map_decision(value: Any) -> str | None:
    """Map a decision value to the OpenCode decision, or None if unknown."""
    return _DECISION_VALUES.get(str(value).strip().lower())


def _parts_and_decision(
    message: Message,
) -> tuple[str, tuple[str, str | None] | None]:
    """Split a message into its text and its decision; reject other part types.

    A raw part carries a file, not text: the file intake reads it from the
    message parts itself.
    """
    text_parts: list[str] = []
    decision: tuple[str, str | None] | None = None
    for part in message.parts:
        which = part.WhichOneof("content")
        if which == "text":
            text_parts.append(part.text)
            continue
        if which == "raw":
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


def oc_event_to_update(event: dict[str, Any], binding: TaskBinding, accumulated: dict[str, str]) -> list[Update]:
    """Map one OpenCode event to the task updates it implies."""
    event_type = str(event.get("type", ""))
    data = event.get("data") or {}

    if event_type == "session.inbox.delivered":
        if data.get("inboxID") != binding.inbox_id:
            return []
        return [Update(op=OP_ACTIVATE)]
    if event_type == "session.text.delta":
        return [
            Update(
                op=OP_ARTIFACT_DELTA,
                artifact_kind="text",
                text=str(data.get("delta", "")),
            )
        ]
    if event_type == "session.text.ended":
        return [
            Update(
                op=OP_ARTIFACT_FINAL,
                artifact_kind="text",
                text=str(data.get("text", "")),
            )
        ]
    if event_type == "session.reasoning.delta":
        return [
            Update(
                op=OP_ARTIFACT_DELTA,
                artifact_kind="reasoning",
                text=str(data.get("delta", "")),
            )
        ]
    if event_type == "session.reasoning.ended":
        return [
            Update(
                op=OP_ARTIFACT_FINAL,
                artifact_kind="reasoning",
                text=str(data.get("text", "")),
            )
        ]
    if event_type.startswith("session.tool."):
        payload = {key: value for key, value in data.items() if key not in ("sessionID", "assistantMessageID")}
        return [Update(op=OP_STATUS_WORKING, data=payload)]
    if event_type in ("session.idle", "session.execution.succeeded"):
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
        tck_sut: bool = False,
        tck_hold_seconds: float = 4.0,
    ) -> None:
        self.agent_id = agent_id
        self.oc = oc
        self.bus = bus
        self.registry = registry
        self.cfg = cfg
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
        task_id = str(context.task_id or "")
        context_id = str(context.context_id or "")

        updater = TaskUpdater(event_queue=event_queue, task_id=task_id, context_id=context_id)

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
        binding = self.registry.find(task_id) if current_task is not None else None
        action = decide_action(message, current_task, binding)

        if action is Action.NEW_TASK:
            await self._start_new_task(context, updater, task_id, context_id)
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
        updater = TaskUpdater(
            event_queue=event_queue,
            task_id=task_id,
            context_id=str(context.context_id or ""),
        )
        # A scripted task is not in the registry - the TCK cancels it anyway.
        if self._tck is not None and await self._tck.cancel(task_id, updater):
            return
        try:
            binding = self.registry.get(task_id)
        except KeyError:
            raise TaskNotFoundError(f"Task {task_id} not found") from None

        interrupted = await self.oc.interrupt(binding.session_id)
        if not interrupted and binding.inbox_id:
            await self.oc.inbox_cancel(binding.session_id, binding.inbox_id)
        await updater.cancel()
        self.registry.set_state(task_id, TaskState.TASK_STATE_CANCELED)
        self._cleanup_files(task_id)

    # -- turn implementations ----------------------------------------------

    async def _start_new_task(
        self,
        context: RequestContext,
        updater: TaskUpdater,
        task_id: str,
        context_id: str,
    ) -> None:
        """Publish a new task and send its first prompt."""
        message = context.message
        files = self._persist_files(message, task_id)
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
            session_id = self.registry.context_session(context_id)
            if session_id is None:
                session = await self.oc.session_create(directory=self.cfg.sessions.cwd, agent=self.agent_id)
                session_id = str(session["id"])
                self.registry.bind_context(context_id, session_id)
            binding = self.registry.create(task_id, session_id, self.agent_id, context_id)
            queue = self.bus.subscribe(session_id)
            try:
                item = await self.oc.prompt(
                    session_id,
                    context.get_user_input(),
                    delivery="queue",
                    metadata={"a2a_task_id": task_id},
                    files=files or None,
                )
                self.registry.set_inbox(task_id, str(item["id"]))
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
        self.registry.set_state(binding.task_id, TaskState.TASK_STATE_WORKING)
        await updater.start_work()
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
            self.registry.clear_permission(binding.task_id)
            queue = self.bus.subscribe(binding.session_id)
            try:
                await self._consume(binding, queue, updater)
            finally:
                self.bus.unsubscribe(binding.session_id, queue)
        finally:
            self._cleanup_files(binding.task_id)

    async def _continue_task(self, message: Message, updater: TaskUpdater, binding: TaskBinding) -> None:
        """Send another prompt to a known, non-terminal task."""
        files = self._persist_files(message, binding.task_id)
        queue = self.bus.subscribe(binding.session_id)
        try:
            item = await self.oc.prompt(
                binding.session_id,
                _message_text(message),
                delivery="queue",
                metadata={"a2a_task_id": binding.task_id},
                files=files or None,
            )
            self.registry.set_inbox(binding.task_id, str(item["id"]))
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

    def _persist_files(self, message: Message | None, task_id: str) -> list[dict[str, Any]]:
        """Persist the raw parts of a message and describe them for OpenCode.

        The file name is random - only the label of the attachment carries the
        name the client sent.
        """
        attachments: list[dict[str, Any]] = []
        for part in message.parts if message is not None else []:
            if part.WhichOneof("content") != "raw":
                continue
            if not self.cfg.files.enabled:
                raise ContentTypeNotSupportedError("file parts are disabled")
            if not part.media_type:
                raise ContentTypeNotSupportedError("a raw part needs a mediaType")
            if len(part.raw) > self.cfg.files.max_bytes:
                raise InvalidParamsError(f"the file exceeds {self.cfg.files.max_bytes} bytes")
            directory = self._task_dir(task_id)
            directory.mkdir(parents=True, exist_ok=True)
            path = directory / secrets.token_hex(16)
            path.write_bytes(part.raw)
            name = Path(part.filename).name or "attachment"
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
            self.registry.set_state(binding.task_id, TaskState.TASK_STATE_FAILED)
            self.registry.clear_active(binding.task_id)
            return
        if not finished:
            # The queue closed under the turn: the event stream is gone.
            logger.warning("the OpenCode event stream of task %s went away", binding.task_id)
            await _fail_turn(updater, "the OpenCode event stream went away")
            self.registry.set_state(binding.task_id, TaskState.TASK_STATE_FAILED)
            self.registry.clear_active(binding.task_id)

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
        """
        accumulated: dict[str, str] = {}
        created: set[str] = set()
        while True:
            event = await queue.get()
            if event is None:
                return False
            event_type = str(event.get("type", ""))
            data = event.get("data") or {}
            target = self._resolve_target(event_type, data, binding.session_id)
            if target is None or target.task_id != binding.task_id:
                continue
            for update in oc_event_to_update(event, binding, accumulated):
                finished = await self._apply(update, binding, updater, accumulated, created, data)
                if finished:
                    return True

    async def _apply(
        self,
        update: Update,
        binding: TaskBinding,
        updater: TaskUpdater,
        accumulated: dict[str, str],
        created: set[str],
        data: dict[str, Any],
    ) -> bool:
        """Apply one update; returns True when the turn is over."""
        task_id = binding.task_id
        if update.op == OP_ACTIVATE:
            self.registry.activate(task_id)
            binding.delivered_at = time.time()
            if binding.state != TaskState.TASK_STATE_WORKING:
                self.registry.set_state(task_id, TaskState.TASK_STATE_WORKING)
                await updater.start_work()
            return False

        if update.op == OP_ARTIFACT_DELTA or update.op == OP_ARTIFACT_FINAL:
            artifact_id = f"{data.get('assistantMessageID', '')}:{update.artifact_kind}"
            if update.op == OP_ARTIFACT_FINAL:
                accumulated[str(data.get("assistantMessageID", ""))] = update.text
                await updater.add_artifact(
                    parts=[new_text_part(update.text)],
                    artifact_id=artifact_id,
                    append=False,
                    last_chunk=True,
                )
            else:
                # The A2A spec only allows appending to an artifact that was
                # already sent, so the first chunk creates it.
                await updater.add_artifact(
                    parts=[new_text_part(update.text)],
                    artifact_id=artifact_id,
                    append=artifact_id in created,
                )
                created.add(artifact_id)
            return False

        if update.op == OP_STATUS_WORKING:
            message = updater.new_agent_message(parts=[new_data_part(update.data or {})])
            await updater.start_work(message)
            return False

        if update.op == OP_TERMINAL:
            state = update.state or TaskState.TASK_STATE_COMPLETED
            message = updater.new_agent_message(parts=[new_text_part(update.text)])
            if state == TaskState.TASK_STATE_COMPLETED:
                await updater.complete(message)
            elif state == TaskState.TASK_STATE_FAILED:
                await updater.failed(message)
            else:
                await updater.cancel(message)
            self.registry.set_state(task_id, state)
            self.registry.clear_active(task_id)
            return True

        if update.op == OP_PERMISSION_ASKED:
            self.registry.set_permission(task_id, update.request_id)
            if self.cfg.permissions.mode == "deny":
                await self.oc.permission_reply(binding.session_id, update.request_id, "reject")
                return False
            message = updater.new_agent_message(parts=[new_text_part(update.text)])
            await updater.requires_input(message)
            self.registry.set_state(task_id, TaskState.TASK_STATE_INPUT_REQUIRED)
            return True

        return False

    # -- reconciliation ----------------------------------------------------

    async def reconcile(self) -> None:
        """Recover state that was missed while the event stream was down."""
        for binding in self.registry.all_bindings():
            if binding.state in TERMINAL_STATES:
                continue
            try:
                await self._reconcile_idle(binding)
                await self._reconcile_permission(binding)
            except OcError as exc:
                logger.warning("Reconcile failed for task %s: %s", binding.task_id, exc)

    async def _reconcile_idle(self, binding: TaskBinding) -> None:
        """Synthesize a missing session.idle."""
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
            {"type": "session.idle", "data": {"sessionID": binding.session_id}},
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


def _message_text(message: Message) -> str:
    """The text of a message, joined with newlines."""
    text, _ = _parts_and_decision(message)
    return text


def files_base_dir(cfg: Config) -> Path:
    """The directory the persisted task files live in."""
    if cfg.files.dir:
        return Path(cfg.files.dir)
    return Path(cfg.sessions.cwd) / FILES_DIR_NAME


def sweep_orphaned_files(cfg: Config) -> int:
    """Remove every task directory the files dir holds; return the count.

    At startup nothing on disk is owned any more - the task registry lives
    in memory and is empty - so whatever is there is what a crashed run left
    behind. A directory that cannot be removed is left alone: it must not
    block the startup.
    """
    base = files_base_dir(cfg)
    if not base.is_dir():
        return 0
    removed = 0
    for child in base.iterdir():
        shutil.rmtree(child, ignore_errors=True)
        if not child.exists():
            removed += 1
    return removed


async def _fail_turn(updater: TaskUpdater, text: str) -> None:
    """End the turn with a FAILED status carrying ``text``."""
    await updater.failed(updater.new_agent_message(parts=[new_text_part(text)]))
