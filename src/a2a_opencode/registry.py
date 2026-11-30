"""A2A task to OpenCode mapping.

One registry per agent executor. The SDK's ``InMemoryTaskStore`` holds the
A2A ``Task`` objects; this registry holds the OpenCode side of the mapping and
the active-task pointer that attributes session-wide events to one task.
"""

from a2a.types import TaskState
from pydantic import BaseModel, ConfigDict

#: A protobuf task state. ``a2a.types.TaskState`` is a protobuf
#: ``EnumTypeWrapper`` whose members are plain ints, so the models carry the
#: int - never a string name.
TaskStateValue = int


class TaskBinding(BaseModel):
    """One A2A task and the OpenCode session it drives."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    session_id: str
    agent_id: str
    context_id: str
    inbox_id: str | None = None
    state: TaskStateValue = TaskState.TASK_STATE_SUBMITTED
    pending_permission: str | None = None
    delivered_at: float | None = None


class TaskRegistry:
    """Maps task ids to OpenCode sessions and tracks the session's active task."""

    def __init__(self) -> None:
        self._tasks: dict[str, TaskBinding] = {}
        self._sessions: dict[str, list[TaskBinding]] = {}
        self._contexts: dict[str, str] = {}
        #: session id -> task id of the task currently owning the session.
        self.active: dict[str, str] = {}

    def create(self, task_id: str, session_id: str, agent_id: str, context_id: str) -> TaskBinding:
        """Register a new task binding in state SUBMITTED."""
        binding = TaskBinding(
            task_id=task_id,
            session_id=session_id,
            agent_id=agent_id,
            context_id=context_id,
        )
        self._tasks[task_id] = binding
        self._sessions.setdefault(session_id, []).append(binding)
        return binding

    def get(self, task_id: str) -> TaskBinding:
        """The binding of a task; unknown ids raise ``KeyError``."""
        return self._tasks[task_id]

    def find(self, task_id: str) -> TaskBinding | None:
        """The binding of a task, or ``None`` for an unknown id."""
        return self._tasks.get(task_id)

    def set_inbox(self, task_id: str, inbox_id: str) -> None:
        """Remember the newest inbox item id of a task (replaces the previous one)."""
        self._tasks[task_id].inbox_id = inbox_id

    def set_state(self, task_id: str, state: TaskStateValue) -> None:
        """Move a task to another state."""
        self._tasks[task_id].state = state

    def set_permission(self, task_id: str, request_id: str) -> None:
        """Remember the permission request a task is waiting for."""
        self._tasks[task_id].pending_permission = request_id

    def clear_permission(self, task_id: str) -> None:
        """Forget the pending permission request of a task."""
        self._tasks[task_id].pending_permission = None

    def activate(self, task_id: str) -> None:
        """Make a task the active task of its session (idempotent)."""
        binding = self._tasks[task_id]
        self.active[binding.session_id] = task_id

    def clear_active(self, task_id: str) -> None:
        """Release the session pointer if it points at the given task."""
        binding = self._tasks[task_id]
        if self.active.get(binding.session_id) == task_id:
            del self.active[binding.session_id]

    def active_for(self, session_id: str) -> TaskBinding | None:
        """The binding that currently owns the session, if any."""
        task_id = self.active.get(session_id)
        if task_id is None:
            return None
        return self._tasks.get(task_id)

    def binding_for_inbox(self, session_id: str, inbox_id: str) -> TaskBinding | None:
        """The binding of a session whose newest prompt is the given inbox item."""
        for binding in self._sessions.get(session_id, []):
            if binding.inbox_id == inbox_id:
                return binding
        return None

    def context_session(self, context_id: str) -> str | None:
        """The OpenCode session behind a client-provided context id."""
        return self._contexts.get(context_id)

    def bind_context(self, context_id: str, session_id: str) -> None:
        """Remember which OpenCode session a client context id maps to."""
        self._contexts[context_id] = session_id

    def all_bindings(self) -> list[TaskBinding]:
        """Every known binding."""
        return list(self._tasks.values())
