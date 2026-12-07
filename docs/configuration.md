# Configuration

The sidecar reads three things: a yaml file, the environment and the command line. The command line wins over the file, the file over the defaults, and the environment overrides the file where the two overlap (`OC_URL` over `oc.url`).

Secrets are environment-only. The yaml loader refuses every key that looks like a secret (`password`, `secret`, `token`, `key`) and exits with code 2.

## Config file

Pass it with `-c/--config`. Every key is optional:

```yaml
--8<-- "config.example.yaml"
```

## Keys

{{ config_schema() }}

The `files` block holds the file parts the sidecar accepts. `files.enabled` is the master switch (off by default): with it off the card advertises only `text/plain` and every file part is refused. `files.max_bytes` caps one file at 10 MiB, `files.dir` says where they are persisted (default `.a2a-files`, a relative path is read below the directory the sidecar runs in). A file part may carry its bytes inline (`raw`) or reference a `url`. The `url` shape is a separate opt-in: `files.url` turns it on (it needs `files.enabled`) and is off by default, so an existing raw-intake deployment never gains remote fetching. The sidecar fetches the url itself - OpenCode cannot fetch `http(s)` urls - behind the same SSRF guard as push: every host is screened by the SDK validator unless `files.allow_targets` names it (exact bare hostnames, no scheme, port or path). Redirects are refused and the body is capped by `files.max_bytes` while streaming. Fetched bytes are written like an inline part, relayed to OpenCode as a `file://` attachment and removed when the turn ends. The fetch uses per-operation timeouts, not a total deadline, so a trickle server can hold one request beyond any single read timeout.

The card's `defaultInputModes` advertise media types only, gated by `files.enabled`: with files on, the capabilities of the agent's model add `image/*`, `video/*`, `audio/*` or `application/pdf` next to `text/plain`. The card has no raw-vs-url dimension, so `files.url` stays a separate documented opt-in: a `url` part is refused even when its media type is advertised. Gating the wildcards on `files.url` too would under-advertise the raw support.

The `card` block fills the optional metadata of every served card: `card.provider.organization` and `card.provider.url` map to the A2A `provider`, `card.documentation_url` to `documentationUrl`, `card.icon_url` to `iconUrl`. All four are optional; an empty value leaves the key out of the served card rather than rendering an empty string.

The files directory is swept at startup: every directory under it belongs to a crashed run, so it is removed before the sidecar serves - with `persistence.path` set, the directories of recovered, non-terminal tasks survive the sweep and only the orphans are removed.

The `persistence` block moves the task stores from memory into one SQLite file: `persistence.path` names the file and turns the persistence on, an unset (or empty) path keeps the in-memory behavior of a restart that forgets everything. `persistence.retention_seconds` says how long a terminal task and its binding are kept, in seconds (3 days by default); `0` keeps them forever. Only terminal rows are removed - a running or waiting task survives the retention.

The `push` block turns the outbound task webhooks on: `push.enabled` sends one POST per task event, `push.allow_targets` names the webhook hosts that skip the SSRF screening (bare hostnames - no scheme, no port, no path). Every other URL is screened against the SDK's SSRF rules. The delivery is best-effort: there is no retry and no queue, so `tasks/get` stays authoritative. The token of a `taskPushNotificationConfig` is echoed to the webhook as the `X-A2A-Notification-Token` header.

## Environment variables

{{ env_vars() }}

The OpenCode url and its password resolve as a pair: the url comes from `OC_URL` (which overrides `oc.url` in the yaml) or from `oc.url`, the password only from `OPENCODE_PASSWORD`. A url without a password - or a password without a url - is a configuration error. With neither, both are discovered in `~/.local/state/opencode/service.json`.

`A2A_API_KEYS` holds the inbound bearer keys, comma separated. `--api-key` replaces the whole list.

`OPENROUTER_API_KEY` is not read by the sidecar - it belongs to the OpenCode process.

## Publish modes

`publish.mode` decides how much of a turn reaches the client. The answer is not part of that choice: every mode delivers it as exactly one artifact, `artifactId = "<taskId>:answer"`, with `lastChunk` only on that chunk, added at `TASK_STATE_COMPLETED`. The `COMPLETED` status carries no message; a task that completed without assistant text is an empty answer (the artifact exists, its text is empty). Progress rides the status channel as `WORKING` messages, and that is what the mode filters:

| What happens in the turn | `opaque` | `redacted` (default) | `full` |
|---|---|---|---|
| Earlier assistant text blocks (narration) | dropped | `WORKING` status with a text part | same as `redacted` |
| Reasoning block | dropped | DataPart `{"type": "reasoning", "phase": "started"\|"ended"}` | adds `text` on `ended` |
| Tool call | dropped | DataPart `{"type": "tool", "name": …, "phase": …}` | adds `input` on start, `output` on end |
| Wire silence | state-only `WORKING` heartbeat | same | same |
| Permission ask | answered `reject` server-side, never surfaced | same | `TASK_STATE_INPUT_REQUIRED` with the raw ask |
| Failure | generic status text, details in the server log | same | raw OpenCode error text |

Status messages land in `task.history` when the next status message replaces them; the heartbeat is state-only (no `message`) and never grows the history. `publish.heartbeat_seconds` sets how long the wire may stay silent before a heartbeat (20 seconds by default); `0` disables it.

`redacted` is structured redaction, not content redaction: narration is real model output and may quote paths, commands or error text. A deployment that must not disclose model content uses `opaque`; deployments with different disclosure needs run separate sidecar instances, because the mode is global.

The permission modes are paired with the publish mode: `permissions.mode: passthrough` asks the client and is only valid with `publish.mode: full`, because the raw ask cannot be surfaced in a mode that hides progress. `opaque` and `redacted` require `permissions.mode: deny` (the default).

### Migrating from the status-text answer

The answer used to be the text of the final status message, and streaming produced per-leg artifact fragments. It is now one artifact per task: read `task.artifacts[-1]` (id `<taskId>:answer`) instead of `task.status.message.parts`. A `COMPLETED` task has no status message; `FAILED` and `CANCELED` keep one, and `INPUT_REQUIRED` carries the permission ask. Clients that still read the status text see an empty reply until they switch.

## Permissions

OpenCode asks for permission before sensitive tool calls. The sidecar turns that into the A2A hitl mechanism:

- `permissions.mode: passthrough` moves the task to `TASK_STATE_INPUT_REQUIRED` and carries the question. The client resumes the task with a decision part (`allow-once`, `allow-always` or `reject`). It is only valid with `publish.mode: full`.
- `permissions.mode: deny` (the default) answers `reject` itself and the turn ends in its own terminal state.
