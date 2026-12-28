"""Production preflight & bootstrap script for Google Cloud Run deployments.

What:
    Runs mandatory production readiness checks using root `config.py` (which loads
    `.env` locally and Cloud Run environment variables / Secret Manager secrets in
    production):
      1. Inspects Google BigQuery to verify the configured dataset (database), all
         11 normalized evaluation tables, and the `is_deprecated` column exist. If
         missing, creates/migrates them automatically and re-verifies readiness.
      2. Verifies that `GEMINI_API_KEY`, `OPENAI_API_KEY`, and `DEEPSEEK_API_KEY`
         are all present and non-placeholder; if any key is missing, emits a Google
         Cloud Error Reporting structured error to stderr and exits non-zero.
      3. Optionally starts the Uvicorn ASGI server bound to `0.0.0.0:$PORT` when
         invoked with `--start-server` (the default Cloud Run container entrypoint).

Why:
    Google Cloud Run parses single-line JSON logs on stdout/stderr into Cloud
    Logging severity levels and automatically ingests `ReportedErrorEvent` payloads
    into Cloud Error Reporting. Failing fast with a non-zero exit code prevents a
    misconfigured Cloud Run revision from passing startup probes or serving broken
    traffic.

Usage:
    # Run as a standalone preflight check or Google Cloud Run Job:
    uv run python scripts/prod_bootstrap.py

    # Run as the Cloud Run Service container entrypoint (preflight + Uvicorn):
    uv run python scripts/prod_bootstrap.py --start-server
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

# Ensure root `config.py` and `src/` packages resolve cleanly regardless of CWD.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
for p in (str(PROJECT_ROOT), str(SRC_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from config import Config, config  # noqa: E402
from dyxi_ingest.bigquery_store import (  # noqa: E402
    BigQueryStoreError,
    create_bigquery_client,
    ensure_bigquery_tables,
    inspect_bigquery_schema,
)

# Common template placeholders that must never be treated as valid production keys.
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
    """Collect standard Google Cloud Run runtime metadata from environment variables.

    Why:
        Attaching `K_SERVICE`, `K_REVISION`, `K_CONFIGURATION`, `CLOUD_RUN_JOB`,
        and `CLOUD_RUN_EXECUTION` correlates bootstrap logs with the exact Cloud Run
        revision or job execution in Cloud Logging and Cloud Error Reporting.
    """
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
    """Emit a Google Cloud Logging / Cloud Error Reporting conformant JSON log line.

    Why:
        - Cloud Run automatically parses `severity`, `message`, and `timestamp` fields
          from single-line JSON written to stdout/stderr.
        - Including `@type: ReportedErrorEvent` and `serviceContext` on `ERROR`/`CRITICAL`
          events triggers automatic aggregation in Google Cloud Error Reporting.
    """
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


def check_and_provision_bigquery(
    *,
    cfg: Config,
    bq_client: Any | None = None,
) -> dict[str, Any]:
    """Verify BigQuery dataset and all 11 tables exist; create them automatically if absent.

    Why:
        Ensures first-time Cloud Run deployments or fresh environments self-provision
        the normalized BigQuery schema before serving traffic, while existing deployments
        verify schema health without unnecessary DDL writes.
    """
    log_cloud_event(
        "INFO",
        "Checking BigQuery dataset and table availability.",
        cfg=cfg,
        bq_project_id=cfg.bq_project_id or cfg.gcs_project_id,
        bq_dataset_id=cfg.bq_dataset_id,
        bq_location=cfg.bq_location,
    )

    client = bq_client or create_bigquery_client(cfg)
    status = inspect_bigquery_schema(client=client, cfg=cfg)

    if status["ready"]:
        log_cloud_event(
            "INFO",
            "BigQuery dataset and all required tables are already available.",
            cfg=cfg,
            dataset_fqn=status["dataset_fqn"],
            table_count=len(status["existing_tables"]),
        )
        return {**status, "provisioned": False}

    log_cloud_event(
        "WARNING",
        "BigQuery schema incomplete; creating missing dataset, tables, or columns.",
        cfg=cfg,
        dataset_fqn=status["dataset_fqn"],
        dataset_exists=status["dataset_exists"],
        missing_tables=status["missing_tables"],
        missing_columns=status["missing_columns"],
    )

    created_tables = ensure_bigquery_tables(client=client, cfg=cfg)
    verified = inspect_bigquery_schema(client=client, cfg=cfg)

    if not verified["ready"]:
        raise BootstrapValidationError(
            f"BigQuery provisioning completed but schema is still incomplete: "
            f"missing_tables={verified['missing_tables']}, missing_columns={verified['missing_columns']}"
        )

    log_cloud_event(
        "INFO",
        "BigQuery dataset and normalized tables provisioned and verified.",
        cfg=cfg,
        dataset_fqn=verified["dataset_fqn"],
        tables_ensured=len(created_tables),
    )
    return {**verified, "provisioned": True}


def check_llm_api_keys(*, cfg: Config) -> dict[str, bool]:
    """Verify Gemini, OpenAI, and DeepSeek API keys are configured; raise if any are missing.

    Why:
        The LiteLLM router relies on Gemini as primary and OpenAI + DeepSeek as the
        `least-busy` fallback pool. Failing startup immediately when any key is missing
        prevents silent failover failures in production.
    """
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
    bq_client: Any | None = None,
) -> dict[str, Any]:
    """Run all production bootstrap checks in order (BigQuery -> LLM keys -> deploy summary)."""
    active_cfg = cfg or config

    # 1. Check BigQuery database (dataset) and tables first; create if missing.
    bq_status = check_and_provision_bigquery(cfg=active_cfg, bq_client=bq_client)

    # 2. Check required Gemini, OpenAI, and DeepSeek API keys; throw error if missing.
    llm_keys = check_llm_api_keys(cfg=active_cfg)

    # 3. Warn if API key guard is enabled without an API_KEY configured.
    if active_cfg.require_api_key and not _is_valid_secret(active_cfg.api_key):
        log_cloud_event(
            "WARNING",
            "REQUIRE_API_KEY is true but API_KEY is unset; protected endpoints will return HTTP 503.",
            cfg=active_cfg,
        )

    summary = {
        "bigquery": bq_status,
        "llm_keys_present": llm_keys,
        "gcs_bucket_configured": bool(active_cfg.gcs_bucket_name),
        "api_auth_required": active_cfg.require_api_key,
    }
    log_cloud_event(
        "INFO",
        "Production bootstrap checks passed; service is ready for Cloud Run traffic.",
        cfg=active_cfg,
        summary={
            "dataset_fqn": bq_status["dataset_fqn"],
            "provisioned": bq_status["provisioned"],
            "llm_keys_present": llm_keys,
            "gcs_bucket_configured": summary["gcs_bucket_configured"],
        },
    )
    return summary


def _exec_uvicorn(cfg: Config) -> None:
    """Replace current process with Uvicorn listening on Cloud Run's `$PORT` (default 8080)."""
    bind_host = os.getenv("HOST", "0.0.0.0")
    bind_port = os.getenv("PORT", str(cfg.port))
    log_cloud_event(
        "INFO",
        f"Starting Uvicorn ASGI server on {bind_host}:{bind_port}.",
        cfg=cfg,
        bind_host=bind_host,
        bind_port=int(bind_port),
    )
    os.execv(
        sys.executable,
        [
            sys.executable,
            "-m",
            "uvicorn",
            "web.main:app",
            "--host",
            bind_host,
            "--port",
            str(bind_port),
            "--proxy-headers",
            "--forwarded-allow-ips",
            "*",
        ],
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Google Cloud Run production bootstrap: verify/create BigQuery schema and validate LLM keys."
    )
    parser.add_argument(
        "--start-server",
        action="store_true",
        help="Start Uvicorn bound to 0.0.0.0:$PORT after all bootstrap checks succeed.",
    )
    args = parser.parse_args()

    try:
        run_bootstrap(cfg=config)
    except (BootstrapValidationError, BigQueryStoreError) as exc:
        log_cloud_event(
            "CRITICAL",
            str(exc),
            cfg=config,
            error=exc,
        )
        return 1
    except Exception as exc:
        log_cloud_event(
            "CRITICAL",
            f"Unexpected fatal error during production bootstrap: {exc}",
            cfg=config,
            error=exc,
        )
        return 1

    if args.start_server:
        _exec_uvicorn(config)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
