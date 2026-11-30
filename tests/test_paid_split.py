"""The paid/free split of the live drift guard.

The two prompt-spending live tests must never be collected by the free
selection - that is what keeps the free CI at $0.
"""

import subprocess
import sys
from pathlib import Path

#: The live drift guard - the module whose split is guarded.
LIVE_MODULE = "tests/test_live_oc.py"

#: The repository root - pytest runs from there so the node ids stay relative.
REPO_ROOT = Path(__file__).resolve().parent.parent


def _collect(marker: str) -> list[str]:
    """The node ids the marker expression collects from the live module."""
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "-q",
            "-p",
            "no:cacheprovider",
            "-o",
            "addopts=",
            "-m",
            marker,
            LIVE_MODULE,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return [line.strip() for line in result.stdout.splitlines() if line.strip().startswith(f"{LIVE_MODULE}::")]


def test_the_paid_tests_are_collected_only_by_the_paid_selection() -> None:
    """Exactly two live tests spend tokens - the free selection never sees them."""
    paid = _collect("live and paid")
    free = _collect("live and not paid")
    assert len(paid) == 2, paid
    assert len(free) == 10, free
    assert not set(paid) & set(free)
