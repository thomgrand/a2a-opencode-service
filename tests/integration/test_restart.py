"""Persistence across a sidecar restart against a mock OpenCode server.

The mock outlives both sides of a restart, the SQLite file does too. One test
per journey: a completed task is readable again, a known context id still
lands on its old session, the owner scoping survives the round trip, no
persistence means no database file, and the boot retention prunes exactly the
terminal rows past its TTL.
"""

import asyncio
import contextlib
import sqlite3
import time
from pathlib import Path

import pytest

from a2a_opencode.config import PersistenceConfig
from tests.conftest import (
    _answer_text,
    _bearer,
    _message,
    _scenario,
    _start_a_held_task,
    _task_of,
    _wait_for_task_state,
    build_sidecar,
    make_config,
    make_sidecar,
    mock_oc,
    restart_sidecar,
    serving,
)
from tests.mock_oc.app import hold_turn, text_turn


def _binding_count(db: Path, task_id: str) -> int:
    """The number of ``task_bindings`` rows a task id still has."""
    with contextlib.closing(sqlite3.connect(db)) as conn:
        row = conn.execute("SELECT COUNT(*) FROM task_bindings WHERE task_id = ?", (task_id,)).fetchone()
    return int(row[0])


@pytest.mark.asyncio
async def test_a_completed_task_survives_a_restart(tmp_path: Path) -> None:
    """A task read after the restart answers with its original result."""
    async with mock_oc(_scenario(turns=[text_turn("first answer")])) as mock:
        cfg = make_config(mock.url, persistence=PersistenceConfig(path=str(tmp_path / "tasks.db")), cwd=tmp_path)
        app1 = await build_sidecar(cfg)
        async with serving(app1, mock) as sidecar:
            await mock.wait_for_stream()
            task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"
            task_id, context_id = task["id"], task["contextId"]
            session_id = mock.state.prompts[0]["session_id"]
            assert session_id in mock.state.sessions

        app2 = await restart_sidecar(cfg, app1)
        async with serving(app2, mock) as sidecar:
            await mock.wait_for_stream()
            recovered = await sidecar.result("GetTask", {"id": task_id})
            assert recovered["status"]["state"] == "TASK_STATE_COMPLETED"
            assert recovered["contextId"] == context_id
            assert _answer_text(recovered) == "first answer"


@pytest.mark.asyncio
async def test_a_known_context_id_continues_the_same_session_after_a_restart(tmp_path: Path) -> None:
    """A send on a recovered context id reuses the pre-restart OC session."""
    async with mock_oc(_scenario(turns=[text_turn("one"), text_turn("two")])) as mock:
        cfg = make_config(mock.url, persistence=PersistenceConfig(path=str(tmp_path / "tasks.db")), cwd=tmp_path)
        app1 = await build_sidecar(cfg)
        async with serving(app1, mock) as sidecar:
            await mock.wait_for_stream()
            task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"
            context_id = task["contextId"]

        app2 = await restart_sidecar(cfg, app1)
        async with serving(app2, mock) as sidecar:
            await mock.wait_for_stream()
            second = _task_of(await sidecar.result("SendMessage", {"message": _message("again", context_id=context_id)}))
            assert second["status"]["state"] == "TASK_STATE_COMPLETED"

            assert len(mock.state.sessions) == 1
            prompts = mock.state.prompts
            assert len(prompts) == 2
            assert prompts[0]["session_id"] == prompts[1]["session_id"], prompts


@pytest.mark.asyncio
async def test_per_agent_and_per_key_isolation_survive_persistence(tmp_path: Path) -> None:
    """After a restart a task is still only readable by its own key and agent."""
    async with mock_oc(_scenario()) as mock:
        cfg = make_config(
            mock.url,
            persistence=PersistenceConfig(path=str(tmp_path / "tasks.db")),
            cwd=tmp_path,
            api_keys=["key-a", "key-b"],
        )
        app1 = await build_sidecar(cfg)
        async with serving(app1, mock) as sidecar:
            await mock.wait_for_stream()
            task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}, headers=_bearer("key-a")))
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"
            task_id = task["id"]

        app2 = await restart_sidecar(cfg, app1)
        async with serving(app2, mock) as sidecar:
            await mock.wait_for_stream()
            foreign_key = await sidecar.rpc("GetTask", {"id": task_id}, headers=_bearer("key-b"))
            assert foreign_key.json()["error"]["code"] == -32001, foreign_key.json()

            foreign_agent = await sidecar.rpc("GetTask", {"id": task_id}, agent="plan", headers=_bearer("key-a"))
            assert foreign_agent.json()["error"]["code"] == -32001, foreign_agent.json()

            own = await sidecar.result("GetTask", {"id": task_id}, headers=_bearer("key-a"))
            assert own["status"]["state"] == "TASK_STATE_COMPLETED"


@pytest.mark.asyncio
async def test_persistence_off_creates_no_database_file(tmp_path: Path) -> None:
    """Without a persistence path the sidecar writes no SQLite file at all."""
    async with make_sidecar(_scenario(), cwd=tmp_path) as sidecar:
        await sidecar.mock.wait_for_stream()
        task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
        assert task["status"]["state"] == "TASK_STATE_COMPLETED"
        assert list(tmp_path.glob("**/*.db")) == []


@pytest.mark.asyncio
async def test_a_zero_retention_prunes_nothing(tmp_path: Path) -> None:
    """A retention of 0 seconds keeps every row, however old it is."""
    db = tmp_path / "tasks.db"
    async with mock_oc(_scenario()) as mock:
        cfg = make_config(mock.url, persistence=PersistenceConfig(path=str(db), retention_seconds=0), cwd=tmp_path)
        app1 = await build_sidecar(cfg)
        async with serving(app1, mock) as sidecar:
            await mock.wait_for_stream()
            task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"
            task_id = task["id"]

        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute("UPDATE task_bindings SET updated_at = 1.0")
            conn.commit()

        app2 = await restart_sidecar(cfg, app1)
        async with serving(app2, mock) as sidecar:
            await mock.wait_for_stream()
            recovered = await sidecar.result("GetTask", {"id": task_id})
            assert recovered["status"]["state"] == "TASK_STATE_COMPLETED"
            assert _binding_count(db, task_id) == 1


@pytest.mark.asyncio
async def test_a_finite_retention_removes_terminal_rows_after_a_restart(tmp_path: Path) -> None:
    """A terminal row past the TTL is pruned at boot - task and binding."""
    db = tmp_path / "tasks.db"
    async with mock_oc(_scenario()) as mock:
        cfg = make_config(mock.url, persistence=PersistenceConfig(path=str(db), retention_seconds=60), cwd=tmp_path)
        app1 = await build_sidecar(cfg)
        async with serving(app1, mock) as sidecar:
            await mock.wait_for_stream()
            task = _task_of(await sidecar.result("SendMessage", {"message": _message("hi")}))
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"
            task_id = task["id"]

        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute("UPDATE task_bindings SET updated_at = ?", (time.time() - 3600,))
            conn.commit()

        app2 = await restart_sidecar(cfg, app1)
        async with serving(app2, mock) as sidecar:
            await mock.wait_for_stream()
            response = await sidecar.rpc("GetTask", {"id": task_id})
            assert response.json()["error"]["code"] == -32001, response.json()
            assert _binding_count(db, task_id) == 0


@pytest.mark.asyncio
async def test_a_non_terminal_binding_survives_the_retention(tmp_path: Path) -> None:
    """A working binding past the TTL is neither pruned nor force-terminated."""
    db = tmp_path / "tasks.db"
    async with mock_oc(_scenario(turns=[hold_turn(), text_turn("late answer")])) as mock:
        cfg = make_config(mock.url, persistence=PersistenceConfig(path=str(db), retention_seconds=60), cwd=tmp_path)
        app1 = await build_sidecar(cfg)
        async with serving(app1, mock) as sidecar:
            await mock.wait_for_stream()
            task_id, reader = await _start_a_held_task(sidecar)
            try:
                await _wait_for_task_state(sidecar, task_id, "TASK_STATE_WORKING")
                session_id = mock.state.prompts[0]["session_id"]
            finally:
                reader.cancel()
                try:
                    await reader
                except asyncio.CancelledError:
                    pass

        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute("UPDATE task_bindings SET updated_at = ?", (time.time() - 3600,))
            conn.commit()

        app2 = await restart_sidecar(cfg, app1)
        async with serving(app2, mock) as sidecar:
            await mock.wait_for_stream()
            recovered = await sidecar.result("GetTask", {"id": task_id})
            assert recovered["status"]["state"] == "TASK_STATE_WORKING"
            assert _binding_count(db, task_id) == 1

            # The binding is not a stale row: the restart attached its resume
            # consumer, so driving the turn to its end moves the task to terminal.
            await mock.prompt(session_id, "go")
            finished = await _wait_for_task_state(sidecar, task_id, "TASK_STATE_COMPLETED")
            assert _answer_text(finished) == "late answer"
            assert _binding_count(db, task_id) == 1
