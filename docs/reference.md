# Reference

## Flags

{{ cli_flags() }}

## Routes

{{ routes() }}

The JSON-RPC routes need a bearer key when `A2A_API_KEYS` or `--api-key` is set - the cards and the index stay public. The REST routes use the same bearer rule and need an `A2A-Version` header of `1.x`: only the major version is compared, so `1.5` is accepted while a missing or `0.3` header is refused as an unsupported version.

With `--root` the single published agent is mounted at the root: `GET /.well-known/agent-card.json` and `POST /`.

## Bindings

Every agent card carries a `JSONRPC` and an `HTTP+JSON` interface, both version 1.0 - the same operations are served over either binding.

## A2A methods

The core operations are served: `SendMessage`, `SendStreamingMessage`, `GetTask`, `ListTasks`, `CancelTask` and `SubscribeToTask` - plus the push-config operations when push is enabled. A v1 call needs the `A2A-Version: 1.x` header - without it the request is refused as an unsupported version. Only the legacy 0.3 method names work without the header, and only while `compat.v03` is on.
