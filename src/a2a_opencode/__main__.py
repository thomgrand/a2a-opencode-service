"""The ``a2a-opencode`` entrypoint.

Loads the configuration, probes the OpenCode server, publishes the matching
agents and serves them over HTTP.
"""

import asyncio
import logging
import re
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, NoReturn

import typer
import uvicorn
from a2a.server.owner_resolver import resolve_user_scope
from a2a.server.tasks import DatabaseTaskStore
from a2a.types import AgentCard

from .cards import FALLBACK_MODES, build_card, resolve_modes, truthful_input_modes
from .config import AppConfig, agent_matches, load_config
from .executor import OcAgentExecutor
from .oc.client import OcClient, OcError
from .oc.eventbus import OcEventBus
from .registry import TaskRegistry
from .server import build_app

logger = logging.getLogger("a2a_opencode")

#: The oldest OpenCode this sidecar supports.
MIN_OC_VERSION = (2, 3, 0)

#: The newest OpenCode this build vouches for - the maintainer-owned
#: compatibility baseline. The CI-only ``LAST_TESTED_OC_VERSION`` marker is a
#: separate dedup flag and never decides what this sidecar accepts.
SUPPORTED_OC_VERSION = (2, 4, 5)

#: The version string of an OpenCode build, e.g. ``2.3.0`` or ``2.3.0-beta``.
VERSION_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def _fail(reason: str) -> NoReturn:
    """Abort with the supervisor's config-error exit code."""
    print(f"config error: {reason}", file=sys.stderr)
    raise typer.Exit(code=2)


def _parse_version(version: str) -> tuple[int, int, int] | None:
    """The leading ``major.minor.patch`` triple of a version string."""
    match = VERSION_RE.match(version)
    if match is None:
        return None
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _check_version(version: str) -> None:
    """Gate on the OpenCode version this sidecar was written against."""
    parsed = _parse_version(version)
    if parsed is None:
        _fail(f"cannot parse the OpenCode version {version!r}")
    if parsed < MIN_OC_VERSION:
        _fail(
            f"OpenCode {version} is not supported - this sidecar needs "
            f">={MIN_OC_VERSION[0]}.{MIN_OC_VERSION[1]}.{MIN_OC_VERSION[2]}"
        )
    if parsed > SUPPORTED_OC_VERSION:
        logger.warning(
            "OpenCode %s is newer than the supported baseline %s - CI tests the latest, "
            "but the maintainers have not moved the baseline; the sidecar proceeds anyway",
            version,
            ".".join(str(part) for part in SUPPORTED_OC_VERSION),
        )


def _select_agents(agents: list[dict[str, Any]], patterns: list[str]) -> list[dict[str, Any]]:
    """The agents to publish: matching, not hidden, not a subagent."""
    selected = []
    for agent in agents:
        if agent.get("hidden") is True:
            continue
        if str(agent.get("mode", "")) == "subagent":
            continue
        if not agent_matches(agent, patterns):
            continue
        selected.append(agent)
    return selected


async def _resolve_root_card(oc: OcClient, cards: dict[str, AgentCard], root: bool) -> AgentCard | None:
    """The card served at ``/.well-known/agent-card.json``.

    The OpenCode default agent wins; without one the first published agent
    (by sorted id) does. An empty published set has no root card.
    """
    if root:
        return next(iter(cards.values()), None)
    default_agent: str | None = None
    try:
        config = await oc.config_get()
    except OcError as exc:
        logger.warning("cannot read the OpenCode config: %s", exc)
    else:
        raw = config.get("default_agent")
        default_agent = str(raw) if raw else None
    if default_agent and default_agent in cards:
        return cards[default_agent]
    if not cards:
        return None
    return cards[sorted(cards)[0]]


async def _agent_list(
    oc: OcClient,
    directory: str,
    *,
    expected: set[str] | None = None,
    settle: float = 1.0,
    timeout: float = 30.0,
) -> list[dict[str, Any]]:
    """The agent list of OpenCode, once it stopped changing.

    OpenCode loads its configuration asynchronously: the first answer of
    ``GET /api/agent`` can miss the agents of the config file. The list is
    therefore polled until two consecutive answers agree and every agent the
    configuration declares is in it.
    """
    wanted = expected or set()
    deadline = time.monotonic() + timeout
    previous: list[tuple[str, str, Any]] | None = None
    while True:
        agents = await oc.agent_list(directory)
        keys = [(str(agent.get("id", "")), str(agent.get("mode", "")), agent.get("hidden")) for agent in agents]
        missing = wanted - {key[0] for key in keys}
        # An empty list that merely stabilized is not an answer: OpenCode
        # warms its agents up asynchronously and may answer `data: []` twice.
        if agents and not missing and keys == previous:
            return agents
        previous = keys
        if time.monotonic() > deadline:
            if missing:
                # A partial agent set is worse than none: the client would
                # find an agent card that answers 404.
                _fail(f"the OpenCode agent list never showed the configured agents: {', '.join(sorted(missing))}")
            logger.warning("the OpenCode agent list never settled - publishing the last answer")
            return agents
        await asyncio.sleep(settle)


async def _declared_agents(oc: OcClient) -> set[str]:
    """The agent ids the OpenCode configuration declares."""
    try:
        return await oc.config_agents()
    except OcError as exc:
        logger.warning("cannot read the OpenCode config: %s", exc)
        return set()


async def _prepare(
    cfg: AppConfig,
    *,
    agent_settle: float = 1.0,
    agent_timeout: float = 30.0,
    heartbeat_clock: Callable[[], float] | None = None,
) -> tuple[dict[str, AgentCard], dict[str, OcAgentExecutor], OcEventBus, OcClient, AgentCard | None]:
    """Probe OpenCode, publish the agents and wire the components."""
    oc = OcClient(cfg.config.oc.url or "", cfg.secrets.oc_password.get_secret_value())
    try:
        info = await oc.info_get()
    except OcError as exc:
        _fail(f"cannot reach the OpenCode server at {cfg.config.oc.url}: {exc}")
    version = str(info.get("version", ""))
    _check_version(version)

    agents = await _agent_list(
        oc,
        cfg.config.sessions.cwd,
        expected=await _declared_agents(oc),
        settle=agent_settle,
        timeout=agent_timeout,
    )
    selected = _select_agents(agents, cfg.config.agents.patterns)
    if not selected:
        logger.warning("no OpenCode agent matched - serving an empty index")

    public_url = cfg.config.server.public_url or ""
    auth_enabled = bool(cfg.secrets.api_keys)
    modes = await resolve_modes(oc, selected, cfg.config.sessions.cwd)
    cards: dict[str, AgentCard] = {}
    executors: dict[str, OcAgentExecutor] = {}
    bus = OcEventBus(oc)
    for agent in selected:
        agent_id = str(agent.get("id", ""))
        if not agent_id:
            continue
        # In the root layout the single agent is mounted at the root itself.
        agent_path = "" if cfg.root else f"/a2a/{agent_id}"
        input_modes, output_modes = modes.get(agent_id, (list(FALLBACK_MODES), list(FALLBACK_MODES)))
        truthful = truthful_input_modes(input_modes, files_enabled=cfg.config.files.enabled)
        cards[agent_id] = build_card(
            agent,
            public_url=public_url,
            agent_path=agent_path,
            auth_enabled=auth_enabled,
            v03_compat=cfg.config.compat.v03,
            server_version=version,
            push_enabled=cfg.config.push.enabled,
            input_modes=truthful,
            output_modes=output_modes,
            card_metadata=cfg.config.card,
        )
        # With persistence every agent shares the engine but keeps its own
        # store; the owner resolver prefixes the agent so a task of one agent
        # is invisible through another's endpoint.
        registry = TaskRegistry(cfg.persistence.bindings) if cfg.persistence else TaskRegistry()
        store: DatabaseTaskStore | None = None
        if cfg.persistence is not None:
            store = DatabaseTaskStore(
                cfg.persistence.engine,
                owner_resolver=lambda ctx, a=agent_id: f"{a}:{resolve_user_scope(ctx)}",
            )
            cfg.persistence.task_stores[agent_id] = store
        executors[agent_id] = OcAgentExecutor(
            agent_id,
            oc,
            bus,
            registry,
            cfg.config,
            input_modes=tuple(truthful),
            store=store,
            persistence=cfg.persistence,
            tck_sut=cfg.tck_sut,
            tck_hold_seconds=cfg.tck_hold_seconds,
            heartbeat_clock=heartbeat_clock,
        )
        bus.register_reconciler(executors[agent_id].reconcile)

    if cfg.root and len(cards) != 1:
        _fail(f"--root needs exactly one published agent, got {len(cards)}")

    root_card = await _resolve_root_card(oc, cards, cfg.root)
    return cards, executors, bus, oc, root_card


app = typer.Typer(add_completion=False)


@app.command()
def serve(
    config: Path | None = typer.Option(None, "--config", "-c", help="Path of the yaml config file."),
    root: bool = typer.Option(False, "--root", help="Publish a single agent's card and RPC at the root."),
    host: str | None = typer.Option(None, "--host", help="Override the listen host."),
    port: int | None = typer.Option(None, "--port", help="Override the listen port."),
    public_url: str | None = typer.Option(None, "--public-url", help="Override the advertised agent card URL."),
    api_key: list[str] | None = typer.Option(
        None, "--api-key", help="Inbound bearer key (repeatable, replaces the env list)."
    ),
) -> None:
    """Serve the OpenCode agents over the A2A protocol."""
    logging.basicConfig(level=logging.INFO)
    cfg = load_config(config, root=root, host=host, port=port, public_url=public_url, api_keys=api_key)
    # The OpenCode client belongs to the event loop that serves the requests:
    # one loop for the probe and the server, so its connection pool stays
    # usable.
    asyncio.run(_serve(cfg))


def server_config(cfg: AppConfig, application: Any) -> uvicorn.Config:
    """The uvicorn configuration of the sidecar - with the optional TLS pair."""
    return uvicorn.Config(
        application,
        host=cfg.config.server.host,
        port=cfg.config.server.port,
        log_level="info",
        ssl_certfile=cfg.tls_certfile,
        ssl_keyfile=cfg.tls_keyfile,
    )


async def _serve(cfg: AppConfig) -> None:
    """Probe OpenCode, build the app and serve it - in one event loop."""
    cards, executors, bus, oc, root_card = await _prepare(cfg)
    application = build_app(cfg, cards, executors, bus, oc, root_card=root_card)
    server = uvicorn.Server(server_config(cfg, application))
    fatal: list[str] = []

    def _on_fatal(reason: str) -> None:
        """The event stream died: shut the server down and fail the process."""
        fatal.append(reason)
        server.should_exit = True

    bus.on_fatal = _on_fatal
    await server.serve()
    if fatal:
        # The supervisor contract: a self-exit is a failure of the service.
        raise SystemExit(1)


def main() -> None:
    """The console-script entry point."""
    app()


if __name__ == "__main__":
    main()
