"""Web-layer configuration bridge.

What:
    Re-exports the root `Config` class (as `Settings`) and singleton `config`
    instance (as `settings`) from the repository root `config.py`.

Why:
    Ensures FastAPI routes, middleware, and security helpers read the exact same
    `.env`-backed settings object as the GCS, LiteLLM, and database modules,
    eliminating configuration drift.
"""

import sys
from pathlib import Path

# Add repository root to `sys.path` so root `config.py` resolves regardless of CWD.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config as Settings  # noqa: E402
from config import config as settings  # noqa: E402

__all__ = ["Settings", "settings"]
