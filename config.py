"""Root configuration module for dyxi_ingest.

What:
    Centralizes all runtime settings (LLM providers, LiteLLM router tuning,
    Google Cloud Storage limits, Google BigQuery targets, API security guards,
    and FastAPI server options) loaded from the project root `.env` file.

Why:
    Keeping a single Pydantic `BaseSettings` source of truth guarantees type-safe
    validation at startup, prevents hardcoded secrets in source code, and allows
    every module (`dyxi_ingest`, `web`, and `scripts`) to share identical settings.
"""

from pathlib import Path
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict

# Anchor `.env` resolution to the repository root so commands launched from
# any working directory (e.g., `src/web` or `scripts/`) still load the same file.
BASE_DIR = Path(__file__).resolve().parent


class Config(BaseSettings):
    """Application, GCS, BigQuery, security, and LLM configuration loaded from root `.env`."""

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        # Ignore unrelated environment variables present on the host OS.
        extra="ignore",
    )

    # --- Provider API Keys ---
    # Optional at import time so tests and dry-run scripts can load config without
    # requiring live credentials; providers validate keys when requests are made.
    gemini_api_key: str | None = None
    openai_api_key: str | None = None
    deepseek_api_key: str | None = None

    # --- LLM Model Identifiers (LiteLLM provider-prefixed format) ---
    # Explicit provider prefixes (`gemini/`, `openai/`, `deepseek/`) ensure LiteLLM
    # always routes to the intended provider even for newly released model names.
    primary_llm_model: str = "gemini/gemini-3.5-flash-lite"
    fallback_openai_model: str = "openai/gpt-6-luna"
    fallback_deepseek_model: str = "deepseek/deepseek-v4-flash"

    # --- LiteLLM Router Configuration ---
    # `least-busy` routes failover traffic to whichever fallback deployment currently
    # has the fewest in-flight requests, preventing overload on a single fallback.
    llm_routing_strategy: str = "least-busy"
    llm_num_retries: int = 2
    llm_timeout: float = 60.0
    llm_allowed_fails: int = 2
    llm_cooldown_time: float = 30.0

    # --- Google Cloud Storage (GCS) Configuration ---
    # Size, file-count, PDF page, DOCX uncompressed, and context-char caps defend
    # against memory exhaustion, zip bombs, and LLM context-window overflow.
    gcs_bucket_name: str | None = None
    gcs_project_id: str | None = None
    gcs_credentials_path: str | None = None
    gcs_base_prefix: str = ""
    gcs_max_files: int = 50
    gcs_max_file_size_bytes: int = 10 * 1024 * 1024  # 10 MiB per file
    # 50 MiB total downloaded per request
    gcs_max_total_bytes: int = 50 * 1024 * 1024
    # Generous full-context window budget (1,000,000 chars; set to 0 for unlimited)
    # so full game docs, tables, and formulas fit without chunking or breaking tables.
    gcs_max_context_chars: int = 1_000_000
    gcs_max_pdf_pages: int = 200
    gcs_max_docx_uncompressed_bytes: int = 25 * \
        1024 * 1024  # 25 MiB zip-bomb ceiling
    gcs_download_timeout: float = 30.0

    # --- Docling Full-Document Extraction Settings (No Chunking) ---
    # Accurate TableFormer mode + formula enrichment preserve complex tables and
    # mathematical/scoring formulas verbatim as Markdown for LLM evaluation.
    docling_do_table_structure: bool = True
    docling_table_mode: str = "accurate"  # "accurate" or "fast"
    docling_do_formula_enrichment: bool = True
    docling_do_ocr: bool = False
    docling_document_timeout: float = 120.0
    docling_artifacts_path: str | None = None

    # --- Google BigQuery Configuration ---
    # Authenticates exclusively via Google Cloud Run's built-in Service Account
    # identity (Application Default Credentials / `google.auth.default()`) with
    # zero credential files. For local dev, run `gcloud auth application-default login`.
    bq_project_id: str | None = None
    bq_dataset_id: str | None = None
    bq_location: str = "US"
    bq_query_timeout: float = 60.0
    bq_enabled: bool = True

    # --- API Security Settings ---
    # `require_api_key` defaults to True (fail-closed) so the API never accidentally
    # exposes paid LLM/GCS/BigQuery operations without authentication in production.
    api_key: str | None = None
    require_api_key: bool = True
    max_payload_bytes: int = 512 * 1024  # 512 KiB max gameplay payload size
    max_payload_depth: int = 10  # Prevents deeply nested JSON recursion DoS
    rate_limit_requests: int = 30
    rate_limit_window_seconds: int = 60

    # --- Web Application Settings ---
    app_name: str = "Dyxi game Evaluation"
    app_version: str = "0.1.0"
    debug: bool = False
    host: str = "127.0.0.1"
    port: int = 8000
    # Restrictive CORS default avoids exposing authenticated APIs to arbitrary origins.
    cors_origins: list[str] = ["http://localhost:3000"]

    def build_litellm_model_list(self) -> list[dict[str, Any]]:
        """Construct the LiteLLM Router `model_list` separating primary from fallback pool.

        Why two distinct `model_name` groups ("primary" and "fallback"):
            If all three deployments shared one `model_name`, `least-busy` would split
            primary traffic across all three models. Placing Gemini alone in `"primary"`
            and GPT + DeepSeek together in `"fallback"` guarantees Gemini is always tried
            first, while failovers load-balance across GPT and DeepSeek using `least-busy`.
        """
        primary_params: dict[str, Any] = {"model": self.primary_llm_model}
        if self.gemini_api_key:
            primary_params["api_key"] = self.gemini_api_key

        openai_params: dict[str, Any] = {"model": self.fallback_openai_model}
        if self.openai_api_key:
            openai_params["api_key"] = self.openai_api_key

        deepseek_params: dict[str, Any] = {
            "model": self.fallback_deepseek_model}
        if self.deepseek_api_key:
            deepseek_params["api_key"] = self.deepseek_api_key

        return [
            {
                "model_name": "primary",
                "litellm_params": primary_params,
            },
            {
                "model_name": "fallback",
                "litellm_params": openai_params,
            },
            {
                "model_name": "fallback",
                "litellm_params": deepseek_params,
            },
        ]


# Singleton configuration instance imported across the application.
config = Config()
