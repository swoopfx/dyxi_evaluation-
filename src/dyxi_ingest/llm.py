from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from litellm import Router

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config import Config, config  # noqa: E402

_router: Router | None = None


def create_llm_router(cfg: Config | None = None) -> Router:
    """Create a LiteLLM Router with Gemini as primary and GPT/DeepSeek as least-busy fallbacks."""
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
    """Return the lazily initialized default LiteLLM Router."""
    global _router
    if _router is None:
        _router = create_llm_router()
    return _router


def build_messages(
    system_prompt: str,
    user_prompt_template: str,
    user_variables: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    """Build chat messages where system_prompt is static and user_prompt_template accepts variables."""
    if user_variables is not None:
        try:
            rendered_user_prompt = user_prompt_template.format(**user_variables)
        except KeyError as exc:
            raise ValueError(f"Missing variable for user prompt template: {exc}") from exc
    else:
        rendered_user_prompt = user_prompt_template

    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": rendered_user_prompt},
    ]


def _extract_content(response: Any) -> str:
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
    """Send a chat completion request using Gemini as primary with least-busy fallbacks."""
    active_router = router or get_llm_router()
    messages = build_messages(system_prompt, user_prompt_template, user_variables)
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
    """Async version of call_llm for FastAPI endpoints and async workflows."""
    active_router = router or get_llm_router()
    messages = build_messages(system_prompt, user_prompt_template, user_variables)
    response = await active_router.acompletion(
        model="primary",
        messages=messages,
        **completion_kwargs,
    )
    return _extract_content(response)
