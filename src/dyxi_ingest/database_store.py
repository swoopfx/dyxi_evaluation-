"""Relational database persistence (PostgreSQL & MySQL via SQLAlchemy) for dyxi_ingest.

What:
    Provides dual-engine PostgreSQL and MySQL persistence using SQLAlchemy 2.x Core
    with pure-Python drivers (`pg8000` for PostgreSQL, `pymysql` for MySQL):
      * Supports both standard TCP `DATABASE_URL` / component credentials AND
        Google Cloud SQL Unix sockets (`--add-cloudsql-instances` -> `/cloudsql/...`).
      * Manages all 11 normalized relational tables with enforced PRIMARY KEY,
        FOREIGN KEY (`ON DELETE CASCADE`), and composite indexes.
      * Decomposes LLM evaluation responses and writes all 11 tables atomically
        inside one ACID transaction.
      * Reads active (`is_deprecated = FALSE`) evaluations and reassembles them
        into the exact 4-key `{user_challenge, evaluation, resolution, reason}` shape.
      * Atomically soft-deprecates active evaluations (`is_deprecated = TRUE`).

Why:
    Replacing BigQuery with PostgreSQL/MySQL gives low-latency transactional OLTP
    writes, enforced foreign-key integrity, dialect portability, and seamless
    Cloud Run integration via either Cloud SQL Unix sockets or external managed DBs.
"""

from __future__ import annotations

import json
import logging
import ssl
import sys
import threading
import uuid
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    MetaData,
    String,
    Table,
    Text,
    create_engine,
    false,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.engine import Engine, URL, make_url
from sqlalchemy.exc import SQLAlchemyError

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config, config  # noqa: E402

logger = logging.getLogger(__name__)

_NULL_STRINGS: frozenset[str] = frozenset({"", "null", "none", "n/a"})
_SUPPORTED_DIALECTS: frozenset[str] = frozenset({"postgresql", "mysql"})

SQL_DIR = PROJECT_ROOT / "sql"
POSTGRESQL_DDL_PATH = SQL_DIR / "postgresql_create_tables.sql"
MYSQL_DDL_PATH = SQL_DIR / "mysql_create_tables.sql"

# Insertion & creation order: parent tables always precede dependent child tables.
TABLE_PRIMARY_KEYS: dict[str, str] = {
    "evaluations": "evaluation_id",
    "user_challenges": "challenge_id",
    "challenge_evidence": "evidence_id",
    "evaluation_strengths": "strength_id",
    "evaluation_areas_for_improvement": "area_improvement_id",
    "improvement_supporting_metrics": "supporting_metric_id",
    "evaluation_metric_analyses": "metric_analysis_id",
    "evaluation_limitations": "limitation_id",
    "evaluation_resolutions": "resolution_id",
    "evaluation_reasons": "reason_id",
    "reason_alternative_explanations": "alternative_explanation_id",
}
TABLE_ORDER: tuple[str, ...] = tuple(TABLE_PRIMARY_KEYS.keys())

# Thread-safe engine cache so Cloud Run instances reuse connection pools cleanly.
_ENGINE_LOCK = threading.Lock()
_ENGINE_CACHE: dict[tuple[Any, ...], Engine] = {}


# ----------------------------------------------------------------------------
# Exceptions & Result Models
# ----------------------------------------------------------------------------
class DatabaseStoreError(Exception):
    """Base exception for relational database storage errors."""


class DatabaseConfigurationError(DatabaseStoreError):
    """Raised when database URL, dialect, or credentials configuration is invalid."""


class DatabaseInsertError(DatabaseStoreError):
    """Raised when inserting normalized rows into the database fails."""


class DatabaseQueryError(DatabaseStoreError):
    """Raised when reading or updating evaluation records in the database fails."""


@dataclass(frozen=True)
class NormalizedEvaluationRecords:
    evaluation_id: str
    user_id: str
    game_id: str
    created_at: str
    tables: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


@dataclass(frozen=True)
class DatabaseInsertResult:
    evaluation_id: str
    user_id: str
    game_id: str
    created_at: str
    dialect: str
    target: str
    inserted_counts: dict[str, int]


# ----------------------------------------------------------------------------
# SQLAlchemy Core Schema (11 Normalized Tables — PostgreSQL & MySQL Portable)
# ----------------------------------------------------------------------------
metadata = MetaData()

evaluations_table = Table(
    "evaluations",
    metadata,
    Column("evaluation_id", String(36), primary_key=True),
    Column("user_id", String(128), nullable=False),
    Column("game_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("is_deprecated", Boolean, nullable=False, default=False, server_default=false()),
    Column("overall_assessment", Text, nullable=True),
    Column("age_consideration", Text, nullable=True),
    Column("learning_progress_status", String(64), nullable=True),
    Column("learning_progress_observation", Text, nullable=True),
    Index("idx_evaluations_user_active", "user_id", "is_deprecated", "created_at"),
    Index("idx_evaluations_user_game_active", "user_id", "game_id", "is_deprecated", "created_at"),
)

user_challenges_table = Table(
    "user_challenges",
    metadata,
    Column("challenge_id", String(36), primary_key=True),
    Column(
        "evaluation_id",
        String(36),
        ForeignKey("evaluations.evaluation_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("user_id", String(128), nullable=False),
    Column("game_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("challenge", Text, nullable=True),
    Column("category", String(255), nullable=True),
    Column("associated_condition", String(128), nullable=True),
    Column("confidence", String(32), nullable=True),
    Index("idx_user_challenges_evaluation", "evaluation_id"),
    Index("idx_user_challenges_user_game", "user_id", "game_id"),
)

challenge_evidence_table = Table(
    "challenge_evidence",
    metadata,
    Column("evidence_id", String(36), primary_key=True),
    Column(
        "challenge_id",
        String(36),
        ForeignKey("user_challenges.challenge_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "evaluation_id",
        String(36),
        ForeignKey("evaluations.evaluation_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("user_id", String(128), nullable=False),
    Column("game_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("metric", String(255), nullable=True),
    Column("observed_result", Text, nullable=True),
    Column("interpretation", Text, nullable=True),
    Index("idx_challenge_evidence_challenge", "challenge_id"),
    Index("idx_challenge_evidence_evaluation", "evaluation_id"),
)

evaluation_strengths_table = Table(
    "evaluation_strengths",
    metadata,
    Column("strength_id", String(36), primary_key=True),
    Column(
        "evaluation_id",
        String(36),
        ForeignKey("evaluations.evaluation_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("user_id", String(128), nullable=False),
    Column("game_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("area", String(255), nullable=True),
    Column("observation", Text, nullable=True),
    Index("idx_evaluation_strengths_evaluation", "evaluation_id"),
)

evaluation_areas_for_improvement_table = Table(
    "evaluation_areas_for_improvement",
    metadata,
    Column("area_improvement_id", String(36), primary_key=True),
    Column(
        "evaluation_id",
        String(36),
        ForeignKey("evaluations.evaluation_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("user_id", String(128), nullable=False),
    Column("game_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("area", String(255), nullable=True),
    Column("observation", Text, nullable=True),
    Index("idx_eval_areas_improvement_evaluation", "evaluation_id"),
)

improvement_supporting_metrics_table = Table(
    "improvement_supporting_metrics",
    metadata,
    Column("supporting_metric_id", String(36), primary_key=True),
    Column(
        "area_improvement_id",
        String(36),
        ForeignKey("evaluation_areas_for_improvement.area_improvement_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "evaluation_id",
        String(36),
        ForeignKey("evaluations.evaluation_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("user_id", String(128), nullable=False),
    Column("game_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("metric_name", String(255), nullable=False),
    Index("idx_impr_supp_metrics_area", "area_improvement_id"),
    Index("idx_impr_supp_metrics_evaluation", "evaluation_id"),
)

evaluation_metric_analyses_table = Table(
    "evaluation_metric_analyses",
    metadata,
    Column("metric_analysis_id", String(36), primary_key=True),
    Column(
        "evaluation_id",
        String(36),
        ForeignKey("evaluations.evaluation_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("user_id", String(128), nullable=False),
    Column("game_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("metric", String(255), nullable=True),
    Column("observed_value", Text, nullable=True),
    Column("evaluation_bracket", Text, nullable=True),
    Column("interpretation", Text, nullable=True),
    Index("idx_eval_metric_analyses_evaluation", "evaluation_id"),
)

evaluation_limitations_table = Table(
    "evaluation_limitations",
    metadata,
    Column("limitation_id", String(36), primary_key=True),
    Column(
        "evaluation_id",
        String(36),
        ForeignKey("evaluations.evaluation_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("user_id", String(128), nullable=False),
    Column("game_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("limitation", Text, nullable=False),
    Index("idx_eval_limitations_evaluation", "evaluation_id"),
)

evaluation_resolutions_table = Table(
    "evaluation_resolutions",
    metadata,
    Column("resolution_id", String(36), primary_key=True),
    Column(
        "evaluation_id",
        String(36),
        ForeignKey("evaluations.evaluation_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("user_id", String(128), nullable=False),
    Column("game_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("target_area", String(255), nullable=True),
    Column("recommendation", Text, nullable=True),
    Column("objective", Text, nullable=True),
    Column("rationale", Text, nullable=True),
    Column("priority", String(32), nullable=True),
    Index("idx_eval_resolutions_evaluation", "evaluation_id"),
)

evaluation_reasons_table = Table(
    "evaluation_reasons",
    metadata,
    Column("reason_id", String(36), primary_key=True),
    Column(
        "evaluation_id",
        String(36),
        ForeignKey("evaluations.evaluation_id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    ),
    Column("user_id", String(128), nullable=False),
    Column("game_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("assessment_basis", Text, nullable=True),
    Column("inference_explanation", Text, nullable=True),
    Column("age_and_developmental_consideration", Text, nullable=True),
    Column("scientific_basis", Text, nullable=True),
    Column("confidence_limitation", Text, nullable=True),
    Index("idx_eval_reasons_evaluation", "evaluation_id"),
)

reason_alternative_explanations_table = Table(
    "reason_alternative_explanations",
    metadata,
    Column("alternative_explanation_id", String(36), primary_key=True),
    Column(
        "reason_id",
        String(36),
        ForeignKey("evaluation_reasons.reason_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column(
        "evaluation_id",
        String(36),
        ForeignKey("evaluations.evaluation_id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("user_id", String(128), nullable=False),
    Column("game_id", String(128), nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("explanation", Text, nullable=False),
    Index("idx_reason_alt_expl_reason", "reason_id"),
    Index("idx_reason_alt_expl_evaluation", "evaluation_id"),
)

TABLES_BY_NAME: dict[str, Table] = {
    "evaluations": evaluations_table,
    "user_challenges": user_challenges_table,
    "challenge_evidence": challenge_evidence_table,
    "evaluation_strengths": evaluation_strengths_table,
    "evaluation_areas_for_improvement": evaluation_areas_for_improvement_table,
    "improvement_supporting_metrics": improvement_supporting_metrics_table,
    "evaluation_metric_analyses": evaluation_metric_analyses_table,
    "evaluation_limitations": evaluation_limitations_table,
    "evaluation_resolutions": evaluation_resolutions_table,
    "evaluation_reasons": evaluation_reasons_table,
    "reason_alternative_explanations": reason_alternative_explanations_table,
}


# ----------------------------------------------------------------------------
# URL Resolution, Cloud SQL Unix Sockets, & Engine Pooling
# ----------------------------------------------------------------------------
def _normalize_dialect(raw_dialect: str | None) -> str:
    cleaned = (raw_dialect or "postgresql").strip().lower()
    if cleaned in ("postgres", "postgresql", "pg"):
        return "postgresql"
    if cleaned in ("mysql", "mariadb"):
        return "mysql"
    raise DatabaseConfigurationError(
        f"Unsupported DB_DIALECT '{raw_dialect}'. Expected 'postgresql' or 'mysql'."
    )


def _build_ssl_context(ssl_mode: str | None) -> ssl.SSLContext | None:
    """Create a Python SSLContext when TLS is requested for pg8000 / PyMySQL."""
    mode = (ssl_mode or "").strip().lower()
    if not mode or mode in ("disable", "disabled", "off", "false", "0"):
        return None
    ctx = ssl.create_default_context()
    if mode in ("require", "prefer", "allow"):
        # Encrypted transport without strict CA hostname verification (matches libpq sslmode=require).
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def resolve_database_connection(cfg: Config | None = None) -> tuple[URL, dict[str, Any], str]:
    """Resolve `(sqlalchemy_url, connect_args, dialect_name)` from `DATABASE_URL` or `DB_*` fields.

    Why:
        Supports three zero-friction deployment topologies with one codebase:
          1. Explicit `DATABASE_URL` (TCP or Unix socket; auto-normalizes `postgresql://`,
             `postgres://`, and `mysql://` to installed `pg8000` / `pymysql` drivers and
             translates `?sslmode=...` into `connect_args` SSL contexts).
          2. Google Cloud SQL Unix socket (`DB_INSTANCE_CONNECTION_NAME=project:region:instance`
             mounted at `/cloudsql/<instance>` via `--add-cloudsql-instances`).
          3. Component TCP settings (`DB_DIALECT`, `DB_HOST`, `DB_PORT`, `DB_NAME`,
             `DB_USER`, `DB_PASSWORD`, `DB_SSL_MODE`).
    """
    active_cfg = cfg or config
    connect_args: dict[str, Any] = {}

    if raw_url := (active_cfg.database_url or "").strip():
        try:
            url = make_url(raw_url)
        except Exception as exc:
            raise DatabaseConfigurationError(f"Invalid DATABASE_URL format: {exc}") from exc

        driver = url.drivername.lower()
        query = dict(url.query)

        if driver in ("postgres", "postgresql"):
            url = url.set(drivername="postgresql+pg8000")
            driver = "postgresql+pg8000"
        elif driver == "mysql":
            url = url.set(drivername="mysql+pymysql")
            driver = "mysql+pymysql"

        ssl_mode = query.pop("sslmode", None) or query.pop("ssl_mode", None) or active_cfg.db_ssl_mode
        if isinstance(ssl_mode, (list, tuple)):
            ssl_mode = ssl_mode[0] if ssl_mode else None

        if driver.startswith("postgresql+pg8000"):
            # pg8000 uses `unix_sock` and `ssl_context` instead of libpq `host`/`sslmode`.
            host_q = query.pop("host", None)
            if isinstance(host_q, (list, tuple)):
                host_q = host_q[0] if host_q else None
            if host_q and str(host_q).startswith("/"):
                sock = str(host_q).rstrip("/")
                query["unix_sock"] = sock if ".s.PGSQL." in sock else f"{sock}/.s.PGSQL.5432"
            if ssl_ctx := _build_ssl_context(ssl_mode):
                connect_args["ssl_context"] = ssl_ctx
            url = url.set(query=query)
            return url, connect_args, "postgresql"

        if driver.startswith("mysql+pymysql"):
            if ssl_ctx := _build_ssl_context(ssl_mode):
                connect_args["ssl"] = ssl_ctx
            url = url.set(query=query)
            return url, connect_args, "mysql"

        base_dialect = driver.split("+", 1)[0]
        return url, connect_args, base_dialect

    # Component-based configuration (Cloud SQL Unix socket or TCP)
    dialect = _normalize_dialect(active_cfg.db_dialect)
    db_name = (active_cfg.db_name or "").strip()
    db_user = (active_cfg.db_user or "").strip()
    db_password = active_cfg.db_password
    instance_conn = (active_cfg.db_instance_connection_name or "").strip()

    if not db_name:
        raise DatabaseConfigurationError("Database is not configured: set DATABASE_URL or DB_NAME.")
    if not db_user:
        raise DatabaseConfigurationError("Database is not configured: set DATABASE_URL or DB_USER.")

    if instance_conn:
        socket_base = f"{(active_cfg.db_unix_socket_dir or '/cloudsql').rstrip('/')}/{instance_conn}"
        if dialect == "postgresql":
            url = URL.create(
                drivername="postgresql+pg8000",
                username=db_user,
                password=db_password,
                database=db_name,
                query={"unix_sock": f"{socket_base}/.s.PGSQL.5432"},
            )
            return url, connect_args, "postgresql"

        url = URL.create(
            drivername="mysql+pymysql",
            username=db_user,
            password=db_password,
            database=db_name,
            query={"unix_socket": socket_base},
        )
        return url, connect_args, "mysql"

    db_host = (active_cfg.db_host or "").strip()
    if not db_host:
        raise DatabaseConfigurationError(
            "Database host is missing: set DATABASE_URL, DB_INSTANCE_CONNECTION_NAME (Cloud SQL), or DB_HOST."
        )

    default_port = 5432 if dialect == "postgresql" else 3306
    db_port = active_cfg.db_port or default_port
    ssl_ctx = _build_ssl_context(active_cfg.db_ssl_mode)

    if dialect == "postgresql":
        if ssl_ctx:
            connect_args["ssl_context"] = ssl_ctx
        url = URL.create(
            drivername="postgresql+pg8000",
            username=db_user,
            password=db_password,
            host=db_host,
            port=db_port,
            database=db_name,
        )
        return url, connect_args, "postgresql"

    if ssl_ctx:
        connect_args["ssl"] = ssl_ctx
    url = URL.create(
        drivername="mysql+pymysql",
        username=db_user,
        password=db_password,
        host=db_host,
        port=db_port,
        database=db_name,
        query={"charset": "utf8mb4"},
    )
    return url, connect_args, "mysql"


def mask_database_target(url: URL) -> str:
    """Return a password-free string describing the database target for safe logging."""
    return url.render_as_string(hide_password=True)


def create_db_engine(cfg: Config | None = None) -> Engine:
    """Create a SQLAlchemy Engine configured with Cloud Run-friendly connection pooling."""
    active_cfg = cfg or config
    url, connect_args, dialect = resolve_database_connection(active_cfg)

    kwargs: dict[str, Any] = {
        "pool_pre_ping": True,
        "connect_args": connect_args,
    }
    if dialect != "sqlite":
        kwargs.update(
            {
                "pool_size": active_cfg.db_pool_size,
                "max_overflow": active_cfg.db_max_overflow,
                "pool_recycle": active_cfg.db_pool_recycle,
                "pool_timeout": active_cfg.db_query_timeout,
            }
        )
    return create_engine(url, **kwargs)


def get_db_engine(cfg: Config | None = None) -> Engine:
    """Return a cached, thread-safe SQLAlchemy Engine for the active configuration."""
    active_cfg = cfg or config
    url, _, _ = resolve_database_connection(active_cfg)
    cache_key = (
        url.render_as_string(hide_password=False),
        active_cfg.db_ssl_mode,
        active_cfg.db_pool_size,
        active_cfg.db_max_overflow,
        active_cfg.db_pool_recycle,
    )
    with _ENGINE_LOCK:
        engine = _ENGINE_CACHE.get(cache_key)
        if engine is None:
            engine = create_db_engine(active_cfg)
            _ENGINE_CACHE[cache_key] = engine
        return engine


def dispose_cached_engines() -> None:
    """Dispose all cached SQLAlchemy engines cleanly (called on FastAPI shutdown or tests)."""
    with _ENGINE_LOCK:
        for engine in _ENGINE_CACHE.values():
            engine.dispose()
        _ENGINE_CACHE.clear()


# ----------------------------------------------------------------------------
# Schema Inspection & Provisioning
# ----------------------------------------------------------------------------
def get_create_tables_sql(*, dialect: str | None = None, cfg: Config | None = None) -> str:
    """Return the dialect-native SQL DDL script (`postgresql_create_tables.sql` or `mysql_create_tables.sql`)."""
    if dialect:
        resolved = _normalize_dialect(dialect)
    else:
        active_cfg = cfg or config
        if (active_cfg.database_url or "").strip():
            _, _, resolved = resolve_database_connection(active_cfg)
        else:
            resolved = _normalize_dialect(active_cfg.db_dialect)

    ddl_path = MYSQL_DDL_PATH if resolved == "mysql" else POSTGRESQL_DDL_PATH
    return ddl_path.read_text(encoding="utf-8")


def inspect_database_schema(
    *,
    engine: Engine | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Verify database connectivity, all 11 normalized tables, and `evaluations.is_deprecated`."""
    active_engine = engine or get_db_engine(cfg)
    try:
        with active_engine.connect() as conn:
            conn.execute(text("SELECT 1"))
        inspector = inspect(active_engine)
        existing_set = set(inspector.get_table_names())
    except SQLAlchemyError as exc:
        raise DatabaseQueryError(f"Failed inspecting database schema: {exc}") from exc

    existing_tables = [t for t in TABLE_ORDER if t in existing_set]
    missing_tables = [t for t in TABLE_ORDER if t not in existing_set]
    missing_columns: dict[str, list[str]] = {}

    if "evaluations" in existing_set:
        col_names = {col["name"] for col in inspector.get_columns("evaluations")}
        if "is_deprecated" not in col_names:
            missing_columns["evaluations"] = ["is_deprecated"]
    else:
        missing_columns["evaluations"] = ["is_deprecated"]

    return {
        "dialect": active_engine.dialect.name,
        "target": mask_database_target(active_engine.url),
        "existing_tables": existing_tables,
        "missing_tables": missing_tables,
        "missing_columns": missing_columns,
        "ready": not missing_tables and not missing_columns,
    }


def ensure_database_tables(
    *,
    engine: Engine | None = None,
    cfg: Config | None = None,
) -> list[str]:
    """Idempotently create all 11 normalized tables, indexes, and additive `is_deprecated` migration."""
    active_engine = engine or get_db_engine(cfg)
    try:
        metadata.create_all(active_engine, checkfirst=True)

        # Additive migration if an existing `evaluations` table predates `is_deprecated`.
        inspector = inspect(active_engine)
        if "evaluations" in inspector.get_table_names():
            col_names = {col["name"] for col in inspector.get_columns("evaluations")}
            if "is_deprecated" not in col_names:
                with active_engine.begin() as conn:
                    if active_engine.dialect.name == "mysql":
                        conn.execute(
                            text("ALTER TABLE evaluations ADD COLUMN is_deprecated TINYINT(1) NOT NULL DEFAULT 0")
                        )
                    else:
                        conn.execute(
                            text("ALTER TABLE evaluations ADD COLUMN is_deprecated BOOLEAN NOT NULL DEFAULT FALSE")
                        )
    except SQLAlchemyError as exc:
        raise DatabaseStoreError(f"Failed creating database tables: {exc}") from exc

    return list(TABLE_ORDER)


# ----------------------------------------------------------------------------
# Canonical Evaluation Parser (shared by write normalization & read reassembly)
# ----------------------------------------------------------------------------
def _to_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if value is not None and hasattr(value, "items"):
        return dict(value.items())
    return {}


def _to_nullable_str(value: Any, *, treat_null_literal_as_none: bool = False) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or (treat_null_literal_as_none and cleaned.lower() in _NULL_STRINGS):
            return None
        return cleaned
    if isinstance(value, list):
        if all(not isinstance(x, (dict, list)) for x in value):
            parts = [str(x).strip() for x in value if x is not None and str(x).strip()]
            return ", ".join(parts) if parts else None
        return json.dumps(value, ensure_ascii=False, default=str)
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _coerce_list(value: Any) -> list[Any]:
    """Coerce an LLM list field safely whether it arrives as list, tuple, single dict, scalar, or None."""
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [x for x in value if x is not None and not (isinstance(x, str) and not x.strip())]
    if isinstance(value, str):
        cleaned = value.strip()
        return [cleaned] if cleaned else []
    if isinstance(value, dict):
        return [value] if value else []
    return [value]


def _coerce_dict(value: Any, *, fallback_key: str) -> dict[str, Any]:
    """Coerce a section into a dict, tolerating strings or single-item lists."""
    mapped = _to_mapping(value)
    if mapped:
        return mapped
    if isinstance(value, list) and len(value) == 1 and (first := _to_mapping(value[0])):
        return first
    text_val = _to_nullable_str(value)
    return {fallback_key: text_val} if text_val is not None else {}


def _first_value(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _extract_string_item(item: Any, *candidate_keys: str) -> str | None:
    if mapped := _to_mapping(item):
        val = _first_value(mapped, *candidate_keys)
        return _to_nullable_str(val if val is not None else mapped)
    return _to_nullable_str(item)


def _canonicalize_evaluation_document(raw: Any) -> dict[str, Any]:
    """Coerce any LLM payload into the exact 4-key evaluation JSON contract."""
    root = _to_mapping(raw)

    # 1. user_challenge[] + nested evidence[]
    user_challenge: list[dict[str, Any]] = []
    for raw_ch in _coerce_list(_first_value(root, "user_challenge", "user_challenges", "challenges")):
        ch = _coerce_dict(raw_ch, fallback_key="challenge")
        evidence: list[dict[str, Any]] = []
        for raw_ev in _coerce_list(_first_value(ch, "evidence", "evidences", "supporting_evidence")):
            ev = _coerce_dict(raw_ev, fallback_key="interpretation")
            ev_item = {
                "metric": _to_nullable_str(_first_value(ev, "metric", "metric_name", "name")),
                "observed_result": _to_nullable_str(
                    _first_value(ev, "observed_result", "observed_value", "observation", "value")
                ),
                "interpretation": _to_nullable_str(
                    _first_value(ev, "interpretation", "analysis", "explanation", "details")
                ),
            }
            if any(ev_item.values()):
                evidence.append(ev_item)

        ch_item = {
            "challenge": _to_nullable_str(_first_value(ch, "challenge", "name", "title", "description")),
            "category": _to_nullable_str(_first_value(ch, "category", "domain")),
            "associated_condition": _to_nullable_str(
                _first_value(ch, "associated_condition", "condition"),
                treat_null_literal_as_none=True,
            ),
            "evidence": evidence,
            "confidence": _to_nullable_str(_first_value(ch, "confidence", "confidence_level")),
        }
        if any((ch_item["challenge"], ch_item["category"], ch_item["associated_condition"], ch_item["confidence"], evidence)):
            user_challenge.append(ch_item)

    # 2. evaluation + strengths[] + areas_for_improvement[] + metric_analysis[] + learning_progress + limitations[]
    raw_eval = _coerce_dict(
        _first_value(root, "evaluation", "evaluations"),
        fallback_key="overall_assessment",
    )

    strengths: list[dict[str, Any]] = []
    for raw_st in _coerce_list(_first_value(raw_eval, "strengths", "strength")):
        st = _coerce_dict(raw_st, fallback_key="observation")
        st_item = {
            "area": _to_nullable_str(_first_value(st, "area", "skill", "domain", "name")),
            "observation": _to_nullable_str(
                _first_value(st, "observation", "evidence", "description", "details")
            ),
        }
        if any(st_item.values()):
            strengths.append(st_item)

    areas_for_improvement: list[dict[str, Any]] = []
    for raw_area in _coerce_list(
        _first_value(raw_eval, "areas_for_improvement", "areas_for_support", "improvement_areas")
    ):
        area = _coerce_dict(raw_area, fallback_key="area")
        supporting_metrics = [
            m
            for raw_m in _coerce_list(_first_value(area, "supporting_metrics", "metrics", "supporting_metric"))
            if (m := _extract_string_item(raw_m, "metric_name", "metric", "name")) is not None
        ]
        area_item = {
            "area": _to_nullable_str(_first_value(area, "area", "skill", "domain", "name")),
            "observation": _to_nullable_str(
                _first_value(area, "observation", "description", "evidence", "details")
            ),
            "supporting_metrics": supporting_metrics,
        }
        if any((area_item["area"], area_item["observation"], supporting_metrics)):
            areas_for_improvement.append(area_item)

    metric_analysis: list[dict[str, Any]] = []
    for raw_ma in _coerce_list(_first_value(raw_eval, "metric_analysis", "metric_analyses", "metric_breakdown")):
        ma = _coerce_dict(raw_ma, fallback_key="interpretation")
        ma_item = {
            "metric": _to_nullable_str(_first_value(ma, "metric", "metric_name", "name")),
            "observed_value": _to_nullable_str(_first_value(ma, "observed_value", "observed_result", "value")),
            "evaluation_bracket": _to_nullable_str(
                _first_value(ma, "evaluation_bracket", "bracket", "benchmark", "expected_range")
            ),
            "interpretation": _to_nullable_str(_first_value(ma, "interpretation", "analysis", "explanation")),
        }
        if any(ma_item.values()):
            metric_analysis.append(ma_item)

    raw_lp = _coerce_dict(raw_eval.get("learning_progress"), fallback_key="observation")
    learning_progress = {
        "status": _to_nullable_str(_first_value(raw_lp, "status", "trajectory")),
        "observation": _to_nullable_str(_first_value(raw_lp, "observation", "summary", "notes")),
    }

    limitations = [
        lim
        for raw_lim in _coerce_list(_first_value(raw_eval, "limitations", "limitation"))
        if (lim := _extract_string_item(raw_lim, "limitation", "description", "note", "text")) is not None
    ]

    evaluation = {
        "overall_assessment": _to_nullable_str(_first_value(raw_eval, "overall_assessment", "summary", "overall")),
        "age_consideration": _to_nullable_str(_first_value(raw_eval, "age_consideration", "age_context")),
        "strengths": strengths,
        "areas_for_improvement": areas_for_improvement,
        "metric_analysis": metric_analysis,
        "learning_progress": learning_progress,
        "limitations": limitations,
    }

    # 3. resolution[]
    resolution: list[dict[str, Any]] = []
    for raw_res in _coerce_list(_first_value(root, "resolution", "resolutions", "recommendations")):
        res = _coerce_dict(raw_res, fallback_key="recommendation")
        res_item = {
            "target_area": _to_nullable_str(_first_value(res, "target_area", "area", "domain")),
            "recommendation": _to_nullable_str(_first_value(res, "recommendation", "action", "intervention")),
            "objective": _to_nullable_str(_first_value(res, "objective", "goal", "expected_outcome")),
            "rationale": _to_nullable_str(_first_value(res, "rationale", "reason", "justification")),
            "priority": _to_nullable_str(_first_value(res, "priority", "urgency")),
        }
        if any(res_item.values()):
            resolution.append(res_item)

    # 4. reason + alternative_explanations[]
    raw_reason = _coerce_dict(
        _first_value(root, "reason", "reasons", "reasoning"),
        fallback_key="assessment_basis",
    )
    alternative_explanations = [
        alt
        for raw_alt in _coerce_list(
            _first_value(raw_reason, "alternative_explanations", "alternatives", "alternative_explanation")
        )
        if (alt := _extract_string_item(raw_alt, "explanation", "description", "alternative", "text")) is not None
    ]
    reason = {
        "assessment_basis": _to_nullable_str(_first_value(raw_reason, "assessment_basis", "basis")),
        "inference_explanation": _to_nullable_str(
            _first_value(raw_reason, "inference_explanation", "inference", "explanation")
        ),
        "alternative_explanations": alternative_explanations,
        "age_and_developmental_consideration": _to_nullable_str(
            _first_value(raw_reason, "age_and_developmental_consideration", "age_consideration")
        ),
        "scientific_basis": _to_nullable_str(_first_value(raw_reason, "scientific_basis", "references")),
        "confidence_limitation": _to_nullable_str(
            _first_value(raw_reason, "confidence_limitation", "limitation", "disclaimer")
        ),
    }

    return {
        "user_challenge": user_challenge,
        "evaluation": evaluation,
        "resolution": resolution,
        "reason": reason,
    }


def _new_id() -> str:
    """Generate a time-ordered UUIDv7 (RFC 9562) for B-Tree index locality and stable list ordering."""
    return str(uuid.uuid7()) if hasattr(uuid, "uuid7") else str(uuid.uuid4())


def _normalize_timestamp(timestamp: datetime | None) -> datetime:
    ts = timestamp or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


# ----------------------------------------------------------------------------
# Write Normalization & ACID Multi-Table Insertion
# ----------------------------------------------------------------------------
def normalize_evaluation_records(
    *,
    user_id: str,
    game_id: str,
    evaluation_payload: dict[str, Any],
    evaluation_id: str | None = None,
    timestamp: datetime | None = None,
) -> NormalizedEvaluationRecords:
    """Decompose an LLM evaluation JSON object into normalized rows for all 11 relational tables."""
    if not user_id or not user_id.strip():
        raise ValueError("user_id is required to normalize evaluation records.")
    if not game_id or not game_id.strip():
        raise ValueError("game_id is required to normalize evaluation records.")

    clean_user_id = user_id.strip()
    clean_game_id = game_id.strip()
    eval_id = evaluation_id or _new_id()
    created_dt = _normalize_timestamp(timestamp)
    created_iso = created_dt.isoformat()
    common = {
        "evaluation_id": eval_id,
        "user_id": clean_user_id,
        "game_id": clean_game_id,
        "created_at": created_dt,
    }

    doc = _canonicalize_evaluation_document(evaluation_payload)
    ev_sec = doc["evaluation"]
    lp_sec = ev_sec["learning_progress"]
    reason_sec = doc["reason"]

    tables: dict[str, list[dict[str, Any]]] = {name: [] for name in TABLE_ORDER}

    # 1. Root evaluations table
    tables["evaluations"].append(
        {
            **common,
            "is_deprecated": False,
            "overall_assessment": ev_sec["overall_assessment"],
            "age_consideration": ev_sec["age_consideration"],
            "learning_progress_status": lp_sec["status"],
            "learning_progress_observation": lp_sec["observation"],
        }
    )

    # 2 & 3. user_challenges + challenge_evidence
    for ch in doc["user_challenge"]:
        challenge_id = _new_id()
        tables["user_challenges"].append(
            {
                "challenge_id": challenge_id,
                **common,
                "challenge": ch["challenge"],
                "category": ch["category"],
                "associated_condition": ch["associated_condition"],
                "confidence": ch["confidence"],
            }
        )
        for ev in ch["evidence"]:
            tables["challenge_evidence"].append(
                {
                    "evidence_id": _new_id(),
                    "challenge_id": challenge_id,
                    **common,
                    "metric": ev["metric"],
                    "observed_result": ev["observed_result"],
                    "interpretation": ev["interpretation"],
                }
            )

    # 4. evaluation_strengths
    for st in ev_sec["strengths"]:
        tables["evaluation_strengths"].append(
            {
                "strength_id": _new_id(),
                **common,
                "area": st["area"],
                "observation": st["observation"],
            }
        )

    # 5 & 6. evaluation_areas_for_improvement + improvement_supporting_metrics
    for area in ev_sec["areas_for_improvement"]:
        area_id = _new_id()
        tables["evaluation_areas_for_improvement"].append(
            {
                "area_improvement_id": area_id,
                **common,
                "area": area["area"],
                "observation": area["observation"],
            }
        )
        for metric_name in area["supporting_metrics"]:
            tables["improvement_supporting_metrics"].append(
                {
                    "supporting_metric_id": _new_id(),
                    "area_improvement_id": area_id,
                    **common,
                    "metric_name": metric_name,
                }
            )

    # 7. evaluation_metric_analyses
    for ma in ev_sec["metric_analysis"]:
        tables["evaluation_metric_analyses"].append(
            {
                "metric_analysis_id": _new_id(),
                **common,
                "metric": ma["metric"],
                "observed_value": ma["observed_value"],
                "evaluation_bracket": ma["evaluation_bracket"],
                "interpretation": ma["interpretation"],
            }
        )

    # 8. evaluation_limitations
    for lim in ev_sec["limitations"]:
        tables["evaluation_limitations"].append(
            {
                "limitation_id": _new_id(),
                **common,
                "limitation": lim,
            }
        )

    # 9. evaluation_resolutions
    for res in doc["resolution"]:
        tables["evaluation_resolutions"].append(
            {
                "resolution_id": _new_id(),
                **common,
                "target_area": res["target_area"],
                "recommendation": res["recommendation"],
                "objective": res["objective"],
                "rationale": res["rationale"],
                "priority": res["priority"],
            }
        )

    # 10 & 11. evaluation_reasons (1:1) + reason_alternative_explanations
    has_reason = any(
        (
            reason_sec["assessment_basis"],
            reason_sec["inference_explanation"],
            reason_sec["age_and_developmental_consideration"],
            reason_sec["scientific_basis"],
            reason_sec["confidence_limitation"],
            reason_sec["alternative_explanations"],
        )
    )
    if has_reason:
        reason_id = _new_id()
        tables["evaluation_reasons"].append(
            {
                "reason_id": reason_id,
                **common,
                "assessment_basis": reason_sec["assessment_basis"],
                "inference_explanation": reason_sec["inference_explanation"],
                "age_and_developmental_consideration": reason_sec["age_and_developmental_consideration"],
                "scientific_basis": reason_sec["scientific_basis"],
                "confidence_limitation": reason_sec["confidence_limitation"],
            }
        )
        for alt in reason_sec["alternative_explanations"]:
            tables["reason_alternative_explanations"].append(
                {
                    "alternative_explanation_id": _new_id(),
                    "reason_id": reason_id,
                    **common,
                    "explanation": alt,
                }
            )

    return NormalizedEvaluationRecords(
        evaluation_id=eval_id,
        user_id=clean_user_id,
        game_id=clean_game_id,
        created_at=created_iso,
        tables=tables,
    )


def insert_evaluation_records(
    *,
    user_id: str,
    game_id: str,
    evaluation_payload: dict[str, Any],
    evaluation_id: str | None = None,
    timestamp: datetime | None = None,
    engine: Engine | None = None,
    cfg: Config | None = None,
) -> DatabaseInsertResult:
    """Persist normalized evaluation records across all 11 tables in one ACID transaction."""
    active_engine = engine or get_db_engine(cfg)
    normalized = normalize_evaluation_records(
        user_id=user_id,
        game_id=game_id,
        evaluation_payload=evaluation_payload,
        evaluation_id=evaluation_id,
        timestamp=timestamp,
    )

    inserted_counts: dict[str, int] = {}
    try:
        with active_engine.begin() as conn:
            for table_name in TABLE_ORDER:
                rows = normalized.tables[table_name]
                if not rows:
                    inserted_counts[table_name] = 0
                    continue
                conn.execute(TABLES_BY_NAME[table_name].insert(), rows)
                inserted_counts[table_name] = len(rows)
    except SQLAlchemyError as exc:
        raise DatabaseInsertError(f"Failed inserting normalized evaluation records: {exc}") from exc

    return DatabaseInsertResult(
        evaluation_id=normalized.evaluation_id,
        user_id=normalized.user_id,
        game_id=normalized.game_id,
        created_at=normalized.created_at,
        dialect=active_engine.dialect.name,
        target=mask_database_target(active_engine.url),
        inserted_counts=inserted_counts,
    )


# ----------------------------------------------------------------------------
# Active Evaluation Read Query (PostgreSQL & MySQL Portable)
# ----------------------------------------------------------------------------
def read_evaluations_by_user(
    *,
    user_id: str,
    game_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
    engine: Engine | None = None,
    cfg: Config | None = None,
) -> list[dict[str, Any]]:
    """Read active (`is_deprecated = FALSE`) evaluations and reassemble the 4-key JSON contract.

    Why:
        Paginates `evaluations` first (`WHERE user_id = :uid AND is_deprecated = FALSE`),
        then loads each related normalized child table for that exact page of evaluation IDs
        using parameterized SQLAlchemy Core queries. This avoids N+1 queries and Cartesian-
        product explosions across sibling 1:N tables while working identically on PostgreSQL,
        MySQL, and SQLite.
    """
    if not user_id or not user_id.strip():
        raise ValueError("user_id is required to read evaluations.")
    if limit < 1 or limit > 200:
        raise ValueError("limit must be between 1 and 200.")
    if offset < 0:
        raise ValueError("offset must be >= 0.")

    active_engine = engine or get_db_engine(cfg)
    clean_user_id = user_id.strip()
    clean_game_id = game_id.strip() if game_id is not None else None

    e = evaluations_table
    r = evaluation_reasons_table

    # Root + 1:1 evaluation_reasons via LEFT JOIN, strictly filtering is_deprecated = FALSE.
    root_stmt = (
        select(
            e.c.evaluation_id,
            e.c.overall_assessment,
            e.c.age_consideration,
            e.c.learning_progress_status,
            e.c.learning_progress_observation,
            r.c.reason_id,
            r.c.assessment_basis,
            r.c.inference_explanation,
            r.c.age_and_developmental_consideration,
            r.c.scientific_basis,
            r.c.confidence_limitation,
        )
        .select_from(e.outerjoin(r, r.c.evaluation_id == e.c.evaluation_id))
        .where(e.c.user_id == clean_user_id)
        .where(e.c.is_deprecated.is_(False))
        .order_by(e.c.created_at.desc(), e.c.evaluation_id.desc())
        .limit(limit)
        .offset(offset)
    )
    if clean_game_id is not None:
        root_stmt = root_stmt.where(e.c.game_id == clean_game_id)

    try:
        with active_engine.connect() as conn:
            root_rows = conn.execute(root_stmt).mappings().all()
            if not root_rows:
                return []

            eval_ids = [row["evaluation_id"] for row in root_rows]

            # Fetch all related normalized child tables for this page of evaluations.
            ch_rows = conn.execute(
                select(user_challenges_table)
                .where(user_challenges_table.c.evaluation_id.in_(eval_ids))
                .order_by(user_challenges_table.c.challenge_id)
            ).mappings().all()

            ev_rows = conn.execute(
                select(challenge_evidence_table)
                .where(challenge_evidence_table.c.evaluation_id.in_(eval_ids))
                .order_by(challenge_evidence_table.c.evidence_id)
            ).mappings().all()

            st_rows = conn.execute(
                select(evaluation_strengths_table)
                .where(evaluation_strengths_table.c.evaluation_id.in_(eval_ids))
                .order_by(evaluation_strengths_table.c.strength_id)
            ).mappings().all()

            area_rows = conn.execute(
                select(evaluation_areas_for_improvement_table)
                .where(evaluation_areas_for_improvement_table.c.evaluation_id.in_(eval_ids))
                .order_by(evaluation_areas_for_improvement_table.c.area_improvement_id)
            ).mappings().all()

            supp_rows = conn.execute(
                select(improvement_supporting_metrics_table)
                .where(improvement_supporting_metrics_table.c.evaluation_id.in_(eval_ids))
                .order_by(improvement_supporting_metrics_table.c.supporting_metric_id)
            ).mappings().all()

            ma_rows = conn.execute(
                select(evaluation_metric_analyses_table)
                .where(evaluation_metric_analyses_table.c.evaluation_id.in_(eval_ids))
                .order_by(evaluation_metric_analyses_table.c.metric_analysis_id)
            ).mappings().all()

            lim_rows = conn.execute(
                select(evaluation_limitations_table)
                .where(evaluation_limitations_table.c.evaluation_id.in_(eval_ids))
                .order_by(evaluation_limitations_table.c.limitation_id)
            ).mappings().all()

            res_rows = conn.execute(
                select(evaluation_resolutions_table)
                .where(evaluation_resolutions_table.c.evaluation_id.in_(eval_ids))
                .order_by(evaluation_resolutions_table.c.resolution_id)
            ).mappings().all()

            alt_rows = conn.execute(
                select(reason_alternative_explanations_table)
                .where(reason_alternative_explanations_table.c.evaluation_id.in_(eval_ids))
                .order_by(reason_alternative_explanations_table.c.alternative_explanation_id)
            ).mappings().all()
    except SQLAlchemyError as exc:
        raise DatabaseQueryError(f"Failed querying evaluation records: {exc}") from exc

    # Index child rows in memory by parent FK.
    evidence_by_challenge: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in ev_rows:
        evidence_by_challenge[row["challenge_id"]].append(
            {
                "metric": row["metric"],
                "observed_result": row["observed_result"],
                "interpretation": row["interpretation"],
            }
        )

    challenges_by_eval: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in ch_rows:
        challenges_by_eval[row["evaluation_id"]].append(
            {
                "challenge": row["challenge"],
                "category": row["category"],
                "associated_condition": row["associated_condition"],
                "evidence": evidence_by_challenge.get(row["challenge_id"], []),
                "confidence": row["confidence"],
            }
        )

    strengths_by_eval: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in st_rows:
        strengths_by_eval[row["evaluation_id"]].append(
            {"area": row["area"], "observation": row["observation"]}
        )

    supp_by_area: dict[str, list[str]] = defaultdict(list)
    for row in supp_rows:
        if row["metric_name"]:
            supp_by_area[row["area_improvement_id"]].append(row["metric_name"])

    areas_by_eval: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in area_rows:
        areas_by_eval[row["evaluation_id"]].append(
            {
                "area": row["area"],
                "observation": row["observation"],
                "supporting_metrics": supp_by_area.get(row["area_improvement_id"], []),
            }
        )

    metrics_by_eval: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in ma_rows:
        metrics_by_eval[row["evaluation_id"]].append(
            {
                "metric": row["metric"],
                "observed_value": row["observed_value"],
                "evaluation_bracket": row["evaluation_bracket"],
                "interpretation": row["interpretation"],
            }
        )

    limitations_by_eval: dict[str, list[str]] = defaultdict(list)
    for row in lim_rows:
        if row["limitation"]:
            limitations_by_eval[row["evaluation_id"]].append(row["limitation"])

    resolutions_by_eval: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in res_rows:
        resolutions_by_eval[row["evaluation_id"]].append(
            {
                "target_area": row["target_area"],
                "recommendation": row["recommendation"],
                "objective": row["objective"],
                "rationale": row["rationale"],
                "priority": row["priority"],
            }
        )

    alts_by_reason: dict[str, list[str]] = defaultdict(list)
    for row in alt_rows:
        if row["explanation"]:
            alts_by_reason[row["reason_id"]].append(row["explanation"])

    # Reassemble in exact root sort order into the canonical 4-key contract.
    results: list[dict[str, Any]] = []
    for row in root_rows:
        eid = row["evaluation_id"]
        rid = row["reason_id"]
        raw_doc = {
            "user_challenge": challenges_by_eval.get(eid, []),
            "evaluation": {
                "overall_assessment": row["overall_assessment"],
                "age_consideration": row["age_consideration"],
                "strengths": strengths_by_eval.get(eid, []),
                "areas_for_improvement": areas_by_eval.get(eid, []),
                "metric_analysis": metrics_by_eval.get(eid, []),
                "learning_progress": {
                    "status": row["learning_progress_status"],
                    "observation": row["learning_progress_observation"],
                },
                "limitations": limitations_by_eval.get(eid, []),
            },
            "resolution": resolutions_by_eval.get(eid, []),
            "reason": {
                "assessment_basis": row["assessment_basis"],
                "inference_explanation": row["inference_explanation"],
                "alternative_explanations": alts_by_reason.get(rid, []) if rid else [],
                "age_and_developmental_consideration": row["age_and_developmental_consideration"],
                "scientific_basis": row["scientific_basis"],
                "confidence_limitation": row["confidence_limitation"],
            },
        }
        results.append(_canonicalize_evaluation_document(raw_doc))

    return results


# ----------------------------------------------------------------------------
# Soft-Deprecation Updates
# ----------------------------------------------------------------------------
def deprecate_user_evaluations(
    *,
    user_id: str,
    engine: Engine | None = None,
    cfg: Config | None = None,
) -> int:
    """Mark all active (`is_deprecated = FALSE`) evaluations for `user_id` as deprecated."""
    if not user_id or not user_id.strip():
        raise ValueError("user_id is required to deprecate evaluations.")

    active_engine = engine or get_db_engine(cfg)
    stmt = (
        update(evaluations_table)
        .where(evaluations_table.c.user_id == user_id.strip())
        .where(evaluations_table.c.is_deprecated.is_(False))
        .values(is_deprecated=True)
    )
    try:
        with active_engine.begin() as conn:
            result = conn.execute(stmt)
            return int(result.rowcount or 0)
    except SQLAlchemyError as exc:
        raise DatabaseQueryError(f"Failed deprecating evaluations for user: {exc}") from exc


def deprecate_evaluation(
    *,
    evaluation_id: str,
    user_id: str | None = None,
    engine: Engine | None = None,
    cfg: Config | None = None,
) -> int:
    """Mark a single active evaluation record as deprecated (`is_deprecated = TRUE`)."""
    if not evaluation_id or not evaluation_id.strip():
        raise ValueError("evaluation_id is required.")

    active_engine = engine or get_db_engine(cfg)
    stmt = (
        update(evaluations_table)
        .where(evaluations_table.c.evaluation_id == evaluation_id.strip())
        .where(evaluations_table.c.is_deprecated.is_(False))
        .values(is_deprecated=True)
    )
    if user_id is not None:
        stmt = stmt.where(evaluations_table.c.user_id == user_id.strip())

    try:
        with active_engine.begin() as conn:
            result = conn.execute(stmt)
            return int(result.rowcount or 0)
    except SQLAlchemyError as exc:
        raise DatabaseQueryError(f"Failed deprecating evaluation: {exc}") from exc
