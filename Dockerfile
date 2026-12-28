# syntax=docker/dockerfile:1
# Production container image for Google Cloud Run deployment of dyxi_ingest.
# Uses uv for reproducible installs, runs as a non-root user, and executes
# `scripts/prod_bootstrap.py --start-server` so BigQuery schema readiness and
# LLM API keys are validated before accepting traffic on Cloud Run's $PORT.

FROM python:3.15-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    UV_LINK_MODE=copy \
    HOST=0.0.0.0 \
    PORT=8080

# Install uv from the official Astral image for fast, locked dependency installation.
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv

WORKDIR /app

# Copy dependency manifests first to leverage Docker layer caching.
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY config.py ./config.py
COPY sql ./sql
COPY scripts ./scripts

# Install locked production dependencies into /app/.venv.
RUN uv sync --frozen --no-dev

# Run as a dedicated non-root user (Cloud Run security best practice).
RUN useradd --create-home --shell /usr/sbin/nologin appuser \
    && chown -R appuser:appuser /app
USER appuser

ENV PATH="/app/.venv/bin:$PATH"

EXPOSE 8080

# Execute Cloud Run bootstrap checks (BigQuery dataset/tables + LLM keys),
# then exec Uvicorn bound to 0.0.0.0:$PORT.
CMD ["python", "scripts/prod_bootstrap.py", "--start-server"]
