"""Public package facade for `dyxi_ingest`.

What:
    Re-exports the core LLM routing helpers, prompt templates, recursive GCS
    document reader, and BigQuery storage/query functions from one namespace.

Why:
    Provides a stable top-level import path (`from dyxi_ingest import ...`) so
    web routes, scripts, and downstream callers do not depend on internal file layout.
"""

from dyxi_ingest.bigquery_store import (
    BigQueryConfigurationError,
    BigQueryInsertError,
    BigQueryInsertResult,
    BigQueryQueryError,
    BigQueryStoreError,
    NormalizedEvaluationRecords,
    build_read_evaluations_sql,
    create_bigquery_client,
    deprecate_evaluation,
    deprecate_user_evaluations,
    ensure_bigquery_tables,
    insert_evaluation_records,
    inspect_bigquery_schema,
    normalize_evaluation_records,
    read_evaluations_by_user,
    render_create_tables_sql,
)
from dyxi_ingest.gcs_reader import (
    ExtractedDocument,
    GCSConfigurationError,
    GCSFolderContext,
    GCSFolderNotFoundError,
    GCSReaderError,
    InvalidFolderNameError,
    SkippedFile,
    read_gcs_folder_recursive,
)
from dyxi_ingest.llm import acall_llm, build_messages, call_llm, create_llm_router, get_llm_router
from dyxi_ingest.prompts import (
    SYSTEM_PROMPT,
    USER_PROMPT_TEMPLATE,
    format_evaluation_variables,
)

__all__ = [
    "BigQueryConfigurationError",
    "BigQueryInsertError",
    "BigQueryInsertResult",
    "BigQueryQueryError",
    "BigQueryStoreError",
    "ExtractedDocument",
    "GCSConfigurationError",
    "GCSFolderContext",
    "GCSFolderNotFoundError",
    "GCSReaderError",
    "InvalidFolderNameError",
    "NormalizedEvaluationRecords",
    "SYSTEM_PROMPT",
    "SkippedFile",
    "USER_PROMPT_TEMPLATE",
    "acall_llm",
    "build_messages",
    "build_read_evaluations_sql",
    "call_llm",
    "create_bigquery_client",
    "create_llm_router",
    "deprecate_evaluation",
    "deprecate_user_evaluations",
    "ensure_bigquery_tables",
    "format_evaluation_variables",
    "get_llm_router",
    "insert_evaluation_records",
    "inspect_bigquery_schema",
    "main",
    "normalize_evaluation_records",
    "read_evaluations_by_user",
    "read_gcs_folder_recursive",
    "render_create_tables_sql",
]


def main() -> None:
    """Default CLI entry point registered in `pyproject.toml` (`dyxi-ingest`)."""
    print("Hello from dyxi-ingest!")
