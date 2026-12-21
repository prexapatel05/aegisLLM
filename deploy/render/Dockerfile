# Single-container image for free hosting (Render free web service, 512 MB).
# Runs the gateway (with the usage worker in-process), the admin console's Node
# server, and Caddy in front of both on Render's $PORT. Build context: repo root.
#   docker build -f deploy/render/Dockerfile -t aegis-render .

FROM --platform=$BUILDPLATFORM node:22-bookworm-slim AS console
WORKDIR /app
COPY dashboard/package.json dashboard/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY dashboard/tsconfig.json dashboard/vite.config.ts dashboard/index.html ./
COPY dashboard/src ./src
RUN npm run build


FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev
RUN /app/.venv/bin/python -c "from fastembed import TextEmbedding; \
TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/app/models')"


FROM python:3.12-slim
COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=caddy:2 /usr/bin/caddy /usr/local/bin/caddy
RUN groupadd --system aegis && useradd --system --gid aegis --home /app aegis
WORKDIR /app
COPY --from=builder --chown=aegis:aegis /app /app
COPY --chown=aegis:aegis config ./config
COPY --chown=aegis:aegis alembic.ini ./
COPY --chown=aegis:aegis migrations ./migrations
COPY --chown=aegis:aegis dashboard/server ./console/server
COPY --from=console --chown=aegis:aegis /app/dist ./console/dist
COPY --chown=aegis:aegis deploy/render/Caddyfile deploy/render/start.sh ./deploy/
RUN rm -f console/server/*.test.mjs && chmod +x deploy/start.sh

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    NODE_ENV=production \
    XDG_DATA_HOME=/tmp XDG_CONFIG_HOME=/tmp \
    AEGIS_EMBED_CACHE_DIR=/app/models \
    AEGIS_CONFIG_PATH=/app/config/config.yaml \
    AEGIS_INPROCESS_WORKER=true \
    AEGIS_EMBED_THREADS=1 \
    AEGIS_PG_POOL_MIN_SIZE=0 \
    AEGIS_PG_POOL_MAX_SIZE=5 \
    AEGIS_PG_IDLE_TIMEOUT_S=60 \
    AEGIS_WORKER_CACHE_CLEANUP_EVERY_S=21600 \
    AEGIS_USAGE_STREAM_MAXLEN=10000 \
    PORT=10000
USER aegis
EXPOSE 10000
CMD ["/app/deploy/start.sh"]
