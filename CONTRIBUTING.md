# Contributing

## Style

- No `from __future__ import annotations`. Use modern annotation syntax (`list[str]`, `str | None`, `X | Y`) - it has to evaluate at runtime on the minimum supported Python (3.15).
- Pydantic models for anything that carries data (config, bindings, update instructions). The field metadata goes into `Annotated[..., Field(...)]`, not into the assignment.
- Standard library logging only (`logging.basicConfig(level=INFO)` to stderr).

## Checks

```bash
uv sync --all-groups          # creates .venv and installs the project + the dev deps
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest
```

Ruff's line length is 125, pyright runs in standard mode. The default suite must keep at least **70 %** of the production code covered (`fail_under` in `pyproject.toml`) - the gate belongs to the default suite only, the opt-in layers drive a slice of the code.

## Docs

The docs are built with [zensical](https://www.zensical.dev). The config schema, the environment variables, the CLI flags and the routes are generated from the code, so a change in the code shows up in the tables:

```bash
uv sync --group docs
uv run --no-sync zensical build
```

`tests/test_docs.py` keeps the example config and the env var registry in sync with the code.

## Test layers

| Layer | Command | Needs | Cost per run |
|---|---|---|---|
| Default (against the mock OC) | `uv run pytest` | nothing | free - no network, no model |
| Live drift-guard, read-only | `uv run pytest -m "live and not paid"` | a running OpenCode | free - no prompt |
| Live turns with a model | `uv run pytest -m "live and paid"` | a running OpenCode + `OPENROUTER_API_KEY` | ≈ $0.0003 - two model turns |
| Docker e2e | `uv run python scripts/e2e/run_e2e.py` | docker + an OpenRouter key | ≈ $0.0009 - five model turns |

The default suite holds the journeys, not the units: every user journey (the card, the index, the send, the stream, the permission, the cancel, the read-back, the startup from a config file) runs against the mock OC.

**Live drift-guard.** Start an OpenCode server and point the guard at it:

```bash
export OPENCODE_PASSWORD=$(uv run python -c 'import secrets; print(secrets.token_hex(16))')
opencode serve --hostname 127.0.0.1 --port 4096
OC_URL=http://127.0.0.1:4096 uv run pytest -m "live and not paid"
```

Without `OC_URL`/`OPENCODE_PASSWORD` the guard discovers the server in `~/.local/state/opencode/service.json`; without a reachable server it skips. It is the oracle for the wire contract (`tests/wire_contract.py`) - run it after every OpenCode upgrade.

**Docker e2e.** The suite starts a container with a real OpenCode and a real model, runs the journeys against it and removes the container afterwards:

```bash
export OPENROUTER_API_KEY=...
uv run python scripts/e2e/run_e2e.py          # builds the image first
uv run python scripts/e2e/run_e2e.py --no-build # reuse the image
uv run python scripts/e2e/run_e2e.py --tck     # also run the A2A conformance TCK
```

The `--tck` run arms the scripted conformance SUT in the container through the `A2A_COMPAT_TCK_SUT` environment variable. The image ships without it, so the switch is off by default.

On Windows the runner drives docker through WSL (`wsl /usr/bin/docker`); override it with `DOCKER_CMD`. A container without a key is not obvious: OpenCode answers every prompt with "Free usage limit reached" and the journey fails as a FAILED task - the sidecar is fine, the model has no provider.

## CI

`ci.yml` runs on every push and pull request: the unit checks, the free live guard against the latest stable OpenCode, the docker e2e suite with the A2A conformance TCK and the docs build. `opencode-latest.yml` runs daily and re-examines the latest stable release - the version it last looked at lives in the repo Actions variable `LAST_TESTED_OC_VERSION`, never in a committed file.
