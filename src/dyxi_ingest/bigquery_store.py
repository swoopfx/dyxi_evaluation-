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

from google.cloud import bigquery

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config, config  # noqa: E402

logger = logging.getLogger(__name__)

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


class BigQueryStoreError(Exception):
    """Base exception for BigQuery storage errors."""


class BigQueryConfigurationError(BigQueryStoreError):
    """Raised when BigQuery project, dataset, location, or credentials config is invalid."""


class BigQueryInsertError(BigQueryStoreError):
    """Raised when inserting normalized rows into one or more BigQuery tables fails."""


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
    """Create a BigQuery client using .env settings (explicit service account JSON or ADC)."""
    active_cfg = cfg or config
    project_id, _, location = _resolve_bq_settings(active_cfg)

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
    statements = [stmt.strip() for stmt in rendered_sql.split(";") if stmt.strip()]

    for statement in statements:
        non_comment_lines = [
            line for line in statement.splitlines() if line.strip() and not line.strip().startswith("--")
        ]
        if not non_comment_lines:
            continue
        clean_stmt = "\n".join(non_comment_lines)
        job = bq_client.query(clean_stmt, location=location)
        job.result()

    return [f"{project_id}.{dataset_id}.{table}" for table in TABLE_ORDER]


def _to_nullable_str(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def normalize_evaluation_records(
    *,
    user_id: str,
    game_id: str,
    evaluation_payload: dict[str, Any],
    evaluation_id: str | None = None,
    created_at: datetime | None = None,
) -> NormalizedEvaluationRecords:
    """Decompose the LLM evaluation JSON payload into normalized rows for all 11 BigQuery tables."""
    eval_id = evaluation_id or str(uuid.uuid4())
    ts_dt = created_at or datetime.now(timezone.utc)
    if ts_dt.tzinfo is None:
        ts_dt = ts_dt.replace(tzinfo=timezone.utc)
    ts_iso = ts_dt.astimezone(timezone.utc).isoformat()

    common = {
        "evaluation_id": eval_id,
        "user_id": user_id,
        "game_id": game_id,
        "created_at": ts_iso,
    }

    tables: dict[str, list[dict[str, Any]]] = {name: [] for name in TABLE_ORDER}

    # 1. Root: evaluations
    eval_obj = _as_dict(evaluation_payload.get("evaluation"))
    learning_progress = _as_dict(eval_obj.get("learning_progress"))
    tables["evaluations"].append(
        {
            **common,
            "overall_assessment": _to_nullable_str(eval_obj.get("overall_assessment")),
            "age_consideration": _to_nullable_str(eval_obj.get("age_consideration")),
            "learning_progress_status": _to_nullable_str(learning_progress.get("status")),
            "learning_progress_observation": _to_nullable_str(learning_progress.get("observation")),
        }
    )

    # 2 & 3. user_challenges + nested challenge_evidence
    for item in _as_list(evaluation_payload.get("user_challenge")):
        item_dict = _as_dict(item)
        challenge_id = str(uuid.uuid4())
        tables["user_challenges"].append(
            {
                "challenge_id": challenge_id,
                **common,
                "challenge": _to_nullable_str(item_dict.get("challenge")),
                "category": _to_nullable_str(item_dict.get("category")),
                "associated_condition": _to_nullable_str(item_dict.get("associated_condition")),
                "confidence": _to_nullable_str(item_dict.get("confidence")),
            }
        )
        for ev in _as_list(item_dict.get("evidence")):
            ev_dict = _as_dict(ev)
            tables["challenge_evidence"].append(
                {
                    "evidence_id": str(uuid.uuid4()),
                    "challenge_id": challenge_id,
                    **common,
                    "metric": _to_nullable_str(ev_dict.get("metric")),
                    "observed_result": _to_nullable_str(ev_dict.get("observed_result")),
                    "interpretation": _to_nullable_str(ev_dict.get("interpretation")),
                }
            )

    # 4. evaluation_strengths
    for item in _as_list(eval_obj.get("strengths")):
        item_dict = _as_dict(item)
        tables["evaluation_strengths"].append(
            {
                "strength_id": str(uuid.uuid4()),
                **common,
                "area": _to_nullable_str(item_dict.get("area")),
                "observation": _to_nullable_str(item_dict.get("observation")),
            }
        )

    # 5 & 6. evaluation_areas_for_improvement + nested improvement_supporting_metrics
    for item in _as_list(eval_obj.get("areas_for_improvement")):
        item_dict = _as_dict(item)
        area_improvement_id = str(uuid.uuid4())
        tables["evaluation_areas_for_improvement"].append(
            {
                "area_improvement_id": area_improvement_id,
                **common,
                "area": _to_nullable_str(item_dict.get("area")),
                "observation": _to_nullable_str(item_dict.get("observation")),
            }
        )
        for metric_name in _as_list(item_dict.get("supporting_metrics")):
            metric_str = _to_nullable_str(metric_name)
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
    for item in _as_list(eval_obj.get("metric_analysis")):
        item_dict = _as_dict(item)
        tables["evaluation_metric_analyses"].append(
            {
                "metric_analysis_id": str(uuid.uuid4()),
                **common,
                "metric": _to_nullable_str(item_dict.get("metric")),
                "observed_value": _to_nullable_str(item_dict.get("observed_value")),
                "evaluation_bracket": _to_nullable_str(item_dict.get("evaluation_bracket")),
                "interpretation": _to_nullable_str(item_dict.get("interpretation")),
            }
        )

    # 8. evaluation_limitations
    for lim in _as_list(eval_obj.get("limitations")):
        lim_str = _to_nullable_str(lim)
        if lim_str is not None:
            tables["evaluation_limitations"].append(
                {
                    "limitation_id": str(uuid.uuid4()),
                    **common,
                    "limitation": lim_str,
                }
            )

    # 9. evaluation_resolutions
    for item in _as_list(evaluation_payload.get("resolution")):
        item_dict = _as_dict(item)
        tables["evaluation_resolutions"].append(
            {
                "resolution_id": str(uuid.uuid4()),
                **common,
                "target_area": _to_nullable_str(item_dict.get("target_area")),
                "recommendation": _to_nullable_str(item_dict.get("recommendation")),
                "objective": _to_nullable_str(item_dict.get("objective")),
                "rationale": _to_nullable_str(item_dict.get("rationale")),
                "priority": _to_nullable_str(item_dict.get("priority")),
            }
        )

    # 10 & 11. evaluation_reasons + nested reason_alternative_explanations
    reason_obj = _as_dict(evaluation_payload.get("reason"))
    if reason_obj:
        reason_id = str(uuid.uuid4())
        tables["evaluation_reasons"].append(
            {
                "reason_id": reason_id,
                **common,
                "assessment_basis": _to_nullable_str(reason_obj.get("assessment_basis")),
                "inference_explanation": _to_nullable_str(reason_obj.get("inference_explanation")),
                "age_and_developmental_consideration": _to_nullable_str(
                    reason_obj.get("age_and_developmental_consideration")
                ),
                "scientific_basis": _to_nullable_str(reason_obj.get("scientific_basis")),
                "confidence_limitation": _to_nullable_str(reason_obj.get("confidence_limitation")),
            }
        )
        for alt in _as_list(reason_obj.get("alternative_explanations")):
            alt_str = _to_nullable_str(alt)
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
        user_id=user_id,
        game_id=game_id,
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
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> BigQueryInsertResult:
    """Normalize and insert an LLM evaluation response across all related BigQuery tables."""
    active_cfg = cfg or config
    project_id, dataset_id, _ = _resolve_bq_settings(active_cfg)
    bq_client = client or create_bigquery_client(active_cfg)

    normalized = normalize_evaluation_records(
        user_id=user_id,
        game_id=game_id,
        evaluation_payload=evaluation_payload,
        evaluation_id=evaluation_id,
        created_at=created_at,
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
