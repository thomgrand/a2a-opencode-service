# The sidecar image: the Python sidecar plus the latest stable OpenCode binary.
#
# The image has exactly one interpreted runtime - the Python of the base
# image. OpenCode ships as a self-contained glibc binary, so no Node and no
# npm are needed anywhere in the image.
FROM python:3.15-slim

# The OpenCode installer drives curl and tar.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates tar \
    && rm -rf /var/lib/apt/lists/*

# The latest stable OpenCode standalone binary (no --version: the image
# always ships the latest, see the version policy in the README).
# --no-modify-path keeps the installer out of the shell profiles.
RUN curl -fsSL https://opencode.ai/v2/install | bash -s -- --no-modify-path
ENV PATH="/root/.opencode/bin:$PATH"

# The sidecar itself.
WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir .

# The demo agent of the e2e journey and the entrypoint.
COPY docker/opencode.json /root/.config/opencode/opencode.json
COPY docker/sidecar.yaml /etc/a2a-opencode/sidecar.yaml
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

# The sessions of the sidecar run here (the default sessions.cwd).
WORKDIR /workspace

EXPOSE 8080

# Python is the probe tool of the image - no curl in the healthcheck.
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os,sys,urllib.request; url='http://127.0.0.1:%s/healthz' % os.environ.get('A2A_PORT','8080'); sys.exit(0 if urllib.request.urlopen(url, timeout=4).status == 200 else 1)"

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
