"""Resolve and validate language support for the selected TTS route/model."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from typing import Any, cast

from . import tts_service_catalogue as catalogue
from .language_capabilities import (
    canonical_language_tag,
    language_decision,
    require_supported_language,
)
from .tts_language_support import tts_language_support
from .tts_model_lifecycle import (
    lifecycle_provider,
    model_lifecycle,
    request_address,
)

_KNOWN_PROVIDER_IDS = frozenset(
    {
        "audio_cpp",
        "azure",
        "chatterbox",
        "fishs2",
        "gemini",
        "kokoro",
        "kobold_qwen",
        "magpie",
        "openai",
        "silero",
        "vertex_ai",
        "voxcpm",
        "voxtral",
        "xtts",
        "elevenlabs",
    }
)
_CUSTOM_ADAPTERS = frozenset({"generic_json", "openai_compatible"})
_ADAPTER_PROVIDER_IDS = {
    "audio_cpp": "audio_cpp",
    "azure_speech": "azure",
    "elevenlabs_native": "elevenlabs",
}
_SELECTED_ENDPOINT_FIELDS = frozenset(
    {
        "id",
        "name",
        "adapter",
        "provider",
        "default_model",
        "api_base",
        "speech_path",
    }
)
_SELECTED_MODEL_CATALOG_FIELDS = frozenset({"model_catalog"})


def _lookup_selected_endpoint(
    settings: Mapping[str, Any],
    selector: str,
    cache: dict | None,
) -> dict[str, Any] | None:
    if cache is None:
        return cast(
            dict[str, Any] | None,
            catalogue.get_service_config(settings, selector, _cache=cache),
        )

    selected = cast(
        dict[str, Any] | None,
        catalogue.get_service_config(
            settings,
            selector,
            _cache=cache,
            _fields=_SELECTED_ENDPOINT_FIELDS,
        ),
    )
    if selected is None:
        return None

    provider_id, _native_route = _provider_identity(selected, selector)
    model_id = _selected_model(settings, selected, provider_id)
    if model_id:
        model_projection = catalogue.get_service_config(
            settings,
            selector,
            _cache=cache,
            _fields=_SELECTED_MODEL_CATALOG_FIELDS,
            _model_catalog_id=model_id,
        )
        if model_projection is not None:
            selected.update(model_projection)
    return selected


def _selected_endpoint(
    settings: Mapping[str, Any], endpoint: Mapping[str, Any] | None, cache: dict | None
) -> tuple[dict[str, Any], str]:
    if endpoint is not None:
        selected = dict(endpoint)
        return selected, str(selected.get("id") or selected.get("name") or "")

    service = str(settings.get("service") or settings.get("tts_service") or "XTTS")
    selected = _lookup_selected_endpoint(settings, service, cache)
    selected_id = str((selected or {}).get("id") or "")

    if selected is None:
        endpoint_name = str(settings.get("openai_audio_endpoint") or "").strip()
        if endpoint_name:
            selected = _lookup_selected_endpoint(settings, endpoint_name, cache)
            selected_id = str((selected or {}).get("id") or endpoint_name)

    if selected is None:
        # Custom OpenAI-compatible configurations are routed by the selected
        # endpoint, or by the same first configured endpoint as synthesis.
        candidate, _error = catalogue.resolve_openai_audio_endpoint(dict(settings), _cache=cache)
        if candidate is not None:
            selected = dict(candidate)
            selected_id = str(
                selected.get("id")
                or selected.get("name")
                or settings.get("openai_audio_endpoint")
                or ""
            )
    return dict(selected or {}), selected_id or service


def _provider_identity(endpoint: Mapping[str, Any], selector: str) -> tuple[str, str]:
    adapter = str(endpoint.get("adapter") or "").strip().casefold().replace("-", "_")
    raw_provider = str(endpoint.get("provider") or "").strip().casefold().replace("-", "_")
    endpoint_id = str(endpoint.get("id") or selector or "").strip().casefold().replace("-", "_")

    if adapter in _CUSTOM_ADAPTERS:
        # A generic transport does not prove which upstream company will
        # receive the request. Do not infer a provider from a URL or name.
        return adapter, adapter
    if adapter in _ADAPTER_PROVIDER_IDS:
        return _ADAPTER_PROVIDER_IDS[adapter], adapter
    if raw_provider in _KNOWN_PROVIDER_IDS:
        return raw_provider, adapter or raw_provider
    if endpoint_id in _KNOWN_PROVIDER_IDS:
        return endpoint_id, adapter or endpoint_id
    provider_id = adapter or endpoint_id or "unknown"
    return provider_id, adapter or provider_id


def _selected_model(
    settings: Mapping[str, Any], endpoint: Mapping[str, Any], provider_id: str
) -> str:
    if provider_id == "silero":
        model = (
            settings.get("silero_model")
            or settings.get("xtts_model")
            or settings.get("model")
            or endpoint.get("default_model")
            or catalogue.SILERO_DEFAULT_MODEL
        )
    elif provider_id == "elevenlabs":
        model = (
            settings.get("elevenlabs_model")
            or settings.get("xtts_model")
            or settings.get("model")
            or endpoint.get("default_model")
            or catalogue.ELEVENLABS_TTS_DEFAULT_MODEL
        )
    else:
        model = settings.get("xtts_model") or settings.get("model") or endpoint.get("default_model")
    return str(model or "").strip()


def _exact_catalogue_model(endpoint: Mapping[str, Any], model_id: str) -> dict[str, Any]:
    catalogue = endpoint.get("model_catalog")
    if not isinstance(catalogue, list):
        return {}
    return next(
        (
            dict(item)
            for item in catalogue
            if isinstance(item, Mapping) and item.get("id") == model_id
        ),
        {},
    )


# Every setting _selected_endpoint, _selected_model and
# resolve_openai_audio_endpoint read; the catalogue key covers the rest.
_LANGUAGE_SUPPORT_SETTING_KEYS = (
    "service",
    "tts_service",
    "openai_audio_endpoint",
    "audio_cpp_base_url",
    "silero_model",
    "elevenlabs_model",
    "xtts_model",
    "model",
)


def resolve_tts_language_support(
    settings: Mapping[str, Any],
    endpoint: Mapping[str, Any] | None = None,
    _service_config_cache: dict | None = None,
) -> dict[str, Any] | None:
    """Return portable language evidence for the selected TTS model, if known.

    Endpoint configuration is used only to identify the effective provider,
    model, route and the exact model-catalogue entry. It is never copied into
    the returned record.

    With no explicit endpoint and a request-local ``_service_config_cache``, the
    result is remembered for that cache only, keyed by every setting the lookup
    reads. A lookup that raises is never remembered.
    """

    if endpoint is not None or _service_config_cache is None:
        return _resolve_tts_language_support(settings, endpoint, _service_config_cache)

    cache_key = (
        "tts_language_support",
        catalogue._service_config_cache_key(settings, _service_config_cache),
        *(str(settings.get(name) or "") for name in _LANGUAGE_SUPPORT_SETTING_KEYS),
    )
    hit = _service_config_cache.get(cache_key)
    if hit is not None:
        return deepcopy(hit[0])
    support = _resolve_tts_language_support(settings, None, _service_config_cache)
    # The wrapper makes a None result a hit as well.
    _service_config_cache[cache_key] = (deepcopy(support),)
    return support


def _resolve_tts_language_support(
    settings: Mapping[str, Any],
    endpoint: Mapping[str, Any] | None,
    _service_config_cache: dict | None,
) -> dict[str, Any] | None:
    selected_endpoint, selector = _selected_endpoint(settings, endpoint, _service_config_cache)
    provider_id, native_route = _provider_identity(selected_endpoint, selector)
    model_id = _selected_model(settings, selected_endpoint, provider_id)
    if not model_id:
        return None

    if provider_id == "audio_cpp":
        from .audio_cpp_catalogue import package_metadata

        package = package_metadata(model_id)
        if package:
            by_operation = package.get("language_support_by_operation")
            tts_record = by_operation.get("tts") if isinstance(by_operation, Mapping) else None
            if not isinstance(tts_record, Mapping):
                raise ValueError(
                    f"audio.cpp package '{model_id}' has no text-to-speech request route."
                )
            return deepcopy(dict(tts_record))

    metadata = _exact_catalogue_model(selected_endpoint, model_id)
    discovery = (
        "provider_live" if metadata.get("language_discovery") == "provider_live" else "static"
    )
    return tts_language_support(
        provider_id,
        model_id,
        adapter=str(selected_endpoint.get("adapter") or ""),
        metadata=metadata,
        operation="tts",
        native_route=native_route,
        discovery=discovery,
    )


def selected_speech_route(settings: Mapping[str, Any]) -> tuple[str, str, str, str]:
    """The service, model, address and kind of service that a run with these settings uses."""
    endpoint, selector = _selected_endpoint(settings, None, None)
    identity, _route = _provider_identity(endpoint, selector)
    return (
        selector,
        _selected_model(settings, endpoint, identity),
        request_address(identity, endpoint),
        identity,
    )


def selected_tts_model_lifecycle(
    settings: Mapping[str, Any],
    _service_config_cache: dict | None = None,
) -> dict[str, Any] | None:
    """Return the provider's lifecycle record for the model a run would request."""
    endpoint, selector = _selected_endpoint(settings, None, _service_config_cache)
    identity, _route = _provider_identity(endpoint, selector)
    provider_id = lifecycle_provider(identity, request_address(identity, endpoint))
    if provider_id is None:
        return None
    model_id = catalogue._normalize_model_for_provider(
        _selected_model(settings, endpoint, identity), provider_id
    )
    return model_lifecycle(provider_id, model_id)


def _route_consumes_language(record: Mapping[str, Any]) -> bool:
    route = str(record.get("native_route") or "").casefold()
    return (
        route == "audio_cpp"
        or route.startswith("audio_cpp:")
        or route
        in {
            "silero",
            "silero_tts",
        }
    )


def tts_language_support_decision(
    settings: Mapping[str, Any],
    endpoint: Mapping[str, Any] | None = None,
    _service_config_cache: dict | None = None,
) -> dict[str, Any]:
    """Report the route's language and its support decision without raising.

    Readiness, plans and receipts disclose the decision; only generation enforces
    it through ``validate_tts_language``.
    """
    try:
        language = canonical_language_tag(
            settings.get("language") or settings.get("target_language"), allow_auto=True
        )
    except ValueError:
        # A stored tag that is not a language cannot be checked against the
        # model; generation refuses it through ``validate_tts_language``.
        return {"language": None, "decision": "unverified"}
    support = resolve_tts_language_support(
        settings,
        endpoint=endpoint,
        _service_config_cache=_service_config_cache,
    )
    return {
        "language": language,
        "decision": language_decision(support, language) if support else "unverified",
    }


def validate_tts_language(
    settings: Mapping[str, Any],
    endpoint: Mapping[str, Any] | None = None,
    _service_config_cache: dict | None = None,
) -> dict[str, Any]:
    """Validate the canonical language against exact selected-model evidence."""

    raw_language = settings.get("language") or settings.get("target_language")
    language = canonical_language_tag(raw_language, allow_auto=True)
    support = resolve_tts_language_support(
        settings,
        endpoint=endpoint,
        _service_config_cache=_service_config_cache,
    )
    if support is None:
        return {
            "language": language,
            "decision": "unverified",
            "language_support": None,
            "native_language": language,
        }

    decision = language_decision(support, language)
    require_supported_language(support, language)
    native_language = language
    if _route_consumes_language(support):
        aliases = support.get("request_aliases")
        if isinstance(aliases, Mapping):
            candidate = aliases.get(language)
            if isinstance(candidate, str) and candidate.strip():
                native_language = candidate
    return {
        "language": language,
        "decision": decision,
        "language_support": support,
        "native_language": native_language,
    }
