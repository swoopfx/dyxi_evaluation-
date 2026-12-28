"""Google BigQuery persistence, deprecation, and joined retrieval for dyxi_ingest.

What:
    Manages BigQuery connectivity (configured via root `.env`), executes the
    11-table normalized DDL script, decomposes varied LLM evaluation responses
    into relational rows (always carrying `user_id`, `game_id`, `created_at`,
    and `is_deprecated=False`), updates deprecation flags, and queries active
    evaluations back via CTE + `LEFT JOIN` into the exact 4-key JSON contract.

Why:
    Normalizing every list field (including nested `evidence[]` and
    `supporting_metrics[]`) into dedicated BigQuery tables enables SQL analytics
    across challenges, metrics, and interventions while preserving full parent/child
    traceability and preventing SQL injection through parameterized queries.
"""

from __future__ import annotations

import json
import logging
import re
import sys
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google.api_core.exceptions import NotFound
from google.cloud import bigquery
from google.oauth2 import service_account

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config, config  # noqa: E402

logger = logging.getLogger(__name__)

# Strict identifier allowlists prevent SQL/DDL injection when interpolating
# BigQuery project, dataset, and location names from environment configuration.
_BQ_PROJECT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{1,127}$")
_BQ_DATASET_RE = re.compile(r"^[A-Za-z0-9_]{1,1024}$")
_BQ_LOCATION_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")

DDL_SQL_PATH = PROJECT_ROOT / "sql" / "bigquery_create_tables.sql"

# Insertion & creation order: parents always come before dependent child tables.
TABLE_ORDER: tuple[str, ...] = (
    "evaluations",
    "user_challenges",
    "challenge_evidence",
    "evaluation_strengths",
    "evaluation_areas_for_improvement",
    "improvement_supporting_metrics",
    "evaluation_metric_analyses",
    "evaluation_limitations",
    "evaluation_resolutions",
    "evaluation_reasons",
    "reason_alternative_explanations",
)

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

_NULL_STRINGS: frozenset[str] = frozenset({"", "null", "none", "n/a"})


class BigQueryStoreError(Exception):
    """Base exception for BigQuery storage errors."""


class BigQueryConfigurationError(BigQueryStoreError):
    """Raised when BigQuery project, dataset, location, or credentials config is invalid."""


class BigQueryInsertError(BigQueryStoreError):
    """Raised when inserting normalized rows into one or more BigQuery tables fails."""


class BigQueryQueryError(BigQueryStoreError):
    """Raised when reading or updating evaluation records in BigQuery fails."""


@dataclass(frozen=True)
class NormalizedEvaluationRecords:
    evaluation_id: str
    user_id: str
    game_id: str
    created_at: str
    tables: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


@dataclass(frozen=True)
class BigQueryInsertResult:
    evaluation_id: str
    user_id: str
    game_id: str
    created_at: str
    dataset_fqn: str
    inserted_counts: dict[str, int]


def _resolve_bq_settings(cfg: Config) -> tuple[str, str, str]:
    """Validate and resolve BigQuery project, dataset, and location identifiers.

    Why:
        BigQuery SQL does not support bind parameters for table/dataset identifiers,
        so we validate `project_id`, `dataset_id`, and `location` against strict
        regexes before placing them in backtick-quoted SQL identifiers.
    """
    project_id = (cfg.bq_project_id or cfg.gcs_project_id or "").strip()
    dataset_id = (cfg.bq_dataset_id or "").strip()
    location = (cfg.bq_location or "US").strip()

    if not project_id or not _BQ_PROJECT_RE.fullmatch(project_id):
        raise BigQueryConfigurationError("BQ_PROJECT_ID (or GCS_PROJECT_ID) is missing or invalid.")
    if not dataset_id or not _BQ_DATASET_RE.fullmatch(dataset_id):
        raise BigQueryConfigurationError("BQ_DATASET_ID is missing or invalid.")
    if not _BQ_LOCATION_RE.fullmatch(location):
        raise BigQueryConfigurationError("BQ_LOCATION contains invalid characters.")

    return project_id, dataset_id, location


def create_bigquery_client(cfg: Config | None = None) -> bigquery.Client:
    """Create a BigQuery client using `.env` / Cloud Run environment settings.

    Authentication priority (designed for local dev and Google Cloud Run):
      1. `BQ_CREDENTIALS_JSON`: Inline service account JSON (e.g. Cloud Run Secret Manager)
      2. `BQ_CREDENTIALS_PATH` (or `GCS_CREDENTIALS_PATH`): Service account JSON file path
      3. Application Default Credentials (ADC): Native Cloud Run Service Account identity
    """
    active_cfg = cfg or config
    project_id, _, location = _resolve_bq_settings(active_cfg)

    if active_cfg.bq_credentials_json and active_cfg.bq_credentials_json.strip():
        try:
            cred_info = json.loads(active_cfg.bq_credentials_json)
        except json.JSONDecodeError as exc:
            raise BigQueryConfigurationError("BQ_CREDENTIALS_JSON is not valid JSON.") from exc
        credentials = service_account.Credentials.from_service_account_info(cred_info)
        return bigquery.Client(
            project=project_id,
            credentials=credentials,
            location=location,
        )

    cred_path_raw = active_cfg.bq_credentials_path or active_cfg.gcs_credentials_path
    if cred_path_raw:
        cred_path = Path(cred_path_raw).expanduser().resolve()
        if not cred_path.is_file():
            raise BigQueryConfigurationError("Configured BigQuery credentials file does not exist.")
        return bigquery.Client.from_service_account_json(
            str(cred_path),
            project=project_id,
            location=location,
        )

    return bigquery.Client(project=project_id, location=location)


def inspect_bigquery_schema(
    *,
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Check whether the configured BigQuery dataset, all 11 tables, and `is_deprecated` exist.

    Why:
        Allows production bootstrap checks to inspect live schema readiness first and
        only invoke DDL creation/migration when the dataset, any table, or required
        columns are absent.
    """
    active_cfg = cfg or config
    project_id, dataset_id, location = _resolve_bq_settings(active_cfg)
    bq_client = client or create_bigquery_client(active_cfg)

    dataset_fqn = f"{project_id}.{dataset_id}"
    dataset_exists = True
    try:
        bq_client.get_dataset(dataset_fqn)
    except NotFound:
        dataset_exists = False

    if not dataset_exists:
        return {
            "dataset_fqn": dataset_fqn,
            "location": location,
            "dataset_exists": False,
            "existing_tables": [],
            "missing_tables": list(TABLE_ORDER),
            "missing_columns": {"evaluations": ["is_deprecated"]},
            "ready": False,
        }

    existing_tables: list[str] = []
    missing_tables: list[str] = []
    missing_columns: dict[str, list[str]] = {}

    for table_name in TABLE_ORDER:
        table_fqn = f"{dataset_fqn}.{table_name}"
        try:
            table_obj = bq_client.get_table(table_fqn)
            existing_tables.append(table_name)
            if table_name == "evaluations":
                col_names = {field.name for field in (getattr(table_obj, "schema", None) or [])}
                if "is_deprecated" not in col_names:
                    missing_columns["evaluations"] = ["is_deprecated"]
        except NotFound:
            missing_tables.append(table_name)

    return {
        "dataset_fqn": dataset_fqn,
        "location": location,
        "dataset_exists": True,
        "existing_tables": existing_tables,
        "missing_tables": missing_tables,
        "missing_columns": missing_columns,
        "ready": not missing_tables and not missing_columns,
    }


def render_create_tables_sql(cfg: Config | None = None, *, sql_path: Path = DDL_SQL_PATH) -> str:
    """Render sql/bigquery_create_tables.sql with validated project, dataset, and location."""
    active_cfg = cfg or config
    project_id, dataset_id, location = _resolve_bq_settings(active_cfg)

    template = sql_path.read_text(encoding="utf-8")
    return (
        template.replace("{{PROJECT_ID}}", project_id)
        .replace("{{DATASET_ID}}", dataset_id)
        .replace("{{LOCATION}}", location)
    )


def _split_sql_statements(sql: str) -> list[str]:
    """Split SQL script into statements on ';' while respecting single-quoted string literals."""
    statements: list[str] = []
    current: list[str] = []
    in_single_quote = False
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if ch == "'":
            # Handle escaped '' inside SQL string literals.
            if in_single_quote and i + 1 < length and sql[i + 1] == "'":
                current.append("''")
                i += 2
                continue
            in_single_quote = not in_single_quote
            current.append(ch)
        elif ch == ";" and not in_single_quote:
            stmt = "".join(current).strip()
            if stmt:
                statements.append(stmt)
            current = []
        else:
            current.append(ch)
        i += 1
    trailing = "".join(current).strip()
    if trailing:
        statements.append(trailing)
    return statements


def ensure_bigquery_tables(
    *,
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> list[str]:
    """Execute the BigQuery DDL script to create the dataset and all 11 normalized tables."""
    active_cfg = cfg or config
    project_id, dataset_id, location = _resolve_bq_settings(active_cfg)
    bq_client = client or create_bigquery_client(active_cfg)

    rendered_sql = render_create_tables_sql(active_cfg)
    statements = _split_sql_statements(rendered_sql)

    for statement in statements:
        non_comment_lines = [
            line for line in statement.splitlines() if line.strip() and not line.strip().startswith("--")
        ]
        if not non_comment_lines:
            continue
        clean_stmt = "\n".join(non_comment_lines)
        job = bq_client.query(clean_stmt, location=location)
        job.result(timeout=active_cfg.bq_query_timeout)

    return [f"{project_id}.{dataset_id}.{table}" for table in TABLE_ORDER]


# ----------------------------------------------------------------------------
# Resilient Normalization Helpers (handles LLM list & field-shape variations)
# ----------------------------------------------------------------------------
def _to_nullable_str(value: Any, *, treat_null_literal_as_none: bool = False) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None
        if treat_null_literal_as_none and cleaned.lower() in _NULL_STRINGS:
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
        out: list[Any] = []
        for item in value:
            if item is None:
                continue
            if isinstance(item, str) and not item.strip():
                continue
            out.append(item)
        return out
    if isinstance(value, str):
        cleaned = value.strip()
        return [cleaned] if cleaned else []
    if isinstance(value, dict):
        return [value] if value else []
    return [value]


def _coerce_dict(value: Any, *, fallback_key: str) -> dict[str, Any]:
    """Coerce a section expected to be an object even if the LLM returns a string or single-item list."""
    if isinstance(value, dict):
        return value
    if isinstance(value, list) and len(value) == 1 and isinstance(value[0], dict):
        return value[0]
    text = _to_nullable_str(value)
    return {fallback_key: text} if text is not None else {}


def _first_value(mapping: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _extract_string_item(item: Any, *candidate_keys: str) -> str | None:
    """Extract a string from a list element that may be a string, scalar, or single-purpose dict."""
    if isinstance(item, dict):
        val = _first_value(item, *candidate_keys)
        if val is not None:
            return _to_nullable_str(val)
        return _to_nullable_str(item)
    return _to_nullable_str(item)


def normalize_evaluation_records(
    *,
    user_id: str,
    game_id: str,
    evaluation_payload: dict[str, Any],
    evaluation_id: str | None = None,
    created_at: datetime | None = None,
    is_deprecated: bool = False,
) -> NormalizedEvaluationRecords:
    """Decompose an LLM evaluation payload into normalized rows across all 11 BigQuery tables.

    Every table row includes `evaluation_id`, `user_id`, `game_id`, and `created_at` (UTC),
    and the root `evaluations` row includes `is_deprecated` (defaults to False).
    """
    if not user_id or not user_id.strip():
        raise ValueError("user_id is required when normalizing evaluation records.")
    if not game_id or not game_id.strip():
        raise ValueError("game_id is required when normalizing evaluation records.")

    clean_user_id = user_id.strip()
    clean_game_id = game_id.strip()
    eval_id = evaluation_id or str(uuid.uuid4())
    ts_dt = created_at or datetime.now(timezone.utc)
    if ts_dt.tzinfo is None:
        ts_dt = ts_dt.replace(tzinfo=timezone.utc)
    ts_iso = ts_dt.astimezone(timezone.utc).isoformat()

    common = {
        "evaluation_id": eval_id,
        "user_id": clean_user_id,
        "game_id": clean_game_id,
        "created_at": ts_iso,
    }

    tables: dict[str, list[dict[str, Any]]] = {name: [] for name in TABLE_ORDER}

    # 1. Root: evaluations (includes user_id, game_id, created_at, is_deprecated=False)
    eval_obj = _coerce_dict(
        _first_value(evaluation_payload, "evaluation", "evaluations"),
        fallback_key="overall_assessment",
    )
    learning_progress = _coerce_dict(
        eval_obj.get("learning_progress"),
        fallback_key="observation",
    )
    tables["evaluations"].append(
        {
            **common,
            "is_deprecated": bool(is_deprecated),
            "overall_assessment": _to_nullable_str(
                _first_value(eval_obj, "overall_assessment", "summary", "overall")
            ),
            "age_consideration": _to_nullable_str(
                _first_value(eval_obj, "age_consideration", "age_context")
            ),
            "learning_progress_status": _to_nullable_str(
                _first_value(learning_progress, "status", "trajectory")
            ),
            "learning_progress_observation": _to_nullable_str(
                _first_value(learning_progress, "observation", "summary", "notes")
            ),
        }
    )

    # 2 & 3. user_challenges + nested challenge_evidence
    raw_challenges = _first_value(evaluation_payload, "user_challenge", "user_challenges", "challenges")
    for item in _coerce_list(raw_challenges):
        item_dict = _coerce_dict(item, fallback_key="challenge")
        challenge_text = _to_nullable_str(
            _first_value(item_dict, "challenge", "name", "title", "description")
        )
        category_text = _to_nullable_str(_first_value(item_dict, "category", "domain"))
        condition_text = _to_nullable_str(
            _first_value(item_dict, "associated_condition", "condition"),
            treat_null_literal_as_none=True,
        )
        confidence_text = _to_nullable_str(_first_value(item_dict, "confidence", "confidence_level"))

        raw_evidence = _first_value(item_dict, "evidence", "evidences", "supporting_evidence")
        evidence_items = _coerce_list(raw_evidence)

        if not any((challenge_text, category_text, condition_text, confidence_text, evidence_items)):
            continue

        challenge_id = str(uuid.uuid4())
        tables["user_challenges"].append(
            {
                "challenge_id": challenge_id,
                **common,
                "challenge": challenge_text,
                "category": category_text,
                "associated_condition": condition_text,
                "confidence": confidence_text,
            }
        )

        for ev in evidence_items:
            ev_dict = _coerce_dict(ev, fallback_key="interpretation")
            metric_val = _to_nullable_str(_first_value(ev_dict, "metric", "metric_name", "name"))
            observed_val = _to_nullable_str(
                _first_value(ev_dict, "observed_result", "observed_value", "observation", "value")
            )
            interp_val = _to_nullable_str(
                _first_value(ev_dict, "interpretation", "analysis", "explanation", "details")
            )
            if not any((metric_val, observed_val, interp_val)):
                continue
            tables["challenge_evidence"].append(
                {
                    "evidence_id": str(uuid.uuid4()),
                    "challenge_id": challenge_id,
                    **common,
                    "metric": metric_val,
                    "observed_result": observed_val,
                    "interpretation": interp_val,
                }
            )

    # 4. evaluation_strengths
    for item in _coerce_list(_first_value(eval_obj, "strengths", "strength")):
        item_dict = _coerce_dict(item, fallback_key="observation")
        area_val = _to_nullable_str(_first_value(item_dict, "area", "skill", "domain", "name"))
        obs_val = _to_nullable_str(
            _first_value(item_dict, "observation", "evidence", "description", "details")
        )
        if not any((area_val, obs_val)):
            continue
        tables["evaluation_strengths"].append(
            {
                "strength_id": str(uuid.uuid4()),
                **common,
                "area": area_val,
                "observation": obs_val,
            }
        )

    # 5 & 6. evaluation_areas_for_improvement + nested improvement_supporting_metrics
    raw_areas = _first_value(
        eval_obj, "areas_for_improvement", "areas_for_support", "improvement_areas"
    )
    for item in _coerce_list(raw_areas):
        item_dict = _coerce_dict(item, fallback_key="area")
        area_val = _to_nullable_str(_first_value(item_dict, "area", "skill", "domain", "name"))
        obs_val = _to_nullable_str(
            _first_value(item_dict, "observation", "description", "evidence", "details")
        )
        raw_metrics = _first_value(item_dict, "supporting_metrics", "metrics", "supporting_metric")
        metric_items = _coerce_list(raw_metrics)

        if not any((area_val, obs_val, metric_items)):
            continue

        area_improvement_id = str(uuid.uuid4())
        tables["evaluation_areas_for_improvement"].append(
            {
                "area_improvement_id": area_improvement_id,
                **common,
                "area": area_val,
                "observation": obs_val,
            }
        )
        for metric_item in metric_items:
            metric_str = _extract_string_item(metric_item, "metric_name", "metric", "name")
            if metric_str is not None:
                tables["improvement_supporting_metrics"].append(
                    {
                        "supporting_metric_id": str(uuid.uuid4()),
                        "area_improvement_id": area_improvement_id,
                        **common,
                        "metric_name": metric_str,
                    }
                )

    # 7. evaluation_metric_analyses
    raw_metric_analyses = _first_value(eval_obj, "metric_analysis", "metric_analyses", "metric_breakdown")
    for item in _coerce_list(raw_metric_analyses):
        item_dict = _coerce_dict(item, fallback_key="interpretation")
        metric_val = _to_nullable_str(_first_value(item_dict, "metric", "metric_name", "name"))
        observed_val = _to_nullable_str(
            _first_value(item_dict, "observed_value", "observed_result", "value")
        )
        bracket_val = _to_nullable_str(
            _first_value(item_dict, "evaluation_bracket", "bracket", "benchmark", "expected_range")
        )
        interp_val = _to_nullable_str(
            _first_value(item_dict, "interpretation", "analysis", "explanation")
        )
        if not any((metric_val, observed_val, bracket_val, interp_val)):
            continue
        tables["evaluation_metric_analyses"].append(
            {
                "metric_analysis_id": str(uuid.uuid4()),
                **common,
                "metric": metric_val,
                "observed_value": observed_val,
                "evaluation_bracket": bracket_val,
                "interpretation": interp_val,
            }
        )

    # 8. evaluation_limitations
    for lim in _coerce_list(_first_value(eval_obj, "limitations", "limitation")):
        lim_str = _extract_string_item(lim, "limitation", "description", "note", "text")
        if lim_str is not None:
            tables["evaluation_limitations"].append(
                {
                    "limitation_id": str(uuid.uuid4()),
                    **common,
                    "limitation": lim_str,
                }
            )

    # 9. evaluation_resolutions
    raw_resolutions = _first_value(evaluation_payload, "resolution", "resolutions", "recommendations")
    for item in _coerce_list(raw_resolutions):
        item_dict = _coerce_dict(item, fallback_key="recommendation")
        target_val = _to_nullable_str(_first_value(item_dict, "target_area", "area", "domain"))
        rec_val = _to_nullable_str(
            _first_value(item_dict, "recommendation", "action", "intervention", "description")
        )
        obj_val = _to_nullable_str(_first_value(item_dict, "objective", "goal", "expected_outcome"))
        rat_val = _to_nullable_str(_first_value(item_dict, "rationale", "reason", "justification"))
        prio_val = _to_nullable_str(_first_value(item_dict, "priority", "urgency"))
        if not any((target_val, rec_val, obj_val, rat_val, prio_val)):
            continue
        tables["evaluation_resolutions"].append(
            {
                "resolution_id": str(uuid.uuid4()),
                **common,
                "target_area": target_val,
                "recommendation": rec_val,
                "objective": obj_val,
                "rationale": rat_val,
                "priority": prio_val,
            }
        )

    # 10 & 11. evaluation_reasons + nested reason_alternative_explanations
    reason_obj = _coerce_dict(
        _first_value(evaluation_payload, "reason", "reasons", "reasoning"),
        fallback_key="assessment_basis",
    )
    if reason_obj:
        reason_id = str(uuid.uuid4())
        tables["evaluation_reasons"].append(
            {
                "reason_id": reason_id,
                **common,
                "assessment_basis": _to_nullable_str(
                    _first_value(reason_obj, "assessment_basis", "basis")
                ),
                "inference_explanation": _to_nullable_str(
                    _first_value(reason_obj, "inference_explanation", "explanation")
                ),
                "age_and_developmental_consideration": _to_nullable_str(
                    _first_value(
                        reason_obj,
                        "age_and_developmental_consideration",
                        "age_consideration",
                    )
                ),
                "scientific_basis": _to_nullable_str(
                    _first_value(reason_obj, "scientific_basis", "research_basis")
                ),
                "confidence_limitation": _to_nullable_str(
                    _first_value(reason_obj, "confidence_limitation", "limitations")
                ),
            }
        )
        raw_alts = _first_value(
            reason_obj, "alternative_explanations", "alternative_explanation", "alternatives"
        )
        for alt in _coerce_list(raw_alts):
            alt_str = _extract_string_item(alt, "explanation", "alternative", "description", "text")
            if alt_str is not None:
                tables["reason_alternative_explanations"].append(
                    {
                        "alternative_explanation_id": str(uuid.uuid4()),
                        "reason_id": reason_id,
                        **common,
                        "explanation": alt_str,
                    }
                )

    return NormalizedEvaluationRecords(
        evaluation_id=eval_id,
        user_id=clean_user_id,
        game_id=clean_game_id,
        created_at=ts_iso,
        tables=tables,
    )


def insert_evaluation_records(
    *,
    user_id: str,
    game_id: str,
    evaluation_payload: dict[str, Any],
    evaluation_id: str | None = None,
    created_at: datetime | None = None,
    is_deprecated: bool = False,
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> BigQueryInsertResult:
    """Normalize and insert an LLM evaluation response across all related BigQuery tables.

    Why:
        Inserts in `TABLE_ORDER` (parents before children) and supplies each row's
        UUID primary key as BigQuery `row_ids` to enable best-effort deduplication
        if transient network retries occur.
    """
    active_cfg = cfg or config
    project_id, dataset_id, _ = _resolve_bq_settings(active_cfg)
    bq_client = client or create_bigquery_client(active_cfg)

    normalized = normalize_evaluation_records(
        user_id=user_id,
        game_id=game_id,
        evaluation_payload=evaluation_payload,
        evaluation_id=evaluation_id,
        created_at=created_at,
        is_deprecated=is_deprecated,
    )

    inserted_counts: dict[str, int] = {}
    failed_tables: dict[str, Any] = {}

    for table_name in TABLE_ORDER:
        rows = normalized.tables.get(table_name, [])
        if not rows:
            inserted_counts[table_name] = 0
            continue

        table_fqn = f"{project_id}.{dataset_id}.{table_name}"
        pk_col = TABLE_PRIMARY_KEYS[table_name]
        row_ids = [str(row[pk_col]) for row in rows]

        errors = bq_client.insert_rows_json(table_fqn, rows, row_ids=row_ids)
        if errors:
            failed_tables[table_name] = errors
            logger.error("BigQuery insert errors on table '%s': %s", table_name, errors)
        else:
            inserted_counts[table_name] = len(rows)

    if failed_tables:
        raise BigQueryInsertError(
            f"BigQuery insertion failed for tables: {sorted(failed_tables.keys())}"
        )

    return BigQueryInsertResult(
        evaluation_id=normalized.evaluation_id,
        user_id=normalized.user_id,
        game_id=normalized.game_id,
        created_at=normalized.created_at,
        dataset_fqn=f"{project_id}.{dataset_id}",
        inserted_counts=inserted_counts,
    )


def deprecate_user_evaluations(
    *,
    user_id: str,
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> int:
    """Update all active (`is_deprecated = FALSE`) evaluations for `user_id` to `is_deprecated = TRUE`."""
    if not user_id or not user_id.strip():
        raise ValueError("user_id is required to deprecate evaluations.")

    active_cfg = cfg or config
    project_id, dataset_id, location = _resolve_bq_settings(active_cfg)
    bq_client = client or create_bigquery_client(active_cfg)

    sql = (
        f"UPDATE `{project_id}.{dataset_id}.evaluations` "
        "SET is_deprecated = TRUE "
        "WHERE user_id = @user_id "
        "AND is_deprecated = FALSE"
    )
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("user_id", "STRING", user_id.strip()),
        ]
    )
    try:
        job = bq_client.query(sql, job_config=job_config, location=location)
        job.result()
        return int(getattr(job, "num_dml_affected_rows", 0) or 0)
    except Exception as exc:
        logger.exception("Failed deprecating evaluations for user.")
        raise BigQueryQueryError("Failed updating evaluation deprecation status.") from exc


def deprecate_evaluation(
    *,
    evaluation_id: str,
    user_id: str | None = None,
    game_id: str | None = None,
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> int:
    """Mark an evaluation record as deprecated (`is_deprecated = TRUE`) via parameterized UPDATE."""
    active_cfg = cfg or config
    project_id, dataset_id, location = _resolve_bq_settings(active_cfg)
    bq_client = client or create_bigquery_client(active_cfg)

    params: list[Any] = [bigquery.ScalarQueryParameter("evaluation_id", "STRING", evaluation_id)]
    extra_clauses: list[str] = []
    if user_id is not None:
        extra_clauses.append("AND user_id = @user_id")
        params.append(bigquery.ScalarQueryParameter("user_id", "STRING", user_id))
    if game_id is not None:
        extra_clauses.append("AND game_id = @game_id")
        params.append(bigquery.ScalarQueryParameter("game_id", "STRING", game_id))

    sql = (
        f"UPDATE `{project_id}.{dataset_id}.evaluations` "
        "SET is_deprecated = TRUE "
        f"WHERE evaluation_id = @evaluation_id {' '.join(extra_clauses)}"
    )
    job_config = bigquery.QueryJobConfig(query_parameters=params)
    try:
        job = bq_client.query(sql, job_config=job_config, location=location)
        job.result()
        return int(getattr(job, "num_dml_affected_rows", 0) or 0)
    except Exception as exc:
        logger.exception("Failed updating is_deprecated flag for evaluation.")
        raise BigQueryQueryError("Failed updating evaluation deprecation status.") from exc


# ----------------------------------------------------------------------------
# Joined Parameterized Read Query (conforms strictly to 4-key LLM JSON schema)
# ----------------------------------------------------------------------------
def build_read_evaluations_sql(
    *,
    filter_by_game: bool = False,
    cfg: Config | None = None,
) -> str:
    """Build a parameterized BigQuery SQL query joining all 11 normalized tables via CTEs + LEFT JOIN.

    Why CTEs + `ARRAY_AGG(IF(child_pk IS NOT NULL, STRUCT(...), NULL) IGNORE NULLS)`:
        1. Pre-aggregating each child table in its own CTE before `LEFT JOIN`ing onto
           `target_evals` prevents Cartesian row multiplication across sibling lists
           (e.g., 3 challenges x 4 strengths x 5 metrics).
        2. Guarding `STRUCT(...)` with `IF(child_pk IS NOT NULL, ..., NULL)` plus
           `IGNORE NULLS` ensures empty child joins return `[]` rather than a list
           containing an all-null struct.
        3. Filtering `e.is_deprecated = FALSE` inside `target_evals` guarantees read
           endpoints only ever return active evaluations.
    """
    active_cfg = cfg or config
    project_id, dataset_id, _ = _resolve_bq_settings(active_cfg)

    def fq(table: str) -> str:
        return f"`{project_id}.{dataset_id}.{table}`"

    game_clause = " AND e.game_id = @game_id" if filter_by_game else ""

    return f"""
WITH target_evals AS (
  SELECT
    e.evaluation_id,
    e.user_id,
    e.game_id,
    e.created_at,
    e.is_deprecated,
    e.overall_assessment,
    e.age_consideration,
    e.learning_progress_status,
    e.learning_progress_observation
  FROM {fq('evaluations')} AS e
  WHERE e.user_id = @user_id{game_clause}
    AND e.is_deprecated = FALSE
  ORDER BY e.created_at DESC
  LIMIT @limit OFFSET @offset
),
challenge_with_evidence AS (
  SELECT
    uc.evaluation_id,
    uc.challenge_id,
    uc.challenge,
    uc.category,
    uc.associated_condition,
    uc.confidence,
    ARRAY_AGG(
      IF(
        ce.evidence_id IS NOT NULL,
        STRUCT(
          ce.metric AS metric,
          ce.observed_result AS observed_result,
          ce.interpretation AS interpretation
        ),
        NULL
      )
      IGNORE NULLS
    ) AS evidence
  FROM {fq('user_challenges')} AS uc
  INNER JOIN target_evals AS te
    ON te.evaluation_id = uc.evaluation_id
    AND te.user_id = uc.user_id
  LEFT JOIN {fq('challenge_evidence')} AS ce
    ON ce.challenge_id = uc.challenge_id
    AND ce.evaluation_id = uc.evaluation_id
    AND ce.user_id = uc.user_id
  GROUP BY
    uc.evaluation_id,
    uc.challenge_id,
    uc.challenge,
    uc.category,
    uc.associated_condition,
    uc.confidence
),
challenges_agg AS (
  SELECT
    evaluation_id,
    ARRAY_AGG(
      STRUCT(
        challenge AS challenge,
        category AS category,
        associated_condition AS associated_condition,
        IFNULL(evidence, []) AS evidence,
        confidence AS confidence
      )
    ) AS user_challenge
  FROM challenge_with_evidence
  GROUP BY evaluation_id
),
strengths_agg AS (
  SELECT
    s.evaluation_id,
    ARRAY_AGG(
      STRUCT(
        s.area AS area,
        s.observation AS observation
      )
    ) AS strengths
  FROM {fq('evaluation_strengths')} AS s
  INNER JOIN target_evals AS te
    ON te.evaluation_id = s.evaluation_id
    AND te.user_id = s.user_id
  GROUP BY s.evaluation_id
),
areas_with_metrics AS (
  SELECT
    a.evaluation_id,
    a.area_improvement_id,
    a.area,
    a.observation,
    ARRAY_AGG(sm.metric_name IGNORE NULLS) AS supporting_metrics
  FROM {fq('evaluation_areas_for_improvement')} AS a
  INNER JOIN target_evals AS te
    ON te.evaluation_id = a.evaluation_id
    AND te.user_id = a.user_id
  LEFT JOIN {fq('improvement_supporting_metrics')} AS sm
    ON sm.area_improvement_id = a.area_improvement_id
    AND sm.evaluation_id = a.evaluation_id
    AND sm.user_id = a.user_id
  GROUP BY
    a.evaluation_id,
    a.area_improvement_id,
    a.area,
    a.observation
),
areas_agg AS (
  SELECT
    evaluation_id,
    ARRAY_AGG(
      STRUCT(
        area AS area,
        observation AS observation,
        IFNULL(supporting_metrics, []) AS supporting_metrics
      )
    ) AS areas_for_improvement
  FROM areas_with_metrics
  GROUP BY evaluation_id
),
metric_analyses_agg AS (
  SELECT
    m.evaluation_id,
    ARRAY_AGG(
      STRUCT(
        m.metric AS metric,
        m.observed_value AS observed_value,
        m.evaluation_bracket AS evaluation_bracket,
        m.interpretation AS interpretation
      )
    ) AS metric_analysis
  FROM {fq('evaluation_metric_analyses')} AS m
  INNER JOIN target_evals AS te
    ON te.evaluation_id = m.evaluation_id
    AND te.user_id = m.user_id
  GROUP BY m.evaluation_id
),
limitations_agg AS (
  SELECT
    l.evaluation_id,
    ARRAY_AGG(l.limitation IGNORE NULLS) AS limitations
  FROM {fq('evaluation_limitations')} AS l
  INNER JOIN target_evals AS te
    ON te.evaluation_id = l.evaluation_id
    AND te.user_id = l.user_id
  GROUP BY l.evaluation_id
),
resolutions_agg AS (
  SELECT
    res.evaluation_id,
    ARRAY_AGG(
      STRUCT(
        res.target_area AS target_area,
        res.recommendation AS recommendation,
        res.objective AS objective,
        res.rationale AS rationale,
        res.priority AS priority
      )
    ) AS resolution
  FROM {fq('evaluation_resolutions')} AS res
  INNER JOIN target_evals AS te
    ON te.evaluation_id = res.evaluation_id
    AND te.user_id = res.user_id
  GROUP BY res.evaluation_id
),
reasons_with_alts AS (
  SELECT
    r.evaluation_id,
    ANY_VALUE(r.assessment_basis) AS assessment_basis,
    ANY_VALUE(r.inference_explanation) AS inference_explanation,
    ARRAY_AGG(rae.explanation IGNORE NULLS) AS alternative_explanations,
    ANY_VALUE(r.age_and_developmental_consideration) AS age_and_developmental_consideration,
    ANY_VALUE(r.scientific_basis) AS scientific_basis,
    ANY_VALUE(r.confidence_limitation) AS confidence_limitation
  FROM {fq('evaluation_reasons')} AS r
  INNER JOIN target_evals AS te
    ON te.evaluation_id = r.evaluation_id
    AND te.user_id = r.user_id
  LEFT JOIN {fq('reason_alternative_explanations')} AS rae
    ON rae.reason_id = r.reason_id
    AND rae.evaluation_id = r.evaluation_id
    AND rae.user_id = r.user_id
  GROUP BY r.evaluation_id
)
SELECT
  IFNULL(c.user_challenge, []) AS user_challenge,
  STRUCT(
    te.overall_assessment AS overall_assessment,
    te.age_consideration AS age_consideration,
    IFNULL(s.strengths, []) AS strengths,
    IFNULL(a.areas_for_improvement, []) AS areas_for_improvement,
    IFNULL(m.metric_analysis, []) AS metric_analysis,
    STRUCT(
      te.learning_progress_status AS status,
      te.learning_progress_observation AS observation
    ) AS learning_progress,
    IFNULL(l.limitations, []) AS limitations
  ) AS evaluation,
  IFNULL(res.resolution, []) AS resolution,
  STRUCT(
    r.assessment_basis AS assessment_basis,
    r.inference_explanation AS inference_explanation,
    IFNULL(r.alternative_explanations, []) AS alternative_explanations,
    r.age_and_developmental_consideration AS age_and_developmental_consideration,
    r.scientific_basis AS scientific_basis,
    r.confidence_limitation AS confidence_limitation
  ) AS reason
FROM target_evals AS te
LEFT JOIN challenges_agg AS c
  ON c.evaluation_id = te.evaluation_id
LEFT JOIN strengths_agg AS s
  ON s.evaluation_id = te.evaluation_id
LEFT JOIN areas_agg AS a
  ON a.evaluation_id = te.evaluation_id
LEFT JOIN metric_analyses_agg AS m
  ON m.evaluation_id = te.evaluation_id
LEFT JOIN limitations_agg AS l
  ON l.evaluation_id = te.evaluation_id
LEFT JOIN resolutions_agg AS res
  ON res.evaluation_id = te.evaluation_id
LEFT JOIN reasons_with_alts AS r
  ON r.evaluation_id = te.evaluation_id
ORDER BY te.created_at DESC
""".strip()


def _to_mapping(value: Any) -> dict[str, Any]:
    """Safely convert a BigQuery Row / Mapping into a plain dict, returning `{}` otherwise."""
    if value is None:
        return {}
    if isinstance(value, dict):
        return value
    if hasattr(value, "items"):
        return dict(value.items())
    return {}


def _normalize_joined_row(row: Any) -> dict[str, Any]:
    """Convert a BigQuery joined row into the exact 4-key evaluation response JSON structure.

    Why:
        Defensively coerces any partial, empty, or shape-varied nested records (e.g.,
        empty challenge/resolution lists, `null` associated_condition, scalar instead of
        list, or string items in object lists) so every `/read` response strictly conforms
        to `{user_challenge, evaluation, resolution, reason}` without runtime errors.
    """
    row_dict = _to_mapping(row)

    # 1. user_challenge[] (with nested evidence[])
    user_challenge: list[dict[str, Any]] = []
    for raw_ch in _coerce_list(_first_value(row_dict, "user_challenge", "user_challenges")):
        ch = _coerce_dict(_to_mapping(raw_ch) or raw_ch, fallback_key="challenge")
        evidence: list[dict[str, Any]] = []
        for raw_ev in _coerce_list(_first_value(ch, "evidence", "evidences")):
            ev = _coerce_dict(_to_mapping(raw_ev) or raw_ev, fallback_key="interpretation")
            ev_item = {
                "metric": _to_nullable_str(_first_value(ev, "metric", "metric_name", "name")),
                "observed_result": _to_nullable_str(
                    _first_value(ev, "observed_result", "observed_value", "value")
                ),
                "interpretation": _to_nullable_str(
                    _first_value(ev, "interpretation", "analysis", "explanation")
                ),
            }
            if any(ev_item.values()):
                evidence.append(ev_item)

        ch_item = {
            "challenge": _to_nullable_str(_first_value(ch, "challenge", "name", "description")),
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

    # 2. evaluation (with strengths[], areas_for_improvement[] + supporting_metrics[],
    #    metric_analysis[], learning_progress{}, limitations[])
    raw_eval_val = _first_value(row_dict, "evaluation", "evaluations")
    raw_eval = _coerce_dict(_to_mapping(raw_eval_val) or raw_eval_val, fallback_key="overall_assessment")

    strengths: list[dict[str, Any]] = []
    for raw_st in _coerce_list(_first_value(raw_eval, "strengths", "strength")):
        st = _coerce_dict(_to_mapping(raw_st) or raw_st, fallback_key="observation")
        st_item = {
            "area": _to_nullable_str(_first_value(st, "area", "skill", "domain", "name")),
            "observation": _to_nullable_str(_first_value(st, "observation", "evidence", "description")),
        }
        if any(st_item.values()):
            strengths.append(st_item)

    areas_for_improvement: list[dict[str, Any]] = []
    for raw_area in _coerce_list(
        _first_value(raw_eval, "areas_for_improvement", "areas_for_support", "improvement_areas")
    ):
        area = _coerce_dict(_to_mapping(raw_area) or raw_area, fallback_key="area")
        supporting_metrics = [
            m
            for raw_m in _coerce_list(_first_value(area, "supporting_metrics", "metrics"))
            if (m := _extract_string_item(raw_m, "metric_name", "metric", "name")) is not None
        ]
        area_item = {
            "area": _to_nullable_str(_first_value(area, "area", "skill", "domain", "name")),
            "observation": _to_nullable_str(_first_value(area, "observation", "description")),
            "supporting_metrics": supporting_metrics,
        }
        if any((area_item["area"], area_item["observation"], supporting_metrics)):
            areas_for_improvement.append(area_item)

    metric_analysis: list[dict[str, Any]] = []
    for raw_ma in _coerce_list(_first_value(raw_eval, "metric_analysis", "metric_analyses")):
        ma = _coerce_dict(_to_mapping(raw_ma) or raw_ma, fallback_key="interpretation")
        ma_item = {
            "metric": _to_nullable_str(_first_value(ma, "metric", "metric_name", "name")),
            "observed_value": _to_nullable_str(_first_value(ma, "observed_value", "observed_result", "value")),
            "evaluation_bracket": _to_nullable_str(_first_value(ma, "evaluation_bracket", "bracket", "benchmark")),
            "interpretation": _to_nullable_str(_first_value(ma, "interpretation", "analysis", "explanation")),
        }
        if any(ma_item.values()):
            metric_analysis.append(ma_item)

    raw_lp_val = raw_eval.get("learning_progress")
    raw_lp = _coerce_dict(_to_mapping(raw_lp_val) or raw_lp_val, fallback_key="observation")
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
        "overall_assessment": _to_nullable_str(_first_value(raw_eval, "overall_assessment", "summary")),
        "age_consideration": _to_nullable_str(_first_value(raw_eval, "age_consideration", "age_context")),
        "strengths": strengths,
        "areas_for_improvement": areas_for_improvement,
        "metric_analysis": metric_analysis,
        "learning_progress": learning_progress,
        "limitations": limitations,
    }

    # 3. resolution[]
    resolution: list[dict[str, Any]] = []
    for raw_res in _coerce_list(_first_value(row_dict, "resolution", "resolutions", "recommendations")):
        res = _coerce_dict(_to_mapping(raw_res) or raw_res, fallback_key="recommendation")
        res_item = {
            "target_area": _to_nullable_str(_first_value(res, "target_area", "area", "domain")),
            "recommendation": _to_nullable_str(_first_value(res, "recommendation", "action", "intervention")),
            "objective": _to_nullable_str(_first_value(res, "objective", "goal")),
            "rationale": _to_nullable_str(_first_value(res, "rationale", "reason")),
            "priority": _to_nullable_str(_first_value(res, "priority", "urgency")),
        }
        if any(res_item.values()):
            resolution.append(res_item)

    # 4. reason (with alternative_explanations[])
    raw_reason_val = _first_value(row_dict, "reason", "reasons", "reasoning")
    raw_reason = _coerce_dict(_to_mapping(raw_reason_val) or raw_reason_val, fallback_key="assessment_basis")
    alternative_explanations = [
        alt
        for raw_alt in _coerce_list(_first_value(raw_reason, "alternative_explanations", "alternatives"))
        if (alt := _extract_string_item(raw_alt, "explanation", "alternative", "description", "text")) is not None
    ]
    reason = {
        "assessment_basis": _to_nullable_str(_first_value(raw_reason, "assessment_basis", "basis")),
        "inference_explanation": _to_nullable_str(_first_value(raw_reason, "inference_explanation", "explanation")),
        "alternative_explanations": alternative_explanations,
        "age_and_developmental_consideration": _to_nullable_str(
            _first_value(raw_reason, "age_and_developmental_consideration", "age_consideration")
        ),
        "scientific_basis": _to_nullable_str(_first_value(raw_reason, "scientific_basis", "research_basis")),
        "confidence_limitation": _to_nullable_str(_first_value(raw_reason, "confidence_limitation", "limitations")),
    }

    return {
        "user_challenge": user_challenge,
        "evaluation": evaluation,
        "resolution": resolution,
        "reason": reason,
    }


def read_evaluations_by_user(
    *,
    user_id: str,
    game_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> list[dict[str, Any]]:
    """Read active (`is_deprecated = FALSE`) evaluations for `user_id` (optionally filtered by `game_id`).

    Returns records conforming strictly to `{user_challenge, evaluation, resolution, reason}`.
    """
    active_cfg = cfg or config
    _, _, location = _resolve_bq_settings(active_cfg)
    bq_client = client or create_bigquery_client(active_cfg)

    sql = build_read_evaluations_sql(filter_by_game=game_id is not None, cfg=active_cfg)
    params: list[Any] = [
        bigquery.ScalarQueryParameter("user_id", "STRING", user_id),
        bigquery.ScalarQueryParameter("limit", "INT64", limit),
        bigquery.ScalarQueryParameter("offset", "INT64", offset),
    ]
    if game_id is not None:
        params.append(bigquery.ScalarQueryParameter("game_id", "STRING", game_id))

    job_config = bigquery.QueryJobConfig(query_parameters=params)
    try:
        job = bq_client.query(sql, job_config=job_config, location=location)
        return [_normalize_joined_row(row) for row in job.result()]
    except Exception as exc:
        logger.exception("Failed querying joined evaluation records from BigQuery.")
        raise BigQueryQueryError("Failed reading evaluations from BigQuery.") from exc
