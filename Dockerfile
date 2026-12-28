FROM node:24-bookworm-slim

# System libraries for Chromium let the workflow run browser tests on the apps it builds.
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv git ca-certificates curl procps tini \
 && npx --yes playwright@1 install-deps chromium \
 && npm install -g @anthropic-ai/claude-code@2.1.346 \
 && rm -rf /var/lib/apt/lists/* /root/.npm

# The server runs as root only to hold secrets out of reach; every agent process is
# started as this unprivileged account with an allow-listed environment.
RUN useradd --create-home --shell /bin/bash agent && chmod 700 /root

WORKDIR /opt/factory
COPY pyproject.toml ./
COPY factory ./factory
COPY .agents ./.agents
COPY .claude/skills ./.claude/skills
COPY context/templates ./context/templates
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir -e .

ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    FACTORY_DATA_DIR=/data \
    FACTORY_AGENT_USER=agent \
    FACTORY_PERMISSION_MODE=bypassPermissions
# /home/agent keeps agent sessions, which resuming a project after a restart needs.
VOLUME ["/data", "/home/agent"]
EXPOSE 8000
HEALTHCHECK CMD curl -fsS http://127.0.0.1:${PORT:-8000}/healthz || exit 1
ENTRYPOINT ["tini", "-g", "--"]
CMD ["sh", "-c", "exec faustyna serve --host 0.0.0.0 --port ${PORT:-8000}"]
