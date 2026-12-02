"""The orphaned-file sweep at startup.

A crash can leave task directories behind; the lifespan sweeps them away
and leaves stray files that are not task directories alone.
"""

from pathlib import Path

import pytest

from tests.conftest import make_sidecar
from tests.mock_oc.app import Scenario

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

    async with make_sidecar(Scenario(agents=AGENTS, default_agent="build"), files_enabled=True, files_dir=str(files_dir)):
        for orphan in orphans:
            assert not orphan.exists()
        assert stray.exists()
