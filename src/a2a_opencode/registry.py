"""A2A task to OpenCode mapping.

One registry per agent executor. The SDK's task store holds the A2A ``Task``
objects; this registry holds the OpenCode side of the mapping and the
active-task pointer that attributes session-wide events to one task. With a
binding store attached it is a write-through view of the ``task_bindings``
table: every durable change lands in its row the moment it happens, so a
restart rebuilds the mapping from the database.
"""

import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from a2a.types import TaskState
from pydantic import BaseModel, ConfigDict

if TYPE_CHECKING:
    from .persistence import BindingStore

#: A protobuf task state. ``a2a.types.TaskState`` is a protobuf
#: ``EnumTypeWrapper`` whose members are plain ints, so the models carry the
#: int - never a string name.
TaskStateValue = int

#: The states a task never leaves again. Boot reconciliation skips these
#: bindings and the retention prunes them.
TERMINAL_STATES = {
    TaskState.TASK_STATE_COMPLETED,
    TaskState.TASK_STATE_CANCELED,
    TaskState.TASK_STATE_FAILED,
    TaskState.TASK_STATE_REJECTED,
}


class TaskBinding(BaseModel):
    """One A2A task and the OpenCode session it drives."""

    model_config = ConfigDict(extra="forbid")

    task_id: str
    session_id: str
    agent_id: str
    context_id: str
    #: The caller the task belongs to - the request's ``user_name``. The
    #: context-to-session map is keyed by the ``(owner, context_id)`` pair, so
    #: one caller's conversation is invisible to another.
    owner: str = ""
    inbox_id: str | None = None
    state: TaskStateValue = TaskState.TASK_STATE_SUBMITTED
    pending_permission: str | None = None
    delivered_at: float | None = None
    #: The wall-clock stamp of the last durable change - it drives the
    #: retention and is independent of the task's own status timestamp.
    updated_at: float = 0.0


class TaskRegistry:
    """Maps task ids to OpenCode sessions and tracks the session's active task.

    Every mutator that changes durable state stamps ``updated_at`` and writes
    the row through to the attached store at once; the in-memory dicts stay
    the read side and are rebuilt from the rows at boot.
    """

    def __init__(self, store: "BindingStore | None" = None, *, clock: Callable[[], float] = time.time) -> None:
        self._store = store
        self._clock = clock
        self._tasks: dict[str, TaskBinding] = {}
        self._sessions: dict[str, list[TaskBinding]] = {}
        self._contexts: dict[tuple[str, str], str] = {}
        #: session id -> task id of the task currently owning the session.
        self.active: dict[str, str] = {}

    async def _persist(self, binding: TaskBinding) -> None:
        """Stamp the change and write the row through, when a store is attached."""
        binding.updated_at = self._clock()
        if self._store is not None:
            await self._store.upsert(binding)

    async def create(
        self,
        task_id: str,
        session_id: str,
        agent_id: str,
        context_id: str,
        owner: str = "",
    ) -> TaskBinding:
        """Register a new task binding in state SUBMITTED."""
        binding = TaskBinding(
            task_id=task_id,
            session_id=session_id,
            agent_id=agent_id,
            context_id=context_id,
            owner=owner,
        )
        self._tasks[task_id] = binding
        self._sessions.setdefault(session_id, []).append(binding)
        await self._persist(binding)
        return binding

    def get(self, task_id: str, owner: str | None = None) -> TaskBinding:
        """The binding of a task; unknown - or foreign - ids raise ``KeyError``."""
        binding = self._tasks[task_id]
        if owner is not None and binding.owner != owner:
            raise KeyError(task_id)
        return binding

    def find(self, task_id: str, owner: str | None = None) -> TaskBinding | None:
        """The binding of a task, or ``None`` for an unknown or foreign id."""
        binding = self._tasks.get(task_id)
        if binding is None or (owner is not None and binding.owner != owner):
            return None
        return binding

    async def set_inbox(self, task_id: str, inbox_id: str) -> None:
        """Remember the newest inbox item id of a task (replaces the previous one)."""
        binding = self._tasks[task_id]
        binding.inbox_id = inbox_id
        await self._persist(binding)

    async def set_state(self, task_id: str, state: TaskStateValue) -> None:
        """Move a task to another state."""
        binding = self._tasks[task_id]
        binding.state = state
        await self._persist(binding)

    async def set_permission(self, task_id: str, request_id: str) -> None:
        """Remember the permission request a task is waiting for."""
        binding = self._tasks[task_id]
        binding.pending_permission = request_id
        await self._persist(binding)

    async def clear_permission(self, task_id: str) -> None:
        """Forget the pending permission request of a task."""
        binding = self._tasks[task_id]
        binding.pending_permission = None
        await self._persist(binding)

    async def set_delivered(self, task_id: str, ts: float) -> None:
        """Stamp the delivery of a prompt - the idle reconciliation compares it."""
        binding = self._tasks[task_id]
        binding.delivered_at = ts
        await self._persist(binding)

    async def remove(self, task_id: str) -> None:
        """Forget a task: the in-memory binding and its durable row."""
        binding = self._tasks.pop(task_id, None)
        if binding is not None:
            session_bindings = self._sessions.get(binding.session_id)
            if session_bindings is not None:
                session_bindings.remove(binding)
                if not session_bindings:
                    self._sessions.pop(binding.session_id, None)
            self._contexts.pop((binding.owner, binding.context_id), None)
        if self._store is not None:
            await self._store.delete(task_id)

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

    def context_session(self, owner: str, context_id: str) -> str | None:
        """The OpenCode session behind a caller's context id."""
        return self._contexts.get((owner, context_id))

    def bind_context(self, owner: str, context_id: str, session_id: str) -> None:
        """Remember which OpenCode session a caller's context id maps to."""
        self._contexts[(owner, context_id)] = session_id

    def all_bindings(self) -> list[TaskBinding]:
        """Every known binding."""
        return list(self._tasks.values())

    async def load(self, agent_id: str) -> None:
        """Replace the in-memory state with the persisted rows of one agent.

        The context map and the active-task pointer are derived from the rows,
        so a restarted conversation continues on its OpenCode session. A
        non-terminal binding owns its session again; boot reconciliation then
        decides what its open turn became.
        """
        if self._store is None:
            return
        rows = await self._store.for_agent(agent_id)
        self._tasks = {row.task_id: row for row in rows}
        self._sessions = {}
        self._contexts = {}
        self.active = {}
        for binding in rows:
            self._sessions.setdefault(binding.session_id, []).append(binding)
            self._contexts[(binding.owner, binding.context_id)] = binding.session_id
            if binding.state not in TERMINAL_STATES:
                self.active[binding.session_id] = binding.task_id
