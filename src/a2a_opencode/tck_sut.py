"""The scripted SUT of the A2A conformance TCK.

The TCK drives deterministic scenarios through the message id: a message
whose id starts with a known prefix is answered with canned task updates
instead of a model turn. The contract is the Gherkin feature files of the
TCK (``scenarios/core_operations.feature`` and ``scenarios/streaming.feature``
at ``main``) - the strings below ARE that contract.

Only the scenarios the conformance suite actually drives are implemented: the
suite sends ``complete-task``, ``artifact-text``, ``artifact-file``,
``artifact-file-url``, ``artifact-data``, ``message-response``,
``input-required`` and ``stream-ordering-001`` (as ``tck_id("<name>")``
arguments), plus a follow-up on an open task. Every other id it sends lands
in the catch-all, so the suite never reaches a model - the reference SUTs do
the same.

The module never touches OpenCode, the event bus, the registry or the files:
a scripted turn is a pure protocol exercise. It is imported only when the
conformance switch is on, so a production sidecar never loads it.
"""

import asyncio
from datetime import datetime, timezone

from a2a.helpers.proto_helpers import new_data_part, new_raw_part, new_text_part, new_url_part
from a2a.server.agent_execution.context import RequestContext
from a2a.server.tasks.task_updater import TaskUpdater
from a2a.types import Message, Task, TaskState, TaskStatus

#: The text of the completed task scenario.
TEXT_COMPLETE = "Hello from TCK"

#: The text of the text artifact scenario.
TEXT_ARTIFACT = "Generated text content"

#: The text of the bare message scenario.
TEXT_MESSAGE = "Direct message response"

#: The text of the ordered streaming scenario.
TEXT_ORDERED = "Ordered output"

#: The file name of the file artifact scenarios.
FILE_NAME = "output.txt"

#: The media type of the file artifact scenarios.
FILE_MEDIA_TYPE = "text/plain"

#: The url of the file url artifact scenario.
FILE_URL = "https://example.com/output.txt"

#: The data of the data artifact scenario.
DATA = {"key": "value", "count": 42}

#: The text of the catch-all scenario - a message id the TCK scripts but
#: that carries no canned content.
TEXT_ECHO = "Handled by the TCK SUT"

#: The namespace of the TCK's message ids: every id the conformance suite
#: sends starts with it. The ids the suite scripts are in ``SCENARIOS``; the
#: rest of the namespace gets the catch-all scenario.
TCK_PREFIX = "tck-"

#: The message id prefixes the TCK scripts, mapped to their scenario.
#: The ids carry a per-run suffix (``tck-{name}-{session-hex}``), so the
#: prefix - not the whole id - is the discriminator.
SCENARIOS: dict[str, str] = {
    "tck-complete-task": "complete_task",
    "tck-artifact-text": "artifact_text",
    "tck-artifact-file": "artifact_file",
    "tck-artifact-file-url": "artifact_file_url",
    "tck-artifact-data": "artifact_data",
    "tck-message-response": "message_response",
    "tck-input-required": "input_required",
    "tck-stream-ordering-001": "stream_ordered",
    "test-resubscribe-message-id": "resubscribe",
}


class TckSut:
    """Answers the TCK's scripted scenarios with canned task updates."""

    def __init__(self, hold_seconds: float = 4.0) -> None:
        self._hold_seconds = hold_seconds
        #: The open scripted tasks and the scenario each one drives.
        self._scripted: dict[str, str] = {}

    def handles(self, message: Message) -> bool:
        """Whether the message belongs to the TCK's scripted scenarios."""
        if message is None:
            return False
        return self._prefix_of(message) != "" or self._is_tck_id(message)

    def _is_tck_id(self, message: Message) -> bool:
        """Whether the message id belongs to the TCK's own namespace."""
        return str(message.message_id or "").startswith(TCK_PREFIX)

    def owns(self, task: Task | None) -> bool:
        """Whether the task is one of the open scripted scenarios.

        A follow-up on such a task carries a message id of its own - the
        TCK sends ``tck-infer-ctx-*`` on a task it created with
        ``tck-input-required-*``. The task keeps its scenario.
        """
        return task is not None and task.id in self._scripted

    async def run(self, message: Message, context: RequestContext, updater: TaskUpdater) -> None:
        """Drive the scenario of the message."""
        prefix = self._prefix_of(message)
        scenario = SCENARIOS.get(prefix)
        if scenario is None:
            # A follow-up on an open scripted task: the task knows its
            # scenario, the message does not.
            current = context.current_task
            scenario = self._scripted.get(current.id) if current is not None else None
        if scenario is None and self._is_tck_id(message):
            # An id the TCK scripts without canned content: the catch-all.
            scenario = "echo"
        if scenario is None:
            return
        self._scripted[updater.task_id] = scenario
        over = await getattr(self, f"_scenario_{scenario}")(message, context, updater)
        if over:
            self._scripted.pop(updater.task_id, None)

    async def cancel(self, task_id: str, updater: TaskUpdater) -> bool:
        """Cancel a scripted task; False when the id is not scripted."""
        if task_id not in self._scripted:
            return False
        self._scripted.pop(task_id, None)
        await updater.cancel()
        return True

    def _prefix_of(self, message: Message) -> str:
        """The longest known prefix the message id starts with.

        The longest match wins: ``tck-artifact-file`` is a prefix of
        ``tck-artifact-file-url``.
        """
        message_id = str(message.message_id or "")
        matches = [prefix for prefix in SCENARIOS if message_id.startswith(prefix)]
        return max(matches, key=len) if matches else ""

    # -- the scenarios ------------------------------------------------------

    async def _scenario_echo(self, message: Message, context: RequestContext, updater: TaskUpdater) -> bool:
        """Complete the task with a canned message - the catch-all."""
        await self._submit(message, context, updater)
        await updater.complete(updater.new_agent_message(parts=[new_text_part(TEXT_ECHO)]))
        return True

    async def _scenario_complete_task(self, message: Message, context: RequestContext, updater: TaskUpdater) -> bool:
        """Complete the task with the message "Hello from TCK"."""
        await self._submit(message, context, updater)
        await updater.complete(updater.new_agent_message(parts=[new_text_part(TEXT_COMPLETE)]))
        return True

    async def _scenario_artifact_text(self, message: Message, context: RequestContext, updater: TaskUpdater) -> bool:
        """Complete the task with a text artifact."""
        await self._submit(message, context, updater)
        await updater.add_artifact(
            parts=[new_text_part(TEXT_ARTIFACT)],
            artifact_id="tck:artifact-text",
            append=False,
            last_chunk=True,
        )
        await updater.complete()
        return True

    async def _scenario_artifact_file(self, message: Message, context: RequestContext, updater: TaskUpdater) -> bool:
        """Complete the task with a file artifact."""
        await self._submit(message, context, updater)
        await updater.add_artifact(
            parts=[new_raw_part(b"output", FILE_MEDIA_TYPE, FILE_NAME)],
            artifact_id="tck:artifact-file",
            append=False,
            last_chunk=True,
        )
        await updater.complete()
        return True

    async def _scenario_artifact_file_url(self, message: Message, context: RequestContext, updater: TaskUpdater) -> bool:
        """Complete the task with a file url artifact."""
        await self._submit(message, context, updater)
        await updater.add_artifact(
            parts=[new_url_part(FILE_URL, FILE_MEDIA_TYPE, FILE_NAME)],
            artifact_id="tck:artifact-file-url",
            append=False,
            last_chunk=True,
        )
        await updater.complete()
        return True

    async def _scenario_artifact_data(self, message: Message, context: RequestContext, updater: TaskUpdater) -> bool:
        """Complete the task with a data artifact."""
        await self._submit(message, context, updater)
        await updater.add_artifact(
            parts=[new_data_part(DATA)],
            artifact_id="tck:artifact-data",
            append=False,
            last_chunk=True,
        )
        await updater.complete()
        return True

    async def _scenario_message_response(self, message: Message, context: RequestContext, updater: TaskUpdater) -> bool:
        """Answer with a bare message instead of a task."""
        await updater.event_queue.enqueue_event(updater.new_agent_message(parts=[new_text_part(TEXT_MESSAGE)]))
        return True

    async def _scenario_input_required(self, message: Message, context: RequestContext, updater: TaskUpdater) -> bool:
        """Park the task in the input-required state."""
        await self._submit(message, context, updater)
        await updater.requires_input()
        return False

    async def _scenario_stream_ordered(self, message: Message, context: RequestContext, updater: TaskUpdater) -> bool:
        """Stream the working state, a text artifact and the completion."""
        await self._publish_task(message, context, updater)
        await updater.start_work()
        await updater.add_artifact(
            parts=[new_text_part(TEXT_ORDERED)],
            artifact_id="tck:stream-ordering-001",
            append=False,
            last_chunk=True,
        )
        await updater.complete()
        return True

    async def _scenario_resubscribe(self, message: Message, context: RequestContext, updater: TaskUpdater) -> bool:
        """Stay working long enough for the client to resubscribe."""
        await self._publish_task(message, context, updater)
        await updater.start_work()
        await asyncio.sleep(self._hold_seconds)
        await updater.complete()
        return True

    # -- helpers ------------------------------------------------------------

    async def _publish_task(self, message: Message, context: RequestContext, updater: TaskUpdater) -> bool:
        """Publish the task itself; True when the task was fresh.

        The SDK refuses a status update for a task it never saw - the task
        comes first, the updates follow.
        """
        if context.current_task is not None:
            return False
        status = TaskStatus(state=TaskState.TASK_STATE_SUBMITTED)
        status.timestamp.FromDatetime(datetime.now(timezone.utc))
        await updater.event_queue.enqueue_event(
            Task(
                id=updater.task_id,
                context_id=updater.context_id,
                status=status,
                history=[message],
            )
        )
        return True

    async def _submit(self, message: Message, context: RequestContext, updater: TaskUpdater) -> None:
        """Publish a fresh task and its submitted status."""
        if await self._publish_task(message, context, updater):
            await updater.submit()
