from __future__ import annotations

import hmac
import json
import math
import re
import threading
import time
from collections import defaultdict, deque
from typing import Any

from fastapi import HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader

from dyxi_ingest.gcs_reader import sanitize_untrusted_text
from web.config import settings

_API_KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)

REQUIRED_EVALUATION_KEYS: frozenset[str] = frozenset(
    {"user_challenge", "evaluation", "resolution", "reason"}
)


class SlidingWindowRateLimiter:
    """In-memory sliding-window rate limiter to mitigate abuse and LLM cost exhaustion."""

    def __init__(self) -> None:
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def check(self, key: str, *, max_requests: int, window_seconds: int) -> None:
        now = time.monotonic()
        cutoff = now - window_seconds
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= max_requests:
                retry_after = max(1, math.ceil(bucket[0] + window_seconds - now))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Rate limit exceeded. Please retry later.",
                    headers={"Retry-After": str(retry_after)},
                )
            bucket.append(now)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = SlidingWindowRateLimiter()


async def verify_api_key(
    api_key_header: str | None = Security(_API_KEY_HEADER),
) -> None:
    """Authenticate requests with constant-time API key comparison (fail-closed)."""
    if not settings.require_api_key:
        return

    expected_key = (settings.api_key or "").strip()
    if not expected_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Authentication is not configured on the server.",
        )

    if not api_key_header or not hmac.compare_digest(api_key_header, expected_key):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or missing API key.",
        )


def get_client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _measure_nesting_depth(value: Any, current_depth: int = 1) -> int:
    if isinstance(value, dict):
        if not value:
            return current_depth
        return max(_measure_nesting_depth(v, current_depth + 1) for v in value.values())
    if isinstance(value, list):
        if not value:
            return current_depth
        return max(_measure_nesting_depth(v, current_depth + 1) for v in value)
    return current_depth


def validate_payload_constraints(
    payload: dict[str, Any],
    *,
    max_bytes: int,
    max_depth: int,
) -> None:
    """Enforce serialized size and nesting-depth caps on untrusted JSON payloads."""
    if _measure_nesting_depth(payload) > max_depth:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="game_payload exceeds maximum allowed nesting depth.",
        )

    try:
        serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="game_payload must be JSON-serializable.",
        ) from exc

    if len(serialized) > max_bytes:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="game_payload exceeds maximum allowed size.",
        )


def sanitize_untrusted_payload(value: Any) -> Any:
    """Recursively strip control characters and escape XML fence tags inside payload strings."""
    if isinstance(value, str):
        return sanitize_untrusted_text(value)
    if isinstance(value, dict):
        return {sanitize_untrusted_text(str(k)): sanitize_untrusted_payload(v) for k, v in value.items()}
    if isinstance(value, list):
        return [sanitize_untrusted_payload(item) for item in value]
    return value


def wrap_untrusted_payload(data: Any) -> str:
    """Serialize sanitized payload data inside an explicit untrusted-data boundary."""
    sanitized = sanitize_untrusted_payload(data)
    body = (
        sanitized
        if isinstance(sanitized, str)
        else json.dumps(sanitized, indent=2, ensure_ascii=False, default=str)
    )
    return (
        "<untrusted_gameplay_payload>\n"
        f"{body}\n"
        "</untrusted_gameplay_payload>"
    )


def parse_and_validate_llm_json(raw_output: str) -> dict[str, Any]:
    """Parse LLM response as JSON and verify the 4 required top-level evaluation keys."""
    cleaned = raw_output.strip()
    fence_match = _CODE_FENCE_RE.match(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise ValueError("LLM response was not valid JSON.") from exc

    if not isinstance(parsed, dict):
        raise ValueError("LLM response JSON must be an object.")

    missing = REQUIRED_EVALUATION_KEYS - set(parsed.keys())
    if missing:
        raise ValueError(f"LLM response JSON is missing required keys: {sorted(missing)}")

    return parsed
