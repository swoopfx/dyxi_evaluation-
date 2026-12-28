"""FastAPI entry point and HTTP API for dyxi_ingest.

What:
    Exposes the secured REST endpoints for the child gameplay evaluation lifecycle:
      * `GET /` & `GET /health`: Service metadata and liveness probe
      * `POST /evaluate`: Reads game docs recursively from GCS (`game_name`), renders
        the static system prompt + variable user prompt, calls LiteLLM (Gemini primary
        with GPT/DeepSeek least-busy fallbacks), and inserts normalized rows into BigQuery
      * `GET /read/{user_id}`: Reads all active (`is_deprecated = FALSE`) evaluations
        for a user across all games via BigQuery SQL JOINs
      * `GET /read/{user_id}/{game_id}`: Reads active evaluations filtered by both
        `user_id` and `game_id`
      * `PATCH /deprecate/{user_id}`: Marks all active evaluations for `user_id` as
        `is_deprecated = TRUE`

Why:
    Provides an async, defense-in-depth HTTP facade that keeps blocking GCS/BigQuery
    SDK calls off the event loop (`asyncio.to_thread`), enforces strict input/auth/rate
    controls, and never leaks internal bucket names, credentials, or stack traces.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.docs import (
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, field_validator

from dyxi_ingest.bigquery_store import (
    BigQueryConfigurationError,
    BigQueryStoreError,
    deprecate_user_evaluations,
    insert_evaluation_records,
    read_evaluations_by_user,
)
from dyxi_ingest.gcs_reader import (
    GCSConfigurationError,
    GCSReaderError,
    InvalidFolderNameError,
    read_gcs_folder_recursive,
)
from dyxi_ingest.llm import acall_llm
from dyxi_ingest.prompts import (
    SYSTEM_PROMPT,
    USER_PROMPT_TEMPLATE,
    format_evaluation_variables,
)
from web.config import settings
from web.routers import health_router
from web.security import (
    get_client_ip,
    parse_and_validate_llm_json,
    rate_limiter,
    validate_payload_constraints,
    verify_api_key,
    wrap_untrusted_payload,
)

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
_DOCS_PATH_PREFIXES = ("/docs", "/redoc", "/openapi.json", "/static")

# Strict allowlist regexes block path traversal (`..`, `/`, `\`), control characters,
# and unexpected symbols in `user_id`, `game_name`, and `game_id` before hitting GCS or BigQuery.
_SAFE_USER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_SAFE_GAME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

# Reserved top-level keys inside `game_payload` that map directly to named prompt sections.
_KNOWN_PAYLOAD_SECTIONS = frozenset(
    {
        "child_info",
        "child_gameplay_metric",
        "previous_evaluation",
        "external_evaluation_parameters",
    }
)


def _validate_safe_user_id(value: str) -> str:
    """Validate path-parameter `user_id` values and reject unsafe characters with HTTP 400."""
    cleaned = value.strip()
    if not _SAFE_USER_ID_RE.fullmatch(cleaned) or ".." in cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="user_id contains invalid characters.",
        )
    return cleaned


def _validate_safe_game_id(value: str) -> str:
    """Validate path-parameter `game_id` values and reject unsafe characters with HTTP 400."""
    cleaned = value.strip()
    if not _SAFE_GAME_NAME_RE.fullmatch(cleaned) or ".." in cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="game_id contains invalid characters.",
        )
    return cleaned


class EvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(..., min_length=1, max_length=128)
    game_name: str = Field(..., min_length=1, max_length=128)
    game_id: str | None = Field(default=None, min_length=1, max_length=128)
    game_payload: dict[str, Any] = Field(...)

    @field_validator("user_id")
    @classmethod
    def _validate_user_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SAFE_USER_ID_RE.fullmatch(cleaned) or ".." in cleaned:
            raise ValueError("user_id contains invalid characters.")
        return cleaned

    @field_validator("game_name")
    @classmethod
    def _validate_game_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not _SAFE_GAME_NAME_RE.fullmatch(cleaned) or ".." in cleaned:
            raise ValueError(
                "game_name must be a single safe folder name (alphanumeric, '.', '_', '-')."
            )
        return cleaned

    @field_validator("game_id")
    @classmethod
    def _validate_game_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not _SAFE_GAME_NAME_RE.fullmatch(cleaned) or ".." in cleaned:
            raise ValueError("game_id contains invalid characters.")
        return cleaned


class EvaluationResponse(BaseModel):
    evaluation_id: str | None = None
    created_at: str | None = None
    user_id: str
    game_id: str
    game_name: str
    files_processed: list[str]
    context_truncated: bool
    stored_in_bigquery: bool
    bq_inserted_counts: dict[str, int] | None = None
    evaluation_result: dict[str, Any]


class EvidenceItem(BaseModel):
    metric: str | None = None
    observed_result: str | None = None
    interpretation: str | None = None


class UserChallengeItem(BaseModel):
    challenge: str | None = None
    category: str | None = None
    associated_condition: str | None = None
    evidence: list[EvidenceItem] = Field(default_factory=list)
    confidence: str | None = None


class StrengthItem(BaseModel):
    area: str | None = None
    observation: str | None = None


class AreaForImprovementItem(BaseModel):
    area: str | None = None
    observation: str | None = None
    supporting_metrics: list[str] = Field(default_factory=list)


class MetricAnalysisItem(BaseModel):
    metric: str | None = None
    observed_value: str | None = None
    evaluation_bracket: str | None = None
    interpretation: str | None = None


class LearningProgressItem(BaseModel):
    status: str | None = None
    observation: str | None = None


class EvaluationSection(BaseModel):
    overall_assessment: str | None = None
    age_consideration: str | None = None
    strengths: list[StrengthItem] = Field(default_factory=list)
    areas_for_improvement: list[AreaForImprovementItem] = Field(default_factory=list)
    metric_analysis: list[MetricAnalysisItem] = Field(default_factory=list)
    learning_progress: LearningProgressItem = Field(default_factory=LearningProgressItem)
    limitations: list[str] = Field(default_factory=list)


class ResolutionItem(BaseModel):
    target_area: str | None = None
    recommendation: str | None = None
    objective: str | None = None
    rationale: str | None = None
    priority: str | None = None


class ReasonSection(BaseModel):
    assessment_basis: str | None = None
    inference_explanation: str | None = None
    alternative_explanations: list[str] = Field(default_factory=list)
    age_and_developmental_consideration: str | None = None
    scientific_basis: str | None = None
    confidence_limitation: str | None = None


class EvaluationDocument(BaseModel):
    """Typed evaluation record conforming strictly to the 4-key assessment JSON contract."""

    user_challenge: list[UserChallengeItem] = Field(default_factory=list)
    evaluation: EvaluationSection = Field(default_factory=EvaluationSection)
    resolution: list[ResolutionItem] = Field(default_factory=list)
    reason: ReasonSection = Field(default_factory=ReasonSection)


class EvaluationsReadResponse(BaseModel):
    user_id: str
    game_id: str | None = None
    count: int
    limit: int
    offset: int
    evaluations: list[EvaluationDocument]


class DeprecateEvaluationsResponse(BaseModel):
    user_id: str
    deprecated_count: int


def _extract_prompt_sections(
    user_id: str,
    game_payload: dict[str, Any],
    game_info_context: str,
    game_metric_context: str,
) -> dict[str, str]:
    """Map `user_id`, `game_payload`, and GCS context into sanitized `USER_PROMPT_TEMPLATE` variables.

    Why:
        Supports both structured `game_payload` objects (containing explicit keys like
        `child_info` and `child_gameplay_metric`) and flat gameplay telemetry dicts,
        while wrapping every untrusted client section in `<untrusted_gameplay_payload>`
        fences to mitigate prompt injection.
    """
    raw_child_info = game_payload.get("child_info")
    if isinstance(raw_child_info, dict):
        child_info_obj: Any = {"user_id": user_id, **raw_child_info}
    elif raw_child_info is not None:
        child_info_obj = {"user_id": user_id, "notes": raw_child_info}
    else:
        child_info_obj = {"user_id": user_id}

    if "child_gameplay_metric" in game_payload:
        gameplay_metric_obj = game_payload["child_gameplay_metric"]
    else:
        remaining = {k: v for k, v in game_payload.items() if k not in _KNOWN_PAYLOAD_SECTIONS}
        gameplay_metric_obj = remaining if remaining else game_payload

    previous_eval_obj = game_payload.get("previous_evaluation")
    external_params_obj = game_payload.get("external_evaluation_parameters")

    return format_evaluation_variables(
        child_info=wrap_untrusted_payload(child_info_obj),
        game_info=game_info_context,
        game_metric_evaluation=game_metric_context,
        child_gameplay_metric=wrap_untrusted_payload(gameplay_metric_obj),
        previous_evaluation=(
            wrap_untrusted_payload(previous_eval_obj) if previous_eval_obj is not None else None
        ),
        external_evaluation_parameters=(
            wrap_untrusted_payload(external_params_obj) if external_params_obj is not None else None
        ),
    )


async def _fetch_evaluations(
    *,
    request: Request,
    user_id: str,
    game_id: str | None,
    limit: int,
    offset: int,
) -> EvaluationsReadResponse:
    """Shared handler for `GET /read/{user_id}` and `GET /read/{user_id}/{game_id}`.

    Why:
        Centralizing validation, rate limiting, thread-pool execution (`asyncio.to_thread`),
        and sanitized error translation ensures both read endpoints enforce identical
        security guarantees.
    """
    safe_user_id = _validate_safe_user_id(user_id)
    safe_game_id = _validate_safe_game_id(game_id) if game_id is not None else None

    client_ip = get_client_ip(request)
    rate_limiter.check(
        f"read:{client_ip}:{safe_user_id}",
        max_requests=settings.rate_limit_requests,
        window_seconds=settings.rate_limit_window_seconds,
    )

    try:
        records = await asyncio.to_thread(
            read_evaluations_by_user,
            user_id=safe_user_id,
            game_id=safe_game_id,
            limit=limit,
            offset=offset,
            cfg=settings,
        )
    except BigQueryConfigurationError:
        logger.error("BigQuery configuration error while reading evaluations.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Analytics storage service is not properly configured.",
        ) from None
    except BigQueryStoreError:
        logger.error("BigQuery query failure while reading evaluations.")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to retrieve evaluation records.",
        ) from None
    except Exception:
        logger.exception("Unexpected BigQuery error while reading evaluations.")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to retrieve evaluation records.",
        ) from None

    return EvaluationsReadResponse(
        user_id=safe_user_id,
        game_id=safe_game_id,
        count=len(records),
        limit=limit,
        offset=offset,
        evaluations=records,
    )


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    yield


def create_app() -> FastAPI:
    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        debug=settings.debug,
        lifespan=lifespan,
        # Disable default CDN-backed /docs so we can serve self-hosted Swagger UI v5 assets
        # locally (fast, works offline, and unaffected by CDN blocks/tracking protection).
        docs_url=None,
    )

    if STATIC_DIR.is_dir():
        application.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=settings.cors_origins != ["*"],
        allow_methods=["GET", "POST", "PATCH"],
        allow_headers=["Content-Type", "X-API-Key"],
    )

    @application.middleware("http")
    async def security_middleware(request: Request, call_next: Any) -> Response:
        """Enforce early request-size limits and attach defensive HTTP security headers.

        Why:
            - Rejecting oversized `Content-Length` headers before body parsing prevents
              memory exhaustion from huge HTTP requests.
            - `X-Frame-Options: DENY` protects API endpoints from clickjacking while
              being omitted on `/docs`, `/redoc`, `/openapi.json`, and `/static` so
              embedded IDE Simple Browsers/iframes do not render `/docs` as a blank page.
            - `Cache-Control: no-store` on evaluation/read/deprecate routes prevents
              sensitive child assessment data from being cached by proxies or browsers.
        """
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > settings.max_payload_bytes + 4096:
                    return Response(
                        content='{"detail":"Request payload too large."}',
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        media_type="application/json",
                    )
            except ValueError:
                return Response(
                    content='{"detail":"Invalid Content-Length header."}',
                    status_code=status.HTTP_400_BAD_REQUEST,
                    media_type="application/json",
                )

        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        if not request.url.path.startswith(_DOCS_PATH_PREFIXES):
            response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith(("/evaluate", "/read", "/deprecate")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @application.get("/docs", include_in_schema=False)
    async def custom_swagger_ui_html() -> HTMLResponse:
        """Serve Swagger UI backed by local v5 static assets instead of an external CDN."""
        return get_swagger_ui_html(
            openapi_url=application.openapi_url or "/openapi.json",
            title=f"{application.title} - Swagger UI",
            oauth2_redirect_url=application.swagger_ui_oauth2_redirect_url,
            swagger_js_url="/static/swagger-ui/swagger-ui-bundle.js",
            swagger_css_url="/static/swagger-ui/swagger-ui.css",
            swagger_favicon_url="",
        )

    @application.get(
        application.swagger_ui_oauth2_redirect_url or "/docs/oauth2-redirect",
        include_in_schema=False,
    )
    async def swagger_ui_redirect() -> HTMLResponse:
        return get_swagger_ui_oauth2_redirect_html()

    application.include_router(health_router)

    @application.get("/", tags=["root"], summary="Service info")
    async def root() -> dict[str, str]:
        return {
            "service": settings.app_name,
            "version": settings.app_version,
            "docs": "/docs",
            "health": "/health",
        }

    @application.post(
        "/evaluate",
        response_model=EvaluationResponse,
        tags=["evaluation"],
        summary="Evaluate child gameplay using GCS documentation, LiteLLM, and BigQuery",
        dependencies=[Depends(verify_api_key)],
    )
    async def evaluate_gameplay(
        payload: EvaluationRequest,
        request: Request,
    ) -> EvaluationResponse:
        client_ip = get_client_ip(request)
        rate_limiter.check(
            f"{client_ip}:{payload.user_id}",
            max_requests=settings.rate_limit_requests,
            window_seconds=settings.rate_limit_window_seconds,
        )

        validate_payload_constraints(
            payload.game_payload,
            max_bytes=settings.max_payload_bytes,
            max_depth=settings.max_payload_depth,
        )

        try:
            gcs_context = await asyncio.to_thread(
                read_gcs_folder_recursive,
                payload.game_name,
                allow_nested_folder_name=False,
                cfg=settings,
            )
        except InvalidFolderNameError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from exc
        except GCSConfigurationError:
            logger.error("GCS configuration error while handling evaluation request.")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Document storage service is not properly configured.",
            ) from None
        except GCSReaderError:
            logger.error("GCS reader failure for game '%s'.", payload.game_name)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to retrieve game documentation from storage.",
            ) from None
        except Exception:
            logger.exception("Unexpected storage error for game '%s'.", payload.game_name)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to retrieve game documentation from storage.",
            ) from None

        if not gcs_context.documents:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="No readable documentation found for the requested game.",
            )

        game_info_context, game_metric_context = gcs_context.split_game_and_metric_context()
        variables = _extract_prompt_sections(
            user_id=payload.user_id,
            game_payload=payload.game_payload,
            game_info_context=game_info_context,
            game_metric_context=game_metric_context,
        )

        try:
            raw_llm_output = await acall_llm(
                SYSTEM_PROMPT,
                USER_PROMPT_TEMPLATE,
                variables,
            )
        except Exception:
            logger.exception("LLM evaluation call failed for game '%s'.", payload.game_name)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Evaluation model service is currently unavailable.",
            ) from None

        try:
            validated_result = parse_and_validate_llm_json(raw_llm_output)
        except ValueError:
            logger.warning("LLM returned malformed evaluation JSON for game '%s'.", payload.game_name)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Evaluation model returned an invalid response format.",
            ) from None

        resolved_game_id = payload.game_id or payload.game_name
        evaluation_id: str | None = None
        created_at: str | None = None
        stored_in_bigquery = False
        bq_inserted_counts: dict[str, int] | None = None

        if settings.bq_enabled and settings.bq_dataset_id:
            try:
                bq_result = await asyncio.to_thread(
                    insert_evaluation_records,
                    user_id=payload.user_id,
                    game_id=resolved_game_id,
                    evaluation_payload=validated_result,
                    cfg=settings,
                )
                evaluation_id = bq_result.evaluation_id
                created_at = bq_result.created_at
                stored_in_bigquery = True
                bq_inserted_counts = bq_result.inserted_counts
            except BigQueryConfigurationError:
                logger.error("BigQuery configuration error while persisting evaluation.")
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Analytics storage service is not properly configured.",
                ) from None
            except BigQueryStoreError:
                logger.error("BigQuery insertion failed for game '%s'.", payload.game_name)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Failed to persist evaluation records.",
                ) from None
            except Exception:
                logger.exception("Unexpected BigQuery error for game '%s'.", payload.game_name)
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail="Failed to persist evaluation records.",
                ) from None

        return EvaluationResponse(
            evaluation_id=evaluation_id,
            created_at=created_at,
            user_id=payload.user_id,
            game_id=resolved_game_id,
            game_name=payload.game_name,
            files_processed=[doc.relative_path for doc in gcs_context.documents],
            context_truncated=gcs_context.truncated,
            stored_in_bigquery=stored_in_bigquery,
            bq_inserted_counts=bq_inserted_counts,
            evaluation_result=validated_result,
        )

    @application.get(
        "/read/{user_id}",
        response_model=EvaluationsReadResponse,
        tags=["evaluation"],
        summary="Read all active (is_deprecated=false) evaluations for a user_id",
        dependencies=[Depends(verify_api_key)],
    )
    async def read_user_evaluations(
        user_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> EvaluationsReadResponse:
        return await _fetch_evaluations(
            request=request,
            user_id=user_id,
            game_id=None,
            limit=limit,
            offset=offset,
        )

    @application.get(
        "/read/{user_id}/{game_id}",
        response_model=EvaluationsReadResponse,
        tags=["evaluation"],
        summary="Read all active (is_deprecated=false) evaluations for a user_id and game_id",
        dependencies=[Depends(verify_api_key)],
    )
    async def read_user_game_evaluations(
        user_id: str,
        game_id: str,
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0),
    ) -> EvaluationsReadResponse:
        return await _fetch_evaluations(
            request=request,
            user_id=user_id,
            game_id=game_id,
            limit=limit,
            offset=offset,
        )

    @application.patch(
        "/deprecate/{user_id}",
        response_model=DeprecateEvaluationsResponse,
        tags=["evaluation"],
        summary="Mark all active (is_deprecated=false) evaluations for a user_id as deprecated",
        dependencies=[Depends(verify_api_key)],
    )
    async def deprecate_evaluations_for_user(
        user_id: str,
        request: Request,
    ) -> DeprecateEvaluationsResponse:
        safe_user_id = _validate_safe_user_id(user_id)

        client_ip = get_client_ip(request)
        rate_limiter.check(
            f"deprecate:{client_ip}:{safe_user_id}",
            max_requests=settings.rate_limit_requests,
            window_seconds=settings.rate_limit_window_seconds,
        )

        try:
            updated_count = await asyncio.to_thread(
                deprecate_user_evaluations,
                user_id=safe_user_id,
                cfg=settings,
            )
        except BigQueryConfigurationError:
            logger.error("BigQuery configuration error while deprecating user evaluations.")
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Analytics storage service is not properly configured.",
            ) from None
        except BigQueryStoreError:
            logger.error("BigQuery update failure while deprecating evaluations for user.")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to update evaluation deprecation status.",
            ) from None
        except Exception:
            logger.exception("Unexpected BigQuery error while deprecating user evaluations.")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Failed to update evaluation deprecation status.",
            ) from None

        return DeprecateEvaluationsResponse(
            user_id=safe_user_id,
            deprecated_count=updated_count,
        )

    return application


app = create_app()


def run() -> None:
    uvicorn.run(
        "web.main:app",
        host=settings.host,
        port=settings.port,
        reload=settings.debug,
    )


if __name__ == "__main__":
    run()
