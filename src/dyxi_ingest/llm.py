"""LiteLLM router and prompt messaging layer for dyxi_ingest.

What:
    Configures a multi-model `litellm.Router` with Gemini (`gemini-3.5-flash-lite`)
    as the primary model and OpenAI (`gpt-6-luna`) + DeepSeek (`deepseek-v4-flash`)
    as a `least-busy` fallback pool, and exposes sync (`call_llm`) and async
    (`acall_llm`) completion helpers.

Why:
    Decouples evaluation callers from vendor-specific SDKs, ensures high availability
    if the primary provider experiences rate limits or outages, and safely separates
    a static `system_prompt` from variable-interpolated `user_prompt_template` inputs.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from litellm import Router

# Ensure root `config.py` is importable even if this module is invoked from a subdirectory.
PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config, config  # noqa: E402

# Lazily initialized default router singleton to keep module imports fast and
# allow unit tests to inject isolated Router instances without side effects.
_router: Router | None = None


def create_llm_router(cfg: Config | None = None) -> Router:
    """Create a LiteLLM Router with Gemini as primary and GPT/DeepSeek as least-busy fallbacks.

    Why:
        Setting `fallbacks=[{"primary": ["fallback"]}]` guarantees all requests hit
        `"primary"` first; only upon failure does LiteLLM route into `"fallback"`,
        where `routing_strategy="least-busy"` balances load between GPT and DeepSeek.
    """
    active_config = cfg or config
    return Router(
        model_list=active_config.build_litellm_model_list(),
        routing_strategy=active_config.llm_routing_strategy,  # type: ignore[arg-type]
        fallbacks=[{"primary": ["fallback"]}],
        num_retries=active_config.llm_num_retries,
        timeout=active_config.llm_timeout,
        allowed_fails=active_config.llm_allowed_fails,
        cooldown_time=active_config.llm_cooldown_time,
    )


def get_llm_router() -> Router:
    """Return the lazily initialized process-wide LiteLLM Router instance.

    Why:
        Reusing one Router instance preserves active request counters (required for
        accurate `least-busy` routing) and failure cooldown state across requests.
    """
    global _router
    if _router is None:
        _router = create_llm_router()
    return _router


def build_messages(
    system_prompt: str,
    user_prompt_template: str,
    user_variables: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Build OpenAI-style chat messages from a static system prompt and templated user prompt.

    Why:
        `system_prompt` is intentionally NEVER passed through `.format()` so literal
        JSON schema braces (`{...}`) inside system instructions do not raise `KeyError`
        and cannot be abused for format-string injection. Only `user_prompt_template`
        is interpolated in a single pass with `user_variables`.
    """
    if user_variables is not None:
        try:
            rendered_user_prompt = user_prompt_template.format(**user_variables)
        except KeyError as exc:
            # Fail fast with an actionable error instead of sending unresolved placeholders.
            raise ValueError(f"Missing variable for user prompt template: {exc}") from exc
    else:
        rendered_user_prompt = user_prompt_template

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": rendered_user_prompt},
    ]


def _extract_content(response: Any) -> str:
    """Extract assistant text content safely, normalizing `None` payloads to an empty string."""
    content = response.choices[0].message.content
    return content if content is not None else ""


def call_llm(
    system_prompt: str,
    user_prompt_template: str,
    user_variables: Mapping[str, Any] | None = None,
    *,
    router: Router | None = None,
    **completion_kwargs: Any,
) -> str:
    """Send a synchronous chat completion using Gemini primary with least-busy fallbacks.

    Why:
        Convenient for CLI scripts, batch jobs, and synchronous LangChain/LangGraph nodes.
    """
    active_router = router or get_llm_router()
    messages = build_messages(system_prompt, user_prompt_template, user_variables)
    # Always target `"primary"` so the router enforces primary -> fallback failover order.
    response = active_router.completion(
        model="primary",
        messages=messages,
        **completion_kwargs,
    )
    return _extract_content(response)


async def acall_llm(
    system_prompt: str,
    user_prompt_template: str,
    user_variables: Mapping[str, Any] | None = None,
    *,
    router: Router | None = None,
    **completion_kwargs: Any,
) -> str:
    """Send an asynchronous chat completion for FastAPI routes and async pipelines.

    Why:
        Uses `router.acompletion` so network I/O to LLM providers never blocks the
        FastAPI/Uvicorn asyncio event loop while handling concurrent evaluations.
    """
    active_router = router or get_llm_router()
    messages = build_messages(system_prompt, user_prompt_template, user_variables)
    response = await active_router.acompletion(
        model="primary",
        messages=messages,
        **completion_kwargs,
    )
    return _extract_content(response)
