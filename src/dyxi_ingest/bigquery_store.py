"""Google BigQuery persistence, deprecation, and joined retrieval for dyxi_ingest.

What:
    Connects to BigQuery exclusively via Google Cloud Run's built-in Service Account
    identity (Application Default Credentials / `google.auth.default()`), manages the
    11-table normalized schema, decomposes LLM evaluation responses into relational
    rows, soft-deprecates evaluations (`is_deprecated = TRUE`), and reads active
    evaluations via a single parameterized CTE + `LEFT JOIN` query.

Why:
    One canonical schema parser (`_canonicalize_evaluation_document`) powers both
    write normalization and read reassembly so write and read shapes never drift.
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

import google.auth
from google.api_core.exceptions import NotFound
from google.auth.exceptions import DefaultCredentialsError
from google.cloud import bigquery

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config, config  # noqa: E402

logger = logging.getLogger(__name__)

# Strict identifier allowlists prevent SQL/DDL injection when interpolating
# BigQuery project, dataset, and location names from configuration.
_BQ_PROJECT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{1,127}$")
_BQ_DATASET_RE = re.compile(r"^[A-Za-z0-9_]{1,1024}$")
_BQ_LOCATION_RE = re.compile(r"^[A-Za-z0-9_-]{2,64}$")
_BIGQUERY_ADC_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/bigquery",)
_NULL_STRINGS: frozenset[str] = frozenset({"", "null", "none", "n/a"})

DDL_SQL_PATH = PROJECT_ROOT / "sql" / "bigquery_create_tables.sql"
_DEFAULT_DDL_PROJECT_ID = "dyxi-502320"
_DEFAULT_DDL_DATASET_ID = "game_evaluation_stage"
_DEFAULT_DDL_LOCATION = "europe-west4"

# Insertion & creation order: parents always come before dependent child tables.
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


class BigQueryStoreError(Exception):
    """Base exception for BigQuery storage errors."""


class BigQueryConfigurationError(BigQueryStoreError):
    """Raised when BigQuery project, dataset, location, or ADC auth is invalid."""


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


# ----------------------------------------------------------------------------
# Client & Configuration Helpers (ADC-only, zero credential files)
# ----------------------------------------------------------------------------
def _resolve_bq_settings(
    cfg: Config,
    *,
    adc_project_id: str | None = None,
) -> tuple[str, str, str]:
    """Validate and resolve `(project_id, dataset_id, location)` for safe DDL/SQL use."""
    project_id = (cfg.bq_project_id or cfg.gcs_project_id or adc_project_id or "").strip()
    dataset_id = (cfg.bq_dataset_id or "").strip()
    location = (cfg.bq_location or "US").strip()

    if not project_id or not _BQ_PROJECT_RE.fullmatch(project_id):
        raise BigQueryConfigurationError(
            "BQ_PROJECT_ID is missing or invalid (and no default GCP project was found via ADC)."
        )
    if not dataset_id or not _BQ_DATASET_RE.fullmatch(dataset_id):
        raise BigQueryConfigurationError("BQ_DATASET_ID is missing or invalid.")
    if not _BQ_LOCATION_RE.fullmatch(location):
        raise BigQueryConfigurationError("BQ_LOCATION contains invalid characters.")

    return project_id, dataset_id, location


def create_bigquery_client(cfg: Config | None = None) -> bigquery.Client:
    """Create a BigQuery client using Application Default Credentials (ADC) only.

    Why:
        On Google Cloud Run, `google.auth.default()` fetches short-lived tokens for
        the attached Service Account identity without any static credential files.
        Locally, authenticate via `gcloud auth application-default login`.
    """
    active_cfg = cfg or config
    try:
        credentials, adc_project_id = google.auth.default(scopes=_BIGQUERY_ADC_SCOPES)
    except DefaultCredentialsError as exc:
        raise BigQueryConfigurationError(
            "Application Default Credentials (ADC) are not available for BigQuery. "
            "On Cloud Run, attach a Service Account with BigQuery IAM roles; "
            "locally, run `gcloud auth application-default login`."
        ) from exc

    project_id, _, location = _resolve_bq_settings(active_cfg, adc_project_id=adc_project_id)
    return bigquery.Client(project=project_id, credentials=credentials, location=location)


def _prepare_bq_context(
    client: bigquery.Client | None,
    cfg: Config | None,
) -> tuple[Config, bigquery.Client, str, str, str]:
    """Resolve active config, ADC BigQuery client, and validated `(project, dataset, location)`."""
    active_cfg = cfg or config
    bq_client = client or create_bigquery_client(active_cfg)
    project_id, dataset_id, location = _resolve_bq_settings(
        active_cfg,
        adc_project_id=getattr(bq_client, "project", None),
    )
    return active_cfg, bq_client, project_id, dataset_id, location


# ----------------------------------------------------------------------------
# Schema Inspection & DDL Provisioning
# ----------------------------------------------------------------------------
def inspect_bigquery_schema(
    *,
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> dict[str, Any]:
    """Check whether the BigQuery dataset, all 11 tables, and `is_deprecated` exist."""
    _, bq_client, project_id, dataset_id, location = _prepare_bq_context(client, cfg)
    dataset_fqn = f"{project_id}.{dataset_id}"

    try:
        bq_client.get_dataset(dataset_fqn)
    except NotFound:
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
        try:
            table_obj = bq_client.get_table(f"{dataset_fqn}.{table_name}")
            existing_tables.append(table_name)
            if table_name == "evaluations":
                col_names = {f.name for f in (getattr(table_obj, "schema", None) or [])}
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


def render_create_tables_sql(
    cfg: Config | None = None,
    *,
    sql_path: Path = DDL_SQL_PATH,
    adc_project_id: str | None = None,
) -> str:
    """Render `sql/bigquery_create_tables.sql` with validated project, dataset, and location."""
    project_id, dataset_id, location = _resolve_bq_settings(
        cfg or config,
        adc_project_id=adc_project_id,
    )
    return (
        sql_path.read_text(encoding="utf-8")
        .replace("{{PROJECT_ID}}", project_id)
        .replace("{{DATASET_ID}}", dataset_id)
        .replace("{{LOCATION}}", location)
        .replace(
            f"`{_DEFAULT_DDL_PROJECT_ID}.{_DEFAULT_DDL_DATASET_ID}",
            f"`{project_id}.{dataset_id}",
        )
        .replace(
            f"location = '{_DEFAULT_DDL_LOCATION}'",
            f"location = '{location}'",
        )
    )


def _split_sql_statements(sql: str) -> list[str]:
    """Split SQL statements on ';' while respecting single-quoted string literals."""
    statements: list[str] = []
    current: list[str] = []
    in_quote = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        if ch == "'":
            if in_quote and i + 1 < len(sql) and sql[i + 1] == "'":
                current.append("''")
                i += 2
                continue
            in_quote = not in_quote
            current.append(ch)
        elif ch == ";" and not in_quote:
            if stmt := "".join(current).strip():
                statements.append(stmt)
            current = []
        else:
            current.append(ch)
        i += 1
    if trailing := "".join(current).strip():
        statements.append(trailing)
    return statements


def ensure_bigquery_tables(
    *,
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> list[str]:
    """Execute the BigQuery DDL script to create the dataset and all 11 normalized tables."""
    active_cfg, bq_client, project_id, dataset_id, location = _prepare_bq_context(client, cfg)
    rendered_sql = render_create_tables_sql(active_cfg, adc_project_id=project_id)

    for statement in _split_sql_statements(rendered_sql):
        non_comment = [
            line for line in statement.splitlines() if line.strip() and not line.strip().startswith("--")
        ]
        if non_comment:
            job = bq_client.query("\n".join(non_comment), location=location)
            job.result(timeout=active_cfg.bq_query_timeout)

    return [f"{project_id}.{dataset_id}.{table}" for table in TABLE_ORDER]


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
    """Coerce a section or BigQuery Row into a dict, tolerating strings or single-item lists."""
    mapped = _to_mapping(value)
    if mapped:
        return mapped
    if isinstance(value, list) and len(value) == 1 and (first := _to_mapping(value[0])):
        return first
    text = _to_nullable_str(value)
    return {fallback_key: text} if text is not None else {}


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
    """Coerce any LLM payload or BigQuery joined row into the exact 4-key evaluation contract.

    Why:
        Using one shared normalizer for both BigQuery writes and BigQuery reads guarantees
        consistent handling of LLM shape variations (single dicts/strings instead of lists,
        key synonyms, numeric scalars, `"null"` literals, or empty sections).
    """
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
            "recommendation": _to_nullable_str(
                _first_value(res, "recommendation", "action", "intervention", "description")
            ),
            "objective": _to_nullable_str(_first_value(res, "objective", "goal", "expected_outcome")),
            "rationale": _to_nullable_str(_first_value(res, "rationale", "reason", "justification")),
            "priority": _to_nullable_str(_first_value(res, "priority", "urgency")),
        }
        if any(res_item.values()):
            resolution.append(res_item)

    # 4. reason + alternative_explanations[]
    raw_reason = _coerce_dict(_first_value(root, "reason", "reasons", "reasoning"), fallback_key="assessment_basis")
    alternative_explanations = [
        alt
        for raw_alt in _coerce_list(
            _first_value(raw_reason, "alternative_explanations", "alternative_explanation", "alternatives")
        )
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


# ----------------------------------------------------------------------------
# Write Path (Normalize & Insert across all 11 tables)
# ----------------------------------------------------------------------------
def normalize_evaluation_records(
    *,
    user_id: str,
    game_id: str,
    evaluation_payload: dict[str, Any],
    evaluation_id: str | None = None,
    created_at: datetime | None = None,
    is_deprecated: bool = False,
) -> NormalizedEvaluationRecords:
    """Decompose an LLM evaluation payload into normalized rows across all 11 BigQuery tables."""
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

    doc = _canonicalize_evaluation_document(evaluation_payload)
    eval_sec = doc["evaluation"]
    lp = eval_sec["learning_progress"]
    reason_sec = doc["reason"]

    tables: dict[str, list[dict[str, Any]]] = {name: [] for name in TABLE_ORDER}

    # 1. Root: evaluations
    tables["evaluations"].append(
        {
            **common,
            "is_deprecated": bool(is_deprecated),
            "overall_assessment": eval_sec["overall_assessment"],
            "age_consideration": eval_sec["age_consideration"],
            "learning_progress_status": lp["status"],
            "learning_progress_observation": lp["observation"],
        }
    )

    # 2 & 3. user_challenges + nested challenge_evidence
    for ch in doc["user_challenge"]:
        challenge_id = str(uuid.uuid4())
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
                    "evidence_id": str(uuid.uuid4()),
                    "challenge_id": challenge_id,
                    **common,
                    **ev,
                }
            )

    # 4. evaluation_strengths
    for st in eval_sec["strengths"]:
        tables["evaluation_strengths"].append({"strength_id": str(uuid.uuid4()), **common, **st})

    # 5 & 6. evaluation_areas_for_improvement + nested improvement_supporting_metrics
    for area in eval_sec["areas_for_improvement"]:
        area_id = str(uuid.uuid4())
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
                    "supporting_metric_id": str(uuid.uuid4()),
                    "area_improvement_id": area_id,
                    **common,
                    "metric_name": metric_name,
                }
            )

    # 7. evaluation_metric_analyses
    for ma in eval_sec["metric_analysis"]:
        tables["evaluation_metric_analyses"].append({"metric_analysis_id": str(uuid.uuid4()), **common, **ma})

    # 8. evaluation_limitations
    for lim in eval_sec["limitations"]:
        tables["evaluation_limitations"].append({"limitation_id": str(uuid.uuid4()), **common, "limitation": lim})

    # 9. evaluation_resolutions
    for res in doc["resolution"]:
        tables["evaluation_resolutions"].append({"resolution_id": str(uuid.uuid4()), **common, **res})

    # 10 & 11. evaluation_reasons + nested reason_alternative_explanations
    has_reason = any(
        (
            reason_sec["assessment_basis"],
            reason_sec["inference_explanation"],
            reason_sec["alternative_explanations"],
            reason_sec["age_and_developmental_consideration"],
            reason_sec["scientific_basis"],
            reason_sec["confidence_limitation"],
        )
    )
    if has_reason:
        reason_id = str(uuid.uuid4())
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
                    "alternative_explanation_id": str(uuid.uuid4()),
                    "reason_id": reason_id,
                    **common,
                    "explanation": alt,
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
        Inserts parents before children (`TABLE_ORDER`) and supplies each row's PK UUID
        as BigQuery `row_ids` for best-effort deduplication on retries.
    """
    _, bq_client, project_id, dataset_id, _ = _prepare_bq_context(client, cfg)
    normalized = normalize_evaluation_records(
        user_id=user_id,
        game_id=game_id,
        evaluation_payload=evaluation_payload,
        evaluation_id=evaluation_id,
        created_at=created_at,
        is_deprecated=is_deprecated,
    )

    inserted_counts: dict[str, int] = {}
    failed_tables: list[str] = []

    for table_name in TABLE_ORDER:
        rows = normalized.tables.get(table_name, [])
        if not rows:
            inserted_counts[table_name] = 0
            continue

        pk_col = TABLE_PRIMARY_KEYS[table_name]
        errors = bq_client.insert_rows_json(
            f"{project_id}.{dataset_id}.{table_name}",
            rows,
            row_ids=[str(row[pk_col]) for row in rows],
        )
        if errors:
            failed_tables.append(table_name)
            logger.error("BigQuery insert errors on table '%s': %s", table_name, errors)
        else:
            inserted_counts[table_name] = len(rows)

    if failed_tables:
        raise BigQueryInsertError(f"BigQuery insertion failed for tables: {sorted(failed_tables)}")

    return BigQueryInsertResult(
        evaluation_id=normalized.evaluation_id,
        user_id=normalized.user_id,
        game_id=normalized.game_id,
        created_at=normalized.created_at,
        dataset_fqn=f"{project_id}.{dataset_id}",
        inserted_counts=inserted_counts,
    )


# ----------------------------------------------------------------------------
# Deprecation Path (Parameterized DML UPDATE)
# ----------------------------------------------------------------------------
def _execute_deprecation_update(
    *,
    where_clauses: list[str],
    params: list[bigquery.ScalarQueryParameter],
    client: bigquery.Client | None,
    cfg: Config | None,
) -> int:
    """Run a parameterized `UPDATE evaluations SET is_deprecated = TRUE` statement."""
    _, bq_client, project_id, dataset_id, location = _prepare_bq_context(client, cfg)
    sql = (
        f"UPDATE `{project_id}.{dataset_id}.evaluations` "
        "SET is_deprecated = TRUE "
        f"WHERE {' AND '.join(where_clauses)}"
    )
    try:
        job = bq_client.query(
            sql,
            job_config=bigquery.QueryJobConfig(query_parameters=params),
            location=location,
        )
        job.result()
        return int(getattr(job, "num_dml_affected_rows", 0) or 0)
    except Exception as exc:
        logger.exception("Failed updating is_deprecated flag in BigQuery.")
        raise BigQueryQueryError("Failed updating evaluation deprecation status.") from exc


def deprecate_user_evaluations(
    *,
    user_id: str,
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> int:
    """Update all active (`is_deprecated = FALSE`) evaluations for `user_id` to `TRUE`."""
    if not user_id or not user_id.strip():
        raise ValueError("user_id is required to deprecate evaluations.")
    return _execute_deprecation_update(
        where_clauses=["user_id = @user_id", "is_deprecated = FALSE"],
        params=[bigquery.ScalarQueryParameter("user_id", "STRING", user_id.strip())],
        client=client,
        cfg=cfg,
    )


def deprecate_evaluation(
    *,
    evaluation_id: str,
    user_id: str | None = None,
    game_id: str | None = None,
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> int:
    """Mark a single evaluation record as deprecated (`is_deprecated = TRUE`)."""
    clauses = ["evaluation_id = @evaluation_id"]
    params = [bigquery.ScalarQueryParameter("evaluation_id", "STRING", evaluation_id)]
    if user_id is not None:
        clauses.append("user_id = @user_id")
        params.append(bigquery.ScalarQueryParameter("user_id", "STRING", user_id))
    if game_id is not None:
        clauses.append("game_id = @game_id")
        params.append(bigquery.ScalarQueryParameter("game_id", "STRING", game_id))
    return _execute_deprecation_update(where_clauses=clauses, params=params, client=client, cfg=cfg)


# ----------------------------------------------------------------------------
# Joined Parameterized Read Path (Active evaluations only: is_deprecated = FALSE)
# ----------------------------------------------------------------------------
def build_read_evaluations_sql(
    *,
    filter_by_game: bool = False,
    cfg: Config | None = None,
    adc_project_id: str | None = None,
) -> str:
    """Build a parameterized BigQuery SQL query joining all 11 normalized tables via CTEs + LEFT JOIN.

    Why:
        Pre-aggregating each child table in its own CTE avoids Cartesian multiplication across
        sibling lists, `IF(child_pk IS NOT NULL, STRUCT(...), NULL) IGNORE NULLS` guarantees
        empty arrays instead of all-null structs, and `e.is_deprecated = FALSE` ensures only
        active evaluations are returned.
    """
    project_id, dataset_id, _ = _resolve_bq_settings(cfg or config, adc_project_id=adc_project_id)

    def fq(table: str) -> str:
        return f"`{project_id}.{dataset_id}.{table}`"

    game_clause = " AND e.game_id = @game_id" if filter_by_game else ""

    return f"""
WITH target_evals AS (
  SELECT
    e.evaluation_id, e.user_id, e.game_id, e.created_at, e.is_deprecated,
    e.overall_assessment, e.age_consideration,
    e.learning_progress_status, e.learning_progress_observation
  FROM {fq('evaluations')} AS e
  WHERE e.user_id = @user_id{game_clause}
    AND e.is_deprecated = FALSE
  ORDER BY e.created_at DESC
  LIMIT @limit OFFSET @offset
),
challenge_with_evidence AS (
  SELECT
    uc.evaluation_id, uc.challenge_id, uc.challenge, uc.category, uc.associated_condition, uc.confidence,
    ARRAY_AGG(
      IF(ce.evidence_id IS NOT NULL, STRUCT(ce.metric, ce.observed_result, ce.interpretation), NULL)
      IGNORE NULLS
    ) AS evidence
  FROM {fq('user_challenges')} AS uc
  INNER JOIN target_evals AS te ON te.evaluation_id = uc.evaluation_id AND te.user_id = uc.user_id
  LEFT JOIN {fq('challenge_evidence')} AS ce
    ON ce.challenge_id = uc.challenge_id AND ce.evaluation_id = uc.evaluation_id AND ce.user_id = uc.user_id
  GROUP BY uc.evaluation_id, uc.challenge_id, uc.challenge, uc.category, uc.associated_condition, uc.confidence
),
challenges_agg AS (
  SELECT
    evaluation_id,
    ARRAY_AGG(STRUCT(challenge, category, associated_condition, IFNULL(evidence, []) AS evidence, confidence)) AS user_challenge
  FROM challenge_with_evidence
  GROUP BY evaluation_id
),
strengths_agg AS (
  SELECT s.evaluation_id, ARRAY_AGG(STRUCT(s.area, s.observation)) AS strengths
  FROM {fq('evaluation_strengths')} AS s
  INNER JOIN target_evals AS te ON te.evaluation_id = s.evaluation_id AND te.user_id = s.user_id
  GROUP BY s.evaluation_id
),
areas_with_metrics AS (
  SELECT
    a.evaluation_id, a.area_improvement_id, a.area, a.observation,
    ARRAY_AGG(sm.metric_name IGNORE NULLS) AS supporting_metrics
  FROM {fq('evaluation_areas_for_improvement')} AS a
  INNER JOIN target_evals AS te ON te.evaluation_id = a.evaluation_id AND te.user_id = a.user_id
  LEFT JOIN {fq('improvement_supporting_metrics')} AS sm
    ON sm.area_improvement_id = a.area_improvement_id AND sm.evaluation_id = a.evaluation_id AND sm.user_id = a.user_id
  GROUP BY a.evaluation_id, a.area_improvement_id, a.area, a.observation
),
areas_agg AS (
  SELECT
    evaluation_id,
    ARRAY_AGG(STRUCT(area, observation, IFNULL(supporting_metrics, []) AS supporting_metrics)) AS areas_for_improvement
  FROM areas_with_metrics
  GROUP BY evaluation_id
),
metric_analyses_agg AS (
  SELECT
    m.evaluation_id,
    ARRAY_AGG(STRUCT(m.metric, m.observed_value, m.evaluation_bracket, m.interpretation)) AS metric_analysis
  FROM {fq('evaluation_metric_analyses')} AS m
  INNER JOIN target_evals AS te ON te.evaluation_id = m.evaluation_id AND te.user_id = m.user_id
  GROUP BY m.evaluation_id
),
limitations_agg AS (
  SELECT l.evaluation_id, ARRAY_AGG(l.limitation IGNORE NULLS) AS limitations
  FROM {fq('evaluation_limitations')} AS l
  INNER JOIN target_evals AS te ON te.evaluation_id = l.evaluation_id AND te.user_id = l.user_id
  GROUP BY l.evaluation_id
),
resolutions_agg AS (
  SELECT
    res.evaluation_id,
    ARRAY_AGG(STRUCT(res.target_area, res.recommendation, res.objective, res.rationale, res.priority)) AS resolution
  FROM {fq('evaluation_resolutions')} AS res
  INNER JOIN target_evals AS te ON te.evaluation_id = res.evaluation_id AND te.user_id = res.user_id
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
  INNER JOIN target_evals AS te ON te.evaluation_id = r.evaluation_id AND te.user_id = r.user_id
  LEFT JOIN {fq('reason_alternative_explanations')} AS rae
    ON rae.reason_id = r.reason_id AND rae.evaluation_id = r.evaluation_id AND rae.user_id = r.user_id
  GROUP BY r.evaluation_id
)
SELECT
  IFNULL(c.user_challenge, []) AS user_challenge,
  STRUCT(
    te.overall_assessment,
    te.age_consideration,
    IFNULL(s.strengths, []) AS strengths,
    IFNULL(a.areas_for_improvement, []) AS areas_for_improvement,
    IFNULL(m.metric_analysis, []) AS metric_analysis,
    STRUCT(te.learning_progress_status AS status, te.learning_progress_observation AS observation) AS learning_progress,
    IFNULL(l.limitations, []) AS limitations
  ) AS evaluation,
  IFNULL(res.resolution, []) AS resolution,
  STRUCT(
    r.assessment_basis,
    r.inference_explanation,
    IFNULL(r.alternative_explanations, []) AS alternative_explanations,
    r.age_and_developmental_consideration,
    r.scientific_basis,
    r.confidence_limitation
  ) AS reason
FROM target_evals AS te
LEFT JOIN challenges_agg AS c ON c.evaluation_id = te.evaluation_id
LEFT JOIN strengths_agg AS s ON s.evaluation_id = te.evaluation_id
LEFT JOIN areas_agg AS a ON a.evaluation_id = te.evaluation_id
LEFT JOIN metric_analyses_agg AS m ON m.evaluation_id = te.evaluation_id
LEFT JOIN limitations_agg AS l ON l.evaluation_id = te.evaluation_id
LEFT JOIN resolutions_agg AS res ON res.evaluation_id = te.evaluation_id
LEFT JOIN reasons_with_alts AS r ON r.evaluation_id = te.evaluation_id
ORDER BY te.created_at DESC
""".strip()


def read_evaluations_by_user(
    *,
    user_id: str,
    game_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
    client: bigquery.Client | None = None,
    cfg: Config | None = None,
) -> list[dict[str, Any]]:
    """Read active (`is_deprecated = FALSE`) evaluations for `user_id` (optionally filtered by `game_id`)."""
    active_cfg, bq_client, project_id, _, location = _prepare_bq_context(client, cfg)
    sql = build_read_evaluations_sql(
        filter_by_game=game_id is not None,
        cfg=active_cfg,
        adc_project_id=project_id,
    )
    params: list[Any] = [
        bigquery.ScalarQueryParameter("user_id", "STRING", user_id),
        bigquery.ScalarQueryParameter("limit", "INT64", limit),
        bigquery.ScalarQueryParameter("offset", "INT64", offset),
    ]
    if game_id is not None:
        params.append(bigquery.ScalarQueryParameter("game_id", "STRING", game_id))

    try:
        job = bq_client.query(
            sql,
            job_config=bigquery.QueryJobConfig(query_parameters=params),
            location=location,
        )
        return [_canonicalize_evaluation_document(row) for row in job.result()]
    except Exception as exc:
        logger.exception("Failed querying joined evaluation records from BigQuery.")
        raise BigQueryQueryError("Failed reading evaluations from BigQuery.") from exc
