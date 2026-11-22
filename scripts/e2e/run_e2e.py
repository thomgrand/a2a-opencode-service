"""Build, run and tear down the e2e container.

    python scripts/e2e/run_e2e.py            # build, run, test, tear down
    python scripts/e2e/run_e2e.py --no-build # reuse the image
    python scripts/e2e/run_e2e.py --tck      # also run the A2A conformance TCK

The container is always removed - also when the run fails.
"""

import argparse
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

#: The image the e2e suite runs.
IMAGE = "a2a-opencode:e2e"

#: The agent the demo config publishes.
AGENT = "a2a-demo"

#: How long the container may take to become healthy.
READY_TIMEOUT = 180.0

#: The conformance TCK of the A2A project.
TCK_REPO = "https://github.com/a2aproject/a2a-tck.git"

#: The root of the repository (the docker build context).
ROOT = Path(__file__).resolve().parents[2]


def docker_command() -> list[str]:
    """The docker command of this host - WSL on Windows."""
    override = os.environ.get("DOCKER_CMD")
    if override:
        return override.split()
    if sys.platform == "win32":
        return ["wsl", "/usr/bin/docker"]
    return ["docker"]


def free_port() -> int:
    """A free port of the loopback interface."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def build() -> None:
    """Build the e2e image."""
    subprocess.run([*docker_command(), "build", "-t", IMAGE, "."], check=True, cwd=ROOT)


def start_container(port: int) -> str:
    """Start the container with the published port; return its name."""
    name = f"a2a-opencode-e2e-{os.getpid()}"
    # The key is handed over by value, not by name: on Windows the docker
    # CLI lives in WSL, which does not pass the Windows environment into the
    # container unless WSLENV says so. A container without a key answers
    # every prompt with "Free usage limit reached".
    subprocess.run(
        [
            *docker_command(),
            "run",
            "-d",
            "--name",
            name,
            "-e",
            f"OPENROUTER_API_KEY={os.environ['OPENROUTER_API_KEY']}",
            "-p",
            f"127.0.0.1:{port}:8080",
            IMAGE,
        ],
        check=True,
    )
    return name


def wait_for_health(base_url: str, timeout: float = READY_TIMEOUT) -> None:
    """Poll the health probe until it answers - never a fixed sleep."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(f"{base_url}/healthz", timeout=3) as response:
                if response.status == 200:
                    return
        except (urllib.error.URLError, OSError):
            pass
        if time.monotonic() > deadline:
            raise TimeoutError("the container did not become healthy in time")
        time.sleep(1)


def run_tests(base_url: str) -> int:
    """Run the e2e pytest suite against the running container."""
    env = {**os.environ, "E2E_BASE_URL": base_url, "E2E_AGENT": AGENT}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", str(Path(__file__).with_name("test_e2e.py")), "-m", "e2e", "-v"],
        env=env,
        cwd=ROOT,
    )
    return result.returncode


def run_tck(base_url: str) -> int:
    """Clone and run the A2A conformance TCK against the running container."""
    with tempfile.TemporaryDirectory() as checkout:
        subprocess.run(["git", "clone", "--depth", "1", TCK_REPO, checkout], check=True)
        subprocess.run([sys.executable, "-m", "pip", "install", "-e", checkout], check=True)
        result = subprocess.run(
            [
                sys.executable,
                str(Path(checkout) / "run_tck.py"),
                "--sut-host",
                f"{base_url}/a2a/{AGENT}",
                "--transport",
                "jsonrpc",
            ],
            cwd=checkout,
        )
        return result.returncode


def main() -> int:
    """Build, run, test and tear down - the container never survives."""
    parser = argparse.ArgumentParser(description="Run the docker e2e suite.")
    parser.add_argument("--no-build", action="store_true", help="reuse the existing image")
    parser.add_argument("--tck", action="store_true", help="also run the A2A conformance TCK")
    args = parser.parse_args()

    if not os.environ.get("OPENROUTER_API_KEY"):
        print("OPENROUTER_API_KEY must be set - the demo agent needs a model", file=sys.stderr)
        return 2

    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    container = ""
    code = 1
    try:
        if not args.no_build:
            build()
        container = start_container(port)
        wait_for_health(base_url)
        code = run_tests(base_url)
        if args.tck:
            code = run_tck(base_url) or code
    finally:
        if container:
            if code:
                subprocess.run([*docker_command(), "logs", container], check=False)
            subprocess.run([*docker_command(), "rm", "-f", container], check=False)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
