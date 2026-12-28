"""FastAPI router registry for the `web` package.

What:
    Re-exports modular `APIRouter` instances (starting with `health_router`).

Why:
    Keeps `web.main` uncluttered and provides a single registration point as new
    domain routers are added.
"""

from web.routers.health import router as health_router

__all__ = ["health_router"]
