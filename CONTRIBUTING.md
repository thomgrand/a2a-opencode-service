---
title: "Contributing to opencode-a2a-server"
request: "House rules for this repository: annotation style, linting and type checking"
created-date: "2026-11-16"
modified-date: "2026-11-16"
created-by: implementation-agent
modified-by: implementation-agent
---

# Contributing

## Style

- No `from __future__ import annotations`. Use modern annotation syntax (`list[str]`, `str | None`, `X | Y`). Annotations must evaluate at runtime on the minimum supported Python (3.12), so no forward references to names that are defined later in the module.
- Pydantic models for anything that carries data (config, bindings, update instructions). Try to avoid dataclasses when parsing/validation is needed.
- Standard library logging only (`logging.basicConfig(level=INFO)` to stderr).

## Checks

- `ruff check .` and `ruff format .` - line length 125.
- `pyright` - normal strictness.
- `pytest` - the default suite; `live` and `e2e` markers are opt-in.
- The coverage criterion: the default suite must keep at least **70 %** of the production code covered. The gate lives in `pyproject.toml` (`[tool.coverage.report] fail_under = 70`) and belongs to the default suite only - the root `conftest.py` turns it off for the two opt-in layers, which drive a slice of the code.

Run them with the project venv (`.venv`, created and kept up to date by `uv`):

```bash
uv sync --all-groups          # creates .venv and installs the project + dev deps
uv run ruff check .
uv run pyright
uv run pytest
```

The venv lives in `.venv/` and is not committed (`.gitignore`). To recreate it
from scratch: `uv venv && uv sync --all-groups`.

## The full test suite

Three layers, two of them opt-in - the opt-in ones drive a real model and
cost money.

| Layer | Command | Needs | Cost per run |
|---|---|---|---|
| Default (integration against the mock OC) | `uv run pytest` | nothing | **$0.00** - no network, no model |
| Live drift-guard | `uv run pytest -m live` | a running OpenCode 2.3.x | **$0.00029543** - two real model turns |
| Docker e2e | `uv run python scripts/e2e/run_e2e.py` | docker + an OpenRouter key | **≈ $0.0009** - three real model turns |

The default suite holds the journeys, not the units: every user journey (the
card, the index, the send, the stream, the permission, the cancel, the
read-back, the startup from a config file) runs against the mock OC, and the
70 % coverage criterion keeps the production code honest. A test that does
not carry a journey has to earn its place against that number.

**Live drift-guard.** Start an OpenCode server and point the guard at it:

```bash
opencode serve --hostname 127.0.0.1 --port 4096
OC_URL=http://127.0.0.1:4096 OPENCODE_PASSWORD=... uv run pytest -m live
```

Without `OC_URL`/`OPENCODE_PASSWORD` the guard discovers the server in
`~/.local/state/opencode/service.json`; without a reachable server it skips.
Run it before every re-pin of the OpenCode version - it is the oracle for
the wire contract (see `tests/wire_contract.py` and the upgrade runbook in
`tests/test_live_oc.py`).

**Docker e2e.** The suite starts a container with a real OpenCode and a real
model, runs the journeys against it and removes the container afterwards:

```bash
export OPENROUTER_API_KEY=...        # the demo agent needs a model
uv run python scripts/e2e/run_e2e.py          # builds the image first
uv run python scripts/e2e/run_e2e.py --no-build # reuse the image
```

On Windows the script drives docker through WSL (`wsl /usr/bin/docker`);
override it with `DOCKER_CMD`. `pytest -m e2e` alone collects the suite but
runs nothing - it needs a container that is already up (`E2E_BASE_URL`).

The runner hands the key to the container by value, so the WSL hop cannot
drop it. A container without a key is not obvious: OpenCode answers every
prompt with "Free usage limit reached" and the journey fails as a FAILED
task - the sidecar is fine, the model has no provider.

The cost figures come from the OpenCode servers' own accounting: the live
guard's from the live server's `cost` field, the e2e one from the session
list of the container (`GET /api/session` reports the cost of every session
the model drove - $0.00039 + $0.00025 + $0.00028 for the three journeys).
Treat them as an order of magnitude, not an invoice.
