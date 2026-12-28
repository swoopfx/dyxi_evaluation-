from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, field_validator

from dyxi_ingest.bigquery_store import (
    BigQueryConfigurationError,
    BigQueryStoreError,
    insert_evaluation_records,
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

_SAFE_USER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@-]{0,127}$")
_SAFE_GAME_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_KNOWN_PAYLOAD_SECTIONS = frozenset(
    {
        "child_info",
        "child_gameplay_metric",
        "previous_evaluation",
        "external_evaluation_parameters",
    }
)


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
    evaluation_result: dict[str, Any]


def _extract_prompt_sections(
    user_id: str,
    game_payload: dict[str, Any],
    game_info_context: str,
    game_metric_context: str,
) -> dict[str, str]:
    """Map user_id, game_payload, and GCS context into sanitized USER_PROMPT_TEMPLATE variables."""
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


@asynccontextmanager
async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
    yield


def create_app() -> FastAPI:
    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        debug=settings.debug,
        lifespan=lifespan,
    )

    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=settings.cors_origins != ["*"],
        allow_methods=["GET", "POST"],
        allow_headers=["Content-Type", "X-API-Key"],
    )

    @application.middleware("http")
    async def security_middleware(request: Request, call_next: Any) -> Response:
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
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if request.url.path.startswith("/evaluate"):
            response.headers["Cache-Control"] = "no-store"
        return response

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
            evaluation_result=validated_result,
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
