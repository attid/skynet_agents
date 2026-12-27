# skynet_agents: the навес for Skynet's external agents — the FastAPI service, the LLM proxy, the
# egress proxy, the tools bridge, and pi inside bubblewrap. Runtime image; the service runs as the
# unprivileged user `skynet` (uid 1000). No agent files are baked in: agents come from their own
# (private) repository, mounted at /agents (docs/runbooks/production.md).
FROM python:3.14-slim-bookworm

# Baked in by CI (build-args): git sha, version tag, build date.
ARG VCS_REF=unknown
ARG VERSION=dev
ARG BUILD_DATE=unknown
ARG NODE_VERSION=24.19.0
ARG PI_VERSION=1.10.0
LABEL org.opencontainers.image.revision=$VCS_REF \
      org.opencontainers.image.version=$VERSION \
      org.opencontainers.image.created=$BUILD_DATE

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    DATA_DIR=/data \
    PROXY_UDS=/run/skynet_agents/proxy.sock \
    LISTEN_API=0.0.0.0:8090 \
    SKYNET_AGENTS_HARNESS=pi \
    AGENTS_DIR=/agents \
    PI_PACKAGE_DIR=/usr/local/lib/node_modules \
    NODE_BIN=/usr/local/bin/node

# bubblewrap: the sandbox; git: the memory sync (M4); tzdata: the agents' time zones; tini: reaps the
# sandboxed children; curl: the healthcheck; xz-utils: unpacking Node.
RUN apt-get update \
 && apt-get install -y --no-install-recommends bubblewrap git ca-certificates curl tini procps tzdata xz-utils \
 && rm -rf /var/lib/apt/lists/* \
 && useradd -m -u 1000 -s /bin/bash skynet \
 && mkdir -p /data /run/skynet_agents /agents \
 && chown -R skynet:skynet /data /run/skynet_agents

# Node and pi go under /usr/local: /usr is bound read-only into every sandbox, so the harness runtime
# needs no extra mount of its own (SANDBOX_RUNTIME_PATHS stays at its default).
RUN cd /tmp \
 && curl -fsSL "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz" -o node.tar.xz \
 && tar -xJf node.tar.xz --strip-components=1 -C /usr/local \
 && rm node.tar.xz \
 && npm install -g --ignore-scripts "@earendil-works/pi-coding-agent@${PI_VERSION}" \
 && npm cache clean --force

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /bin/

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY skynet_agents ./skynet_agents
COPY scripts ./scripts
RUN uv sync --frozen --no-dev --no-editable

USER skynet
VOLUME ["/data"]
EXPOSE 8090
HEALTHCHECK --interval=60s --timeout=5s --start-period=30s --retries=3 \
  CMD curl -fsS 127.0.0.1:8090/health || exit 1

# `python -m skynet_agents bwrap-ok` appends to the entrypoint: the deployment check
ENTRYPOINT ["/usr/bin/tini", "--", "/app/.venv/bin/python", "-m", "skynet_agents"]
