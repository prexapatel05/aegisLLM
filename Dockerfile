# One image for all three apps (gateway, worker, mock provider); the command differs.
# Multi-arch: docker buildx build --platform linux/amd64,linux/arm64 .

FROM python:3.12-slim AS builder
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app

# dependencies first, for layer caching
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project

COPY src ./src
RUN uv sync --frozen --no-dev

# Download the embedding model at build time so containers start without network.
ENV FASTEMBED_CACHE_DIR=/app/models
RUN /app/.venv/bin/python -c "from fastembed import TextEmbedding; \
TextEmbedding('BAAI/bge-small-en-v1.5', cache_dir='/app/models')"


FROM python:3.12-slim
RUN groupadd --system aegis && useradd --system --gid aegis --home /app aegis
WORKDIR /app
COPY --from=builder --chown=aegis:aegis /app /app
COPY --chown=aegis:aegis config ./config
COPY --chown=aegis:aegis alembic.ini ./
COPY --chown=aegis:aegis migrations ./migrations

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    AEGIS_EMBED_CACHE_DIR=/app/models \
    AEGIS_CONFIG_PATH=/app/config/config.yaml
USER aegis
EXPOSE 8080

# One uvicorn worker per container; scale by running more containers.
CMD ["uvicorn", "aegis_gateway.main:app", "--host", "0.0.0.0", "--port", "8080", \
     "--loop", "uvloop", "--http", "httptools", "--no-access-log", \
     "--timeout-graceful-shutdown", "30"]
