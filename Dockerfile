# syntax=docker/dockerfile:1
# Production container image for Google Cloud Run deployment of dyxi_ingest.
#
# Architecture Note (One-Time Deployment Bootstrap):
#   This image serves BOTH:
#     1. The one-time Cloud Run Job (`dyxi-ingest-bootstrap`), invoked ONCE at
#        deployment time with `python scripts/prod_bootstrap.py` (see `cloudbuild.yaml`).
#     2. The autoscaling Cloud Run Service (`dyxi-ingest`), whose default CMD
#        below runs Uvicorn directly so `prod_bootstrap.py` does NOT re-run on
#        every cold start or horizontal scale-out instance.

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

# Copy dependency manifests and application source.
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

# Start Uvicorn directly as PID 1 bound to Cloud Run's $PORT (default 8080).
# `scripts/prod_bootstrap.py` is executed once at deploy time via a Cloud Run Job
# before this service revision is deployed (see `cloudbuild.yaml`).
CMD ["sh", "-c", "exec uvicorn web.main:app --host 0.0.0.0 --port \"${PORT:-8080}\" --proxy-headers --forwarded-allow-ips='*'"]
