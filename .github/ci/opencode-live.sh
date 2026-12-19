#!/usr/bin/env bash
# Start the latest OpenCode with a CI config, wait for readiness, run one live
# pytest selection, then stop the server. OPENROUTER_API_KEY is never read
# here; the workflow decides whether the child process inherits it.
set -euo pipefail

marker="${1:?usage: opencode-live.sh '<pytest -m expression>'}"
port="${OC_PORT:-4096}"
: "${OPENCODE_CONFIG:?set OPENCODE_CONFIG to a .github/ci/opencode-*.json}"
summary="${GITHUB_STEP_SUMMARY:-/dev/null}"

# The server must use the password we probe with, so generate one and export it
# before the server starts - the docker/entrypoint.sh pattern. Python is on the
# runner, so no openssl dependency.
if [ -z "${OPENCODE_PASSWORD:-}" ]; then
    OPENCODE_PASSWORD="$(python -c 'import secrets; print(secrets.token_hex(16))')"
fi
export OPENCODE_PASSWORD

echo "### OpenCode live guard" >> "$summary"
opencode --version | sed 's/^/- Installed: /' >> "$summary"
echo "- Selection: \`$marker\`" >> "$summary"

opencode serve --hostname 127.0.0.1 --port "$port" &
pid=$!
cleanup() { kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true; }
trap cleanup EXIT

# Poll /api/info with Basic auth until 200 — the docker/entrypoint.sh pattern,
# no fixed sleep. --service is deliberately omitted.
python - "$port" "$OPENCODE_PASSWORD" <<'PYTHON'
import base64, sys, time, urllib.error, urllib.request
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
    except urllib.error.HTTPError as error:
        # Any status but 503 means the server is up and rejecting for good
        # (e.g. wrong password) - 503 is OpenCode's boot window on Linux.
        if error.code != 503:
            print(f"OpenCode answered with HTTP {error.code}", file=sys.stderr)
            sys.exit(1)
    except (urllib.error.URLError, OSError):
        pass
    if time.monotonic() > deadline:
        print("OpenCode did not answer within 60s", file=sys.stderr)
        sys.exit(1)
    time.sleep(0.5)
PYTHON

export OC_URL="http://127.0.0.1:$port"
uv run pytest -m "$marker" -q
