"""The doc tables of the site.

zensical renders the pages with its macros extension; this pluglet turns the
code into the markdown tables the pages show. The tables are generated, so they
cannot drift from the code they describe.
"""

import asyncio
from functools import cache
from typing import Any, Literal, get_args, get_origin

import typer
import typer.core
import yaml
from pydantic import BaseModel, SecretStr
from pydantic.fields import FieldInfo
from starlette.routing import Route

from a2a_opencode.__main__ import app
from a2a_opencode.cards import build_card
from a2a_opencode.config import ENV_VARS, AppConfig, Config, Secrets
from a2a_opencode.executor import OcAgentExecutor
from a2a_opencode.oc.client import OcClient
from a2a_opencode.oc.eventbus import OcEventBus
from a2a_opencode.registry import TaskRegistry
from a2a_opencode.server import build_app

#: The agent of the throwaway app the route table is read from.
DUMMY_AGENT = "docs-agent"

#: The routes FastAPI adds on its own - not part of the sidecar's surface.
BUILTIN_ROUTES = frozenset({"/openapi.json", "/docs", "/docs/oauth2-redirect", "/redoc"})

#: The endpoint that only answers 404 - the index has no POST method. It would
#: contradict the root layout, where ``POST /`` is the JSON-RPC route.
SKIPPED_ENDPOINTS = frozenset({"index_post"})

#: The purposes of the A2A SDK's own endpoints. Their docstrings are prose;
#: the table keeps the tone of the sidecar's one-liners.
PURPOSE_OVERRIDES = {
    "/a2a/<agent-id>/.well-known/agent-card.json": "The public agent card of this agent.",
    "/a2a/<agent-id>/": "The JSON-RPC endpoint of this agent.",
}


def _cell(value: str) -> str:
    """One table cell - a pipe would end the cell."""
    return value.replace("|", "\\|")


def _table(headers: list[str], rows: list[list[str]]) -> str:
    """Render a markdown table."""
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    lines += ["| " + " | ".join(_cell(cell) for cell in row) + " |" for row in rows]
    return "\n".join(lines)


def _pydantic_table(infos: dict[str, FieldInfo]) -> str:
    return _table(
        ["Key", "Type", "Default", "Description"],
        [[key, _type_name(field.annotation), _default(field), field.description or ""] for key, field in infos.items()],
    )


def _value(value: Any) -> str:
    """Render a value the way the yaml config spells it."""
    text = yaml.safe_dump(value, default_flow_style=True).strip()
    return text.removesuffix("\n...").strip()


def _type_name(annotation: object) -> str:
    """The name of an annotation, as the config table shows it."""
    if get_origin(annotation) is Literal:
        return " | ".join(f"`{arg}`" for arg in get_args(annotation))
    if isinstance(annotation, type):
        return annotation.__name__
    return str(annotation).replace("typing.", "")


def _default(field: FieldInfo) -> str:
    """The default of a field, as the config table shows it."""
    if field.is_required():
        return "required"
    return _value(field.get_default(call_default_factory=True))


def _leaves(model: type[BaseModel], prefix: str = "") -> dict[str, FieldInfo]:
    """The leaf fields of a model, with their dotted key path."""
    leaves: dict[str, FieldInfo] = {}
    for name, field in model.model_fields.items():
        key = f"{prefix}{name}"
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            leaves |= _leaves(annotation, f"{key}.")
        else:
            leaves.update({key: field})
    return leaves


@cache
def _routes() -> list[tuple[str, str, str]]:
    """The routes of the sidecar - read from the app the runtime builds."""
    cfg = AppConfig(config=Config(), secrets=Secrets(oc_password=SecretStr("docs")))
    oc = OcClient("http://127.0.0.1:4096", "docs")
    bus = OcEventBus(oc)
    executor = OcAgentExecutor(DUMMY_AGENT, oc, bus, TaskRegistry(), cfg.config)
    card = build_card(
        {"id": DUMMY_AGENT, "name": DUMMY_AGENT},
        public_url="http://127.0.0.1:8080",
        agent_path=f"/a2a/{DUMMY_AGENT}",
        auth_enabled=False,
        v03_compat=True,
        server_version="0.0.0",
    )
    app = build_app(cfg, {DUMMY_AGENT: card}, {DUMMY_AGENT: executor}, bus, oc, root_card=card)
    asyncio.run(oc.aclose())

    routes: list[tuple[str, str, str]] = []
    for route in app.routes:
        if not isinstance(route, Route):
            continue
        path = route.path
        if path in BUILTIN_ROUTES:
            continue
        endpoint = route.endpoint
        if getattr(endpoint, "__name__", "") in SKIPPED_ENDPOINTS:
            continue
        methods = sorted(route.methods or [])
        purpose = (endpoint.__doc__ or "").strip().splitlines()
        shown = path.replace(DUMMY_AGENT, "<agent-id>")
        routes.append(
            (
                ", ".join(methods),
                # A code span: the browser would read a bare <agent-id> as a tag.
                f"`{shown}`",
                PURPOSE_OVERRIDES.get(shown, purpose[0] if purpose else ""),
            )
        )
    return routes


def define_env(env: Any) -> None:
    """Register the macros the pages call."""

    @env.macro
    def config_schema() -> str:
        """The config schema - the keys, their types, defaults and meanings."""
        return _pydantic_table(_leaves(Config))

    @env.macro
    def env_vars() -> str:
        """The environment variables the sidecar reads."""
        return _table(["Variable", "Meaning"], [[name, meaning] for name, meaning in ENV_VARS.items()])

    @env.macro
    def cli_flags() -> str:
        """The flags of the serve command."""
        command = typer.main.get_command(app)
        rows = []
        for param in command.params:
            if not isinstance(param, typer.core.TyperOption):
                continue
            flags = ", ".join(param.opts)
            if param.multiple:
                flags += " (repeatable)"
            rows.append(
                [
                    ",".join((f"`{flag}`" if flag.startswith("-") else f"{flag}" for flag in flags.split())),
                    # param.default or "-",
                    param.help,
                ]
            )
        return _table(
            [
                "Flag(s)",
                # "Default",
                "Meaning",
            ],
            rows,
        )

    @env.macro
    def routes() -> str:
        """The HTTP routes of the sidecar."""
        return _table(["Method", "Path", "Purpose"], [list(route) for route in _routes()])
