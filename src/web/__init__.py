"""Web application package facade.

What:
    Exposes the ASGI `app` instance and `create_app` factory from `web.main`.

Why:
    Allows Uvicorn, FastAPI CLI, and tests to import `web:app` or `web.main:app`
    consistently without coupling to internal module organization.
"""

from web.main import app, create_app

__all__ = ["app", "create_app"]
