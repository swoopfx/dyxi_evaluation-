from pathlib import Path
from typing import Any

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent


class Config(BaseSettings):
    """Application, GCS, BigQuery, security, and LLM configuration loaded from root .env."""

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Provider API keys
    gemini_api_key: str | None = None
    openai_api_key: str | None = None
    deepseek_api_key: str | None = None

    # LLM model identifiers (LiteLLM provider-prefixed format)
    primary_llm_model: str = "gemini/gemini-3.5-flash-lite"
    fallback_openai_model: str = "openai/gpt-6-luna"
    fallback_deepseek_model: str = "deepseek/deepseek-v4-flash"

    # LiteLLM Router configuration
    llm_routing_strategy: str = "least-busy"
    llm_num_retries: int = 2
    llm_timeout: float = 60.0
    llm_allowed_fails: int = 2
    llm_cooldown_time: float = 30.0

    # Google Cloud Storage configuration
    gcs_bucket_name: str | None = None
    gcs_project_id: str | None = None
    gcs_credentials_path: str | None = None
    gcs_base_prefix: str = ""
    gcs_max_files: int = 50
    gcs_max_file_size_bytes: int = 10 * 1024 * 1024  # 10 MiB per file
    gcs_max_total_bytes: int = 50 * 1024 * 1024  # 50 MiB total downloaded
    gcs_max_context_chars: int = 120_000
    gcs_max_pdf_pages: int = 200
    gcs_max_docx_uncompressed_bytes: int = 25 * 1024 * 1024  # 25 MiB zip-bomb cap
    gcs_download_timeout: float = 30.0

    # Google BigQuery configuration
    bq_project_id: str | None = None
    bq_dataset_id: str | None = None
    bq_location: str = "US"
    bq_credentials_path: str | None = None
    bq_enabled: bool = True

    # API security settings
    api_key: str | None = None
    require_api_key: bool = True
    max_payload_bytes: int = 512 * 1024  # 512 KiB max request payload
    max_payload_depth: int = 10
    rate_limit_requests: int = 30
    rate_limit_window_seconds: int = 60

    # Web application settings
    app_name: str = "dyxi_ingest API"
    app_version: str = "0.1.0"
    debug: bool = False
    host: str = "127.0.0.1"
    port: int = 8000
    cors_origins: list[str] = ["http://localhost:3000"]

    def build_litellm_model_list(self) -> list[dict[str, Any]]:
        """Build LiteLLM Router model_list with Gemini as primary and GPT/DeepSeek as fallback pool."""
        primary_params: dict[str, Any] = {"model": self.primary_llm_model}
        if self.gemini_api_key:
            primary_params["api_key"] = self.gemini_api_key

        openai_params: dict[str, Any] = {"model": self.fallback_openai_model}
        if self.openai_api_key:
            openai_params["api_key"] = self.openai_api_key

        deepseek_params: dict[str, Any] = {"model": self.fallback_deepseek_model}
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


config = Config()
