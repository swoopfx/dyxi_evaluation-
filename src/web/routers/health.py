"""Health-check router for liveness and readiness probes.

What:
    Exposes `GET /health` returning service status, name, and version.

Why:
    Load balancers, Kubernetes/Cloud Run health checks, and monitoring tools need
    a lightweight, unauthenticated endpoint that never triggers paid GCS, BigQuery,
    or LLM calls.
"""

from fastapi import APIRouter
from pydantic import BaseModel

from web.config import settings

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    """Typed response payload for the `/health` probe."""

    status: str
    service: str
    version: str


@router.get("/health", response_model=HealthResponse, summary="Health check")
async def health_check() -> HealthResponse:
    """Return service liveness metadata without touching external dependencies."""
    return HealthResponse(
        status="ok",
        service=settings.app_name,
        version=settings.app_version,
    )
