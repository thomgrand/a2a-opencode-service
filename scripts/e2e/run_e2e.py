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

#: The conformance image: the e2e image plus the conformance config. The
#: deployment image stays free of conformance material - the CI builds this
#: one on top of it.
IMAGE_TCK = "a2a-opencode:e2e-tck"

#: The config of the conformance image - the sidecar reads it when the
#: container points at it.
TCK_CONFIG = "/etc/a2a-opencode/tck.yaml"

#: The agent the demo config publishes.
AGENT = "a2a-demo"

#: How long the container may take to become healthy.
READY_TIMEOUT = 180.0

#: The conformance TCK of the A2A project.
TCK_REPO = "https://github.com/a2aproject/a2a-tck.git"

#: The branch of the TCK the gate runs. ``main`` is the only living branch
#: - it carries the push-notification, HTTP+JSON and agent-card suites and
#: the 1.0.1 media-type checks. A moving ref means an upstream change can
#: redden the gate without our involvement: that is conformance drift
#: detection, and pinning to a commit SHA is a one-line change.
TCK_REF = "main"

# WARNING — DEFERRED CONFORMANCE REQUIREMENTS (gate exceptions).
# A TCK test may ONLY be listed here while an OPEN issue in
# thomgrand/a2a-opencode-dev plans the missing feature. Every entry MUST
# carry a "# TODO(#N): <what is deferred>" comment linking that issue and
# MUST be removed the moment the feature lands. A failing test with NO
# open issue is NOT allowed here — it stays in the gate and fails the
# build. The TCK's own capability skips (card-declared capabilities,
# unconfigured transports) are the SUT honestly declaring what it
# supports — they are NOT gate exceptions and never belong here.
# The entries are exact pytest node ids, e.g.
# "tests/compatibility/jsonrpc/test_error_codes.py::TestX::test_y"
DEFERRED_REQUIREMENTS: list[str] = [
    # TODO(#9): the sidecar does not enforce the media types the agent card
    # declares - the card modes and the file intake can contradict each
    # other, so the server accepts parts it never advertised.
    "tests/compatibility/core_operations/test_requirements.py::test_must_requirement[CORE-SEND-003-jsonrpc]",
    # TODO(#9): the sidecar does not enforce the media types the agent card
    # declares - the card modes and the file intake can contradict each
    # other, so the server accepts parts it never advertised.
    "tests/compatibility/core_operations/test_requirements.py::test_must_requirement[CORE-SEND-003-http_json]",
    # TODO(#9): the same media-type gap over the REST binding - the sidecar
    # accepts a part whose media type the agent card does not advertise.
    "tests/compatibility/http_json/test_http_status.py::TestHttpJsonStatusCodes::test_content_type_not_supported_returns_expected_error",
]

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


def build_tck_image() -> None:
    """Build the conformance image on top of the e2e image."""
    subprocess.run(
        [*docker_command(), "build", "-f", "docker/Dockerfile.tck", "-t", IMAGE_TCK, "."],
        check=True,
        cwd=ROOT,
    )


def start_container(port: int, tck: bool = False) -> str:
    """Start the container with the published port; return its name."""
    name = f"a2a-opencode-e2e-{os.getpid()}"
    # The key is handed over by value, not by name: on Windows the docker
    # CLI lives in WSL, which does not pass the Windows environment into the
    # container unless WSLENV says so. A container without a key answers
    # every prompt with "Free usage limit reached".
    command = [
        *docker_command(),
        "run",
        "-d",
        "--name",
        name,
        "-e",
        f"OPENROUTER_API_KEY={os.environ['OPENROUTER_API_KEY']}",
        "-e",
        # The card must advertise a reachable address: the container
        # listens on every interface but is published on a random
        # loopback port.
        f"A2A_PUBLIC_URL=http://127.0.0.1:{port}",
    ]
    if tck:
        # The conformance suite needs deterministic answers: the sidecar
        # answers the scripted message ids with canned updates. The switch is
        # environment-only and off by default - the image ships without it.
        command += ["-e", "A2A_COMPAT_TCK_SUT=true"]
        # The conformance image carries its own config: push is on there,
        # with the webhook receiver on the host as the only allowed target.
        command += ["-e", f"A2A_CONFIG={TCK_CONFIG}"]
        if sys.platform != "win32":
            # Linux/CI docker has no built-in host.docker.internal; map it to
            # the host gateway. Docker Desktop (Windows/macOS) already provides
            # the name, and overriding it with host-gateway can break it.
            command += ["--add-host", "host.docker.internal:host-gateway"]
    command += [
        "-p",
        f"127.0.0.1:{port}:8080",
        IMAGE_TCK if tck else IMAGE,
    ]
    subprocess.run(command, check=True)
    return name


def wait_for_health(base_url: str, timeout: float = READY_TIMEOUT) -> None:
    """Poll the health probe until it answers - never a fixed sleep."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with urllib.request.urlopen(f"{base_url}/healthz", timeout=3) as response:
                if response.status == 200:
                    return
        except urllib.error.URLError, OSError:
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
    with tempfile.TemporaryDirectory() as workdir:
        work = Path(workdir)
        checkout = work / "tck"
        checkout.mkdir()
        subprocess.run(["git", "clone", "--depth", "1", "--branch", TCK_REF, TCK_REPO, str(checkout)], check=True)
        # The TCK gets its own venv: its dependencies (grpcio, protobuf, ...)
        # must not shift the versions the sidecar is pinned to.
        venv = work / "venv"
        subprocess.run(["uv", "venv", "--python", "3.15", str(venv)], check=True)
        python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        # A uv venv has no importable pip - uv installs into it directly.
        # `uv pip install` ignores uv.lock: the TCK's dependency set floats
        # with its own pyproject, not with a lock file.
        subprocess.run(["uv", "pip", "install", "--python", str(python), "-e", str(checkout)], check=True)
        command = [
            str(python),
            str(checkout / "run_tck.py"),
            "--sut-host",
            f"{base_url}/a2a/{AGENT}",
            "--transport",
            "jsonrpc,http_json",
        ]
        # The runner forwards the extra pytest arguments after "--".
        # --webhook-host is a forwarded pytest option (the TCK's webhook
        # receiver must reach the host), the deselects drop the deferred
        # conformance requirements from the gate.
        pytest_args = ["--webhook-host=host.docker.internal"]
        pytest_args += [f"--deselect={node_id}" for node_id in DEFERRED_REQUIREMENTS]
        command += ["--", *pytest_args]
        result = subprocess.run(command, cwd=checkout)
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
        if args.tck:
            # The conformance image is a layer on top of the e2e image, so it
            # needs the base - a --no-build run reuses the local one.
            build_tck_image()
        container = start_container(port, tck=args.tck)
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
