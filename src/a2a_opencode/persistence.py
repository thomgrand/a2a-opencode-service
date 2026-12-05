"""The SQLite persistence of the task stores.

One optional file holds everything a restart would lose: the A2A ``Task``
snapshots (one store per agent, one shared ``tasks`` table) and the task
bindings. This is the only module that imports SQLAlchemy. The registry is a
write-through view of the ``task_bindings`` table; boot reconciliation turns
a recovered non-terminal binding into what OpenCode observed while the
sidecar was down.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from a2a.auth.user import User
from a2a.server.context import ServerCallContext
from a2a.server.events.event_queue import Event, EventQueue
from a2a.server.tasks import DatabaseTaskStore, TaskManager
from sqlalchemy import Float, Index, Integer, String, delete, select
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from .registry import TERMINAL_STATES, TaskBinding

if TYPE_CHECKING:
    from .executor import OcAgentExecutor


class _Base(DeclarativeBase):
    """The private metadata of this module - never the SDK's ``Base``."""


class BindingRow(_Base):
    """One row of ``task_bindings`` - the durable half of a ``TaskBinding``."""

    __tablename__ = "task_bindings"
    __table_args__ = (Index("idx_task_bindings_state_updated", "state", "updated_at"),)

    task_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner: Mapped[str] = mapped_column(String(255), nullable=False)
    session_id: Mapped[str] = mapped_column(String(255), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(255), nullable=False)
    context_id: Mapped[str] = mapped_column(String(255), nullable=False)
    inbox_id: Mapped[str | None] = mapped_column(String(255))
    #: The protobuf task state - an int, never a name.
    state: Mapped[int] = mapped_column(Integer, nullable=False)
    pending_permission: Mapped[str | None] = mapped_column(String(255))
    delivered_at: Mapped[float | None] = mapped_column(Float)
    #: The wall-clock stamp of the last durable change - drives the retention.
    updated_at: Mapped[float] = mapped_column(Float, nullable=False)


def _to_row(binding: TaskBinding) -> BindingRow:
    """The row of a binding."""
    return BindingRow(
        task_id=binding.task_id,
        owner=binding.owner,
        session_id=binding.session_id,
        agent_id=binding.agent_id,
        context_id=binding.context_id,
        inbox_id=binding.inbox_id,
        state=binding.state,
        pending_permission=binding.pending_permission,
        delivered_at=binding.delivered_at,
        updated_at=binding.updated_at,
    )


def _from_row(row: BindingRow) -> TaskBinding:
    """The binding of a row."""
    return TaskBinding(
        task_id=row.task_id,
        session_id=row.session_id,
        agent_id=row.agent_id,
        context_id=row.context_id,
        owner=row.owner,
        inbox_id=row.inbox_id,
        state=row.state,
        pending_permission=row.pending_permission,
        delivered_at=row.delivered_at,
        updated_at=row.updated_at,
    )


class _OwnerUser(User):
    """The stored owner as the user of a server call context."""

    def __init__(self, owner: str) -> None:
        self._owner = owner

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._owner


class _StoreEventQueue(EventQueue):
    """The event queue of a resumed turn - the store is its consumer.

    Every event goes straight into the task manager, which merges it into the
    persisted ``Task``. A custom ``EventQueue`` subclass is the sanctioned way
    to run an executor outside the framework.
    """

    def __init__(self, manager: TaskManager) -> None:
        self._manager = manager

    async def enqueue_event(self, event: Event) -> None:
        await self._manager.process(event)


class BindingStore:
    """The ``task_bindings`` table - the durable half of every registry."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._session_maker = async_sessionmaker(engine, expire_on_commit=False)

    async def upsert(self, binding: TaskBinding) -> None:
        """Write one binding's row (insert or update, keyed on the task id)."""
        async with self._session_maker.begin() as session:
            await session.merge(_to_row(binding))

    async def for_agent(self, agent_id: str) -> list[TaskBinding]:
        """The bindings of one agent, oldest change first."""
        async with self._session_maker() as session:
            result = await session.execute(
                select(BindingRow).where(BindingRow.agent_id == agent_id).order_by(BindingRow.updated_at)
            )
            rows = result.scalars().all()
        return [_from_row(row) for row in rows]

    async def delete(self, task_id: str) -> None:
        """Drop one binding's row."""
        async with self._session_maker.begin() as session:
            await session.execute(delete(BindingRow).where(BindingRow.task_id == task_id))


@dataclass
class Persistence:
    """The one SQLite file: the engine, the binding store and the retention.

    One instance per process; every agent's task store and the
    ``task_bindings`` table share the engine.
    """

    engine: AsyncEngine
    retention_seconds: int
    bindings: BindingStore
    task_stores: dict[str, DatabaseTaskStore] = field(default_factory=dict)
    clock: Callable[[], float] = time.time
    _initialized: bool = field(default=False, init=False)

    async def initialize(self) -> None:
        """Create the tables - idempotent, so every boot can call it."""
        if self._initialized:
            return
        async with self.engine.begin() as conn:
            await conn.run_sync(_Base.metadata.create_all)
        for store in self.task_stores.values():
            await store.initialize()
        self._initialized = True

    async def load(self, executors: "dict[str, OcAgentExecutor]") -> None:
        """Load every agent's bindings into its registry."""
        for agent_id, executor in executors.items():
            await executor.registry.load(agent_id)

    async def prune(self, now: float | None = None) -> int:
        """Delete the terminal bindings past the retention, with their tasks.

        Returns the number of removed bindings. A retention of 0 keeps
        everything; non-terminal bindings are never pruned - a running or
        waiting turn must survive the TTL. The scan walks each agent's rows
        through the pinned store so a task row is never orphaned.
        """
        if self.retention_seconds == 0:
            return 0
        cutoff = (now if now is not None else self.clock()) - self.retention_seconds
        removed = 0
        for agent_id, store in self.task_stores.items():
            for binding in await self.bindings.for_agent(agent_id):
                if binding.state not in TERMINAL_STATES or binding.updated_at >= cutoff:
                    continue
                await store.delete(binding.task_id, self.owner_context(binding.owner))
                await self.bindings.delete(binding.task_id)
                removed += 1
        return removed

    async def aclose(self) -> None:
        """Dispose the engine - the file stays for the next boot."""
        await self.engine.dispose()

    @staticmethod
    def owner_context(owner: str) -> ServerCallContext:
        """The server call context of a stored owner.

        The context carries the raw owner - the per-agent store's resolver
        adds its agent prefix exactly once, like the live path does.
        """
        return ServerCallContext(user=_OwnerUser(owner))


def build_persistence(path: str, retention_seconds: int) -> Persistence | None:
    """The persistence of a config - ``None`` when no path is set.

    The engine is lazy: no connection is opened until the first use.
    """
    if not path:
        return None
    engine = create_async_engine(f"sqlite+aiosqlite:///{path}")
    return Persistence(engine=engine, retention_seconds=retention_seconds, bindings=BindingStore(engine))
