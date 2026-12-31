"""Health and readiness probe router for Google Cloud Run.

What:
    Exposes:
      * `GET /health`: Fast, unauthenticated liveness probe returning service metadata.
      * `GET /ready`: Lightweight startup/readiness probe validating that required
        runtime configuration (GCS bucket, LLM keys, database target, API key, and
        pre-baked Docling model directory if configured) is loaded without making
        external network or paid API calls.

Why:
    Cloud Run liveness probes need an instant zero-dependency check (`/health`),
    while startup/readiness probes and deployment smoke checks benefit from verifying
    configuration completeness (`/ready`) without exposing secret values.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Response, status
from pydantic import BaseModel

from web.config import settings
from web.logging_config import is_cloud_run

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    """Typed response payload for the `/health` liveness probe."""

    status: str
    service: str
    version: str
    environment: str
    config_source: str


class ReadinessResponse(BaseModel):
    """Typed response payload for the `/ready` startup/readiness probe."""

    status: str
    service: str
    version: str
    environment: str
    config_source: str
    checks: dict[str, bool]


def _has_value(value: str | None) -> bool:
    return bool(value and value.strip())


@router.get("/health", response_model=HealthResponse, summary="Liveness health check")
async def health_check() -> HealthResponse:
    """Return service liveness metadata without touching external dependencies."""
    return HealthResponse(
        status="ok",
        service=settings.app_name,
        version=settings.app_version,
        environment="cloud_run" if is_cloud_run() else "local",
        config_source=settings.config_source,
    )


@router.get("/ready", response_model=ReadinessResponse, summary="Readiness probe")
async def readiness_check(response: Response) -> ReadinessResponse:
    """Verify local runtime configuration readiness without triggering paid API calls."""
    docling_path = (settings.docling_artifacts_path or "").strip()
    has_db_config = _has_value(settings.database_url) or (
        _has_value(settings.db_name)
        and _has_value(settings.db_user)
        and (_has_value(settings.db_host) or _has_value(settings.db_instance_connection_name))
    )
    checks: dict[str, bool] = {
        "gcs_bucket_configured": _has_value(settings.gcs_bucket_name),
        "gemini_api_key_configured": _has_value(settings.gemini_api_key),
        "openai_api_key_configured": _has_value(settings.openai_api_key),
        "deepseek_api_key_configured": _has_value(settings.deepseek_api_key),
        "database_configured": (not settings.db_enabled) or has_db_config,
        "api_key_configured": (not settings.require_api_key) or _has_value(settings.api_key),
        "docling_artifacts_ready": (not docling_path) or Path(docling_path).is_dir(),
    }
    all_ready = all(checks.values())
    if not all_ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return ReadinessResponse(
        status="ready" if all_ready else "not_ready",
        service=settings.app_name,
        version=settings.app_version,
        environment="cloud_run" if is_cloud_run() else "local",
        config_source=settings.config_source,
        checks=checks,
    )
