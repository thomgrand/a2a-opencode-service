"""The orphaned-file sweep at startup.

A crash can leave task directories behind; the lifespan sweeps them away
and leaves stray files that are not task directories alone. A restart that
recovers persisted bindings instead keeps the directories those recovered
tasks own - only the orphans go.
"""

import asyncio
import base64
import hashlib
import json
from pathlib import Path

import pytest

from a2a_opencode.config import FilesConfig, PersistenceConfig
from tests.conftest import (
    Sidecar,
    build_sidecar,
    make_config,
    make_sidecar,
    mock_oc,
    restart_sidecar,
    serving,
    wait_for,
)
from tests.mock_oc.app import Scenario, hold_turn

AGENTS = [{"id": "build", "name": "Build", "mode": "all"}]


@pytest.mark.asyncio
async def test_the_sidecar_lifespan_sweeps_orphaned_directories(tmp_path: Path) -> None:
    """The sweep runs when the sidecar starts: task directories go, stray files stay."""
    files_dir = tmp_path / ".a2a-files"
    files_dir.mkdir()
    orphans = [files_dir / "0123456789abcdef", files_dir / "fedcba9876543210"]
    for orphan in orphans:
        orphan.mkdir()
        (orphan / "part-1.bin").write_bytes(b"data")
    stray = files_dir / "stray.txt"
    stray.write_text("keep me", encoding="utf-8")

    async with make_sidecar(
        Scenario(agents=AGENTS, default_agent="build"), files=FilesConfig(enabled=True, dir=str(files_dir))
    ):
        for orphan in orphans:
            assert not orphan.exists()
        assert stray.exists()


def _raw_part(payload: bytes, *, media_type: str = "image/png", filename: str = "circle.png") -> dict[str, object]:
    """An inline file part in the JSON-RPC wire shape."""
    return {
        "raw": base64.b64encode(payload).decode("ascii"),
        "mediaType": media_type,
        "filename": filename,
    }


def _kind(event: dict[str, object]) -> str:
    """The kind of a streamed A2A event."""
    result = event.get("result")
    return "status-update" if isinstance(result, dict) and "statusUpdate" in result else ""


async def _start_a_held_task(sidecar: Sidecar, message: dict[str, object]) -> tuple[str, asyncio.Task]:
    """Start a turn that never terminates.

    Returns the task id and the reader task that keeps the event stream
    open - the caller closes it.
    """
    payload = {"jsonrpc": "2.0", "id": 1, "method": "SendStreamingMessage", "params": {"message": message}}
    found: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def _read() -> None:
        async with sidecar.client.stream("POST", "/a2a/build/", json=payload, headers={"A2A-Version": "1.0"}) as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[len("data:") :])
                if _kind(event) == "status-update" and not found.done():
                    found.set_result(event["result"]["statusUpdate"]["taskId"])  # type: ignore[index]

    reader = asyncio.create_task(_read())
    task_id = await asyncio.wait_for(found, timeout=15)
    return task_id, reader


@pytest.mark.asyncio
async def test_a_restart_keeps_the_directories_of_recovered_tasks(tmp_path: Path) -> None:
    """The startup sweep removes orphans but leaves the directories of recovered tasks.

    The turn stays open while the successor app boots - exactly the state a
    crashed run leaves behind: the binding row reads WORKING, the directory
    of its files is still there and the orphan next to it is not. Exiting
    the first serving block ends the turn and would clean the directory, so
    the restart happens while the first app still serves the held round.
    """
    files_dir = tmp_path / "files"
    files_dir.mkdir()
    db = tmp_path / "tasks.db"
    scenario = Scenario(agents=AGENTS, default_agent="build", turns=[hold_turn()])
    async with mock_oc(scenario) as mock:
        cfg = make_config(
            mock.url,
            persistence=PersistenceConfig(path=str(db)),
            files=FilesConfig(enabled=True, dir=str(files_dir)),
            cwd=tmp_path,
        )
        app1 = await build_sidecar(cfg)
        async with serving(app1, mock) as sidecar:
            await mock.wait_for_stream()
            message = {
                "role": "ROLE_USER",
                "messageId": "msg-client-sweep",
                "parts": [{"text": "hold"}, _raw_part(b"bytes", media_type="text/plain")],
            }
            task_id, reader = await _start_a_held_task(sidecar, message)
            task_dir = files_dir / hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]
            await wait_for(task_dir.exists)
            orphan = files_dir / "0123456789abcdef"
            orphan.mkdir()
            (orphan / "x.bin").write_bytes(b"x")

            # The successor app takes over while the held round is live: the
            # same SQLite file, the same mock OpenCode, a fresh engine.
            app2 = await restart_sidecar(cfg, app1)
            async with serving(app2, mock):
                await mock.wait_for_stream()
                assert not orphan.exists()
                assert task_dir.exists()

            reader.cancel()
            try:
                await reader
            except asyncio.CancelledError:
                pass
