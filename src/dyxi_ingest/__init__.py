"""Public package facade for `dyxi_ingest`.

What:
    Re-exports the core LLM routing helpers, prompt templates, recursive GCS
    document reader, and PostgreSQL/MySQL relational storage functions from one
    namespace.

Why:
    Provides a stable top-level import path (`from dyxi_ingest import ...`) so
    web routes, scripts, and downstream callers do not depend on internal file layout.
"""

from dyxi_ingest.database_store import (
    DatabaseConfigurationError,
    DatabaseInsertError,
    DatabaseInsertResult,
    DatabaseQueryError,
    DatabaseStoreError,
    NormalizedEvaluationRecords,
    create_db_engine,
    deprecate_evaluation,
    deprecate_user_evaluations,
    dispose_cached_engines,
    ensure_database_tables,
    get_create_tables_sql,
    get_db_engine,
    insert_evaluation_records,
    inspect_database_schema,
    normalize_evaluation_records,
    read_evaluations_by_user,
    resolve_database_connection,
)
from dyxi_ingest.gcs_reader import (
    ExtractedDocument,
    GCSConfigurationError,
    GCSFolderContext,
    GCSReaderError,
    InvalidFolderNameError,
    SkippedFile,
    get_docling_converter,
    read_gcs_folder_recursive,
)
from dyxi_ingest.llm import acall_llm, build_messages, call_llm, create_llm_router, get_llm_router
from dyxi_ingest.prompts import (
    SYSTEM_PROMPT,
    USER_PROMPT_TEMPLATE,
    format_evaluation_variables,
)

__all__ = [
    "DatabaseConfigurationError",
    "DatabaseInsertError",
    "DatabaseInsertResult",
    "DatabaseQueryError",
    "DatabaseStoreError",
    "ExtractedDocument",
    "GCSConfigurationError",
    "GCSFolderContext",
    "GCSReaderError",
    "InvalidFolderNameError",
    "NormalizedEvaluationRecords",
    "SYSTEM_PROMPT",
    "SkippedFile",
    "USER_PROMPT_TEMPLATE",
    "acall_llm",
    "build_messages",
    "call_llm",
    "create_db_engine",
    "create_llm_router",
    "deprecate_evaluation",
    "deprecate_user_evaluations",
    "dispose_cached_engines",
    "ensure_database_tables",
    "format_evaluation_variables",
    "get_create_tables_sql",
    "get_db_engine",
    "get_docling_converter",
    "get_llm_router",
    "insert_evaluation_records",
    "inspect_database_schema",
    "main",
    "normalize_evaluation_records",
    "read_evaluations_by_user",
    "read_gcs_folder_recursive",
    "resolve_database_connection",
]


def main() -> None:
    """Default CLI entry point registered in `pyproject.toml` (`dyxi-ingest`)."""
    print("Hello from dyxi-ingest!")
