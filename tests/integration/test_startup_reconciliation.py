"""Startup reconciliation against a mock OpenCode server.

After a restart the sidecar repairs every recovered non-terminal binding
against what the mock reports: a turn that finished while the sidecar was
down reads terminal with its real answer, a pending permission survives, a
turn still running gets a background consumer - and an unknown outcome is
never guessed into a success.
"""

import asyncio
import contextlib
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from a2a_opencode.config import AppConfig, PersistenceConfig
from a2a_opencode.registry import TERMINAL_STATES
from tests.conftest import (
    MockOc,
    Sidecar,
    _answer_text,
    _message,
    _scenario,
    _start_a_held_task,
    _status_text,
    _task_of,
    _wait_for_task_state,
    build_sidecar,
    make_config,
    mock_oc,
    restart_sidecar,
    serving,
    wait_for,
)
from tests.mock_oc.app import Scenario, Step, Turn, hold_turn, permission_turn, text_turn


@contextlib.asynccontextmanager
async def _torn_down_mid_turn(tmp_path: Path, scenario: Scenario) -> AsyncIterator[tuple[MockOc, AppConfig, Any, str, str]]:
    """A held turn whose sidecar went down before the turn finished.

    Starts a streaming turn, waits until the task reads ``WORKING`` (the
    first streamed status-update is still ``SUBMITTED`` - only the inbox
    delivery flips the task), tears the reader and the sidecar down and
    hands over the mock, the config, the first app, the task id and the OC
    session id - the turn is still open on the mock.
    """
    async with mock_oc(scenario) as mock:
        cfg = make_config(mock.url, persistence=PersistenceConfig(path=str(tmp_path / "tasks.db")))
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
        yield mock, cfg, app1, task_id, session_id


@contextlib.asynccontextmanager
async def _resumed(mock: MockOc, cfg: AppConfig, previous_app: Any) -> AsyncIterator[tuple[Sidecar, Any]]:
    """Build the successor app for the same SQLite file, serve and subscribe it."""
    app = await restart_sidecar(cfg, previous_app)
    async with serving(app, mock) as sidecar:
        await mock.wait_for_stream()
        yield sidecar, app


async def _finish_turn_during_the_outage(mock: MockOc, session_id: str) -> None:
    """Drive the held turn to its end while no sidecar is watching."""
    await mock.prompt(session_id, "go")
    await wait_for(lambda: mock.state.sessions[session_id]["time"].get("idle") is not None)


# -- finished during the outage -------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_that_finished_during_the_outage_reads_completed_with_the_answer(tmp_path: Path) -> None:
    scenario = _scenario(turns=[hold_turn(), text_turn("the answer")])
    async with _torn_down_mid_turn(tmp_path, scenario) as (mock, cfg, app1, task_id, session_id):
        await _finish_turn_during_the_outage(mock, session_id)
        async with _resumed(mock, cfg, app1) as (sidecar, _app):
            task = await sidecar.result("GetTask", {"id": task_id})
            assert task["status"]["state"] == "TASK_STATE_COMPLETED"
            assert _answer_text(task) == "the answer"


@pytest.mark.asyncio
async def test_a_failed_turn_during_the_outage_reads_failed(tmp_path: Path) -> None:
    scenario = _scenario(message_outcome="failed", turns=[hold_turn(), text_turn("no answer")])
    async with _torn_down_mid_turn(tmp_path, scenario) as (mock, cfg, app1, task_id, session_id):
        await _finish_turn_during_the_outage(mock, session_id)
        async with _resumed(mock, cfg, app1) as (sidecar, _app):
            task = await sidecar.result("GetTask", {"id": task_id})
            assert task["status"]["state"] == "TASK_STATE_FAILED"


@pytest.mark.asyncio
async def test_an_interrupted_turn_during_the_outage_reads_canceled(tmp_path: Path) -> None:
    scenario = _scenario(message_outcome="interrupted", turns=[hold_turn(), text_turn("no answer")])
    async with _torn_down_mid_turn(tmp_path, scenario) as (mock, cfg, app1, task_id, session_id):
        await _finish_turn_during_the_outage(mock, session_id)
        async with _resumed(mock, cfg, app1) as (sidecar, _app):
            task = await sidecar.result("GetTask", {"id": task_id})
            assert task["status"]["state"] == "TASK_STATE_CANCELED"


@pytest.mark.asyncio
async def test_a_turn_without_a_terminal_marker_never_becomes_a_false_success(tmp_path: Path) -> None:
    scenario = _scenario(idle_message=False, turns=[hold_turn(), text_turn("no marker")])
    async with _torn_down_mid_turn(tmp_path, scenario) as (mock, cfg, app1, task_id, session_id):
        await _finish_turn_during_the_outage(mock, session_id)
        async with _resumed(mock, cfg, app1) as (sidecar, app2):
            task = await sidecar.result("GetTask", {"id": task_id})
            assert task["status"]["state"] == "TASK_STATE_WORKING"
        app3 = await restart_sidecar(cfg, app2)
        async with serving(app3, mock) as sidecar3:
            await mock.wait_for_stream()
            task = await sidecar3.result("GetTask", {"id": task_id})
            assert task["status"]["state"] == "TASK_STATE_WORKING"


@pytest.mark.asyncio
async def test_an_errored_assistant_message_is_a_failure_signal(tmp_path: Path) -> None:
    errored_turn = Turn(
        steps=[
            Step(
                events=[
                    {"type": "session.text.ended", "data": {"text": "boom", "finish": "error"}},
                    {"type": "session.execution.succeeded", "data": {}},
                ]
            )
        ]
    )
    scenario = _scenario(idle_message=False, turns=[hold_turn(), errored_turn])
    async with _torn_down_mid_turn(tmp_path, scenario) as (mock, cfg, app1, task_id, session_id):
        await _finish_turn_during_the_outage(mock, session_id)
        async with _resumed(mock, cfg, app1) as (sidecar, _app):
            task = await sidecar.result("GetTask", {"id": task_id})
            assert task["status"]["state"] == "TASK_STATE_FAILED"


# -- pending permission -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_pending_permission_survives_a_restart(tmp_path: Path) -> None:
    scenario = _scenario(turns=[permission_turn("Run ls?")])
    async with mock_oc(scenario) as mock:
        cfg = make_config(mock.url, persistence=PersistenceConfig(path=str(tmp_path / "tasks.db")))
        app1 = await build_sidecar(cfg)
        async with serving(app1, mock) as sidecar:
            await mock.wait_for_stream()
            task = _task_of(await sidecar.result("SendMessage", {"message": _message("run ls")}))
            assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
            task_id = task["id"]
            context_id = task["contextId"]
            session_id = mock.state.prompts[0]["session_id"]
        async with _resumed(mock, cfg, app1) as (sidecar, _app):
            read_back = await sidecar.result("GetTask", {"id": task_id})
            assert read_back["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
            assert "Run ls?" in _status_text(read_back)

            # The client of a resumed task knows its context id from round 1
            # and answers with the decision part of the live flow.
            send = asyncio.create_task(
                sidecar.result(
                    "SendMessage",
                    {
                        "message": {
                            "role": "ROLE_USER",
                            "messageId": "msg-client-2",
                            "taskId": task_id,
                            "contextId": context_id,
                            "parts": [{"data": {"decision": "allow-once"}}],
                        }
                    },
                )
            )
            # The reply itself can end the turn: the resumed consumer has its
            # queue in place before the reply, so the terminal execution event
            # cannot fall into a gap between the reply and the subscribe.
            await wait_for(lambda: bool(mock.state.permission_replies))
            await wait_for(lambda: mock.state.sessions[session_id]["time"].get("idle") is not None)
            resumed = _task_of(await asyncio.wait_for(send, timeout=15))
            assert resumed["status"]["state"] == "TASK_STATE_COMPLETED"


# -- still running at boot --------------------------------------------------


@pytest.mark.asyncio
async def test_a_turn_still_running_at_boot_streams_into_the_store(tmp_path: Path) -> None:
    scenario = _scenario(turns=[hold_turn(), text_turn("late answer")])
    async with _torn_down_mid_turn(tmp_path, scenario) as (mock, cfg, app1, task_id, session_id):
        async with _resumed(mock, cfg, app1) as (sidecar, _app):
            # The resumed sidecar is subscribed: the remaining events arrive live.
            await mock.prompt(session_id, "go")
            task = await _wait_for_task_state(sidecar, task_id, "TASK_STATE_COMPLETED")
            assert _answer_text(task) == "late answer"


@pytest.mark.asyncio
async def test_cancel_interrupts_a_recovered_binding(tmp_path: Path) -> None:
    scenario = _scenario(turns=[hold_turn()])
    async with _torn_down_mid_turn(tmp_path, scenario) as (mock, cfg, app1, task_id, session_id):
        async with _resumed(mock, cfg, app1) as (sidecar, _app):
            result = _task_of(await sidecar.result("CancelTask", {"id": task_id}))
            assert result["status"]["state"] == "TASK_STATE_CANCELED"
            # The cancel routed through the executor: the interrupt was sent
            # inside the CancelTask call itself.
            assert session_id in mock.state.interrupts
            read_back = await sidecar.result("GetTask", {"id": task_id})
            assert read_back["status"]["state"] == "TASK_STATE_CANCELED"


@pytest.mark.asyncio
async def test_an_observation_failure_leaves_the_binding_untouched(tmp_path: Path) -> None:
    scenario = _scenario(turns=[hold_turn()])
    async with _torn_down_mid_turn(tmp_path, scenario) as (mock, cfg, app1, task_id, session_id):
        mock.state.sessions.pop(session_id)
        async with _resumed(mock, cfg, app1) as (sidecar, _app):
            task = await sidecar.result("GetTask", {"id": task_id})
            assert task["status"]["state"] == "TASK_STATE_WORKING"


# -- the missing task row ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_missing_task_row_marks_the_binding_terminal(tmp_path: Path) -> None:
    scenario = _scenario(turns=[hold_turn(), text_turn("gone")])
    db = tmp_path / "tasks.db"
    async with _torn_down_mid_turn(tmp_path, scenario) as (mock, cfg, app1, task_id, session_id):
        await _finish_turn_during_the_outage(mock, session_id)
        with contextlib.closing(sqlite3.connect(db)) as conn:
            conn.execute("DELETE FROM tasks WHERE id = ?", (task_id,))
            conn.commit()
        async with _resumed(mock, cfg, app1) as (sidecar, _app):
            response = await sidecar.rpc("GetTask", {"id": task_id})
            assert response.json()["error"]["code"] == -32001
            with contextlib.closing(sqlite3.connect(db)) as conn:
                row = conn.execute("SELECT state FROM task_bindings WHERE task_id = ?", (task_id,)).fetchone()
            assert row is not None
            assert row[0] in TERMINAL_STATES
