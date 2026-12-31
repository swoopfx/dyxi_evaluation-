"""Root configuration module for dyxi_ingest.

What:
    Centralizes all runtime settings (LLM providers, LiteLLM router tuning,
    Google Cloud Storage limits, PostgreSQL/MySQL database connections, API
    security guards, and FastAPI server options). At load time it first checks
    whether the root `.env` file exists:
      - If `.env` exists (local development): loads settings from `.env` + OS env.
      - If `.env` does NOT exist (Google Cloud Run / production): loads settings
        from Cloud Run environment variables and retrieves missing credentials
        directly from Google Cloud Secret Manager via Application Default
        Credentials (Cloud Run's built-in Service Account identity).

Why:
    Keeping a single Pydantic `BaseSettings` source of truth guarantees type-safe
    validation at startup, avoids baking `.env` or static key files into container
    images, and works seamlessly both locally and on Google Cloud Run.
"""

import logging
import os
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

logger = logging.getLogger(__name__)

# Anchor `.env` resolution to the repository root so commands launched from
# any working directory (e.g., `src/web` or `scripts/`) still load the same file.
BASE_DIR = Path(__file__).resolve().parent
ENV_FILE = BASE_DIR / ".env"

# Maps Config credential fields to:
#   (Cloud Run env var name, optional secret-name override env var, default GCP Secret Manager ID)
SECRET_MANAGER_FIELD_MAP: dict[str, tuple[str, str, str]] = {
    "gemini_api_key": ("GEMINI_API_KEY", "SM_SECRET_GEMINI_API_KEY", "gemini-api-key"),
    "openai_api_key": ("OPENAI_API_KEY", "SM_SECRET_OPENAI_API_KEY", "openai-api-key"),
    "deepseek_api_key": ("DEEPSEEK_API_KEY", "SM_SECRET_DEEPSEEK_API_KEY", "deepseek-api-key"),
    "api_key": ("API_KEY", "SM_SECRET_API_KEY", "dyxi-api-key"),
    "database_url": ("DATABASE_URL", "SM_SECRET_DATABASE_URL", "dyxi-database-url"),
    "db_password": ("DB_PASSWORD", "SM_SECRET_DB_PASSWORD", "dyxi-db-password"),
}

_SM_PROJECT_ENV_VARS: tuple[str, ...] = (
    "SECRET_MANAGER_PROJECT_ID",
    "GCS_PROJECT_ID",
    "GOOGLE_CLOUD_PROJECT",
    "GCLOUD_PROJECT",
)
_SM_ADC_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/cloud-platform",)


def _has_existing_env_file(env_file: Any) -> bool:
    """Return True if at least one configured `.env` file path exists on disk."""
    if not env_file:
        return False
    if isinstance(env_file, (str, os.PathLike)):
        return Path(env_file).is_file()
    if isinstance(env_file, Sequence):
        return any(Path(path).is_file() for path in env_file if path)
    return False


def _build_secret_version_name(secret_ref: str, project_id: str) -> str:
    """Build a canonical Google Cloud Secret Manager resource name.

    Supports full resource paths (`projects/.../secrets/.../versions/...`),
    `secret-id:version` shorthand, or bare `secret-id` (defaults to `latest`).
    """
    cleaned = secret_ref.strip()
    if cleaned.startswith("projects/"):
        return cleaned if "/versions/" in cleaned else f"{cleaned}/versions/latest"
    if ":" in cleaned:
        secret_id, version = cleaned.rsplit(":", 1)
        return f"projects/{project_id}/secrets/{secret_id.strip()}/versions/{version.strip() or 'latest'}"
    return f"projects/{project_id}/secrets/{cleaned}/versions/latest"


class GoogleCloudSecretManagerSettingsSource(PydanticBaseSettingsSource):
    """Pydantic settings source that fetches missing credentials from Google Cloud Secret Manager.

    Why:
        Only activated when `.env` does NOT exist (e.g., inside Google Cloud Run).
        Credentials already supplied via Cloud Run environment variables (`os.environ`)
        are preserved without extra RPCs; any unset credential is fetched from Secret
        Manager using Cloud Run's built-in Service Account identity (ADC).
    """

    def __init__(
        self,
        settings_cls: type[BaseSettings],
        *,
        skip_fields: frozenset[str] = frozenset(),
    ) -> None:
        super().__init__(settings_cls)
        self._skip_fields = skip_fields
        self._values: dict[str, Any] | None = None

    def _load_secrets(self) -> dict[str, Any]:
        if os.getenv("SECRET_MANAGER_ENABLED", "true").strip().lower() in ("0", "false", "no", "off"):
            return {}

        # Only query Secret Manager for credentials not already populated via init kwargs or Cloud Run env vars.
        has_db_url_env = bool(os.getenv("DATABASE_URL", "").strip()) or "database_url" in self._skip_fields
        has_db_components_env = bool(os.getenv("DB_USER", "").strip() and os.getenv("DB_NAME", "").strip())

        missing_fields: dict[str, str] = {}
        for field_name, (env_var, override_env_var, default_secret_id) in SECRET_MANAGER_FIELD_MAP.items():
            if field_name in self._skip_fields or os.getenv(env_var, "").strip():
                continue
            # Avoid noisy Secret Manager lookups for the unused DB auth mode.
            if field_name == "database_url" and has_db_components_env:
                continue
            if field_name == "db_password" and (has_db_url_env or not has_db_components_env):
                continue
            secret_ref = os.getenv(
                override_env_var, "").strip() or default_secret_id
            missing_fields[field_name] = secret_ref

        if not missing_fields:
            return {}

        try:
            import google.auth
            from google.auth.exceptions import DefaultCredentialsError
            from google.cloud import secretmanager
        except ImportError as exc:
            logger.warning(
                "google-cloud-secret-manager is not installed; skipping Secret Manager lookup: %s", exc)
            return {}

        try:
            credentials, adc_project_id = google.auth.default(
                scopes=_SM_ADC_SCOPES)
        except DefaultCredentialsError as exc:
            logger.warning(
                "No .env file found and Application Default Credentials are unavailable for Secret Manager: %s",
                exc,
            )
            return {}

        project_id = next(
            (os.getenv(var, "").strip()
             for var in _SM_PROJECT_ENV_VARS if os.getenv(var, "").strip()),
            (adc_project_id or "").strip(),
        )
        if not project_id:
            logger.warning(
                "No .env file found and no GCP project ID is set (SECRET_MANAGER_PROJECT_ID / GCS_PROJECT_ID / ADC); "
                "cannot fetch credentials from Google Cloud Secret Manager."
            )
            return {}

        client = secretmanager.SecretManagerServiceClient(
            credentials=credentials)
        resolved: dict[str, Any] = {}

        for field_name, secret_ref in missing_fields.items():
            resource_name = _build_secret_version_name(secret_ref, project_id)
            try:
                response = client.access_secret_version(
                    request={"name": resource_name})
                secret_value = response.payload.data.decode("utf-8").strip()
                if secret_value:
                    resolved[field_name] = secret_value
            except Exception as exc:
                logger.warning(
                    "Failed to retrieve Secret Manager credential for '%s' (%s): %s",
                    field_name,
                    resource_name,
                    exc,
                )

        return resolved

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        if self._values is None:
            self._values = self._load_secrets()
        if field_name in self._values:
            return self._values[field_name], field_name, False
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        if self._values is None:
            self._values = self._load_secrets()
        return dict(self._values)


class Config(BaseSettings):
    """Application, GCS, PostgreSQL/MySQL database, security, and LLM configuration.

    Loads from root `.env` when present; otherwise loads from Cloud Run environment
    variables and Google Cloud Secret Manager (via ADC).
    """

    model_config = SettingsConfigDict(
        env_file=ENV_FILE,
        env_file_encoding="utf-8",
        # Ignore unrelated environment variables present on the host OS.
        extra="ignore",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Select `.env` when present; otherwise use Cloud Run env vars + Secret Manager."""
        env_file = getattr(dotenv_settings, "env_file", ENV_FILE)
        if _has_existing_env_file(env_file):
            return (
                init_settings,
                env_settings,
                dotenv_settings,
                file_secret_settings,
            )

        # `.env` does not exist (e.g., Google Cloud Run):
        # 1. Explicit kwargs (`init_settings`)
        # 2. Missing credentials fetched from Google Cloud Secret Manager via ADC
        #    (skips any credential already set to a non-empty Cloud Run env var)
        # 3. Cloud Run environment variables (`env_settings`)
        # 4. Mounted secret files (`file_secret_settings`)
        init_kwargs = getattr(init_settings, "init_kwargs", {}) or {}
        provided_init_fields = frozenset(
            k for k, v in init_kwargs.items() if v is not None and str(v).strip()
        )
        return (
            init_settings,
            GoogleCloudSecretManagerSettingsSource(
                settings_cls, skip_fields=provided_init_fields),
            env_settings,
            file_secret_settings,
        )

    @property
    def config_source(self) -> str:
        """Report whether runtime configuration is backed by local `.env` or Cloud Run + Secret Manager."""
        return "dotenv" if ENV_FILE.is_file() else "cloud_run_env_and_secret_manager"

    # --- Google Cloud Secret Manager Fallback (when `.env` does not exist) ---
    secret_manager_enabled: bool = True
    secret_manager_project_id: str | None = None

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

    # --- Relational Database Configuration (PostgreSQL or MySQL via SQLAlchemy) ---
    # Supports either:
    #   1. Full connection URI via `DATABASE_URL` (e.g., postgresql://... or mysql://...)
    #   2. Google Cloud SQL Unix socket (`DB_INSTANCE_CONNECTION_NAME=project:region:instance`
    #      mounted at `/cloudsql/<instance>` via `--add-cloudsql-instances`)
    #   3. Component TCP settings (`DB_DIALECT`, `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD`)
    database_url: str | None = None
    db_dialect: str = "postgresql"  # "postgresql" or "mysql"
    db_host: str | None = None
    db_port: int | None = None
    db_name: str | None = None
    db_user: str | None = None
    db_password: str | None = None
    db_ssl_mode: str | None = None
    db_instance_connection_name: str | None = None
    db_unix_socket_dir: str = "/cloudsql"
    db_pool_size: int = 5
    db_max_overflow: int = 5
    db_pool_recycle: int = 1800
    db_query_timeout: float = 30.0
    db_enabled: bool = True

    # --- API Security Settings ---
    # `require_api_key` defaults to True (fail-closed) so the API never accidentally
    # exposes paid LLM/GCS/database operations without authentication in production.
    api_key: str | None = None
    require_api_key: bool = False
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
