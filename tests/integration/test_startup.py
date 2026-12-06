"""The startup journey: the yaml config file, the environment and the CLI.

The sidecar reads exactly one file - the yaml config. This is the journey of
a user who writes that file and starts the sidecar with it.
"""

import logging
from pathlib import Path
from typing import Any

import httpx
import pytest
import typer
from fastapi import FastAPI

import a2a_opencode.__main__ as entrypoint
from a2a_opencode.__main__ import _agent_list, _check_version, _serve, server_config
from a2a_opencode.config import CardConfig, FilesConfig, ProviderConfig, load_config
from a2a_opencode.oc.client import OcClient
from a2a_opencode.oc.eventbus import OcEventBus
from tests.conftest import build_sidecar, make_config, make_sidecar, serve
from tests.mock_oc.app import DEFAULT_AGENT, Scenario, create_mock_app, text_turn


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """No leaked OpenCode credentials from the developer's shell."""
    for name in ("OC_URL", "OPENCODE_PASSWORD", "A2A_API_KEYS", "A2A_TLS_CERTFILE", "A2A_TLS_KEYFILE"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.asyncio
async def test_the_sidecar_starts_from_a_config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = create_mock_app(Scenario(agents=[DEFAULT_AGENT], default_agent="build", turns=[text_turn()]))
    async with serve(app) as mock_url:
        monkeypatch.setenv("OPENCODE_PASSWORD", "test-password")
        config_file = tmp_path / "config.yaml"
        config_file.write_text(
            f"oc:\n  url: {mock_url}\nserver:\n  host: 127.0.0.1\n  port: 8080\nsessions:\n  cwd: '{tmp_path}'\n",
            encoding="utf-8",
        )
        cfg = load_config(config_file)
        assert cfg.config.oc.url == mock_url
        assert Path(cfg.config.sessions.cwd) == tmp_path
        assert cfg.config.server.public_url == "http://127.0.0.1:8080"

        async with serve(await build_sidecar(cfg)) as sidecar_url:
            async with httpx.AsyncClient(base_url=sidecar_url, timeout=10) as client:
                response = await client.get("/a2a/build/.well-known/agent-card.json")
                assert response.status_code == 200
                assert response.json()["name"] == "Build"


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("server:\n  api_key: hunter2\n", id="secret-key"),
        pytest.param("server:\n  hostname: localhost\n", id="unknown-key"),
        pytest.param("sessions:\n  cwd: /definitely/not/here\n", id="missing-cwd"),
    ],
)
def test_a_broken_config_file_is_refused(tmp_path: Path, body: str) -> None:
    """A broken config aborts the start with the config-error exit code."""
    config_file = tmp_path / "config.yaml"
    config_file.write_text(body, encoding="utf-8")
    with pytest.raises(SystemExit) as excinfo:
        load_config(config_file)
    assert excinfo.value.code == 2


def test_the_cli_overrides_the_config_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OC_URL", "http://127.0.0.1:4096")
    monkeypatch.setenv("OPENCODE_PASSWORD", "test-password")
    config_file = tmp_path / "config.yaml"
    config_file.write_text("server:\n  host: 10.0.0.1\n  port: 1111\n", encoding="utf-8")
    cfg = load_config(config_file, host="0.0.0.0", port=2222)
    assert cfg.config.server.host == "0.0.0.0"
    assert cfg.config.server.port == 2222
    assert cfg.config.server.public_url == "http://0.0.0.0:2222"
    # The advertised card address has its own override.
    cards = load_config(config_file, public_url="http://cards.example")
    assert cards.config.server.public_url == "http://cards.example"
    assert load_config(config_file).config.server.public_url == "http://10.0.0.1:1111"


# -- the version gate ------------------------------------------------------


def test_the_version_gate_refuses_an_old_build_and_only_warns_above_the_baseline(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Below the minimum is fatal, above the blessed baseline is a warning."""
    with pytest.raises(typer.Exit) as excinfo:
        _check_version("2.2.9")
    assert excinfo.value.exit_code == 2

    with pytest.raises(typer.Exit) as excinfo:
        _check_version("not-a-version")
    assert excinfo.value.exit_code == 2

    _check_version("2.4.2")

    with caplog.at_level(logging.WARNING):
        _check_version("2.4.3")
    assert [record for record in caplog.records if record.levelno == logging.WARNING]


# -- TLS -------------------------------------------------------------------


def test_the_tls_pair_reaches_the_uvicorn_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the pair the sidecar serves plain http, with it the uvicorn config carries the paths."""
    monkeypatch.setenv("OC_URL", "http://127.0.0.1:4096")
    monkeypatch.setenv("OPENCODE_PASSWORD", "test-password")

    plain = load_config(None)
    assert plain.tls_certfile is None
    assert plain.tls_keyfile is None
    assert (plain.config.server.public_url or "").startswith("http://")
    plain_uvicorn = server_config(plain, FastAPI())
    assert plain_uvicorn.ssl_certfile is None
    assert plain_uvicorn.ssl_keyfile is None

    certfile = tmp_path / "cert.pem"
    keyfile = tmp_path / "key.pem"
    certfile.write_text("cert", encoding="utf-8")
    keyfile.write_text("key", encoding="utf-8")
    monkeypatch.setenv("A2A_TLS_CERTFILE", str(certfile))
    monkeypatch.setenv("A2A_TLS_KEYFILE", str(keyfile))

    cfg = load_config(None)
    assert cfg.tls_certfile == str(certfile)
    assert cfg.tls_keyfile == str(keyfile)
    assert (cfg.config.server.public_url or "").startswith("https://")
    secured = server_config(cfg, FastAPI())
    assert secured.ssl_certfile == str(certfile)
    assert secured.ssl_keyfile == str(keyfile)


@pytest.mark.parametrize(
    ("drop", "missing_files"),
    [
        pytest.param("A2A_TLS_KEYFILE", False, id="lone-cert"),
        pytest.param("A2A_TLS_CERTFILE", False, id="lone-key"),
        pytest.param("", True, id="missing-files"),
    ],
)
def test_a_broken_tls_pair_is_refused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    drop: str,
    missing_files: bool,
) -> None:
    """One half of the pair or a missing file is a configuration error."""
    monkeypatch.setenv("OC_URL", "http://127.0.0.1:4096")
    monkeypatch.setenv("OPENCODE_PASSWORD", "test-password")
    certfile = tmp_path / "cert.pem"
    keyfile = tmp_path / "key.pem"
    certfile.write_text("cert", encoding="utf-8")
    keyfile.write_text("key", encoding="utf-8")
    monkeypatch.setenv("A2A_TLS_CERTFILE", str(certfile))
    monkeypatch.setenv("A2A_TLS_KEYFILE", str(keyfile))
    if missing_files:
        monkeypatch.setenv("A2A_TLS_CERTFILE", str(tmp_path / "not-there.pem"))
        monkeypatch.setenv("A2A_TLS_KEYFILE", str(tmp_path / "not-there-either.pem"))
    else:
        monkeypatch.delenv(drop, raising=False)

    with pytest.raises(SystemExit) as excinfo:
        load_config(None)
    assert excinfo.value.code == 2


# -- the model routes ------------------------------------------------------


@pytest.mark.asyncio
async def test_the_model_routes_are_read_with_the_location(tmp_path: Path) -> None:
    """The model routes answer only when the directory travels with them."""
    scenario = Scenario(models=[{"id": "m1"}], default_model={"id": "m1"})
    app = create_mock_app(scenario)
    async with serve(app) as mock_url:
        oc = OcClient(mock_url, scenario.password)
        try:
            models = await oc.model_list(str(tmp_path))
            assert [model["id"] for model in models] == ["m1"]
            default = await oc.model_default(str(tmp_path))
            assert default == {"id": "m1"}
        finally:
            await oc.aclose()
    assert app.state.oc.model_requests == [str(tmp_path), str(tmp_path)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent", "models", "default_model", "expected_input", "files_enabled"),
    [
        pytest.param(
            {**DEFAULT_AGENT, "model": {"id": "z-ai/glm-5.3-flash", "providerID": "openrouter"}},
            [{"id": "z-ai/glm-5.3-flash", "capabilities": {"input": ["text", "image"], "output": ["text"]}}],
            None,
            ["text/plain", "image/*"],
            True,
            id="named-model",
        ),
        pytest.param(
            DEFAULT_AGENT,
            [],
            {"id": "m1", "capabilities": {"input": ["text"], "output": ["text"]}},
            ["text/plain"],
            True,
            id="default-model",
        ),
        pytest.param(
            {**DEFAULT_AGENT, "model": {"id": "not-a-model", "providerID": "openrouter"}},
            [{"id": "m1"}],
            None,
            ["text/plain"],
            True,
            id="unknown-model",
        ),
        pytest.param(
            DEFAULT_AGENT,
            [],
            {"id": "m1", "capabilities": {"input": ["text", "image"], "output": ["text"]}},
            ["text/plain"],
            False,
            id="files-off",
        ),
    ],
)
async def test_the_card_advertises_the_media_types_of_the_model(
    agent: dict[str, Any],
    models: list[dict[str, Any]],
    default_model: dict[str, Any] | None,
    expected_input: list[str],
    files_enabled: bool,
) -> None:
    """The card modes come from the capabilities of the agent's model, gated by the file intake."""
    scenario = Scenario(agents=[agent], default_agent="build", models=models, default_model=default_model)
    async with make_sidecar(scenario, files=FilesConfig(enabled=files_enabled)) as sidecar:
        response = await sidecar.client.get("/a2a/build/.well-known/agent-card.json")
        card = response.json()
        assert card["defaultInputModes"] == expected_input
        assert card["defaultOutputModes"] == ["text/plain"]
        # The card is a public document - the spec asks it to be cacheable.
        assert "max-age" in response.headers["cache-control"]


@pytest.mark.asyncio
async def test_the_card_renders_the_configured_metadata() -> None:
    """The configured provider/documentationUrl/iconUrl render; a default sidecar omits them."""
    scenario = Scenario(agents=[DEFAULT_AGENT], default_agent="build")
    async with make_sidecar(
        scenario,
        card=CardConfig(
            provider=ProviderConfig(organization="Acme", url="https://acme.example"),
            documentation_url="https://docs.example",
            icon_url="https://icon.example",
        ),
    ) as sidecar:
        for path in ("/a2a/build/.well-known/agent-card.json", "/.well-known/agent-card.json"):
            card = (await sidecar.client.get(path)).json()
            assert card["provider"] == {"organization": "Acme", "url": "https://acme.example"}
            assert card["documentationUrl"] == "https://docs.example"
            assert card["iconUrl"] == "https://icon.example"

    async with make_sidecar(scenario) as sidecar:
        card = (await sidecar.client.get("/a2a/build/.well-known/agent-card.json")).json()
        assert "provider" not in card
        assert "documentationUrl" not in card
        assert "iconUrl" not in card


# -- the startup race ------------------------------------------------------


@pytest.mark.asyncio
async def test_the_sidecar_waits_for_real_agents_after_empty_answers(tmp_path: Path) -> None:
    """An empty agent list that merely stabilized is not an answer."""
    scenario = Scenario(agents=[], empty_agent_calls=3, agents_after_calls=[DEFAULT_AGENT])
    app = create_mock_app(scenario)
    async with serve(app) as mock_url:
        oc = OcClient(mock_url, scenario.password)
        try:
            agents = await _agent_list(oc, str(tmp_path), settle=0)
        finally:
            await oc.aclose()
        assert agents == scenario.agents_after_calls


@pytest.mark.asyncio
async def test_the_sidecar_waits_for_the_configured_agents(tmp_path: Path) -> None:
    """A stable agent list without the configured agent is not the answer."""
    demo = {**DEFAULT_AGENT, "id": "a2a-demo", "name": "a2a-demo"}
    scenario = Scenario(
        agents=[DEFAULT_AGENT],
        warmup_agents=[DEFAULT_AGENT],
        empty_agent_calls=2,
        agents_after_calls=[DEFAULT_AGENT, demo],
        config_agents=["a2a-demo"],
        disabled_agents=["a2a-off"],
    )
    app = create_mock_app(scenario)
    async with serve(app) as mock_url:
        oc = OcClient(mock_url, scenario.password)
        try:
            expected = await oc.config_agents()
            agents = await _agent_list(oc, str(tmp_path), expected=expected, settle=0)
        finally:
            await oc.aclose()
        # A disabled agent is never listed by OpenCode, so it is not waited for.
        assert expected == {"a2a-demo"}
        assert [agent["id"] for agent in agents] == ["build", "a2a-demo"]


@pytest.mark.asyncio
async def test_a_configured_agent_that_never_shows_up_fails_the_startup(tmp_path: Path) -> None:
    """A configured agent that never appears is a startup error."""
    scenario = Scenario(agents=[DEFAULT_AGENT], config_agents=["a2a-demo"])
    app = create_mock_app(scenario)
    async with serve(app) as mock_url:
        oc = OcClient(mock_url, scenario.password)
        try:
            with pytest.raises(typer.Exit) as failure:
                await _agent_list(oc, str(tmp_path), expected={"a2a-demo"}, settle=0, timeout=0)
        finally:
            await oc.aclose()
        assert failure.value.exit_code == 2


@pytest.mark.asyncio
async def test_a_fatal_event_stream_exits_with_code_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fatal drain shuts the server down and the process exits with code 1."""
    app = create_mock_app(Scenario(agents=[DEFAULT_AGENT], default_agent="build"))
    async with serve(app) as mock_url:
        buses: list[OcEventBus] = []

        class _Bus(OcEventBus):
            """The entrypoint's bus - it remembers itself for the test."""

            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                buses.append(self)

        class _Server:
            """A uvicorn server that never listens - it reports the fatal error."""

            def __init__(self, config: Any) -> None:
                self.config = config
                self.should_exit = False

            async def serve(self) -> None:
                buses[0].fatal("the event stream went away")

        monkeypatch.setattr(entrypoint, "OcEventBus", _Bus)
        monkeypatch.setattr(entrypoint.uvicorn, "Server", _Server)
        with pytest.raises(SystemExit) as failure:
            await _serve(make_config(mock_url))
    assert failure.value.code == 1
