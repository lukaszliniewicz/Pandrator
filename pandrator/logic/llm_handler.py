import copy
import logging
import math
import os
import re
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from threading import Lock
from typing import Any, Callable, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .litellm_word_lists import prepare_litellm_import
from .network_reach import AddressNotAllowed, NetworkReach, network_reach_scope
from .retry_utils import (
    MAX_HONOURED_RETRY_AFTER_SECONDS,
    is_timeout_error,
    rate_limit_wait_sentence,
    retry_after_seconds,
    retry_delay_seconds,
    retryable_error,
    status_code_from_error,
    wait_for_retry,
)

DEFAULT_LITELLM_MODEL = "openai/gpt-5.4-mini"
PLACEHOLDER_API_KEY = "sk-placeholder"

# LiteLLM and provider adapters use several spellings for an output-token
# limit. Pandrator does not impose one: strip all known aliases at every
# boundary where provider options enter the shared completion path.
OUTPUT_LIMIT_OPTION_NAMES = frozenset({"maxtokens", "maxcompletiontokens", "maxoutputtokens"})


def strip_output_limit_options(options: Any) -> dict[str, Any]:
    """Return provider options without output-token limit aliases.

    Keys are compared case-insensitively, ignoring hyphens and underscores,
    while the spelling of all retained keys is preserved for provider-specific
    options.
    """

    if not isinstance(options, dict):
        return {}
    return {
        str(key): value
        for key, value in options.items()
        if re.sub(r"[-_]", "", str(key).strip().lower()) not in OUTPUT_LIMIT_OPTION_NAMES
    }


_REQUEST_FIELD_NAMES = frozenset(
    {"model", "messages", "timeout", "api_key", "api_base", "temperature", "reasoning_effort"}
)
# LiteLLM takes these beside the request. They send it to another service,
# with that service's credentials from this computer, or hand it to a callback.
_ROUTING_OPTION_NAMES = frozenset(
    {
        "base_url",
        "callbacks",
        "content_policy_fallbacks",
        "context_window_fallback_dict",
        "context_window_fallbacks",
        "custom_llm_provider",
        "failure_callback",
        "fallbacks",
        "input_callback",
        "litellm_credential_name",
        "model_list",
        "success_callback",
        "use_litellm_proxy",
    }
)
# Where the computer's own credentials must stay out of reach, only options
# known to stay with the provider: those of the form, and the sampling ones.
_OPTION_NAMES_WITHOUT_HOST_CREDENTIALS = frozenset(
    {
        "api_version",
        "aws_region_name",
        "deployment_id",
        "extra_body",
        "extra_headers",
        "frequency_penalty",
        "max_retries",
        "min_p",
        "num_retries",
        "organization",
        "presence_penalty",
        "region_name",
        "repetition_penalty",
        "safety_settings",
        "seed",
        "service_tier",
        "stop",
        "thinking",
        "top_k",
        "top_p",
        "verbosity",
        "vertex_location",
        "vertex_project",
    }
)


def refused_request_options(options: Any, *, host_credentials: bool = True) -> list[str]:
    """Name the provider options that are not passed on to LiteLLM."""

    names = set(strip_output_limit_options(options)) - _REQUEST_FIELD_NAMES
    if host_credentials:
        return sorted(names & _ROUTING_OPTION_NAMES)
    return sorted(names - _OPTION_NAMES_WITHOUT_HOST_CREDENTIALS)


def provider_request_options(options: Any, *, host_credentials: bool = True) -> dict[str, Any]:
    """Return the provider options that may go into a request."""

    refused = _REQUEST_FIELD_NAMES.union(
        refused_request_options(options, host_credentials=host_credentials)
    )
    return {
        key: value
        for key, value in strip_output_limit_options(options).items()
        if key not in refused
    }


def default_model_record(model_id: str) -> dict[str, Any]:
    return {
        "id": str(model_id or "").strip(),
        "default_temperature": None,
        "default_reasoning_effort": "",
        "input_cost_per_million": None,
        "cached_input_cost_per_million": None,
        "output_cost_per_million": None,
    }


def _builtin_models(*model_ids: str) -> list[dict[str, Any]]:
    return [default_model_record(model_id) for model_id in model_ids]


BUILTIN_PROVIDER_ORDER = ["openai", "gemini", "anthropic"]
BUILTIN_PROVIDER_CONFIGS: dict[str, dict[str, Any]] = {
    "openai": {
        "id": "openai",
        "name": "OpenAI",
        "provider": "openai",
        "api_base": "https://api.openai.com/v1",
        "api_key_env": "OPENAI_API_KEY",
        "api_key": "",
        "is_custom": False,
        "models": _builtin_models("gpt-5.4", "gpt-5.4-mini"),
    },
    "gemini": {
        "id": "gemini",
        "name": "Gemini",
        "provider": "gemini",
        "api_base": "https://generativelanguage.googleapis.com/v1beta",
        "api_key_env": "GEMINI_API_KEY",
        "api_key": "",
        "is_custom": False,
        "models": _builtin_models("gemini-3.1-pro-preview", "gemini-3.6-flash"),
    },
    "anthropic": {
        "id": "anthropic",
        "name": "Anthropic",
        "provider": "anthropic",
        "api_base": "https://api.anthropic.com/v1",
        "api_key_env": "ANTHROPIC_API_KEY",
        "api_key": "",
        "is_custom": False,
        "models": _builtin_models("claude-opus-5-6", "claude-sonnet-5-6"),
    },
}

KNOWN_PROVIDER_PREFIXES = {
    "openai",
    "gemini",
    "anthropic",
    "vertex_ai",
    "azure",
    "bedrock",
    "openrouter",
    "groq",
    "mistral",
    "ollama",
}
COMMON_PROVIDER_API_KEY_ENVS = {
    "openai": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "groq": "GROQ_API_KEY",
    "mistral": "MISTRAL_API_KEY",
}
CLOUD_API_KEY_PROVIDER_KEYS = {
    "anthropic",
    "azure",
    "bedrock",
    "gemini",
    "groq",
    "mistral",
    "openrouter",
}
KEYLESS_PROVIDER_KEYS = {
    "ollama",
}
LOCAL_BASE_URL_HOSTS = (
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "[::1]",
)

NON_TEXT_MODEL_KEYWORDS = (
    "embedding",
    "embeddings",
    "tts",
    "speech",
    "transcribe",
    "transcription",
    "audio",
    "image",
    "moderation",
    "whisper",
    "dall",
)

_litellm_completion = None
_litellm_get_valid_models = None
_litellm_module = None
_litellm_import_attempted = False
_litellm_import_error: BaseException | None = None
_litellm_import_lock = Lock()


class LLMRequestError(RuntimeError):
    """No answer came from the language model provider; the message says why."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 0,
        result: "ChatCompletionResult | None" = None,
    ):
        super().__init__(message)
        self.status_code = int(status_code or 0)
        self.result = result


_SECRET_TOKEN_PATTERNS = (
    re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
)


def _redact_error_message(message: Any, request_payload: dict[str, Any]) -> str:
    text = str(message or "")
    secrets: list[str] = []
    for key in ("api_key", "vertex_credentials"):
        value = request_payload.get(key)
        if isinstance(value, str) and value and value != PLACEHOLDER_API_KEY:
            secrets.append(value)
    for secret in sorted(set(secrets), key=len, reverse=True):
        if len(secret) >= 4:
            text = text.replace(secret, "[REDACTED]")
    for pattern in _SECRET_TOKEN_PATTERNS:
        text = pattern.sub("[REDACTED]", text)
    return text or "The language model provider did not answer."


@dataclass
class ChatCompletionResult:
    content: str = ""
    model: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    cost: float | None = None
    cost_source: str = ""
    response_id: str = ""
    finish_reason: str = ""
    assistant_message: dict[str, Any] = field(default_factory=dict)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def usage_response_count(usage: Any) -> int:
    """Return the physical number of provider responses a usage record reports."""
    values = usage if isinstance(usage, dict) else {}
    try:
        count = int(values.get("provider_response_count") or 0)
    except (TypeError, ValueError):
        count = 0
    return count if count > 0 else 1


def _result_response_count(result: ChatCompletionResult | str) -> int:
    return usage_response_count(getattr(result, "usage", None))


def _result_usage_tokens(usage: Any) -> dict[str, Any]:
    if not isinstance(usage, dict):
        return {}
    tokens: dict[str, Any] = {}
    for key, value in usage.items():
        if key == "provider_response_count":
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if isinstance(value, float) and not value.is_integer():
                tokens[key] = float(tokens.get(key) or 0.0) + value
            else:
                tokens[key] = int(tokens.get(key) or 0) + int(value)
    return tokens


def _result_cost_sources(result: ChatCompletionResult) -> list[str]:
    sources: list[str] = []
    for item in getattr(result, "cost_sources", ()) or ():
        for source in str(item or "").split(","):
            if source and source not in sources:
                sources.append(source)
    for source in str(result.cost_source or "").split(","):
        if source and source not in sources:
            sources.append(source)
    return sources


def _normalize_usage_totals(tokens: dict[str, Any]) -> None:
    if "prompt_tokens" in tokens:
        prompt = int(tokens.get("prompt_tokens") or 0)
        cached = max(0, int(tokens.get("cached_prompt_tokens") or 0))
        tokens["cached_prompt_tokens"] = min(cached, prompt)
        tokens["uncached_prompt_tokens"] = max(0, prompt - tokens["cached_prompt_tokens"])
    if "completion_tokens" in tokens or "prompt_tokens" in tokens:
        tokens["total_tokens"] = int(tokens.get("prompt_tokens") or 0) + int(
            tokens.get("completion_tokens") or 0
        )


def completion_result_summary(
    *,
    model: str = "",
    cost: float = 0.0,
    response_count: int = 0,
    cost_sources: Any = (),
    usage: Any = None,
) -> ChatCompletionResult | None:
    """Build a partial result from spent totals local to one model call."""
    try:
        total_cost = float(cost or 0.0)
    except (TypeError, ValueError):
        total_cost = 0.0
    if not math.isfinite(total_cost):
        total_cost = 0.0
    try:
        total_count = int(response_count or 0)
    except (TypeError, ValueError):
        total_count = 0
    sources: list[str] = []
    for item in cost_sources or ():
        for source in str(item or "").split(","):
            if source and source not in sources:
                sources.append(source)
    tokens = _result_usage_tokens(usage)
    _normalize_usage_totals(tokens)
    if total_count <= 0 and total_cost == 0.0 and not tokens:
        return None
    return ChatCompletionResult(
        content="",
        model=model,
        usage={**tokens, "provider_response_count": max(0, total_count)},
        cost=total_cost if (sources or total_cost != 0.0) else None,
        cost_source=",".join(sources),
    )


def sum_completion_results(
    results: Any,
    *,
    model: str = "",
) -> ChatCompletionResult | None:
    """Sum spent usage and cost from several provider results."""
    tokens: dict[str, Any] = {}
    cost = 0.0
    count = 0
    sources: list[str] = []
    resolved_model = model
    for item in results or ():
        if not isinstance(item, ChatCompletionResult):
            continue
        resolved_model = item.model or resolved_model
        count += _result_response_count(item)
        try:
            cost += float(item.cost or 0.0)
        except (TypeError, ValueError):
            pass
        for key, value in _result_usage_tokens(item.usage).items():
            previous = tokens.get(key)
            if isinstance(value, float) or isinstance(previous, float):
                tokens[key] = float(previous or 0.0) + float(value)
            else:
                tokens[key] = int(previous or 0) + int(value)
        for source in _result_cost_sources(item):
            if source not in sources:
                sources.append(source)
    _normalize_usage_totals(tokens)
    if count <= 0 and cost == 0.0 and not tokens:
        return None
    return ChatCompletionResult(
        content="",
        model=resolved_model,
        usage={**tokens, "provider_response_count": count},
        cost=cost if (sources or cost != 0.0) else None,
        cost_source=",".join(sources),
    )


def carry_completion_usage(
    error: BaseException,
    summary: ChatCompletionResult | None,
) -> ChatCompletionResult | None:
    """Attach the spent totals, including an already carried partial result."""
    current = getattr(error, "result", None)
    if current is not None and not isinstance(current, ChatCompletionResult):
        current = None
    if summary is None:
        return current
    if current is None:
        combined = summary
    else:
        combined = sum_completion_results([summary, current])
    if combined is not None:
        try:
            setattr(error, "result", combined)  # noqa: B010
        except Exception:
            pass
    return combined


def merge_failed_worker_usage(
    primary: BaseException,
    failures: Iterable[BaseException],
) -> BaseException:
    """Fold each failed worker's partial result into the error that propagates."""
    primary_result = getattr(primary, "result", None)
    partials: list[ChatCompletionResult] = []
    seen: set[int] = set()
    for error in failures:
        partial = getattr(error, "result", None)
        if (
            isinstance(partial, ChatCompletionResult)
            and partial is not primary_result
            and id(partial) not in seen
        ):
            seen.add(id(partial))
            partials.append(partial)
    if partials:
        carry_completion_usage(primary, sum_completion_results(partials))
    return primary


def interrupted_error(
    result: ChatCompletionResult | None,
    message: str = "The language model request was cancelled.",
) -> InterruptedError:
    """An interruption that carries usage already spent by provider answers."""
    error = InterruptedError(message)
    setattr(error, "result", result)  # noqa: B010
    return error


@dataclass(frozen=True)
class ModelDiscoveryResult:
    models: tuple[str, ...]
    source: str
    endpoint: str = ""
    warning: str = ""


def _import_litellm_clients() -> tuple[Any, Any, Any]:
    prepare_litellm_import()
    import litellm
    from litellm import completion as litellm_completion

    try:
        from litellm.utils import get_valid_models as litellm_get_valid_models
    except Exception as error:  # pragma: no cover - optional discovery helper
        logging.debug("LiteLLM model-discovery helper import failed: %s", error)
        litellm_get_valid_models = None
    return litellm, litellm_completion, litellm_get_valid_models


def _get_litellm_clients() -> tuple[Any, Any]:
    global _litellm_completion, _litellm_get_valid_models, _litellm_module
    global _litellm_import_attempted, _litellm_import_error
    if _litellm_import_attempted:
        return _litellm_completion, _litellm_get_valid_models

    # TTS optimization can start many worker threads at once. Importing LiteLLM
    # must be atomic: otherwise one worker can observe "attempted" before the
    # importing worker has published the clients and falsely report it missing.
    with _litellm_import_lock:
        if not _litellm_import_attempted:
            try:
                litellm, litellm_completion, litellm_get_valid_models = _import_litellm_clients()
            except Exception as error:  # pragma: no cover - runtime dependency guard
                _litellm_import_error = error
                logging.warning(
                    "LiteLLM could not be loaded (%s): %s",
                    type(error).__name__,
                    error,
                )
            else:
                # Drop unsupported parameters (e.g. reasoning_effort on
                # non-reasoning models) instead of raising.
                try:
                    litellm.drop_params = True
                except Exception:
                    pass
                _litellm_module = litellm
                _litellm_completion = litellm_completion
                _litellm_get_valid_models = litellm_get_valid_models
                _litellm_import_error = None
            finally:
                # Publish this only after every client/global above is ready.
                _litellm_import_attempted = True

    return _litellm_completion, _litellm_get_valid_models


_NEWER_CLAUDE = re.compile(r"claude-[a-z]+-([5-9]|\d{2})(-\d+)*")


def _introduce_newer_claude_model(resolved_model: str) -> None:
    """Tell LiteLLM what a Claude model can do that is newer than its own list.

    It cuts the answer of a Claude model it does not know at 4,096 tokens,
    sends a temperature that the model refuses and leaves out the effort. All
    since Claude 5 are alike in this, so the oldest one stands in for them.
    Prices are not alike, and are left out.
    """
    provider, _separator, name = resolved_model.partition("/")
    known = getattr(_litellm_module, "model_cost", None)
    if provider != "anthropic" or not isinstance(known, dict) or name in known:
        return
    if _NEWER_CLAUDE.fullmatch(name) and "claude-opus-5" in known:
        abilities = {
            key: value for key, value in known["claude-opus-5"].items() if "cost" not in key
        }
        cast(Any, _litellm_module).register_model({name: abilities})


def _litellm_unavailable_message(capability: str = "chat") -> str:
    detail = ""
    if _litellm_import_error is not None:
        detail = f" ({type(_litellm_import_error).__name__}: {_litellm_import_error})"
    return (
        f"LiteLLM {capability} support could not be loaded{detail}. "
        "Verify that the 'litellm' package and its dependencies are installed."
    )


def _read_setting(settings: Any, key: str, default: Any = None) -> Any:
    if settings is None:
        return default
    if isinstance(settings, dict):
        return settings.get(key, default)
    return getattr(settings, key, default)


def _dedupe_ordered(items: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for item in items:
        normalized = str(item or "").strip()
        if not normalized or normalized in seen:
            continue
        deduped.append(normalized)
        seen.add(normalized)
    return deduped


def _normalize_base_url(base_url: str | None) -> str:
    return str(base_url or "").strip().rstrip("/")


def _litellm_api_base(provider_key: str, api_base: str | None) -> str:
    """Return the base URL to pass to LiteLLM for a request (not for model discovery).

    Pandrator stores Anthropic's base as https://api.anthropic.com/v1, but LiteLLM
    appends /v1/messages itself, so the stored /v1 would reach /v1/v1/messages.
    The address is always handed over: without one, LiteLLM would take the one
    in ANTHROPIC_BASE_URL, which other programs set for themselves.
    """
    base = str(api_base or "").strip()
    if _normalize_provider_key(provider_key) != "anthropic":
        return base
    parts = urlsplit(base.rstrip("/"))
    # Only the path: a proxy may itself be called "v1".
    return urlunsplit(parts._replace(path=parts.path.removesuffix("/v1")))


def _normalize_provider_key(raw_provider: str | None) -> str:
    provider = str(raw_provider or "").strip().lower()
    aliases = {
        "google": "gemini",
        "google-ai": "gemini",
        "google_ai": "gemini",
        "google-ai-studio": "gemini",
        "openai-compatible": "openai",
        "openai_compatible": "openai",
    }
    provider = aliases.get(provider, provider)
    if provider in {"openai", "gemini", "anthropic"}:
        return provider
    return provider


def _normalize_provider_id(raw_name: str | None) -> str:
    lowered = str(raw_name or "").strip().lower()
    slug = re.sub(r"[^a-z0-9]+", "-", lowered).strip("-")
    return slug


def _normalize_model_id(raw_model: str, provider: str) -> str:
    normalized = str(raw_model or "").strip()
    if not normalized:
        return ""

    if normalized.lower().startswith("models/"):
        normalized = normalized.split("/", 1)[1].strip()

    if normalized.startswith("custom:"):
        remainder = normalized[len("custom:") :].strip()
        _, separator, model_part = remainder.partition("/")
        if separator and model_part.strip():
            normalized = model_part.strip()

    if "/" in normalized:
        prefix, remainder = normalized.split("/", 1)
        if _normalize_provider_key(prefix) == provider and remainder.strip():
            return remainder.strip()

    return normalized


def _names_provider(provider_config: Mapping[str, Any]) -> str:
    """The maker whose name may be taken off this connection's models; empty for a gateway.

    A server of one's own that speaks OpenAI's language lists models of many makers, such as
    "openai/gpt-oss-20b", and knows them only by the whole name.
    """
    provider = str(provider_config.get("provider") or "openai")
    api_base = str(provider_config.get("api_base") or "")
    try:
        host = urlsplit(api_base).hostname or ""
    except ValueError:  # An address that is none; its own requests say so.
        host = ""
    if (
        provider_config.get("is_custom")
        and _normalize_provider_key(provider) == "openai"
        and api_base
        and host != "api.openai.com"
    ):
        return ""
    return provider


def _to_litellm_model_name(provider: str, model_id: str) -> str:
    normalized_provider = _normalize_provider_key(provider) or "openai"
    normalized_model = str(model_id or "").strip()
    if not normalized_model:
        return ""

    if "/" in normalized_model:
        prefix, _ = normalized_model.split("/", 1)
        if prefix.strip().lower() in KNOWN_PROVIDER_PREFIXES:
            return normalized_model

    return f"{normalized_provider}/{normalized_model}"


def _parse_models(raw_models: Any, provider: str) -> list[str]:
    candidate_items: list[str] = []
    if isinstance(raw_models, list):
        candidate_items = [
            str(item.get("id") or "") if isinstance(item, dict) else str(item)
            for item in raw_models
        ]
    elif isinstance(raw_models, str):
        split_items = re.split(r"[,\n;]", raw_models)
        candidate_items = [str(item) for item in split_items]

    normalized_models = [_normalize_model_id(model, provider) for model in candidate_items]
    return _dedupe_ordered(normalized_models)


def _model_optional_float(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def _request_reasoning_effort(
    model_record: Any,
    llm_settings: Any | None,
) -> str:
    """Prefer a task override, otherwise inherit the selected model default."""

    override = str(_read_setting(llm_settings, "reasoning_effort", "") or "").strip()
    if override and override.lower() not in {"default", "inherit", "model_default"}:
        return override
    if isinstance(model_record, dict):
        return str(model_record.get("default_reasoning_effort") or "").strip()
    return ""


def normalize_model_records(raw_models: Any, provider: str) -> list[dict[str, Any]]:
    """Normalize legacy string model IDs and current model-setting records."""
    raw_items = (
        raw_models if isinstance(raw_models, list) else re.split(r"[,\n;]", str(raw_models or ""))
    )
    records_by_id: dict[str, dict[str, Any]] = {}
    for item in raw_items:
        source = item if isinstance(item, dict) else {"id": item}
        model_id = _normalize_model_id(str(source.get("id") or ""), provider)
        if not model_id:
            continue
        record = default_model_record(model_id)
        temperature = _model_optional_float(source.get("default_temperature"))
        if temperature is not None and temperature <= 2.0:
            record["default_temperature"] = temperature
        record["default_reasoning_effort"] = str(
            source.get("default_reasoning_effort") or ""
        ).strip()
        for key in (
            "input_cost_per_million",
            "cached_input_cost_per_million",
            "output_cost_per_million",
        ):
            record[key] = _model_optional_float(source.get(key))
        records_by_id[model_id] = record
    return list(records_by_id.values())


def _coerce_provider_record(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None

    raw_id = str(item.get("id") or item.get("name") or "").strip()
    provider_id = _normalize_provider_id(raw_id)
    if not provider_id:
        return None

    explicit_provider = _normalize_provider_key(
        item.get("provider") or item.get("litellm_provider") or provider_id
    )

    if provider_id in BUILTIN_PROVIDER_CONFIGS:
        record = copy.deepcopy(BUILTIN_PROVIDER_CONFIGS[provider_id])
        models = normalize_model_records(item.get("models", []), record["provider"])
        if "models" in item:
            record["models"] = models
            record["models_explicit"] = True

        name = str(item.get("name") or "").strip()
        if name:
            record["name"] = name

        api_base = _normalize_base_url(item.get("api_base") or item.get("base_url") or "")
        if api_base:
            record["api_base"] = api_base

        # An empty name is an answer too: no variable is meant for this one.
        if item.get("api_key_env") is not None:
            record["api_key_env"] = str(item["api_key_env"]).strip()

        api_key = str(item.get("api_key") or "").strip()
        if api_key:
            record["api_key"] = api_key

        record["is_custom"] = False
        record["request_options"] = strip_output_limit_options(item.get("request_options"))
        return record

    api_base = _normalize_base_url(item.get("api_base") or item.get("base_url") or "")

    names = _names_provider(
        {"provider": explicit_provider, "api_base": api_base, "is_custom": True}
    )
    return {
        "id": provider_id,
        "name": str(item.get("name") or raw_id or provider_id).strip() or provider_id,
        "provider": explicit_provider or "openai",
        "api_base": api_base,
        "api_key_env": str(item.get("api_key_env") or "").strip(),
        "api_key": str(item.get("api_key") or "").strip(),
        "is_custom": True,
        "models": normalize_model_records(item.get("models", []), names),
        "models_explicit": True,
        "request_options": strip_output_limit_options(item.get("request_options")),
        "network_reach": item.get("network_reach"),
    }


def get_provider_configs(llm_settings: Any | None = None) -> list[dict[str, Any]]:
    builtins: dict[str, dict[str, Any]] = {
        provider_id: copy.deepcopy(config)
        for provider_id, config in BUILTIN_PROVIDER_CONFIGS.items()
    }

    custom_configs: dict[str, dict[str, Any]] = {}
    raw_provider_configs = _read_setting(llm_settings, "provider_configs", [])
    if isinstance(raw_provider_configs, list):
        for item in raw_provider_configs:
            record = _coerce_provider_record(item)
            if record is None:
                continue

            provider_id = record["id"]
            if provider_id in builtins and not record.get("is_custom", False):
                builtins[provider_id] = record
            elif provider_id not in builtins:
                custom_configs[provider_id] = record

    ordered_providers: list[dict[str, Any]] = [
        builtins[provider_id] for provider_id in BUILTIN_PROVIDER_ORDER if provider_id in builtins
    ]

    sorted_custom = sorted(
        custom_configs.values(),
        key=lambda item: str(item.get("name") or item.get("id") or "").lower(),
    )

    for provider in ordered_providers + sorted_custom:
        provider_key = _normalize_provider_key(provider.get("provider"))
        if not provider_key:
            provider_key = "openai"
        provider["provider"] = provider_key

        provider["api_base"] = _normalize_base_url(provider.get("api_base"))
        provider["api_key_env"] = str(provider.get("api_key_env") or "").strip()
        provider["api_key"] = str(provider.get("api_key") or "").strip()
        provider["request_options"] = strip_output_limit_options(provider.get("request_options"))

        models = normalize_model_records(provider.get("models", []), _names_provider(provider))
        if models:
            provider["models"] = models
        elif provider["id"] in BUILTIN_PROVIDER_CONFIGS and not provider.get(
            "models_explicit", False
        ):
            provider["models"] = copy.deepcopy(BUILTIN_PROVIDER_CONFIGS[provider["id"]]["models"])
        else:
            provider["models"] = []

    return ordered_providers + sorted_custom


def normalize_default_model(model_name: str | None) -> str:
    normalized = str(model_name or "").strip()
    if not normalized or normalized == "default":
        return DEFAULT_LITELLM_MODEL
    return normalized


def _resolve_api_key(provider_config: dict[str, Any]) -> str:
    """Prefer the key that was saved for this provider to the computer's own."""
    explicit = str(provider_config.get("api_key") or "").strip()
    if explicit:
        return explicit
    api_key_env = str(provider_config.get("api_key_env") or "").strip()
    return os.getenv(api_key_env, "").strip() if api_key_env else ""


def _common_provider_env(provider_key: str) -> str:
    return COMMON_PROVIDER_API_KEY_ENVS.get(_normalize_provider_key(provider_key), "")


def _common_provider_api_key(provider_key: str) -> str:
    env_name = _common_provider_env(provider_key)
    return os.getenv(env_name, "").strip() if env_name else ""


def _is_text_model(model_id: str) -> bool:
    lowered = model_id.lower()
    if not lowered:
        return False

    for keyword in NON_TEXT_MODEL_KEYWORDS:
        if keyword in lowered:
            return False

    return True


def _normalize_detected_models(models: list[str], provider: str) -> list[str]:
    normalized_models: list[str] = []
    for model in models:
        model_id = _normalize_model_id(model, provider)
        if model_id and _is_text_model(model_id):
            normalized_models.append(model_id)
    return _dedupe_ordered(normalized_models)


def _models_endpoint(api_base: str, provider: str = "") -> str:
    normalized = _normalize_base_url(api_base)
    if provider == "ollama":
        if normalized.lower().endswith("/api/tags"):
            return normalized
        if normalized.lower().endswith("/api"):
            return f"{normalized}/tags"
        return f"{normalized}/api/tags"
    if normalized.lower().endswith("/models"):
        return normalized
    return f"{normalized}/models"


def _with_query_params(url: str, params: dict[str, str]) -> str:
    parts = urlsplit(url)
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in params
    ]
    query.extend(params.items())
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _first_models_page_url(endpoint: str, provider: str) -> str:
    if provider == "anthropic":
        return _with_query_params(endpoint, {"limit": "1000"})
    if provider == "gemini":
        return _with_query_params(endpoint, {"pageSize": "1000"})
    return endpoint


def _next_models_page_url(endpoint: str, provider: str, payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    if provider == "gemini":
        token = payload.get("nextPageToken")
        if isinstance(token, str) and token.strip():
            return _with_query_params(endpoint, {"pageSize": "1000", "pageToken": token.strip()})
        return ""
    if provider == "anthropic":
        if payload.get("has_more") is True:
            last_id = payload.get("last_id")
            if isinstance(last_id, str) and last_id.strip():
                return _with_query_params(endpoint, {"limit": "1000", "after_id": last_id.strip()})
    return ""


def _model_discovery_headers(provider: str, api_key: str) -> dict[str, str]:
    headers = {
        "Accept": "application/json",
        "User-Agent": "Pandrator/model-discovery",
    }
    if not api_key:
        return headers
    if provider == "gemini":
        headers["x-goog-api-key"] = api_key
    elif provider == "anthropic":
        headers["x-api-key"] = api_key
        headers["anthropic-version"] = "2023-06-01"
    else:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _models_from_endpoint_payload(payload: Any) -> list[str]:
    rows: Any
    if isinstance(payload, list):
        rows = payload
    elif isinstance(payload, dict):
        rows = payload.get("data")
        if not isinstance(rows, list):
            rows = payload.get("models")
    else:
        rows = None
    if not isinstance(rows, list):
        raise ValueError("the response did not contain a model list")

    models: list[str] = []
    for row in rows:
        if isinstance(row, str):
            model_id = row
        elif isinstance(row, dict):
            model_id = row.get("id") or row.get("name") or row.get("model")
        else:
            continue
        normalized = str(model_id or "").strip()
        if normalized:
            models.append(normalized)
    return models


@contextmanager
def _within_reach(provider_config: dict[str, Any] | None, api_base: str) -> Iterator[None]:
    """Keep a call to the addresses its workspace may use.

    The connection brings them along, as its calls are made in several threads.
    """
    reach = (provider_config or {}).get("network_reach")
    if not isinstance(reach, NetworkReach):
        yield
        return
    if api_base:
        reach.require_url(api_base)
    with network_reach_scope(reach):
        yield


def _refused_address(error: BaseException) -> AddressNotAllowed | None:
    """The refusal inside an error that LiteLLM or its client made of it."""
    current: BaseException | None = error
    for _depth in range(20):
        if current is None or isinstance(current, AddressNotAllowed):
            return current
        current = current.__cause__ or current.__context__
    return None


def _discover_models_at_configured_endpoint(
    *,
    api_base: str,
    api_key: str,
    provider: str,
) -> tuple[list[str], str]:
    endpoint = _models_endpoint(api_base, provider)
    _get_litellm_clients()
    client = getattr(_litellm_module, "module_level_client", None)
    if client is None:
        raise RuntimeError(_litellm_unavailable_message("HTTP"))

    models: list[str] = []
    page_url = _first_models_page_url(endpoint, provider)
    seen_urls: set[str] = set()
    for _page in range(100):
        if not page_url or page_url in seen_urls:
            break
        seen_urls.add(page_url)
        response = client.get(
            url=page_url,
            headers=_model_discovery_headers(provider, api_key),
            follow_redirects=True,
            timeout=30,
        )
        status_code = int(getattr(response, "status_code", 0) or 0)
        if status_code < 200 or status_code >= 300:
            content_type = str(
                (getattr(response, "headers", {}) or {}).get("content-type", "")
            ).split(";", 1)[0]
            detail = f"HTTP {status_code}" if status_code else "an invalid HTTP response"
            if content_type:
                detail += f" ({content_type})"
            raise RuntimeError(detail)
        try:
            payload = response.json()
        except Exception as error:
            raise ValueError("the response was not valid JSON") from error
        models.extend(_models_from_endpoint_payload(payload))
        page_url = _next_models_page_url(endpoint, provider, payload)
    return models, endpoint


def discover_provider_models(
    provider_config: dict[str, Any],
) -> ModelDiscoveryResult:
    fallback_models = _parse_models(
        provider_config.get("models", []),
        _names_provider(provider_config),
    )
    provider = _normalize_provider_key(provider_config.get("provider"))
    if not provider:
        return ModelDiscoveryResult(
            models=tuple(fallback_models),
            source="preserved",
            warning=(
                "The provider adapter is blank, so the existing model catalogue was preserved."
            ),
        )

    api_base = _normalize_base_url(provider_config.get("api_base"))
    api_key = _resolve_api_key(provider_config)
    if api_base:
        endpoint = _models_endpoint(api_base, provider)
        try:
            with _within_reach(provider_config, api_base):
                discovered_models, endpoint = _discover_models_at_configured_endpoint(
                    api_base=api_base,
                    api_key=api_key,
                    provider=provider,
                )
        except Exception as error:
            logging.warning(
                "Model discovery failed at configured endpoint '%s': %s",
                endpoint,
                error,
            )
            return ModelDiscoveryResult(
                models=tuple(fallback_models),
                source="preserved",
                endpoint=endpoint,
                warning=(
                    f"Could not refresh models from {endpoint}: {str(error).rstrip('.')}. "
                    "Existing and manually added models were preserved."
                ),
            )
        normalized = _normalize_detected_models(discovered_models, _names_provider(provider_config))
        if normalized:
            return ModelDiscoveryResult(
                models=tuple(normalized),
                source="endpoint",
                endpoint=endpoint,
            )
        return ModelDiscoveryResult(
            models=tuple(fallback_models),
            source="preserved",
            endpoint=endpoint,
            warning=(
                f"{endpoint} returned no usable text models. "
                "Existing and manually added models were preserved."
            ),
        )

    _, get_valid_models = _get_litellm_clients()
    if get_valid_models is None:
        return ModelDiscoveryResult(
            models=tuple(fallback_models),
            source="preserved",
            warning=(
                "LiteLLM's provider catalogue is unavailable. "
                "Existing and manually added models were preserved."
            ),
        )

    try:
        discovered_models = get_valid_models(
            check_provider_endpoint=False,
            custom_llm_provider=provider,
            api_key=api_key or None,
            api_base=None,
        )
    except Exception as error:
        logging.warning(
            "LiteLLM provider catalogue lookup failed for '%s': %s",
            provider,
            error,
        )
        return ModelDiscoveryResult(
            models=tuple(fallback_models),
            source="preserved",
            warning=(
                f"Could not load LiteLLM's {provider} model catalogue. "
                "Existing and manually added models were preserved."
            ),
        )

    normalized = _normalize_detected_models(
        [str(model) for model in discovered_models],
        provider,
    )
    if normalized:
        return ModelDiscoveryResult(
            models=tuple(normalized),
            source="provider_catalog",
        )
    return ModelDiscoveryResult(
        models=tuple(fallback_models),
        source="preserved",
        warning=(
            f"LiteLLM's {provider} catalogue returned no usable text models. "
            "Existing and manually added models were preserved."
        ),
    )


def _provider_models_for_catalog(provider_config: dict[str, Any]) -> list[str]:
    provider = _names_provider(provider_config)
    models = _parse_models(provider_config.get("models", []), provider)
    if models:
        return models

    provider_id = str(provider_config.get("id") or "").strip().lower()
    if provider_id in BUILTIN_PROVIDER_CONFIGS and not provider_config.get(
        "models_explicit", False
    ):
        return _parse_models(BUILTIN_PROVIDER_CONFIGS[provider_id]["models"], provider)

    return []


def _find_model_record(
    provider_config: dict[str, Any] | None, model_id: str
) -> dict[str, Any] | None:
    if not provider_config:
        return None
    provider = _names_provider(provider_config)
    normalized_id = _normalize_model_id(model_id, provider)
    for record in normalize_model_records(provider_config.get("models", []), provider):
        if record["id"] == normalized_id:
            return record
    return None


def _infer_provider_for_unprefixed_model(
    model_id: str,
    provider_configs: list[dict[str, Any]],
) -> str:
    normalized_model_id = str(model_id or "").strip()
    if not normalized_model_id:
        return ""

    matching_providers: list[str] = []
    for provider in provider_configs:
        if provider.get("is_custom", False):
            continue

        provider_models = _provider_models_for_catalog(provider)
        if normalized_model_id in provider_models:
            matching_providers.append(str(provider.get("provider") or ""))

    unique_matches = list({provider for provider in matching_providers if provider})
    if len(unique_matches) == 1:
        return unique_matches[0]

    lowered = normalized_model_id.lower()
    if lowered.startswith("claude"):
        return "anthropic"
    if lowered.startswith("gemini"):
        return "gemini"
    if lowered.startswith(("gpt", "o1", "o3", "o4")):
        return "openai"

    return ""


def _provider_key_for_resolved_model(model_name: str) -> str:
    normalized_model = str(model_name or "").strip()
    if "/" not in normalized_model:
        return ""

    prefix, _remainder = normalized_model.split("/", 1)
    return _normalize_provider_key(prefix)


def _builtin_provider_config_for_key(
    provider_configs: list[dict[str, Any]],
    provider_key: str,
) -> dict[str, Any] | None:
    normalized_provider_key = _normalize_provider_key(provider_key)
    if not normalized_provider_key:
        return None

    for provider in provider_configs:
        if provider.get("is_custom", False):
            continue
        provider_id = str(provider.get("id") or "").strip()
        configured_provider_key = _normalize_provider_key(provider.get("provider"))
        if (
            provider_id == normalized_provider_key
            or configured_provider_key == normalized_provider_key
        ):
            return provider

    return None


def _resolve_model_request_details(
    model_name: str | None,
    llm_settings: Any | None,
) -> dict[str, Any]:
    configured_default = normalize_default_model(
        _read_setting(llm_settings, "default_model", DEFAULT_LITELLM_MODEL)
    )
    normalized_model = (model_name or "").strip()
    if not normalized_model or normalized_model == "default":
        normalized_model = configured_default

    provider_configs = get_provider_configs(llm_settings)
    providers_by_id = {
        str(provider.get("id") or "").strip(): provider for provider in provider_configs
    }
    custom_provider_ids = {
        provider_id
        for provider_id, provider in providers_by_id.items()
        if provider.get("is_custom", False)
    }

    custom_provider_id = ""

    if normalized_model.startswith("custom:"):
        remainder = normalized_model[len("custom:") :].strip()
        custom_provider_id, separator, endpoint_model = remainder.partition("/")
        custom_provider_id = custom_provider_id.strip()
        if not separator or not custom_provider_id or not endpoint_model.strip():
            raise ValueError("Custom provider model must use custom:<provider>/<model>.")
        normalized_model = endpoint_model.strip()

    if not custom_provider_id and "@" in normalized_model:
        model_part, endpoint_suffix = normalized_model.rsplit("@", 1)
        endpoint_suffix = endpoint_suffix.strip()
        if endpoint_suffix in custom_provider_ids:
            custom_provider_id = endpoint_suffix
            normalized_model = model_part.strip()

    if not custom_provider_id and "/" in normalized_model:
        prefix, remainder = normalized_model.split("/", 1)
        if prefix in custom_provider_ids and remainder.strip():
            custom_provider_id = prefix
            normalized_model = remainder.strip()

    request_overrides: dict[str, Any] = {}
    if custom_provider_id:
        provider = providers_by_id.get(custom_provider_id)
        if provider is None or not provider.get("is_custom", False):
            raise ValueError(f"Custom provider '{custom_provider_id}' is not configured.")

        if not normalized_model or normalized_model == "<model-id>":
            raise ValueError(
                f"Custom provider '{custom_provider_id}' does not have a concrete model selected."
            )

        custom_provider_key = _normalize_provider_key(provider.get("provider")) or "openai"
        custom_model_id = _normalize_model_id(normalized_model, _names_provider(provider))
        if not custom_model_id:
            raise ValueError(
                f"Custom provider '{custom_provider_id}' has an invalid model identifier."
            )

        # "openai/" chooses the language that is spoken; the server gets all that follows it.
        # A maker in the model's own name must not choose another one.
        resolved_model = (
            f"openai/{custom_model_id}"
            if custom_provider_key == "openai"
            else _to_litellm_model_name(custom_provider_key, custom_model_id)
        )
        api_base = str(provider.get("api_base") or "").strip()
        if custom_provider_key == "openai" and not api_base:
            raise ValueError(f"Custom provider '{custom_provider_id}' is missing an API base URL.")

        request_overrides.update(provider_request_options(provider.get("request_options")))

        litellm_api_base = _litellm_api_base(custom_provider_key, api_base)
        if litellm_api_base:
            request_overrides["api_base"] = litellm_api_base

        resolved_api_key = _resolve_api_key(provider)
        if custom_provider_key == "vertex_ai":
            if resolved_api_key and "vertex_credentials" not in request_overrides:
                request_overrides["vertex_credentials"] = resolved_api_key
        elif custom_provider_key in COMMON_PROVIDER_API_KEY_ENVS:
            # Without a key LiteLLM would take the usual variable by itself.
            request_overrides["api_key"] = resolved_api_key or PLACEHOLDER_API_KEY
        elif resolved_api_key:
            request_overrides["api_key"] = resolved_api_key

        return {
            "model": resolved_model,
            "request_overrides": request_overrides,
            "provider_config": provider,
            "model_record": _find_model_record(provider, custom_model_id),
            "provider_key": custom_provider_key,
            "is_custom": True,
        }

    if "/" not in normalized_model:
        inferred_provider = _infer_provider_for_unprefixed_model(
            normalized_model,
            provider_configs,
        )
        if inferred_provider:
            normalized_model = _to_litellm_model_name(inferred_provider, normalized_model)

    provider_key = _provider_key_for_resolved_model(normalized_model)
    provider_config = _builtin_provider_config_for_key(provider_configs, provider_key)
    request_overrides.update(
        provider_request_options(
            provider_config.get("request_options") if provider_config else None
        )
    )
    provider_api_base = (
        _litellm_api_base(provider_key, provider_config.get("api_base")) if provider_config else ""
    )
    if provider_api_base:
        request_overrides["api_base"] = provider_api_base
    resolved_api_key = (
        _resolve_api_key(provider_config)
        if provider_config
        else _common_provider_api_key(provider_key)
    )
    if provider_key == "vertex_ai" and resolved_api_key:
        request_overrides.setdefault("vertex_credentials", resolved_api_key)
    elif resolved_api_key:
        request_overrides["api_key"] = resolved_api_key
    elif provider_config and not provider_config.get("api_key_env"):
        # No variable is meant for this one, and without a key LiteLLM would
        # take the usual variable by itself.
        if provider_key in COMMON_PROVIDER_API_KEY_ENVS:
            request_overrides["api_key"] = PLACEHOLDER_API_KEY

    return {
        "model": normalized_model,
        "request_overrides": request_overrides,
        "provider_config": provider_config,
        "model_record": _find_model_record(provider_config, normalized_model),
        "provider_key": provider_key,
        "is_custom": False,
    }


def _extract_choice_content(response_data: Any) -> str:
    if response_data is None:
        return ""

    if hasattr(response_data, "model_dump"):
        payload = response_data.model_dump()
    elif isinstance(response_data, dict):
        payload = response_data
    else:
        payload = {}

    choices = payload.get("choices", []) if isinstance(payload, dict) else []
    if not choices:
        return ""

    first_choice = choices[0] if isinstance(choices[0], dict) else {}
    message = first_choice.get("message", {}) if isinstance(first_choice, dict) else {}
    content = message.get("content", "") if isinstance(message, dict) else ""

    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text":
                    parts.append(str(item.get("text", "")))
                elif "text" in item:
                    parts.append(str(item.get("text", "")))
            elif item is not None:
                parts.append(str(item))
        return "".join(parts)

    return str(content or "")


def _response_payload(response_data: Any) -> dict[str, Any]:
    if response_data is None:
        return {}
    if isinstance(response_data, dict):
        return response_data
    if hasattr(response_data, "model_dump"):
        try:
            payload = response_data.model_dump(mode="json")
        except TypeError:
            payload = response_data.model_dump()
        return payload if isinstance(payload, dict) else {}
    if hasattr(response_data, "dict"):
        payload = response_data.dict()
        return payload if isinstance(payload, dict) else {}
    return {}


def _coerce_optional_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _extract_response_cost(response_data: Any, payload: dict[str, Any]) -> tuple[float | None, str]:
    hidden_params = getattr(response_data, "_hidden_params", None)
    if not isinstance(hidden_params, dict):
        hidden_params = payload.get("_hidden_params")
    if not isinstance(hidden_params, dict):
        hidden_params = {}

    # LiteLLM also answers 0 when it does not know the price of a model.
    response_cost = _coerce_optional_float(hidden_params.get("response_cost"))
    if response_cost:
        return response_cost, "litellm_hidden_params"

    usage = payload.get("usage")
    if isinstance(usage, dict):
        usage_cost = _coerce_optional_float(usage.get("cost"))
        if usage_cost is not None:
            return usage_cost, "response_usage"

    header_sources = [
        getattr(response_data, "_response_headers", None),
        hidden_params.get("additional_headers"),
    ]
    for headers in header_sources:
        if not isinstance(headers, dict):
            continue
        normalized_headers = {str(key).lower(): value for key, value in headers.items()}
        for key in (
            "x-litellm-response-cost",
            "llm_provider-x-litellm-response-cost",
        ):
            header_cost = _coerce_optional_float(normalized_headers.get(key))
            if header_cost is not None:
                return header_cost, "litellm_response_header"

    try:
        from litellm import completion_cost

        calculated_cost = _coerce_optional_float(completion_cost(completion_response=response_data))
    except Exception:
        calculated_cost = None
    if calculated_cost:
        return calculated_cost, "litellm_completion_cost"

    return None, ""


def _usage_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def normalize_usage_tokens(usage: dict[str, Any]) -> dict[str, Any]:
    normalized = copy.deepcopy(usage) if isinstance(usage, dict) else {}
    prompt_tokens = _usage_int(normalized.get("prompt_tokens") or normalized.get("input_tokens"))
    completion_tokens = _usage_int(
        normalized.get("completion_tokens") or normalized.get("output_tokens")
    )
    cached_candidates = [
        normalized.get("cache_read_input_tokens"),
        normalized.get("cached_input_tokens"),
    ]
    for details_key in ("prompt_tokens_details", "input_tokens_details", "token_details"):
        details = normalized.get(details_key)
        if isinstance(details, dict):
            cached_candidates.extend(
                [details.get("cached_tokens"), details.get("cache_read_input_tokens")]
            )
    cached_tokens = max((_usage_int(value) for value in cached_candidates), default=0)
    cached_tokens = min(prompt_tokens, cached_tokens) if prompt_tokens else cached_tokens
    normalized["prompt_tokens"] = prompt_tokens
    normalized["completion_tokens"] = completion_tokens
    normalized["cached_prompt_tokens"] = cached_tokens
    normalized["uncached_prompt_tokens"] = max(0, prompt_tokens - cached_tokens)
    normalized.setdefault("total_tokens", prompt_tokens + completion_tokens)
    return normalized


def _custom_model_cost(usage: dict[str, Any], model_record: dict[str, Any] | None) -> float | None:
    if not model_record:
        return None
    input_rate = _model_optional_float(model_record.get("input_cost_per_million"))
    output_rate = _model_optional_float(model_record.get("output_cost_per_million"))
    if input_rate is None or output_rate is None:
        return None
    cached_rate = _model_optional_float(model_record.get("cached_input_cost_per_million"))
    if cached_rate is None:
        cached_rate = input_rate
    normalized_usage = normalize_usage_tokens(usage)
    return round(
        (
            normalized_usage["uncached_prompt_tokens"] * input_rate
            + normalized_usage["cached_prompt_tokens"] * cached_rate
            + normalized_usage["completion_tokens"] * output_rate
        )
        / 1_000_000.0,
        12,
    )


def _extract_chat_completion_result(
    response_data: Any,
    requested_model: str = "",
    model_record: dict[str, Any] | None = None,
) -> ChatCompletionResult:
    payload = _response_payload(response_data)
    choices = payload.get("choices") if isinstance(payload.get("choices"), list) else []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    raw_message = choice.get("message")
    message = raw_message if isinstance(raw_message, dict) else {}
    raw_tool_calls = message.get("tool_calls") if isinstance(message, dict) else []
    tool_calls = [
        copy.deepcopy(item)
        for item in (raw_tool_calls if isinstance(raw_tool_calls, list) else [])
        if isinstance(item, dict)
    ]
    usage = payload.get("usage")
    usage = normalize_usage_tokens(usage if isinstance(usage, dict) else {})
    cost, cost_source = _extract_response_cost(response_data, payload)
    if cost is None:
        cost = _custom_model_cost(usage, model_record)
        if cost is not None:
            cost_source = "custom_model_pricing"
    return ChatCompletionResult(
        content=_extract_choice_content(response_data),
        model=str(payload.get("model") or requested_model or ""),
        usage=usage,
        cost=cost,
        cost_source=cost_source,
        response_id=str(payload.get("id") or ""),
        finish_reason=str(choice.get("finish_reason") or ""),
        # Keep the provider-normalized assistant message intact. Gemini 3
        # thought signatures live inside tool calls/extra_content and must be
        # returned verbatim on the following tool-result turn.
        assistant_message=copy.deepcopy(message),
        tool_calls=tool_calls,
    )


def chat_completion_with_metadata(
    messages: list[dict[str, Any]],
    model_name: str | None = None,
    llm_settings: Any | None = None,
    cancel_event: Any | None = None,
    retry_callback: Any | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any | None = None,
    *,
    before_request: Callable[[], None] | None = None,
    response_callback: Callable[[ChatCompletionResult], None] | None = None,
) -> ChatCompletionResult:
    """Runs a LiteLLM chat completion and preserves usage/cost metadata."""
    completion, _ = _get_litellm_clients()
    if completion is None:
        raise RuntimeError(_litellm_unavailable_message())

    try:
        details = _resolve_model_request_details(model_name, llm_settings)
        resolved_model = str(details["model"])
        _introduce_newer_claude_model(resolved_model)
        request_overrides = dict(details.get("request_overrides") or {})
    except ValueError as e:
        logging.error("Could not resolve LLM model '%s': %s", model_name, e)
        raise LLMRequestError(_redact_error_message(e, {})) from e

    timeout_setting = _read_setting(llm_settings, "request_timeout_seconds", 180)
    try:
        request_timeout = max(1, int(timeout_setting))
    except (TypeError, ValueError):
        request_timeout = 180

    request_payload: dict[str, Any] = {
        "model": resolved_model,
        "messages": messages,
        "timeout": request_timeout,
    }
    request_payload.update(request_overrides)
    # LiteLLM and its OpenAI client must not add hidden retries of their own.
    request_payload["max_retries"] = 0
    if tools:
        request_payload["tools"] = copy.deepcopy(tools)
        if tool_choice is not None:
            request_payload["tool_choice"] = copy.deepcopy(tool_choice)
    model_record = details.get("model_record")
    if isinstance(model_record, dict):
        temperature = _model_optional_float(model_record.get("default_temperature"))
        if temperature is not None and temperature <= 2.0:
            request_payload["temperature"] = temperature
    reasoning_effort = _request_reasoning_effort(model_record, llm_settings)
    if reasoning_effort:
        request_payload["reasoning_effort"] = reasoning_effort
    request_payload = strip_output_limit_options(request_payload)

    try:
        max_attempts = max(1, min(20, int(_read_setting(llm_settings, "llm_max_attempts", 5) or 5)))
    except (TypeError, ValueError):
        max_attempts = 5
    try:
        maximum_retry_delay = max(
            1.0,
            min(300.0, float(_read_setting(llm_settings, "llm_retry_max_delay_seconds", 90) or 90)),
        )
    except (TypeError, ValueError):
        maximum_retry_delay = 90.0
    try:
        base_retry_delay = max(
            0.1,
            min(30.0, float(_read_setting(llm_settings, "llm_retry_base_delay_seconds", 1) or 1)),
        )
    except (TypeError, ValueError):
        base_retry_delay = 1.0

    accumulated_cost = 0.0
    accumulated_cost_sources: list[str] = []
    accumulated_usage: dict[str, Any] = {}
    provider_response_count = 0
    last_error: BaseException | None = None
    timeout_failures = 0

    def partial_result() -> ChatCompletionResult | None:
        if provider_response_count <= 0:
            return None
        return completion_result_summary(
            model=resolved_model,
            cost=accumulated_cost,
            response_count=provider_response_count,
            cost_sources=accumulated_cost_sources,
            usage=accumulated_usage,
        )

    logging.info("LiteLLM chat request model=%s max_attempts=%d", resolved_model, max_attempts)
    for attempt in range(1, max_attempts + 1):
        if cancel_event is not None and cancel_event.is_set():
            logging.info(
                "LiteLLM chat request canceled before attempt %d/%d", attempt, max_attempts
            )
            raise interrupted_error(partial_result())
        error: BaseException | None = None
        cancelled_result: ChatCompletionResult | None = None
        if before_request is not None:
            before_request()
        try:
            with _within_reach(
                details.get("provider_config"), str(request_payload.get("api_base") or "")
            ):
                response = completion(**request_payload)
            result = _extract_chat_completion_result(
                response,
                requested_model=resolved_model,
                model_record=model_record if isinstance(model_record, dict) else None,
            )
        except Exception as caught:
            error = _refused_address(caught) or caught
        else:
            if response_callback is not None:
                response_callback(result)
            try:
                provider_response_count += 1
                for key, value in (result.usage or {}).items():
                    if isinstance(value, (int, float)):
                        accumulated_usage[key] = accumulated_usage.get(key, 0) + value
                if result.cost is not None:
                    accumulated_cost += float(result.cost)
                    if result.cost_source and result.cost_source not in accumulated_cost_sources:
                        accumulated_cost_sources.append(result.cost_source)
                if result.content or result.tool_calls:
                    result.usage = {
                        **accumulated_usage,
                        "provider_response_count": provider_response_count,
                    }
                    result.cost = accumulated_cost if accumulated_cost_sources else result.cost
                    result.cost_source = ",".join(accumulated_cost_sources) or result.cost_source
                    if cancel_event is not None and cancel_event.is_set():
                        cancelled_result = partial_result()
                    else:
                        return result
                else:
                    completion_details = result.usage.get("completion_tokens_details")
                    reasoning_tokens = (
                        _usage_int(completion_details.get("reasoning_tokens"))
                        if isinstance(completion_details, dict)
                        else 0
                    )
                    diagnostic = (
                        f"finish_reason={result.finish_reason or 'unknown'}, "
                        f"completion_tokens={_usage_int(result.usage.get('completion_tokens'))}, "
                        f"reasoning_tokens={reasoning_tokens}"
                    )
                    error = RuntimeError(
                        f"LiteLLM returned neither visible content nor a tool call ({diagnostic})."
                    )
            except Exception as caught:
                error = caught

        if cancelled_result is not None:
            raise interrupted_error(cancelled_result)
        assert error is not None
        last_error = error
        status = status_code_from_error(error)
        retryable = retryable_error(error)
        if is_timeout_error(error):
            timeout_failures += 1
            if timeout_failures > 1:
                retryable = False
        logging.warning(
            "LiteLLM chat attempt %d/%d failed%s: %s",
            attempt,
            max_attempts,
            f" (HTTP {status})" if status else "",
            _redact_error_message(error, request_payload),
        )
        if not retryable or attempt >= max_attempts:
            logging.error(
                "LiteLLM chat request failed after %d attempt(s): %s",
                attempt,
                _redact_error_message(error, request_payload),
            )
            break
        retry_after = retry_after_seconds(error)
        if retry_after > MAX_HONOURED_RETRY_AFTER_SECONDS:
            subject = "rate limit" if status == 429 else "Retry-After request"
            last_error = LLMRequestError(
                _redact_error_message(
                    rate_limit_wait_sentence(
                        retry_after,
                        MAX_HONOURED_RETRY_AFTER_SECONDS,
                        subject=subject,
                    ),
                    request_payload,
                ),
                status_code=status,
                result=partial_result(),
            )
            break
        delay = retry_delay_seconds(
            attempt,
            retry_after=retry_after,
            base_delay=base_retry_delay,
            maximum_delay=maximum_retry_delay,
        )
        if retry_callback is not None:
            retry_callback(attempt + 1, max_attempts, delay)
        logging.info(
            "Retrying LiteLLM chat request in %.1f seconds (attempt %d/%d)",
            delay,
            attempt + 1,
            max_attempts,
        )
        if not wait_for_retry(delay, cancel_event):
            logging.info("LiteLLM chat retry wait was canceled.")
            raise interrupted_error(partial_result())

    assert last_error is not None
    result = partial_result()
    if cancel_event is not None and cancel_event.is_set():
        raise interrupted_error(result)
    if isinstance(last_error, LLMRequestError):
        last_error.result = result
        raise last_error
    message = _redact_error_message(last_error, request_payload)
    raise LLMRequestError(
        message,
        status_code=status_code_from_error(last_error),
        result=result,
    ) from last_error
