# a2a-opencode

<!-- --8<-- [start:home] -->
<div align="center">

<a href="https://github.com/thomgrand/a2a-opencode-service/actions/workflows/ci.yml"><img src="https://github.com/thomgrand/a2a-opencode-service/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
<a href="https://github.com/thomgrand/a2a-opencode-service/blob/main/LICENSE"><img src="https://img.shields.io/github/license/thomgrand/a2a-opencode-service" alt="License: Apache 2.0"></a>
<a href="https://github.com/thomgrand/a2a-opencode-service/blob/main/pyproject.toml"><img src="https://img.shields.io/badge/python-3.15%2B-blue" alt="Python 3.15+"></a>
<a href="https://opencode.ai"><img src="https://img.shields.io/badge/OpenCode-V2-000000" alt="OpenCode V2"></a>
<a href="https://a2a-protocol.org/"><img src="https://img.shields.io/badge/A2A-v1.0-blue" alt="A2A v1.0"></a>
<a href="https://ko-fi.com/tomgee"><img src="https://img.shields.io/badge/Ko--fi-Support%20me-ff5f5f?logo=ko-fi&logoColor=white" alt="Ko-fi"></a>

</div>

An [A2A](https://a2a-protocol.org) sidecar for [OpenCode V2](https://opencode.ai): it publishes the agents of a running OpenCode server over the JSON-RPC binding (with SSE streaming) and the `HTTP+JSON` REST binding, so any A2A client can talk to them. The client never sees OpenCode.

## Requirements

- A running OpenCode V2 API server, 2.3.0 or newer. An older one is refused, a newer one than the baseline (2.4.5) only warns - CI proves the fit against the latest stable OpenCode.
- Python 3.15 or newer.

## Quickstart

```bash
git clone https://github.com/thomgrand/a2a-opencode-service
cd a2a-opencode-service
uv sync

export OC_URL=http://127.0.0.1:4096
export OPENCODE_PASSWORD=...        # or let the sidecar find it in service.json
uv run a2a-opencode --host 127.0.0.1 --port 8080
```

```bash
curl http://127.0.0.1:8080/                                    # the agent index
curl http://127.0.0.1:8080/a2a/build/.well-known/agent-card.json
```

With Docker (the image carries the latest stable OpenCode binary and the sidecar):

```bash
docker build -t a2a-opencode .
docker run --rm -p 8080:8080 -e OPENROUTER_API_KEY a2a-opencode
```

The entrypoint starts OpenCode on `127.0.0.1:4096`, waits for its API and then runs the sidecar on `0.0.0.0:8080`. `OPENCODE_PASSWORD` is generated when it is not set. The agent cards advertise the address the client can reach: set `A2A_PUBLIC_URL` to it, otherwise the card points at the container's own port. The sidecar reads the demo config of the image; `A2A_CONFIG` points it at another file.

## Talk to it

The official [A2A CLI](https://github.com/a2aproject/a2a-cli) is the client to reach for - it speaks v1.0 and v0.3 and needs no SDK.

On macOS or Linux with Homebrew:

```bash
brew tap a2aproject/a2a-cli https://github.com/a2aproject/a2a-cli
brew install a2a
```

On Windows:

```powershell
winget install a2aproject.a2acli
```

Without Homebrew, the install script puts `a2a` in `/usr/local/bin`:

```bash
curl -fsSL https://raw.githubusercontent.com/a2aproject/a2a-cli/main/install.sh | bash
```

Then:

```bash
a2a card get 127.0.0.1:8080                  # the card of the default agent
a2a send -a 127.0.0.1:8080 "hello"           # one blocking turn
a2a send -a 127.0.0.1:8080 --stream "hello"   # the same turn as a stream
```

`a2a card get` reads the root card, `a2a send` follows it to the interface of the default agent. Add `--auth "Bearer $KEY"` when bearer keys are configured and `-o json` for machine-readable output. The list of the published agents is not part of the spec - `curl http://127.0.0.1:8080/` answers it.

For clients that stay in Python, [examples/e2e_client.py](https://github.com/thomgrand/a2a-opencode-service/blob/main/examples/e2e_client.py) does the same round trip with the official SDK.

## Isolation

The sidecar is an isolation boundary by construction: no OpenCode route is proxied wholesale and no agent or configuration write route is ever called, so a client only sees the A2A operations of the agent it addresses. Every agent has its own task store and every inbound API key has its own task scope - a task of one key is invisible to another, and conversation continuation is owner-scoped with it: a `contextId` presented by the wrong key starts a fresh OpenCode session instead of resolving to another caller's.
<!-- --8<-- [end:home] -->

## Configuration

The yaml file (`-c/--config`) holds the non-secret settings, the environment holds the secrets. [config.example.yaml](config.example.yaml) carries every key - the active block is the default config, the commented keys show an example value.

- [Configuration](docs/configuration.md) - the config file, the environment variables, the publish and permission modes.
- [TLS](docs/tls.md) - the HTTPS listener, a self-signed certificate and a proxy for a real one.
- [Reference](docs/reference.md) - the flags and the routes.

## Known limitations

- Tasks and their session mapping live in memory by default; `persistence.path` moves them into one SQLite file that survives a restart - a turn that finished during the outage is recovered with its final answer, a pending permission is restored, and a turn still running streams to completion. The incremental events of the outage are gone for good, and `tasks/resubscribe` after a restart yields the stored snapshot and then only future in-memory events.
- The final answer is one artifact (id `<taskId>:answer`); a `COMPLETED` task has no status message. Progress disclosure is set by `publish.mode` (`opaque`, `redacted` or `full`) and is global to the sidecar; `redacted` hides structure, not narration content. See [configuration](docs/configuration.md).
- The published agent set is frozen at startup - `agent.updated` and `config.updated` are subscribed but dropped, a restart picks up the changes.
- One OpenCode server per sidecar; no aggregation of several.
- The `HTTP+JSON` REST binding is always served; gRPC is not offered. Push notifications are off by default (`push.enabled` gates them, `push.allow_targets` names the webhook hosts that skip the SSRF screening). When on, the delivery is best-effort - one POST per task event, no retry - and `tasks/get` stays authoritative. The push configs live in memory - a restart forgets them. No extended card, no JWS signing.
- A blocking turn fails after `server.blocking_timeout_seconds` (10 minutes by default).
- File parts are off by default (`files.enabled`). Inline `raw` parts are always part of the master switch; `url`-referenced parts are a separate opt-in (`files.url`, off by default) that the sidecar fetches itself behind the push SSRF guard (`files.allow_targets` names internal hosts) and caps with `files.max_bytes`. The uploaded and fetched files are removed when the turn ends - a restart sweeps whatever a crash left behind, except the directories of tasks recovered through `persistence.path`.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Apache 2.0 - see [LICENSE](LICENSE).
