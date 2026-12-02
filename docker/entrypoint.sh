#!/usr/bin/env bash
# Start OpenCode, wait for it, then run the sidecar in its place.
#
# Environment:
#   OC_PORT             the port of the OpenCode server (default 4096)
#   A2A_PORT            the port of the sidecar (default 8080)
#   OPENCODE_PASSWORD   the Basic password of OpenCode (generated when unset)
#   OPENROUTER_API_KEY  passed through to OpenCode, never read by the sidecar
#   A2A_PUBLIC_URL      the URL the agent cards advertise (the sidecar listens
#                       on 0.0.0.0 but the card must advertise a reachable
#                       address, e.g. http://127.0.0.1:8080)
set -euo pipefail

OC_PORT="${OC_PORT:-4096}"
A2A_PORT="${A2A_PORT:-8080}"

if [ -z "${OPENCODE_PASSWORD:-}" ]; then
    # Python is guaranteed in the image - no openssl dependency.
    OPENCODE_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(16))')"
    export OPENCODE_PASSWORD
fi

opencode serve --hostname 127.0.0.1 --port "${OC_PORT}" &

# Wait for the OpenCode API to answer with the password above.
python - "${OC_PORT}" "${OPENCODE_PASSWORD}" <<'PYTHON'
import base64
import sys
import time
import urllib.error
import urllib.request

port, password = sys.argv[1], sys.argv[2]
url = f"http://127.0.0.1:{port}/api/info"
token = base64.b64encode(f"opencode:{password}".encode()).decode()
deadline = time.monotonic() + 60
while True:
    request = urllib.request.Request(url, headers={"Authorization": f"Basic {token}"})
    try:
        with urllib.request.urlopen(request, timeout=2) as response:
            if response.status == 200:
                break
    except (urllib.error.URLError, OSError):
        pass
    if time.monotonic() > deadline:
        print("OpenCode did not answer within 60s", file=sys.stderr)
        sys.exit(1)
    time.sleep(0.5)
PYTHON

export OC_URL="http://127.0.0.1:${OC_PORT}"

# Run the sidecar in the foreground - the container ends with it. It binds to
# every interface: a container must answer on the published port. A stop
# signal is forwarded to it; an exit that nobody asked for is logged and
# reported as a failure, so a sidecar that dies on its own never looks like
# a clean shutdown.
PUBLIC_URL_ARGS=()
if [ -n "${A2A_PUBLIC_URL:-}" ]; then
    PUBLIC_URL_ARGS=(--public-url "${A2A_PUBLIC_URL}")
fi
python -m a2a_opencode --config /etc/a2a-opencode/sidecar.yaml --host 0.0.0.0 --port "${A2A_PORT}" "${PUBLIC_URL_ARGS[@]}" &
SIDECAR_PID=$!
STOPPING=0
trap 'STOPPING=1; kill -TERM "${SIDECAR_PID}" 2>/dev/null || true' TERM INT

STATUS=0
while true; do
    wait "${SIDECAR_PID}" || STATUS=$?
    kill -0 "${SIDECAR_PID}" 2>/dev/null || break
done

echo "the sidecar exited with code ${STATUS}" >&2
if [ "${STOPPING}" -eq 0 ] && [ "${STATUS}" -eq 0 ]; then
    echo "the sidecar stopped on its own - the container fails" >&2
    exit 1
fi
exit "${STATUS}"
