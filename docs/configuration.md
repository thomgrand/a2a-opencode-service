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

The `files` block holds the inline file parts: `files.enabled` turns them on (off by default), `files.max_bytes` caps one file at 10 MiB, `files.dir` says where they are persisted (default `.a2a-files`, a relative path is read below the directory the sidecar runs in). A part with a `url` is refused - the sidecar never fetches one. The files directory is swept at startup: every directory under it belongs to a crashed run, so it is removed before the sidecar serves - with `persistence.path` set, the directories of recovered, non-terminal tasks survive the sweep and only the orphans are removed.

The `persistence` block moves the task stores from memory into one SQLite file: `persistence.path` names the file and turns the persistence on, an unset (or empty) path keeps the in-memory behavior of a restart that forgets everything. `persistence.retention_seconds` says how long a terminal task and its binding are kept, in seconds (3 days by default); `0` keeps them forever. Only terminal rows are removed - a running or waiting task survives the retention.

The `push` block turns the outbound task webhooks on: `push.enabled` sends one POST per task event, `push.allow_targets` names the webhook hosts that skip the SSRF screening (bare hostnames - no scheme, no port, no path). Every other URL is screened against the SDK's SSRF rules. The delivery is best-effort: there is no retry and no queue, so `tasks/get` stays authoritative. The token of a `taskPushNotificationConfig` is echoed to the webhook as the `X-A2A-Notification-Token` header.

## Environment variables

{{ env_vars() }}

The OpenCode url and its password resolve as a pair: the url comes from `OC_URL` (which overrides `oc.url` in the yaml) or from `oc.url`, the password only from `OPENCODE_PASSWORD`. A url without a password - or a password without a url - is a configuration error. With neither, both are discovered in `~/.local/state/opencode/service.json`.

`A2A_API_KEYS` holds the inbound bearer keys, comma separated. `--api-key` replaces the whole list.

`OPENROUTER_API_KEY` is not read by the sidecar - it belongs to the OpenCode process.

## Permissions

OpenCode asks for permission before sensitive tool calls. The sidecar turns that into the A2A hitl mechanism:

- `permissions.mode: passthrough` (the default) moves the task to `TASK_STATE_INPUT_REQUIRED` and carries the question. The client resumes the task with a decision part (`allow-once`, `allow-always` or `reject`).
- `permissions.mode: deny` answers `reject` itself and the turn ends in its own terminal state.
