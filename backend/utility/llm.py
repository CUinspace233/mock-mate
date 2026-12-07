"""Unified LLM client and provider abstraction for OpenAI, DeepSeek, and Google Gemini.

Provider behavior is aligned with each vendor's official API documentation:
- OpenAI: Responses API (default base URL). Reasoning models (e.g. gpt-6.2-sol,
  gpt-5.6-terra, o3/o4) omit temperature/top_p and include reasoning tokens inside
  max_output_tokens.
- DeepSeek: OpenAI-compatible Chat Completions API at https://api.deepseek.com.
  Models list via GET /models; structured JSON via response_format={"type": "json_object"}
  with "json" + schema in prompt and whitespace-fallback retry.
- Google Gemini: OpenAI-compatible endpoint at
  https://generativelanguage.googleapis.com/v1beta/openai/.
  Models list via GET /models (strips optional "models/" prefix); structured JSON via
  response_format json_schema with fallback to json_object.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any

from openai import AsyncOpenAI, BadRequestError, OpenAI

logger = logging.getLogger(__name__)

PROVIDER_OPENAI = "openai"
PROVIDER_DEEPSEEK = "deepseek"
PROVIDER_GEMINI = "gemini"
SUPPORTED_PROVIDERS = {PROVIDER_OPENAI, PROVIDER_DEEPSEEK, PROVIDER_GEMINI}

DEEPSEEK_BASE_URL = "https://api.deepseek.com"
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"

DEFAULT_MODEL_BY_PROVIDER: dict[str, str] = {
    PROVIDER_OPENAI: "gpt-5.4-mini",
    PROVIDER_DEEPSEEK: "deepseek-flash",
    PROVIDER_GEMINI: "gemini-2.5-flash",
}

_OPENAI_ALLOWED_PATTERN = re.compile(
    r"^(?:gpt-(?:[5-9]|[1-9]\d+)(?:\b|[.-])|gpt-4\.1|gpt-4\.5|gpt-4o|gpt-4-turbo|o[3-9](?:\b|-))",
    re.IGNORECASE,
)
_OPENAI_EXCLUDED_KEYWORDS = (
    "tts",
    "transcribe",
    "audio",
    "realtime",
    "search",
    "image",
    "whisper",
    "embedding",
    "moderation",
    "dall-e",
    "sora",
    "instruct",
    "babbage",
    "davinci",
)

_OPENAI_NO_SAMPLING_PATTERN = re.compile(
    r"^(?:o[1-9](?:\b|-)|gpt-(?:[6-9]|[1-9]\d+)(?:\b|[.-])|gpt-5\.(?:[6-9]|[1-9]\d+)(?:\b|[.-])|gpt-5(?:-mini|-nano|-pro)?$)",
    re.IGNORECASE,
)

_GEMINI_EXCLUDED_KEYWORDS = (
    "embedding",
    "imagen",
    "veo",
    "aqa",
    "tts",
    "audio",
    "live",
    "robotics",
    "computer-use",
    "image",
    "vision",
    "tuning",
    "omni",
    "bison",
    "gecko",
)

_DEEPSEEK_PRIORITY = {
    "deepseek-flash": 0,
    "deepseek-v4-pro": 1,
    "deepseek-chat": 2,
    "deepseek-reasoner": 3,
}


def resolve_provider(
    api_provider: str | None = None,
    model: str | None = None,
    api_key: str | None = None,
) -> str:
    """Resolve provider name from explicit parameter, model prefix, or key prefix."""
    if api_provider is not None:
        raw = api_provider.value if hasattr(api_provider, "value") else str(api_provider)
        normalized = raw.strip().lower()
        if normalized in SUPPORTED_PROVIDERS:
            return normalized

    model_norm = (model or "").strip().lower()
    if model_norm.startswith("models/"):
        model_norm = model_norm[len("models/") :]
    if model_norm.startswith("deepseek"):
        return PROVIDER_DEEPSEEK
    if model_norm.startswith("gemini"):
        return PROVIDER_GEMINI

    key_norm = (api_key or "").strip()
    if key_norm.startswith("AIza"):
        return PROVIDER_GEMINI

    return PROVIDER_OPENAI


def normalize_model_id(model: str | None, provider: str) -> str:
    """Normalize model ID and apply provider default when omitted."""
    cleaned = (model or "").strip()
    if provider == PROVIDER_GEMINI and cleaned.startswith("models/"):
        cleaned = cleaned[len("models/") :]
    if not cleaned:
        return DEFAULT_MODEL_BY_PROVIDER.get(provider, DEFAULT_MODEL_BY_PROVIDER[PROVIDER_OPENAI])
    return cleaned


def _base_url_for_provider(provider: str) -> str | None:
    if provider == PROVIDER_DEEPSEEK:
        return DEEPSEEK_BASE_URL
    if provider == PROVIDER_GEMINI:
        return GEMINI_BASE_URL
    return None


def create_client(api_key: str = "", provider: str = PROVIDER_OPENAI) -> OpenAI:
    """Create a synchronous OpenAI-SDK client configured for the target provider."""
    kwargs: dict[str, Any] = {}
    if api_key:
        kwargs["api_key"] = api_key
    base_url = _base_url_for_provider(provider)
    if base_url:
        kwargs["base_url"] = base_url
    return OpenAI(**kwargs)


def create_async_client(api_key: str = "", provider: str = PROVIDER_OPENAI) -> AsyncOpenAI:
    """Create an async OpenAI-SDK client configured for the target provider."""
    kwargs: dict[str, Any] = {}
    if api_key:
        kwargs["api_key"] = api_key
    base_url = _base_url_for_provider(provider)
    if base_url:
        kwargs["base_url"] = base_url
    return AsyncOpenAI(**kwargs)


def _natural_sort_key(model_id: str) -> list[tuple[int, int | str]]:
    """Split text into numeric and string tokens so 6.2 > 5.6 and 10 > 9."""
    parts = re.split(r"(\d+)", model_id.lower())
    return [(1, int(p)) if p.isdigit() else (0, p) for p in parts if p]


def filter_and_sort_models(raw_models: list[Any], provider: str) -> list[str]:
    """Filter and sort model IDs according to provider conventions."""
    ids: list[str] = []
    seen: set[str] = set()

    for item in raw_models:
        model_id = item if isinstance(item, str) else getattr(item, "id", "")
        if not isinstance(model_id, str):
            continue
        model_id = model_id.strip()
        if not model_id:
            continue

        if provider == PROVIDER_GEMINI and model_id.startswith("models/"):
            model_id = model_id[len("models/") :]

        if provider == PROVIDER_DEEPSEEK:
            output_modalities = (
                getattr(item, "output_modalities", None) if not isinstance(item, str) else None
            )
            if isinstance(output_modalities, list) and "text" not in output_modalities:
                continue

        lower_id = model_id.lower()
        if provider == PROVIDER_OPENAI:
            if (
                ":" in model_id
                or not _OPENAI_ALLOWED_PATTERN.match(model_id)
                or any(kw in lower_id for kw in _OPENAI_EXCLUDED_KEYWORDS)
            ):
                continue
        elif provider == PROVIDER_DEEPSEEK:
            if not lower_id.startswith("deepseek"):
                continue
        elif provider == PROVIDER_GEMINI:
            if not lower_id.startswith("gemini-") or any(
                kw in lower_id for kw in _GEMINI_EXCLUDED_KEYWORDS
            ):
                continue

        if model_id not in seen:
            seen.add(model_id)
            ids.append(model_id)

    if provider == PROVIDER_DEEPSEEK:
        ids.sort(key=_natural_sort_key, reverse=True)
        ids.sort(key=lambda mid: _DEEPSEEK_PRIORITY.get(mid.lower(), 100))
        return ids

    ids.sort(key=_natural_sort_key, reverse=True)
    return ids


def list_models(api_key: str, api_provider: str | None = None) -> tuple[str, list[str]]:
    """Validate API key against provider /models endpoint and return filtered model IDs."""
    provider = resolve_provider(api_provider=api_provider, api_key=api_key)
    client = create_client(api_key=api_key, provider=provider)
    response = client.models.list()
    raw_items = list(getattr(response, "data", None) or response)
    return provider, filter_and_sort_models(raw_items, provider)


def _openai_disallows_sampling(model: str) -> bool:
    return bool(_OPENAI_NO_SAMPLING_PATTERN.match(model.strip()))


def _is_sampling_param_error(exc: Exception) -> bool:
    if not isinstance(exc, BadRequestError):
        return False
    msg = str(exc).lower()
    return any(
        token in msg for token in ("temperature", "top_p", "unsupported parameter", "not supported")
    )


def _is_json_schema_error(exc: Exception) -> bool:
    if not isinstance(exc, BadRequestError):
        return False
    msg = str(exc).lower()
    return any(token in msg for token in ("response_format", "json_schema", "strict"))


def _strip_markdown_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _schema_instruction_suffix(schema_name: str, json_schema: dict[str, Any]) -> str:
    return (
        "\n\nYou MUST respond with a single valid JSON object (no markdown fences, no extra text) "
        f"matching the `{schema_name}` JSON schema:\n"
        f"{json.dumps(json_schema, ensure_ascii=False)}"
    )


def _build_openai_responses_kwargs(
    *,
    model: str,
    instructions: str,
    prompt: str,
    max_output_tokens: int,
    temperature: float | None = None,
    top_p: float | None = None,
    reasoning_effort: str | None = None,
    text_format: dict[str, Any] | None = None,
    store: bool | None = None,
) -> dict[str, Any]:
    disallows_sampling = _openai_disallows_sampling(model)
    effective_max_tokens = (
        max(max_output_tokens, 2048) if disallows_sampling else max_output_tokens
    )
    kwargs: dict[str, Any] = {
        "model": model,
        "instructions": instructions,
        "input": prompt,
        "max_output_tokens": effective_max_tokens,
    }
    if disallows_sampling:
        if reasoning_effort:
            kwargs["reasoning"] = {"effort": reasoning_effort}
    else:
        if temperature is not None:
            kwargs["temperature"] = temperature
        if top_p is not None:
            kwargs["top_p"] = top_p

    if text_format is not None:
        kwargs["text"] = text_format
    if store is not None:
        kwargs["store"] = store
    return kwargs


def _build_chat_messages(instructions: str, prompt: str) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    if instructions.strip():
        messages.append({"role": "system", "content": instructions})
    messages.append({"role": "user", "content": prompt})
    return messages


def stream_text(
    *,
    api_key: str,
    model: str,
    instructions: str,
    prompt: str,
    max_output_tokens: int,
    on_delta: Callable[[str], None],
    temperature: float | None = None,
    top_p: float | None = None,
    api_provider: str | None = None,
    reasoning_effort: str | None = "low",
) -> tuple[str, str | None]:
    """Stream text from OpenAI, DeepSeek, or Gemini and return (full_text, response_id)."""
    provider = resolve_provider(api_provider=api_provider, model=model, api_key=api_key)
    resolved_model = normalize_model_id(model, provider)
    client = create_client(api_key=api_key, provider=provider)

    if provider == PROVIDER_OPENAI:
        create_kwargs = _build_openai_responses_kwargs(
            model=resolved_model,
            instructions=instructions,
            prompt=prompt,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            top_p=top_p,
            reasoning_effort=reasoning_effort,
        )
        return _stream_openai_responses(client, create_kwargs, on_delta)

    chat_kwargs: dict[str, Any] = {
        "model": resolved_model,
        "messages": _build_chat_messages(instructions, prompt),
        "max_tokens": max(max_output_tokens, 2048),
        "stream": True,
    }
    if temperature is not None:
        chat_kwargs["temperature"] = temperature
    if top_p is not None:
        chat_kwargs["top_p"] = top_p

    return _stream_chat_completions(client, chat_kwargs, on_delta)


def _stream_openai_responses(
    client: OpenAI,
    create_kwargs: dict[str, Any],
    on_delta: Callable[[str], None],
) -> tuple[str, str | None]:
    def _run(kwargs: dict[str, Any]) -> tuple[str, str | None]:
        content = ""
        with client.responses.stream(**kwargs) as stream:
            for event in stream:
                if event.type == "response.output_text.delta" and event.delta:
                    content += event.delta
                    on_delta(event.delta)
            try:
                final_response = stream.get_final_response()
                response_id = final_response.id
            except Exception as final_error:
                logger.warning(
                    "OpenAI stream ended without final response event; discarding partial content. Error: %s",
                    final_error,
                )
                raise RuntimeError(
                    "OpenAI stream ended before the response completed"
                ) from final_error
        return content, response_id

    try:
        return _run(create_kwargs)
    except BadRequestError as exc:
        if _is_sampling_param_error(exc) and (
            "temperature" in create_kwargs or "top_p" in create_kwargs
        ):
            logger.info("Retrying OpenAI stream without sampling parameters for model %s", create_kwargs.get("model"))
            retry_kwargs = {
                k: v for k, v in create_kwargs.items() if k not in {"temperature", "top_p"}
            }
            retry_kwargs["max_output_tokens"] = max(int(retry_kwargs.get("max_output_tokens", 500)), 2048)
            return _run(retry_kwargs)
        raise


def _stream_chat_completions(
    client: OpenAI,
    chat_kwargs: dict[str, Any],
    on_delta: Callable[[str], None],
) -> tuple[str, str | None]:
    def _run(kwargs: dict[str, Any]) -> tuple[str, str | None]:
        content = ""
        response_id: str | None = None
        stream = client.chat.completions.create(**kwargs)
        for chunk in stream:
            if response_id is None and getattr(chunk, "id", None):
                response_id = chunk.id
            choices = getattr(chunk, "choices", None)
            if not choices:
                continue
            delta = getattr(choices[0], "delta", None)
            text_delta = getattr(delta, "content", None) if delta is not None else None
            if text_delta:
                content += text_delta
                on_delta(text_delta)
        return content, response_id

    try:
        return _run(chat_kwargs)
    except BadRequestError as exc:
        if _is_sampling_param_error(exc) and (
            "temperature" in chat_kwargs or "top_p" in chat_kwargs
        ):
            logger.info("Retrying chat stream without sampling parameters for model %s", chat_kwargs.get("model"))
            retry_kwargs = {
                k: v for k, v in chat_kwargs.items() if k not in {"temperature", "top_p"}
            }
            return _run(retry_kwargs)
        raise


def generate_text(
    *,
    api_key: str,
    model: str,
    instructions: str,
    prompt: str,
    max_output_tokens: int,
    temperature: float | None = None,
    top_p: float | None = None,
    api_provider: str | None = None,
    reasoning_effort: str | None = "low",
    store: bool | None = None,
) -> str:
    """Synchronous non-streaming text generation across OpenAI, DeepSeek, and Gemini."""
    provider = resolve_provider(api_provider=api_provider, model=model, api_key=api_key)
    resolved_model = normalize_model_id(model, provider)
    client = create_client(api_key=api_key, provider=provider)

    if provider == PROVIDER_OPENAI:
        create_kwargs = _build_openai_responses_kwargs(
            model=resolved_model,
            instructions=instructions,
            prompt=prompt,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            top_p=top_p,
            reasoning_effort=reasoning_effort,
            store=store,
        )
        try:
            response = client.responses.create(**create_kwargs)
        except BadRequestError as exc:
            if _is_sampling_param_error(exc) and (
                "temperature" in create_kwargs or "top_p" in create_kwargs
            ):
                retry_kwargs = {
                    k: v for k, v in create_kwargs.items() if k not in {"temperature", "top_p"}
                }
                retry_kwargs["max_output_tokens"] = max(int(retry_kwargs.get("max_output_tokens", 500)), 2048)
                response = client.responses.create(**retry_kwargs)
            else:
                raise
        return (response.output_text or "").strip()

    chat_kwargs: dict[str, Any] = {
        "model": resolved_model,
        "messages": _build_chat_messages(instructions, prompt),
        "max_tokens": max(max_output_tokens, 2048),
    }
    if temperature is not None:
        chat_kwargs["temperature"] = temperature
    if top_p is not None:
        chat_kwargs["top_p"] = top_p

    try:
        response = client.chat.completions.create(**chat_kwargs)
    except BadRequestError as exc:
        if _is_sampling_param_error(exc) and (
            "temperature" in chat_kwargs or "top_p" in chat_kwargs
        ):
            retry_kwargs = {
                k: v for k, v in chat_kwargs.items() if k not in {"temperature", "top_p"}
            }
            response = client.chat.completions.create(**retry_kwargs)
        else:
            raise
    message = response.choices[0].message if response.choices else None
    return ((message.content if message else None) or "").strip()


async def agenerate_text(
    *,
    api_key: str,
    model: str,
    instructions: str,
    prompt: str,
    max_output_tokens: int,
    temperature: float | None = None,
    top_p: float | None = None,
    api_provider: str | None = None,
    reasoning_effort: str | None = "low",
    store: bool | None = None,
) -> str:
    """Asynchronous non-streaming text generation across OpenAI, DeepSeek, and Gemini."""
    provider = resolve_provider(api_provider=api_provider, model=model, api_key=api_key)
    resolved_model = normalize_model_id(model, provider)
    client = create_async_client(api_key=api_key, provider=provider)

    if provider == PROVIDER_OPENAI:
        create_kwargs = _build_openai_responses_kwargs(
            model=resolved_model,
            instructions=instructions,
            prompt=prompt,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            top_p=top_p,
            reasoning_effort=reasoning_effort,
            store=store,
        )
        try:
            response = await client.responses.create(**create_kwargs)
        except BadRequestError as exc:
            if _is_sampling_param_error(exc) and (
                "temperature" in create_kwargs or "top_p" in create_kwargs
            ):
                retry_kwargs = {
                    k: v for k, v in create_kwargs.items() if k not in {"temperature", "top_p"}
                }
                retry_kwargs["max_output_tokens"] = max(int(retry_kwargs.get("max_output_tokens", 500)), 2048)
                response = await client.responses.create(**retry_kwargs)
            else:
                raise
        return (response.output_text or "").strip()

    chat_kwargs: dict[str, Any] = {
        "model": resolved_model,
        "messages": _build_chat_messages(instructions, prompt),
        "max_tokens": max(max_output_tokens, 2048),
    }
    if temperature is not None:
        chat_kwargs["temperature"] = temperature
    if top_p is not None:
        chat_kwargs["top_p"] = top_p

    try:
        response = await client.chat.completions.create(**chat_kwargs)
    except BadRequestError as exc:
        if _is_sampling_param_error(exc) and (
            "temperature" in chat_kwargs or "top_p" in chat_kwargs
        ):
            retry_kwargs = {
                k: v for k, v in chat_kwargs.items() if k not in {"temperature", "top_p"}
            }
            response = await client.chat.completions.create(**retry_kwargs)
        else:
            raise
    message = response.choices[0].message if response.choices else None
    return ((message.content if message else None) or "").strip()


def generate_json(
    *,
    api_key: str,
    model: str,
    instructions: str,
    prompt: str,
    schema_name: str,
    json_schema: dict[str, Any],
    max_output_tokens: int,
    temperature: float | None = 0.0,
    api_provider: str | None = None,
) -> str:
    """Generate structured JSON text across OpenAI, DeepSeek, and Gemini."""
    provider = resolve_provider(api_provider=api_provider, model=model, api_key=api_key)
    resolved_model = normalize_model_id(model, provider)
    client = create_client(api_key=api_key, provider=provider)

    if provider == PROVIDER_OPENAI:
        text_format = {
            "format": {
                "type": "json_schema",
                "name": schema_name,
                "strict": True,
                "schema": json_schema,
            }
        }
        create_kwargs = _build_openai_responses_kwargs(
            model=resolved_model,
            instructions=instructions,
            prompt=prompt,
            max_output_tokens=max(max_output_tokens, 3000)
            if _openai_disallows_sampling(resolved_model)
            else max_output_tokens,
            temperature=temperature,
            reasoning_effort="low",
            text_format=text_format,
        )
        try:
            response = client.responses.create(**create_kwargs)
        except BadRequestError as exc:
            if _is_sampling_param_error(exc) and (
                "temperature" in create_kwargs or "top_p" in create_kwargs
            ):
                retry_kwargs = {
                    k: v for k, v in create_kwargs.items() if k not in {"temperature", "top_p"}
                }
                retry_kwargs["max_output_tokens"] = max(int(retry_kwargs.get("max_output_tokens", 2000)), 3000)
                response = client.responses.create(**retry_kwargs)
            else:
                raise
        return _strip_markdown_fences(response.output_text or "")

    # DeepSeek and Gemini use Chat Completions API.
    enriched_instructions = instructions + _schema_instruction_suffix(schema_name, json_schema)
    chat_kwargs: dict[str, Any] = {
        "model": resolved_model,
        "messages": _build_chat_messages(enriched_instructions, prompt),
        "max_tokens": max(max_output_tokens, 4096),
    }
    if temperature is not None:
        chat_kwargs["temperature"] = temperature

    if provider == PROVIDER_GEMINI:
        chat_kwargs["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema_name,
                "strict": True,
                "schema": json_schema,
            },
        }
    else:
        # DeepSeek official JSON Output spec: response_format={"type": "json_object"}
        # with "json" and schema/example in the prompt.
        chat_kwargs["response_format"] = {"type": "json_object"}

    def _invoke_chat(kwargs: dict[str, Any]) -> str:
        try:
            resp = client.chat.completions.create(**kwargs)
        except BadRequestError as exc:
            next_kwargs = dict(kwargs)
            retried = False
            if _is_sampling_param_error(exc) and (
                "temperature" in next_kwargs or "top_p" in next_kwargs
            ):
                next_kwargs.pop("temperature", None)
                next_kwargs.pop("top_p", None)
                retried = True
            if (
                _is_json_schema_error(exc)
                and next_kwargs.get("response_format", {}).get("type") == "json_schema"
            ):
                next_kwargs["response_format"] = {"type": "json_object"}
                retried = True
            if retried:
                resp = client.chat.completions.create(**next_kwargs)
            else:
                raise
        msg = resp.choices[0].message if resp.choices else None
        return _strip_markdown_fences((msg.content if msg else None) or "")

    raw_output = _invoke_chat(chat_kwargs)
    # DeepSeek JSON Output docs note that non-JSON outputs may be replaced with spaces;
    # retry once if the stripped response is empty.
    if not raw_output and provider == PROVIDER_DEEPSEEK:
        logger.warning("DeepSeek JSON mode returned blank content; retrying once")
        raw_output = _invoke_chat(chat_kwargs)
    return raw_output
