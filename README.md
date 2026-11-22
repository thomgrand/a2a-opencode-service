# opencode-a2a-server

A2A (Agent2Agent) v1.0 sidecar that exposes the agents of an OpenCode V2 API server over JSON-RPC and SSE. On startup it queries the OpenCode server, publishes one agent card per matching OpenCode agent and translates A2A traffic into OpenCode HTTP/SSE calls. The client talks only to the sidecar - never to OpenCode.

- Distribution name `a2a-opencode`, module `opencode_a2a`, console script `a2a-opencode`.
- Python 3.12+, `a2a-sdk[fastapi]` 1.3.x, OpenCode 2.3.x.
- Everything is in memory: tasks do not survive a restart (an explicit non-goal of the A2A spec).

## Quickstart

With `uv` (the project venv lives in `.venv/`):

```bash
uv sync --all-groups
export OC_URL=http://127.0.0.1:4096
export OPENCODE_PASSWORD=...          # or let the sidecar discover it in service.json
uv run a2a-opencode --host 127.0.0.1 --port 8080
```

The sidecar then serves one endpoint per published agent:

```bash
curl http://127.0.0.1:8080/                                   # the agent index (non-standard, see below)
curl http://127.0.0.1:8080/a2a/build/.well-known/agent-card.json
curl -X POST http://127.0.0.1:8080/a2a/build/ \
  -H 'Content-Type: application/json' -H 'A2A-Version: 1.0' \
  -d '{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{"role":"ROLE_USER","parts":[{"text":"hello"}],"messageId":"m1"}}}'
```

With Docker (the image carries a pinned OpenCode binary and the sidecar):

```bash
docker build -t a2a-opencode .
docker run --rm -p 8080:8080 -e OPENROUTER_API_KEY a2a-opencode
```

The entrypoint starts OpenCode on `127.0.0.1:4096`, waits for its API and then runs the sidecar on `0.0.0.0:8080`. `OPENCODE_PASSWORD` is generated when it is not set.

The demo image publishes the agent `a2a-demo` (plus the primary agents OpenCode ships with) - `a2a-demo` asks for permission before every shell command, see `docker/opencode.json`.

## Try it with a client

The official [A2A CLI](https://github.com/a2aproject/a2a-cli) is the client to reach for - it speaks v1.0 and v0.3 and needs no SDK:

```bash
winget install a2aproject.a2acli        # Windows (brew on macOS/Linux)

a2a card get 127.0.0.1:8080             # the card of the default agent
a2a card get http://127.0.0.1:8080/a2a/build/.well-known/agent-card.json
a2a send -a 127.0.0.1:8080 "hello"      # one blocking turn
a2a send -a 127.0.0.1:8080 --stream "hello"   # the same turn as a stream
```

`a2a card get` reads the root card, `a2a send` follows that card to the interface of the default agent. Add `--auth "Bearer $KEY"` when bearer keys are configured and `-o json` for machine-readable output. The list of published agents is not part of the spec - `curl http://127.0.0.1:8080/` answers it.

`examples/e2e_client.py` does the same round trip with the official Python SDK, for clients that stay in Python.

## Configuration

Secrets are environment-only: the yaml file refuses any key that looks like a secret (`password`, `secret`, `token`, `key`) and the process exits with code 2.

| Variable | Meaning | Notes |
|---|---|---|
| `OC_URL` | the OpenCode server | e.g. `http://127.0.0.1:4096`; unset means discovery via `~/.local/state/opencode/service.json` |
| `OPENCODE_PASSWORD` | the Basic password of OpenCode | the username is always `opencode`; unset means discovery via `service.json` |
| `A2A_API_KEYS` | the inbound bearer keys | comma separated; `--api-key` replaces the whole list |
| `OPENROUTER_API_KEY` | read by OpenCode, never by the sidecar | pass it through to the OpenCode process |

OpenCode credentials resolve as a pair: either both explicit (`OC_URL` + `OPENCODE_PASSWORD`) or both from `~/.local/state/opencode/service.json`. One explicit without the other is a configuration error (exit 2).

Yaml keys (all optional, all with the default below):

| Key | Default | Meaning |
|---|---|---|
| `server.host` | `127.0.0.1` | the listen host (`--host` overrides it) |
| `server.port` | `8080` | the listen port (`--port` overrides it) |
| `server.public_url` | `http://{host}:{port}` | the url the cards advertise; an explicit value wins over the CLI |
| `oc.url` | - | the OpenCode server (`OC_URL` overrides it) |
| `sessions.cwd` | the process working directory | must be an existing directory; the sessions run here |
| `agents.patterns` | `["*"]` | fnmatch globs, case sensitive, matched against the agent id and name |
| `permissions.mode` | `passthrough` | `passthrough` or `deny` (see below) |
| `compat.v03` | `true` | also serve the legacy 0.3 method names and advertise a 0.3 interface |

CLI flags: `-c/--config <path>`, `--root` (publish a single agent at the root), `--host`, `--port`, `--api-key` (repeatable, replaces `A2A_API_KEYS`).

Hidden OpenCode agents and subagents (`mode: subagent`) are never published - a subagent reports to the inbox of its parent and is meaningless on its own.

Exit codes: `0` clean shutdown, `1` restartable (the event stream went stale - a supervisor should restart the process), `2` configuration error.

## Routes

| Route | Auth | Purpose |
|---|---|---|
| `GET /a2a/{agent}/.well-known/agent-card.json` | public | the card of one published agent |
| `POST /a2a/{agent}/` | bearer key, when configured | the JSON-RPC endpoint (blocking and SSE) |
| `GET /.well-known/agent-card.json` | public | the card of the OpenCode default agent (multi-agent layout) |
| `GET /` | public | the agent index - **not part of the A2A spec**, see below |
| `GET /healthz` | public | 200 while OpenCode answers, 503 when it does not |

With `--root` the single agent is published at the root: `GET /.well-known/agent-card.json` and `POST /`.

All six A2A core operations are served: `SendMessage`, `SendStreamingMessage`, `GetTask`, `ListTasks`, `CancelTask`, `SubscribeToTask`. Calls on the v1 path need the `A2A-Version: 1.0` header; without it the request is treated as 0.3.

The `GET /` index is a deliberate extension: the A2A spec has no method that lists the agents of a server, so the index answers "which agents live here" for humans and for scripts. It lists `{id, name, description, card_url, rpc_url}` per agent.

## Isolation and permissions

The sidecar is an isolation boundary by construction: no OpenCode route is proxied wholesale and no agent or configuration write route is ever called. A client only sees the six A2A operations of the agent it addresses. Every agent gets its own task store, so tasks never leak between agents, and each inbound API key gets its own task scope - a task of one key is invisible to another (the other key gets `TaskNotFound`).

OpenCode asks for permission before sensitive tool calls. The sidecar turns that into the A2A hitl mechanism:

- `permissions.mode: passthrough` (default): the task moves to `TASK_STATE_INPUT_REQUIRED` and carries the question. The client resumes the task with a decision part (`{"decision": "allow-once" | "allow-always" | "reject"}`) or a plain keyword (`allow`, `always`, `reject`/`deny`).
- `permissions.mode: deny`: the sidecar answers `reject` itself and the turn ends with its own terminal state (usually `TASK_STATE_FAILED`).

Passthrough is the default because the A2A hitl mechanism exists exactly for this; use `deny` when the client must not approve anything.

## The OpenCode pin policy

The OpenCode API is self-declared experimental and its event names churn between releases. The sidecar is therefore written against one minor version:

- The startup probes `GET /api/info` and refuses anything outside `>=2.3.0, <2.4.0` (exit 2).
- The docker image pins the OpenCode binary to `2.3.0`.
- `pytest -m live` re-asserts the whole wire table against a real server. Run it before every re-pin and update the table in the change folder when an event was renamed.

## Tests

```bash
uv run pytest                 # the default suite (integration against the mock OC)
uv run pytest -m live         # drift-guard against a real OpenCode server
uv run python scripts/e2e/run_e2e.py   # the docker suite (see below)
```

The default suite runs against a scriptable mock of the OpenCode API - no network, no model, no tokens. It keeps at least **70 %** of the production code covered (`fail_under` in `pyproject.toml`): that number is the criterion a test may only break by keeping the coverage above it. The gate belongs to the default suite - the two opt-in layers drive a slice of the code only.

The other two layers drive a real model and therefore cost money: `pytest -m live` **$0.00029543 per run** (two real model turns) and a full docker e2e run **≈ $0.0009** (three turns). The live guard needs `OC_URL` and `OPENCODE_PASSWORD` (or a running OpenCode it discovers in `~/.local/state/opencode/service.json`), the e2e suite needs `OPENROUTER_API_KEY`. `CONTRIBUTING.md` has the details.

## The docker end-to-end suite

The e2e suite runs the shipped image with a real OpenCode and a real model, so it costs tokens. It is opt-in and never part of the default suite.

```bash
export OPENROUTER_API_KEY=...
uv run python scripts/e2e/run_e2e.py            # build, run, test, tear down
uv run python scripts/e2e/run_e2e.py --no-build # reuse the image
uv run python scripts/e2e/run_e2e.py --tck      # also run the A2A conformance TCK
```

On this Windows host the docker daemon lives in WSL, so the runner calls `wsl /usr/bin/docker` (override it with `DOCKER_CMD`). The runner publishes the container on a free loopback port, polls `/healthz` until it is green, runs `scripts/e2e/test_e2e.py` and removes the container in a `finally` - also when the run fails.

The journeys of the suite: card discovery, a blocking send that completes with a reply, a streaming send and the permission journey (`TASK_STATE_INPUT_REQUIRED` -> resume -> completed). Cancel is covered deterministically in the integration suite only - a mid-flight cancel against a live model is nondeterministic.

`examples/e2e_client.py` is a standalone client that uses the official `a2a-sdk` client:

```bash
uv run python examples/e2e_client.py http://127.0.0.1:8080/a2a/a2a-demo "hello"
```

## Known limitations

- Everything is in memory: a restart loses the tasks and the session mapping.
- The published agent set is frozen at startup - `agent.updated` and `config.updated` are logged, a restart picks up the changes.
- One OpenCode server per sidecar; no aggregation of several.
- No push notifications, no extended card, no JWS signing, no REST or gRPC binding (the SDK ships REST routes, we mount only JSON-RPC).
- Blocking sends have no artificial timeout - a slow model keeps the request open.
