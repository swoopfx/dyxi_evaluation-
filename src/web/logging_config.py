"""Structured Google Cloud Logging configuration and request trace correlation.

What:
    Configures single-line JSON logging conforming to Google Cloud Logging when
    running on Google Cloud Run (`K_SERVICE` / `CLOUD_RUN_JOB` set, or
    `LOG_FORMAT=json`), while keeping readable text logs for local development.
    Also extracts Cloud Run's `X-Cloud-Trace-Context` header into a `ContextVar`
    so every log emitted during an HTTP request correlates in Cloud Trace.

Why:
    Default Python logging writes plain text to stderr, causing Cloud Logging to
    misclassify INFO logs as ERROR and split multi-line Python tracebacks across
    separate log entries. Structured JSON on stdout preserves exact severities,
    single-entry stack traces, and request-level trace grouping.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import sys
from datetime import datetime, timezone
from typing import Any

_trace_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("gcp_trace_id", default=None)
_span_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("gcp_span_id", default=None)


def is_cloud_run() -> bool:
    """Return True when executing inside a Google Cloud Run Service or Job."""
    return bool(os.getenv("K_SERVICE") or os.getenv("CLOUD_RUN_JOB"))


def bind_cloud_trace_context(
    header_value: str | None,
    *,
    project_id: str | None,
) -> tuple[contextvars.Token[str | None], contextvars.Token[str | None]]:
    """Parse Cloud Run's `X-Cloud-Trace-Context` header into request-scoped ContextVars."""
    trace_field: str | None = None
    span_field: str | None = None
    if header_value:
        trace_part = header_value.split(";", 1)[0].strip()
        if "/" in trace_part:
            raw_trace, raw_span = trace_part.split("/", 1)
            span_field = raw_span.strip() or None
        else:
            raw_trace = trace_part
        raw_trace = raw_trace.strip()
        if raw_trace and project_id:
            trace_field = f"projects/{project_id}/traces/{raw_trace}"
        elif raw_trace:
            trace_field = raw_trace

    return _trace_id_var.set(trace_field), _span_id_var.set(span_field)


def reset_cloud_trace_context(
    tokens: tuple[contextvars.Token[str | None], contextvars.Token[str | None]],
) -> None:
    """Reset request-scoped Cloud Trace ContextVars after the request completes."""
    _trace_id_var.reset(tokens[0])
    _span_id_var.reset(tokens[1])


class CloudRunJsonFormatter(logging.Formatter):
    """Formats log records as single-line JSON compatible with Google Cloud Logging."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "severity": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if trace_id := _trace_id_var.get():
            payload["logging.googleapis.com/trace"] = trace_id
        if span_id := _span_id_var.get():
            payload["logging.googleapis.com/spanId"] = span_id
        if record.exc_info:
            payload["stack_trace"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure_logging(*, debug: bool = False) -> None:
    """Configure root logging for Cloud Run JSON output or local console formatting."""
    level = logging.DEBUG if debug else logging.INFO
    use_json = is_cloud_run() or os.getenv("LOG_FORMAT", "").strip().lower() == "json"

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(level)
    if use_json:
        handler.setFormatter(CloudRunJsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
        )

    root_logger.handlers = [handler]
