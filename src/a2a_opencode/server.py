"""FastAPI assembly.

Builds the HTTP surface of the sidecar: one A2A endpoint per published
OpenCode agent, the agent index, the root card and the health probe.
"""

import hashlib
import logging
from contextlib import asynccontextmanager
from typing import Any

from a2a.auth.user import User
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.server.routes import (
    add_a2a_routes_to_fastapi,
    create_agent_card_routes,
    create_jsonrpc_routes,
)
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCard
from fastapi import FastAPI
from starlette.authentication import (
    AuthCredentials,
    AuthenticationBackend,
    AuthenticationError,
    BaseUser,
)
from starlette.middleware.authentication import AuthenticationMiddleware
from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response

from .cards import ROOT_CARD_PATH, index_payload
from .config import AppConfig
from .executor import OcAgentExecutor, sweep_orphaned_files
from .oc.client import OcClient, OcError
from .oc.eventbus import OcEventBus

logger = logging.getLogger(__name__)

#: The JSON-RPC path of a published agent in the multi-agent layout.
AGENT_RPC_PREFIX = "/a2a"

#: The cache directive of the agent card endpoint. The spec asks for one
#: (the card changes rarely - the agent set is frozen at startup) and the
#: ETag of the route makes a revalidation cheap.
CARD_CACHE_CONTROL = "public, max-age=300"


class ApiKeyUser(User, BaseUser):
    """The authenticated caller behind one API key.

    ``User`` is the A2A interface (the SDK reads ``user_name``), ``BaseUser``
    the Starlette one (the SDK's context builder reads ``display_name``).
    Both are answered with the same hashed name so the task store scopes
    tasks per key.
    """

    def __init__(self, key: str) -> None:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
        self._name = f"a2a-key-{digest}"

    @property
    def is_authenticated(self) -> bool:
        return True

    @property
    def user_name(self) -> str:
        return self._name

    @property
    def display_name(self) -> str:
        return self._name

    @property
    def identity(self) -> str:
        return self._name


class ApiKeyBackend(AuthenticationBackend):
    """Bearer-key backend protecting the JSON-RPC routes only."""

    def __init__(self, keys: list[str], protected: set[tuple[str, str]]) -> None:
        self._keys = set(keys)
        self._protected = protected

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, BaseUser] | None:
        """Authenticate a request, or raise for a protected route."""
        method = str(conn.scope.get("method", ""))
        if (method, conn.url.path) not in self._protected:
            return None
        scheme, _, token = conn.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise AuthenticationError("missing bearer token")
        key = token.strip()
        if key not in self._keys:
            raise AuthenticationError("invalid api key")
        return AuthCredentials(scopes=["authenticated"]), ApiKeyUser(key)


def _unauthorized(conn: HTTPConnection, exc: Exception) -> Response:
    """401 for a protected route without a valid key."""
    logger.info("rejected unauthorized request to %s", conn.url.path)
    return JSONResponse(
        {"error": "unauthorized"},
        status_code=401,
        headers={"WWW-Authenticate": "Bearer"},
    )


def build_app(
    cfg: AppConfig,
    cards: dict[str, AgentCard],
    executors: dict[str, OcAgentExecutor],
    bus: OcEventBus,
    oc: OcClient,
    root_card: AgentCard | None = None,
) -> FastAPI:
    """Assemble the FastAPI application.

    Every published agent gets its own request handler and task store, so
    tasks never leak between agents.
    """
    handlers: dict[str, DefaultRequestHandler] = {}
    for agent_id, card in cards.items():
        handlers[agent_id] = DefaultRequestHandler(
            agent_executor=executors[agent_id],
            task_store=InMemoryTaskStore(),
            agent_card=card,
        )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Whatever a crashed run left behind is orphaned by definition: the
        # task registry is in memory and empty at startup.
        removed = sweep_orphaned_files(cfg.config)
        if removed:
            logger.info("swept %d orphaned task file directories", removed)
        await bus.start()
        try:
            yield
        finally:
            for handler in handlers.values():
                await handler.aclose()
            await bus.stop()
            await oc.aclose()

    app = FastAPI(
        title="a2a-opencode",
        version=cfg.config.server.public_url or "0.1.0",
        lifespan=lifespan,
    )

    card_routes = []
    rpc_routes = []
    protected: set[tuple[str, str]] = set()

    if cfg.root:
        agent_id = next(iter(cards))
        card_routes += create_agent_card_routes(
            cards[agent_id],
            card_url=ROOT_CARD_PATH,
            cache_control=CARD_CACHE_CONTROL,
        )
        rpc_routes += create_jsonrpc_routes(
            handlers[agent_id],
            rpc_url="/",
            enable_v0_3_compat=cfg.config.compat.v03,
        )
        protected.add(("POST", "/"))
    else:
        for agent_id, card in cards.items():
            rpc_url = f"{AGENT_RPC_PREFIX}/{agent_id}/"
            card_routes += create_agent_card_routes(
                card,
                card_url=f"{rpc_url}.well-known/agent-card.json",
                cache_control=CARD_CACHE_CONTROL,
            )
            rpc_routes += create_jsonrpc_routes(
                handlers[agent_id],
                rpc_url=rpc_url,
                enable_v0_3_compat=cfg.config.compat.v03,
            )
            protected.add(("POST", rpc_url))

    add_a2a_routes_to_fastapi(app, agent_card_routes=card_routes, jsonrpc_routes=rpc_routes)

    public_url = cfg.config.server.public_url or ""

    @app.get("/")
    async def index() -> dict[str, Any]:
        """The non-standard agent index (the spec has no listing method)."""
        return index_payload(cards, public_url=public_url, root=cfg.root)

    @app.get("/healthz")
    async def healthz() -> Response:
        """200 while OpenCode answers, 503 when it does not."""
        try:
            info = await oc.info_get()
        except OcError as exc:
            logger.warning("health check failed: %s", exc)
            return JSONResponse({"status": "unhealthy", "detail": str(exc)}, status_code=503)
        return JSONResponse({"status": "ok", "opencode": info})

    if not cfg.root:

        @app.post("/")
        async def index_post() -> Response:
            """404 - the index has no POST method (only the RPC routes have)."""
            return JSONResponse({"error": "not found"}, status_code=404)

        @app.get(ROOT_CARD_PATH)
        async def root_agent_card() -> Response:
            """The cached card of the default agent; 404 when there is none."""
            if root_card is None:
                return JSONResponse({"error": "no agent published"}, status_code=404)
            return JSONResponse(
                agent_card_to_dict(root_card),
                headers={"Cache-Control": CARD_CACHE_CONTROL},
            )

    if cfg.secrets.api_keys:
        app.add_middleware(
            AuthenticationMiddleware,
            backend=ApiKeyBackend(cfg.secrets.api_keys, protected),
            on_error=_unauthorized,
        )

    return app
