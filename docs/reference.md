# Reference

## Flags

{{ cli_flags() }}

## Routes

{{ routes() }}

The JSON-RPC routes need a bearer key when `A2A_API_KEYS` or `--api-key` is set - the cards and the index stay public.

With `--root` the single published agent is mounted at the root: `GET /.well-known/agent-card.json` and `POST /`.

## A2A methods

All six core operations are served: `SendMessage`, `SendStreamingMessage`, `GetTask`, `ListTasks`, `CancelTask` and `SubscribeToTask`. A v1 call needs the `A2A-Version: 1.0` header - without it the request is refused as an unsupported version. Only the legacy 0.3 method names work without the header, and only while `compat.v03` is on.
