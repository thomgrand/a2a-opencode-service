# TLS

The certificate and the key come from the environment. With the pair set, the listener speaks HTTPS and the agent cards advertise `https://`:

```bash
export A2A_TLS_CERTFILE=/etc/a2a/cert.pem
export A2A_TLS_KEYFILE=/etc/a2a/key.pem
uv run a2a-opencode
```

Set both variables or neither. Both files must exist. A half-configured pair or a missing file exits with code 2. The pair is read at startup, so a renewed certificate needs a restart.

The sidecar serves HTTPS itself when the certificate exists already and the clients trust its issuer. A proxy in front terminates TLS when the certificate has to be fetched and renewed automatically.

## Development

A self-signed certificate is enough here. Generate one with a `subjectAltName`. The clients check the certificate against the name in the URL:

```bash
openssl req -x509 -newkey rsa:2048 -nodes -days 30 \
  -keyout a2a.key -out a2a.crt -subj "/CN=localhost" \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"
```

Start the sidecar with the pair:

```bash
export A2A_TLS_CERTFILE=$PWD/a2a.crt
export A2A_TLS_KEYFILE=$PWD/a2a.key
uv run a2a-opencode --port 8443
```

The cards advertise the listen address, `127.0.0.1` by default. Without `IP:127.0.0.1` in the `subjectAltName` the clients refuse the host.

Trust the certificate on the client side. `curl` takes a file, the A2A CLI takes `--ca-cert`:

```bash
curl --cacert a2a.crt https://localhost:8443/a2a/build/.well-known/agent-card.json
a2a card get https://localhost:8443 --ca-cert a2a.crt
```

Without a scheme, the A2A CLI fetches a loopback host over plain http - write `https://` in the URL.

## A public hostname

A public hostname needs a certificate from a public CA. A reverse proxy in front of the sidecar fetches the certificate, renews it and terminates TLS.

The sidecar stays on plain HTTP, and the cards have to point at the proxy:

```yaml
server:
  public_url: https://a2a.example.com
```

Caddy does it from a two-line Caddyfile:

```
a2a.example.com {
    reverse_proxy 127.0.0.1:8080
}
```
