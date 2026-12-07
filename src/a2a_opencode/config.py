"""Configuration loading.

The only module that reads files, environment variables and CLI options.
Everything else receives validated values through :class:`AppConfig`.
"""

import fnmatch
import json
import math
import os
import re
import sys
from pathlib import Path
from typing import Annotated, Any, Literal, NoReturn

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

from .persistence import Persistence, build_persistence

#: Any yaml key matching this pattern is refused - secrets belong in the environment.
SECRET_KEY_RE = re.compile(r"(?i)(password|secret|token|key)")

#: Where the OpenCode CLI records the running server's url and password.
SERVICE_JSON = Path.home() / ".local" / "state" / "opencode" / "service.json"

#: The environment variables the sidecar reads and what each one is for -
#: the doc tables render this map.
ENV_VARS: dict[str, str] = {
    "OC_URL": "The OpenCode server, e.g. `http://127.0.0.1:4096`. Needs `OPENCODE_PASSWORD` too.",
    "OPENCODE_PASSWORD": "The Basic password of the OpenCode server (the user is always `opencode`).",
    "A2A_API_KEYS": "The inbound bearer keys, comma separated. The JSON-RPC routes stay open when unset.",
    "A2A_TLS_CERTFILE": "The TLS certificate of the sidecar's own HTTPS listener. Needs `A2A_TLS_KEYFILE` too.",
    "A2A_TLS_KEYFILE": "The TLS key of the sidecar's own HTTPS listener. Needs `A2A_TLS_CERTFILE` too.",
    "A2A_COMPAT_TCK_SUT": (
        "Answer the A2A conformance TCK's scripted message-id scenarios with canned "
        "updates instead of a model turn (conformance runs only)."
    ),
    "A2A_COMPAT_TCK_HOLD_SECONDS": (
        "How long the conformance SUT holds a resubscribe task working, in seconds (conformance runs only)."
    ),
}


def _fail(reason: str) -> NoReturn:
    """Abort with the supervisor's config-error exit code."""
    print(f"config error: {reason}", file=sys.stderr)
    raise SystemExit(2)


def _env(name: str) -> str:
    """The value of an environment variable - empty when it is unset.

    The only place the environment is read.
    """
    return os.environ.get(name, "")


class ServerConfig(BaseModel):
    """Where the sidecar listens and which URL it advertises."""

    model_config = ConfigDict(extra="forbid")

    host: Annotated[str, Field(description="The listen host. `--host` overrides it.")] = "127.0.0.1"
    port: Annotated[int, Field(description="The listen port. `--port` overrides it.")] = 8080
    public_url: Annotated[
        str | None,
        Field(description="The url the agent cards advertise. Defaults to the listen address (`https` when TLS is on)."),
    ] = None
    blocking_timeout_seconds: Annotated[
        float,
        Field(description="How long a blocking turn may take. `0` disables the deadline."),
    ] = 600.0


class FilesConfig(BaseModel):
    """The inline file parts the sidecar accepts.

    A relative ``dir`` is read below the directory the sidecar runs in.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: Annotated[
        bool,
        Field(description="Master switch for file parts (`raw`, and `url` when `files.url` is also on); off by default."),
    ] = False
    max_bytes: Annotated[int, Field(gt=0, description="The size cap of one file part (10 MiB).")] = 10485760
    dir: Annotated[
        str,
        Field(
            description="Where the uploaded files are persisted. A relative path is read below the directory the sidecar runs in; the default is `.a2a-files`."
        ),
    ] = ".a2a-files"
    url: Annotated[
        bool,
        Field(description="Fetch and accept `url`-referenced file parts (needs `files.enabled`); off by default."),
    ] = False
    allow_targets: Annotated[
        list[str],
        Field(
            description="Exact hostnames allowed without SSRF screening for `url` parts; bare hostnames, no scheme/port/path."
        ),
    ] = []


class PersistenceConfig(BaseModel):
    """The SQLite persistence of the task stores.

    An unset ``path`` keeps everything in memory - the behavior of a sidecar
    without this section.
    """

    model_config = ConfigDict(extra="forbid")

    path: Annotated[
        str | None,
        Field(description="The SQLite file that persists the tasks and their bindings. Unset keeps everything in memory."),
    ] = None
    retention_seconds: Annotated[
        int,
        Field(
            ge=0,
            description="How long a terminal task and its binding are kept, in seconds. `0` keeps them forever.",
        ),
    ] = 259200


class SessionsConfig(BaseModel):
    """Where OpenCode runs the sessions.

    ``cwd`` defaults to the working directory of the process;
    :func:`load_config` resolves it to an existing absolute directory.
    """

    model_config = ConfigDict(extra="forbid")

    cwd: Annotated[
        str,
        Field(description="The working directory of the sessions. Defaults to `.` - the working directory of the process."),
    ] = "."


class AgentsConfig(BaseModel):
    """Which OpenCode agents are published."""

    model_config = ConfigDict(extra="forbid")

    patterns: Annotated[
        list[str],
        Field(description="fnmatch globs, matched against the agent id and name."),
    ] = ["*"]


class PermissionsConfig(BaseModel):
    """How tool permission requests are handled."""

    model_config = ConfigDict(extra="forbid")

    mode: Annotated[
        Literal["passthrough", "deny"],
        Field(description="How a tool permission request is answered: `passthrough` asks the client, `deny` rejects it."),
    ] = "deny"


#: The disclosure of progress on the status channel.
PublishMode = Literal["opaque", "redacted", "full"]


class PublishConfig(BaseModel):
    """What a turn publishes on the artifact and status channels."""

    model_config = ConfigDict(extra="forbid")

    mode: Annotated[
        PublishMode,
        Field(description="Disclosure of progress on the status channel: opaque | redacted | full."),
    ] = "redacted"
    heartbeat_seconds: Annotated[
        float,
        Field(ge=0, description="State-only WORKING heartbeat on wire silence, in seconds; 0 disables it."),
    ] = 20.0


class CompatConfig(BaseModel):
    """Protocol compatibility switches."""

    model_config = ConfigDict(extra="forbid")

    v03: Annotated[
        bool,
        Field(description="Also serve the legacy 0.3 method names and advertise a 0.3 interface."),
    ] = True


class PushConfig(BaseModel):
    """The outbound task push notifications.

    The webhooks are off by default: an outbound call is a surface of its
    own, so it is turned on deliberately and the reachable hosts are named.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: Annotated[
        bool,
        Field(description="Advertise pushNotifications and send task webhooks; off by default."),
    ] = False
    allow_targets: Annotated[
        list[str],
        Field(
            description="Exact webhook hostnames allowed without SSRF screening; empty delegates every URL to the SDK validator."
        ),
    ] = []


class ProviderConfig(BaseModel):
    """The optional ``provider`` of the A2A card."""

    model_config = ConfigDict(extra="forbid")

    organization: Annotated[str, Field(description="Organization of `provider` on the A2A card.")] = ""
    url: Annotated[str, Field(description="Homepage url of `provider` on the A2A card.")] = ""


class CardConfig(BaseModel):
    """The optional A2A agent-card metadata."""

    model_config = ConfigDict(extra="forbid")

    provider: Annotated[ProviderConfig, Field(description="Optional `provider` of the A2A card.")] = ProviderConfig()
    documentation_url: Annotated[str, Field(description="A2A card `documentationUrl`.")] = ""
    icon_url: Annotated[str, Field(description="A2A card `iconUrl`.")] = ""


class OcConfig(BaseModel):
    """The OpenCode upstream."""

    model_config = ConfigDict(extra="forbid")

    url: Annotated[str | None, Field(description="The OpenCode server. `OC_URL` overrides it.")] = None


class Config(BaseModel):
    """Non-secret configuration."""

    model_config = ConfigDict(extra="forbid")

    server: Annotated[ServerConfig, Field(description="Where the sidecar listens.")] = ServerConfig()
    sessions: Annotated[SessionsConfig, Field(description="Where OpenCode runs the sessions.")] = SessionsConfig()
    agents: Annotated[AgentsConfig, Field(description="Which OpenCode agents are published.")] = AgentsConfig()
    permissions: Annotated[PermissionsConfig, Field(description="How tool permissions are handled.")] = PermissionsConfig()
    publish: Annotated[
        PublishConfig,
        Field(description="What the turn publishes on the artifact and status channels."),
    ] = PublishConfig()
    compat: Annotated[CompatConfig, Field(description="The protocol compatibility switches.")] = CompatConfig()
    oc: Annotated[OcConfig, Field(description="The OpenCode upstream.")] = OcConfig()
    files: Annotated[FilesConfig, Field(description="The inline file parts the sidecar accepts.")] = FilesConfig()
    persistence: Annotated[
        PersistenceConfig,
        Field(description="The SQLite persistence of the task stores."),
    ] = PersistenceConfig()
    push: Annotated[
        PushConfig,
        Field(description="Outbound task push notifications (off by default)."),
    ] = PushConfig()
    card: Annotated[CardConfig, Field(description="Optional A2A agent-card metadata.")] = CardConfig()

    @model_validator(mode="after")
    def _check_publish_permission_pairing(self) -> "Config":
        """Refuse a permission passthrough the publish mode would hide."""
        if self.permissions.mode == "passthrough" and self.publish.mode in ("redacted", "opaque"):
            raise ValueError(
                "permissions.mode 'passthrough' is only allowed with publish.mode 'full'; "
                "redacted/opaque drop the permission ask and deny it server-side"
            )
        return self


class Secrets(BaseModel):
    """Secrets, resolved from the environment or the CLI only."""

    model_config = ConfigDict(extra="forbid")

    oc_password: SecretStr
    api_keys: list[str] = Field(default_factory=list)


class AppConfig(BaseModel):
    """Everything the app needs to start."""

    model_config = ConfigDict(extra="forbid", arbitrary_types_allowed=True)

    config: Config
    secrets: Secrets
    root: bool = False
    #: The SQLite persistence - set only when ``persistence.path`` names a file.
    persistence: Persistence | None = None
    #: The TLS certificate/key pair - environment-only, never from the yaml.
    tls_certfile: str | None = None
    tls_keyfile: str | None = None
    #: The conformance switch - environment-only, never from the yaml.
    tck_sut: bool = False
    tck_hold_seconds: float = 4.0


def _check_no_secret_keys(node: Any, path: str = "") -> None:
    """Refuse yaml keys that look like secrets, at every nesting level."""
    if isinstance(node, dict):
        for key, value in node.items():
            key_path = f"{path}.{key}" if path else str(key)
            if SECRET_KEY_RE.search(str(key)):
                _fail(f"secret-looking key {key_path!r} in config file")
            _check_no_secret_keys(value, key_path)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            _check_no_secret_keys(value, f"{path}[{index}]")


def _parse_config_file(path: Path) -> dict[str, Any]:
    """Read and sanity-check the yaml config file."""
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        _fail(f"cannot read config file {path}: {exc}")
    except yaml.YAMLError as exc:
        _fail(f"invalid yaml in {path}: {exc}")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        _fail(f"config file {path} must contain a mapping")
    _check_no_secret_keys(raw)
    return raw


def _resolve_cwd(value: str) -> str:
    """Resolve the session working directory to an existing absolute path."""
    cwd = Path(value).expanduser().resolve()
    if not cwd.is_dir():
        _fail(f"sessions.cwd {value!r} is not an existing directory")
    return str(cwd)


def _resolve_oc_credentials(yaml_url: str | None) -> tuple[str, str]:
    """Resolve the OpenCode url/password pair - explicit or discovered, never mixed."""
    explicit_url = _env("OC_URL") or yaml_url or ""
    explicit_password = _env("OPENCODE_PASSWORD")
    if bool(explicit_url) != bool(explicit_password):
        _fail(
            "OpenCode credentials must be given as a pair: set both OC_URL and "
            "OPENCODE_PASSWORD (or neither, to use service.json discovery)"
        )
    if explicit_url and explicit_password:
        return explicit_url, explicit_password

    if not SERVICE_JSON.is_file():
        _fail(
            "no OpenCode credentials: set OC_URL and OPENCODE_PASSWORD, or start "
            f"the OpenCode server so that {SERVICE_JSON} exists"
        )
    try:
        discovered = json.loads(SERVICE_JSON.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _fail(f"cannot read {SERVICE_JSON}: {exc}")
    discovered_url = discovered.get("url") if isinstance(discovered, dict) else None
    discovered_password = discovered.get("password") if isinstance(discovered, dict) else None
    if not discovered_url or not discovered_password:
        _fail(f"{SERVICE_JSON} does not contain both 'url' and 'password'")
    return str(discovered_url), str(discovered_password)


def _resolve_api_keys(cli_keys: list[str] | None) -> list[str]:
    """Resolve the inbound bearer keys: CLI flags replace the env list entirely."""
    if cli_keys is not None:
        return [key.strip() for key in cli_keys if key.strip()]
    raw = _env("A2A_API_KEYS")
    return [key.strip() for key in raw.split(",") if key.strip()]


def _resolve_tls() -> tuple[str | None, str | None]:
    """Resolve the optional TLS certificate/key pair from the environment.

    The pair is environment-only: a yaml key named ``tls.keyfile`` would be
    refused as a secret-looking key.
    """
    certfile = _env("A2A_TLS_CERTFILE").strip()
    keyfile = _env("A2A_TLS_KEYFILE").strip()
    if bool(certfile) != bool(keyfile):
        _fail("TLS needs both A2A_TLS_CERTFILE and A2A_TLS_KEYFILE")
    if not certfile:
        return None, None
    for name, value in (("A2A_TLS_CERTFILE", certfile), ("A2A_TLS_KEYFILE", keyfile)):
        if not Path(value).expanduser().is_file():
            _fail(f"{name} {value!r} is not an existing file")
    return str(Path(certfile).expanduser()), str(Path(keyfile).expanduser())


def _resolve_tck() -> tuple[bool, float]:
    """Resolve the conformance switch from the environment.

    The pair is environment-only: a yaml key named ``compat.tck_sut`` is
    refused, because the conformance suite arms the scripted SUT - not the
    user's config file. The hold is validated only when the switch is on -
    a conformance setting must not stop a production startup.
    """
    raw = _env("A2A_COMPAT_TCK_SUT").strip().lower()
    enabled = raw in {"1", "true", "yes", "on"}
    seconds = 4.0
    if enabled:
        hold = _env("A2A_COMPAT_TCK_HOLD_SECONDS").strip()
        if hold:
            try:
                seconds = float(hold)
            except ValueError:
                _fail("A2A_COMPAT_TCK_HOLD_SECONDS must be a number")
            if not math.isfinite(seconds) or seconds <= 0:
                _fail("A2A_COMPAT_TCK_HOLD_SECONDS must be a positive number")
    return enabled, seconds


def agent_matches(agent: dict[str, Any], patterns: list[str]) -> bool:
    """Whether an OpenCode agent is published under the given glob patterns.

    Patterns are matched case-sensitively against the agent id and name.
    """
    ident = str(agent.get("id", ""))
    name = str(agent.get("name", ""))
    return any(fnmatch.fnmatchcase(ident, pattern) or fnmatch.fnmatchcase(name, pattern) for pattern in patterns)


def load_config(
    config_path: Path | None,
    *,
    root: bool = False,
    host: str | None = None,
    port: int | None = None,
    public_url: str | None = None,
    api_keys: list[str] | None = None,
) -> AppConfig:
    """Load, validate and merge the yaml file, the environment and the CLI."""
    data: dict[str, Any] = _parse_config_file(Path(config_path)) if config_path else {}

    raw_server = data.get("server") or {}
    if not isinstance(raw_server, dict):
        _fail("config section 'server' must be a mapping")
    server = dict(raw_server)
    if host is not None:
        server["host"] = host
    if port is not None:
        server["port"] = port
    if public_url is not None:
        server["public_url"] = public_url
    data["server"] = server

    try:
        config = Config.model_validate(data)
    except ValidationError as exc:
        _fail(f"invalid config: {exc.errors()[0]['msg']} ({exc.errors()[0]['loc']})")

    cwd = _resolve_cwd(config.sessions.cwd or str(Path.cwd()))
    config.sessions.cwd = cwd
    persistence = _resolve_persistence(config.persistence)
    tls_certfile, tls_keyfile = _resolve_tls()
    if not config.server.public_url:
        scheme = "https" if tls_certfile else "http"
        config.server.public_url = f"{scheme}://{config.server.host}:{config.server.port}"

    oc_url, oc_password = _resolve_oc_credentials(config.oc.url)
    config.oc.url = oc_url

    secrets = Secrets(oc_password=SecretStr(oc_password), api_keys=_resolve_api_keys(api_keys))
    tck_sut, tck_hold_seconds = _resolve_tck()
    return AppConfig(
        config=config,
        secrets=secrets,
        root=root,
        persistence=persistence,
        tls_certfile=tls_certfile,
        tls_keyfile=tls_keyfile,
        tck_sut=tck_sut,
        tck_hold_seconds=tck_hold_seconds,
    )


def _resolve_persistence(raw: PersistenceConfig) -> Persistence | None:
    """Resolve the persistence of a config - ``None`` keeps it in memory."""
    if not raw.path:
        return None
    resolved = Path(raw.path).expanduser().resolve()
    try:
        resolved.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _fail(f"persistence.path {raw.path!r} cannot be used: {exc}")
    return build_persistence(str(resolved), raw.retention_seconds)
