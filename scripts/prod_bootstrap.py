"""One-time production deployment bootstrap script for Google Cloud Run.

What:
    Designed to run ONCE per deployment (as a single-task Google Cloud Run Job
    or Cloud Build pre-deploy step — NOT on every autoscaled container cold start):
      1. Connects to the configured PostgreSQL or MySQL database (TCP `DATABASE_URL`
         or Google Cloud SQL Unix socket) and verifies all 11 normalized evaluation
         tables and `evaluations.is_deprecated` exist. If missing, creates/migrates
         them automatically and re-verifies readiness.
      2. Verifies that `GEMINI_API_KEY`, `OPENAI_API_KEY`, and `DEEPSEEK_API_KEY`
         are all present and non-placeholder; if any key is missing, emits a Google
         Cloud Error Reporting structured error to stderr and exits non-zero.

Why:
    Running `prod_bootstrap.py` once at deployment time (via `cloudbuild.yaml` and a
    Cloud Run Job with `--tasks=1 --max-retries=0`) avoids redundant DDL checks on
    every cold start / scale-out while blocking unhealthy revisions from being
    deployed if database setup or LLM API keys fail validation.

Usage:
    uv run python scripts/prod_bootstrap.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for p in (str(PROJECT_ROOT), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from config import Config, config  # noqa: E402
from dyxi_ingest.database_store import (  # noqa: E402
    DatabaseStoreError,
    ensure_database_tables,
    get_db_engine,
    inspect_database_schema,
)

_PLACEHOLDER_PREFIXES: tuple[str, ...] = (
    "your-",
    "replace-with-",
    "changeme",
    "placeholder",
    "<",
)

REQUIRED_LLM_KEY_FIELDS: tuple[tuple[str, str], ...] = (
    ("GEMINI_API_KEY", "gemini_api_key"),
    ("OPENAI_API_KEY", "openai_api_key"),
    ("DEEPSEEK_API_KEY", "deepseek_api_key"),
)


class BootstrapValidationError(RuntimeError):
    """Raised when a mandatory production readiness check fails."""


def _cloud_run_context(cfg: Config) -> dict[str, Any]:
    """Collect standard Google Cloud Run runtime metadata from environment variables."""
    return {
        "service": os.getenv("K_SERVICE") or os.getenv("CLOUD_RUN_JOB") or "dyxi-ingest",
        "revision": os.getenv("K_REVISION") or os.getenv("CLOUD_RUN_EXECUTION") or cfg.app_version,
        "configuration": os.getenv("K_CONFIGURATION"),
        "port": int(os.getenv("PORT", str(cfg.port))),
        "environment": "cloud_run" if (os.getenv("K_SERVICE") or os.getenv("CLOUD_RUN_JOB")) else "local",
    }


def log_cloud_event(
    severity: str,
    message: str,
    *,
    cfg: Config,
    error: BaseException | None = None,
    **fields: Any,
) -> None:
    """Emit a Google Cloud Logging / Cloud Error Reporting conformant JSON log line."""
    ctx = _cloud_run_context(cfg)
    payload: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "severity": severity.upper(),
        "component": "dyxi_ingest.prod_bootstrap",
        "message": message,
        "cloud_run": ctx,
        **fields,
    }

    if severity.upper() in ("ERROR", "CRITICAL"):
        payload["@type"] = (
            "type.googleapis.com/google.devtools.clouderrorreporting.v1beta1.ReportedErrorEvent"
        )
        payload["serviceContext"] = {
            "service": ctx["service"],
            "version": ctx["revision"],
        }
        if error is not None:
            payload["error_type"] = type(error).__name__
            payload["stack_trace"] = "".join(
                traceback.format_exception(type(error), error, error.__traceback__)
            )

    stream = sys.stderr if severity.upper() in ("ERROR", "CRITICAL") else sys.stdout
    print(json.dumps(payload, ensure_ascii=False, default=str), file=stream, flush=True)


def _is_valid_secret(value: str | None) -> bool:
    """Return True if a secret value is non-empty and not an unedited template placeholder."""
    if not value:
        return False
    cleaned = value.strip()
    if not cleaned:
        return False
    lowered = cleaned.lower()
    return not any(lowered.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES)


def check_and_provision_database(
    *,
    cfg: Config,
    engine: Any | None = None,
) -> dict[str, Any]:
    """Verify PostgreSQL/MySQL connectivity and all 11 normalized tables; create if absent."""
    log_cloud_event(
        "INFO",
        "Checking relational database connectivity and schema availability.",
        cfg=cfg,
        db_dialect=cfg.db_dialect,
        cloud_sql_instance=cfg.db_instance_connection_name or None,
    )

    active_engine = engine or get_db_engine(cfg)
    status = inspect_database_schema(engine=active_engine, cfg=cfg)

    if status["ready"]:
        log_cloud_event(
            "INFO",
            "Database and all required normalized tables are already available.",
            cfg=cfg,
            dialect=status["dialect"],
            target=status["target"],
            table_count=len(status["existing_tables"]),
        )
        return {**status, "provisioned": False}

    log_cloud_event(
        "WARNING",
        "Database schema incomplete; creating missing tables or columns.",
        cfg=cfg,
        dialect=status["dialect"],
        target=status["target"],
        missing_tables=status["missing_tables"],
        missing_columns=status["missing_columns"],
    )

    ensured_tables = ensure_database_tables(engine=active_engine, cfg=cfg)
    verified = inspect_database_schema(engine=active_engine, cfg=cfg)

    if not verified["ready"]:
        raise BootstrapValidationError(
            f"Database provisioning completed but schema is still incomplete: "
            f"missing_tables={verified['missing_tables']}, missing_columns={verified['missing_columns']}"
        )

    log_cloud_event(
        "INFO",
        "Database normalized tables provisioned and verified.",
        cfg=cfg,
        dialect=verified["dialect"],
        target=verified["target"],
        tables_ensured=len(ensured_tables),
    )
    return {**verified, "provisioned": True}


def check_llm_api_keys(*, cfg: Config) -> dict[str, bool]:
    """Verify Gemini, OpenAI, and DeepSeek API keys are configured; raise if any are missing."""
    presence: dict[str, bool] = {}
    missing_keys: list[str] = []

    for env_name, attr_name in REQUIRED_LLM_KEY_FIELDS:
        ok = _is_valid_secret(getattr(cfg, attr_name, None))
        presence[env_name] = ok
        if not ok:
            missing_keys.append(env_name)

    if missing_keys:
        raise BootstrapValidationError(
            "Missing or placeholder required LLM API key(s) in configuration: "
            + ", ".join(missing_keys)
            + ". Configure them via Google Cloud Run Secret Manager (--set-secrets) or .env."
        )

    log_cloud_event(
        "INFO",
        "All required LLM provider API keys are configured.",
        cfg=cfg,
        llm_keys_present=presence,
        primary_model=cfg.primary_llm_model,
        fallback_models=[cfg.fallback_openai_model, cfg.fallback_deepseek_model],
        routing_strategy=cfg.llm_routing_strategy,
    )
    return presence


def run_bootstrap(
    *,
    cfg: Config | None = None,
    engine: Any | None = None,
) -> dict[str, Any]:
    """Run all production bootstrap checks in order (Database -> LLM keys -> deploy summary)."""
    active_cfg = cfg or config

    # 1. Check PostgreSQL/MySQL schema first; create missing tables/columns automatically.
    db_status = check_and_provision_database(cfg=active_cfg, engine=engine)

    # 2. Check required Gemini, OpenAI, and DeepSeek API keys; throw error if missing.
    llm_keys = check_llm_api_keys(cfg=active_cfg)

    # 3. Warn if API key guard is enabled without an API_KEY configured.
    if active_cfg.require_api_key and not _is_valid_secret(active_cfg.api_key):
        log_cloud_event(
            "WARNING",
            "REQUIRE_API_KEY is true but API_KEY is unset; protected endpoints will return HTTP 503.",
            cfg=active_cfg,
        )

    log_cloud_event(
        "INFO",
        "Production bootstrap checks passed; service is ready for Cloud Run traffic.",
        cfg=active_cfg,
        summary={
            "config_source": active_cfg.config_source,
            "db_dialect": db_status["dialect"],
            "db_target": db_status["target"],
            "provisioned": db_status["provisioned"],
            "llm_keys_present": llm_keys,
            "gcs_bucket_configured": bool(active_cfg.gcs_bucket_name),
        },
    )
    return {
        "database": db_status,
        "llm_keys_present": llm_keys,
        "gcs_bucket_configured": bool(active_cfg.gcs_bucket_name),
        "api_auth_required": active_cfg.require_api_key,
    }


def main() -> int:
    """Execute one-time deployment bootstrap checks and exit 0 on success or 1 on failure."""
    argparse.ArgumentParser(
        description="One-time Google Cloud Run deployment bootstrap: verify/create PostgreSQL/MySQL schema and validate LLM keys."
    ).parse_args()

    try:
        run_bootstrap(cfg=config)
    except Exception as exc:
        msg = (
            str(exc)
            if isinstance(exc, (BootstrapValidationError, DatabaseStoreError))
            else f"Unexpected fatal error during production bootstrap: {exc}"
        )
        log_cloud_event("CRITICAL", msg, cfg=config, error=exc)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
