"""The startup journey: the yaml config file, the environment and the CLI.

The sidecar reads exactly one file - the yaml config. This is the journey of
a user who writes that file and starts the sidecar with it.
"""

from pathlib import Path

import httpx
import pytest

from opencode_a2a.config import load_config
from tests.conftest import build_sidecar, serve
from tests.mock_oc.app import DEFAULT_AGENT, Scenario, create_mock_app, text_turn


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """No leaked OpenCode credentials from the developer's shell."""
    for name in ("OC_URL", "OPENCODE_PASSWORD", "A2A_API_KEYS"):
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
