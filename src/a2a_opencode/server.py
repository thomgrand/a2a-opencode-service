"""FastAPI assembly.

Builds the HTTP surface of the sidecar: one A2A endpoint per published
OpenCode agent, the agent index, the root card and the health probe.
"""

import hashlib
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlparse

import httpx
from a2a.auth.user import User
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.request_handlers.response_helpers import agent_card_to_dict
from a2a.server.routes import (
    add_a2a_routes_to_fastapi,
    create_agent_card_routes,
    create_jsonrpc_routes,
    create_rest_routes,
)
from a2a.server.tasks import InMemoryTaskStore
from a2a.server.tasks.base_push_notification_sender import BasePushNotificationSender
from a2a.server.tasks.inmemory_push_notification_config_store import InMemoryPushNotificationConfigStore
from a2a.types import AgentCard
from a2a.utils.push_url_validator import validate_push_notification_url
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
from starlette.routing import Route

from .cards import ROOT_CARD_PATH, index_payload
from .config import AppConfig
from .executor import TERMINAL_STATES, OcAgentExecutor, sweep_orphaned_files
from .oc.client import OcClient, OcError
from .oc.eventbus import OcEventBus

logger = logging.getLogger(__name__)

#: The JSON-RPC path of a published agent in the multi-agent layout.
AGENT_RPC_PREFIX = "/a2a"

#: The cache directive of the agent card endpoint. The spec asks for one
#: (the card changes rarely - the agent set is frozen at startup) and the
#: ETag of the route makes a revalidation cheap.
CARD_CACHE_CONTROL = "public, max-age=300"


def make_push_url_validator(allow_targets: frozenset[str]) -> Callable[[str], Awaitable[bool]]:
    """The push-URL policy of the sidecar: the allowlist first, then the SDK.

    The allowlist holds exact, lowercased hostnames - no wildcards, ports or
    paths. An allowlisted host is accepted without the DNS screening the SDK
    does (a host like ``host.docker.internal`` resolves to a private address
    the SDK would refuse). Every other URL is screened by the SDK validator.

    The callable never raises: the request handler does not catch a raising
    validator, so an error would become a 500 instead of a refused config.
    """

    async def validate(url: str) -> bool:
        try:
            parsed = urlparse(url)
            _ = parsed.port  # ValueError on a malformed port
            host = (parsed.hostname or "").lower()
        except Exception:  # fail closed; never raise into _reject_unsafe_push_url
            return False
        if parsed.scheme in ("http", "https") and host in allow_targets:
            return True
        try:
            return await validate_push_notification_url(url)
        except Exception:  # a non-OSError (e.g. IDNA/UnicodeError) must not become a 500
            return False

    return validate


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
    """Bearer-key backend protecting the A2A routes.

    The JSON-RPC endpoints are protected as exact ``(method, path)`` pairs,
    the REST endpoints as the path prefixes their routes are mounted under.
    Everything else - the cards, the index and the health probe - stays
    public.
    """

    def __init__(
        self,
        keys: list[str],
        protected: set[tuple[str, str]],
        protected_prefixes: frozenset[str] = frozenset(),
    ) -> None:
        self._keys = set(keys)
        self._protected = protected
        self._protected_prefixes = protected_prefixes

    async def authenticate(self, conn: HTTPConnection) -> tuple[AuthCredentials, BaseUser] | None:
        """Authenticate a request, or raise for a protected route."""
        method = str(conn.scope.get("method", ""))
        path = conn.url.path
        if (method, path) not in self._protected and not any(path.startswith(prefix) for prefix in self._protected_prefixes):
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
    tasks never leak between agents or between API keys.
    """
    handlers: dict[str, DefaultRequestHandler] = {}
    rest_routes: list[Route] = []
    protected_prefixes: set[str] = set()
    # The push components are app-wide: one HTTP client and one URL policy
    # for every agent. They exist only when push is on.
    push_client: httpx.AsyncClient | None = None
    push_validator: Callable[[str], Awaitable[bool]] | None = None
    if cfg.config.push.enabled:
        push_client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=2.0, read=5.0, write=5.0, pool=2.0),
            # A redirect is not followed to an unvalidated url.
            follow_redirects=False,
        )
        push_validator = make_push_url_validator(frozenset(t.lower() for t in cfg.config.push.allow_targets))
    for agent_id, card in cards.items():
        # One push config store per agent, shared by its handler and its
        # sender. The store is the gate of the push-config methods: without
        # one they refuse the request.
        push_store: InMemoryPushNotificationConfigStore | None = None
        push_sender: BasePushNotificationSender | None = None
        if push_client is not None and push_validator is not None:
            push_store = InMemoryPushNotificationConfigStore()
            push_sender = BasePushNotificationSender(
                push_client,
                push_store,
                push_url_validator=push_validator,
            )
        handler = DefaultRequestHandler(
            agent_executor=executors[agent_id],
            task_store=cfg.persistence.task_stores[agent_id] if cfg.persistence else InMemoryTaskStore(),
            agent_card=card,
            push_config_store=push_store,
            push_sender=push_sender,
            push_url_validator=push_validator,
        )
        # The handler routes cancels through its active-task registry; the
        # executor parks the bindings it recovers from the database there,
        # so their cancels reach this sidecar instead of being answered
        # from the store like a remote replica's. The SDK exposes no
        # public accessor for the registry.
        executors[agent_id]._active_tasks = handler._active_task_registry
        handlers[agent_id] = handler
        # The REST routes of this agent live under its mount prefix (the
        # root layout mounts them at the root). The SDK's trailing
        # ``/{tenant}`` mount is dropped: it would register a second,
        # unprotected copy of every route under an arbitrary prefix.
        prefix = "" if cfg.root else f"{AGENT_RPC_PREFIX}/{agent_id}"
        for route in create_rest_routes(handler, path_prefix=prefix, enable_v0_3_compat=False):
            if not isinstance(route, Route):
                continue
            rest_routes.append(route)
            protected_prefixes.add(route.path.split("{", 1)[0])

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # The boot order: the persisted bindings load first (so the sweep
        # keeps the task directories of the open turns), boot reconciliation
        # repairs them against the state OpenCode reports, the retention
        # prunes the terminal rows a restart recovered, and only then the
        # event stream starts - the resume consumers registered before it
        # receive everything the stream delivers.
        live_task_ids: set[str] = set()
        if cfg.persistence is not None:
            await cfg.persistence.initialize()
            await cfg.persistence.load(executors)
            live_task_ids = {
                binding.task_id
                for executor in executors.values()
                for binding in executor.registry.all_bindings()
                if binding.state not in TERMINAL_STATES
            }
        removed = sweep_orphaned_files(cfg.config, live_task_ids)
        if removed:
            logger.info("swept %d orphaned task file directories", removed)
        if cfg.persistence is not None:
            for executor in executors.values():
                await executor.reconcile_startup()
            pruned = await cfg.persistence.prune()
            if pruned:
                logger.info("pruned %d terminal tasks past the retention", pruned)
        await bus.start()
        try:
            yield
        finally:
            for executor in executors.values():
                await executor.aclose()
            for handler in handlers.values():
                await handler.aclose()
            # The push client belongs to the app, not to a sender: the
            # sender has no close of its own.
            if push_client is not None:
                await push_client.aclose()
            if cfg.persistence is not None:
                await cfg.persistence.aclose()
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

    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=card_routes,
        jsonrpc_routes=rpc_routes,
        rest_routes=rest_routes,
    )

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
            backend=ApiKeyBackend(cfg.secrets.api_keys, protected, frozenset(protected_prefixes)),
            on_error=_unauthorized,
        )

    return app
