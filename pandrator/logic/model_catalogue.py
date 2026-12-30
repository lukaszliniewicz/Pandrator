"""Static, provider-neutral catalogue of TTS models known to Pandrator.

The catalogue describes models registered in Pandrator's defaults and provider
profiles. It never probes a provider, reports installation state, or includes
connection settings or credentials.
"""

from __future__ import annotations

import copy
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from .audio_cpp_catalogue import inventory as audio_cpp_inventory
from .audio_cpp_catalogue import package_metadata
from .model_measurements import measured
from .speech_capabilities import capabilities_for_endpoint_model, capabilities_for_model
from .tts_language_support import tts_language_support

_OPENAI_TTS_SOURCE = "https://developers.openai.com/api/docs/guides/text-to-speech"
_GEMINI_TTS_SOURCE = "https://ai.google.dev/gemini-api/docs/speech-generation"
_VERTEX_TTS_SOURCE = "https://docs.cloud.google.com/text-to-speech/docs/gemini-tts"
_VERTEX_38_TTS_SOURCE = (
    "https://docs.cloud.google.com/gemini-enterprise-agent-platform/models/text-to-speech/overview"
)
_ELEVENLABS_TTS_SOURCE = "https://elevenlabs.io/docs/overview/models"
_AZURE_TTS_SOURCE = "https://learn.microsoft.com/en-us/azure/ai-services/speech-service/mai-voices"

_OFFICIAL_PROVIDER_SOURCES = {
    "openai": [_OPENAI_TTS_SOURCE],
    "gemini": [_GEMINI_TTS_SOURCE],
    "vertex_ai": [_VERTEX_TTS_SOURCE],
    "elevenlabs": [_ELEVENLABS_TTS_SOURCE],
}
_KNOWN_GEMINI_MODELS = {
    "gemini-3.8-flash-tts",
    "gemini-3.8-flash-lite-tts",
    "gemini-3.1-flash-tts-preview",
    "gemini-2.5-flash-preview-tts",
    "gemini-2.5-pro-preview-tts",
    "gemini-2.5-flash-tts",
    "gemini-2.5-flash-lite-preview-tts",
    "gemini-2.5-pro-tts",
}
_KNOWN_ELEVENLABS_MODELS = {
    "eleven_v4": {
        "label": "Eleven v4",
        "description": "Expressive speech with inline audio tags and short before/after text context over the dialogue API.",
    },
    "eleven_v4_turbo": {
        "label": "Eleven v4 Turbo",
        "description": "Realtime expressive speech over the dialogue WebSocket API; Pandrator saves the completed stream as an audio take.",
    },
    "eleven_v3": {
        "label": "Eleven v3",
        "description": "Expressive speech generation with inline audio tags.",
    },
    "eleven_multilingual_v2": {
        "label": "Eleven Multilingual v2",
        "description": "Natural-sounding multilingual speech for consistent, long-form generation.",
    },
    "eleven_flash_v2_5": {
        "label": "Eleven Flash v2.5",
        "description": "Low-latency speech generation across 32 languages.",
    },
    "eleven_turbo_v2_5": {
        "label": "Eleven Turbo v2.5",
        "description": "Deprecated low-latency speech model; upstream recommends Eleven Flash v2.5.",
    },
}
_AZURE_SPEECH_ADAPTER = "azure_speech"
_AUDIO_CPP_ADAPTER = "audio_cpp"
_ELEVENLABS_ADAPTER = "elevenlabs_native"
_IMPLEMENTED_CAPABILITIES = {
    "prebuilt_voices",
    "voice_cloning",
    "voice_design",
    "instructions",
    "emotion_control",
    "vocal_events",
    "semantic_context",
    "acoustic_context",
    "multilingual",
}
_NON_MODEL_REQUEST_SELECTORS = {
    ("kobold_qwen", "Prebuilt Voices"),
    ("kobold_qwen", "Voice Cloning"),
    ("voxtral", "auto"),
    ("voxtral", "gguf"),
    ("voxtral", "bf16"),
    ("pandrator-voxtral-fastapi", "auto"),
    ("pandrator-voxtral-fastapi", "gguf"),
    ("pandrator-voxtral-fastapi", "bf16"),
    ("pandrator-kobold-qwen-fastapi", "qwen3-tts"),
    ("qwen3-second-state", "qwen3-tts"),
    ("chatterbox-travisvn", "chatterbox-tts-1"),
    ("cosyvoice-jianchang512", "tts-1"),
    ("open-unified-tts", "tts-1"),
    ("kokoro", "tts-1"),
    ("kokoro", "tts-1-hd"),
    ("kokoro", "gpt-4o-mini-tts"),
}
_REQUEST_MODEL_ALIASES: dict[tuple[str, str], tuple[str, ...]] = {
    ("voxcpm", "openbmb/VoxCPM2"): ("voxcpm2",),
    ("pandrator-voxcpm-fastapi", "openbmb/VoxCPM2"): ("voxcpm2",),
    ("pandrator-fishs2-fastapi", "fishaudio/s2-pro"): (
        "fishs2",
        "fish-s2",
        "s2-pro",
    ),
}


def _capability_notes(*values: Any) -> list[str]:
    notes: list[str] = []
    for value in values:
        if not isinstance(value, (list, tuple)):
            continue
        for item in value:
            if not isinstance(item, str):
                continue
            note = item.strip()
            normalized = note.casefold()
            if not note or any(
                marker in normalized
                for marker in ("http://", "https://", "api_key", "api key", "base_url", "secret")
            ):
                continue
            notes.append(note)
    return list(dict.fromkeys(notes))


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return list(dict.fromkeys(str(item).strip() for item in value if str(item).strip()))


def _model_metadata(profile: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    catalog = profile.get("model_catalog")
    if not isinstance(catalog, list):
        return {}
    return {
        str(item["id"]): copy.deepcopy(item)
        for item in catalog
        if isinstance(item, dict) and isinstance(item.get("id"), str)
    }


def _profile_identity(
    profile: Mapping[str, Any], default_provider_ids: set[str]
) -> tuple[str, str, str]:
    profile_id = str(profile.get("id") or "").strip()
    adapter = str(profile.get("adapter") or "").strip()
    if adapter == _AZURE_SPEECH_ADAPTER:
        return "azure", str(profile.get("name") or "Azure Speech"), "commercial"
    if profile_id in default_provider_ids:
        return (
            profile_id,
            str(profile.get("name") or profile_id),
            "",
        )
    kind = str(profile.get("kind") or "custom").strip() or "custom"
    return profile_id, str(profile.get("name") or profile_id), kind


def _profile_rows(
    profiles: list[dict[str, Any]], default_provider_ids: set[str]
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    providers: dict[str, dict[str, Any]] = {}
    metadata: dict[tuple[str, str], dict[str, Any]] = {}
    for profile in profiles:
        if not isinstance(profile, dict):
            continue
        if str(profile.get("adapter") or "") == _AUDIO_CPP_ADAPTER:
            # The pinned audio.cpp inventory below is the single source for
            # those package rows; the endpoint profile is only a connection.
            continue
        provider_id, name, kind = _profile_identity(profile, default_provider_ids)
        if not provider_id:
            continue
        provider = providers.setdefault(
            provider_id,
            {"id": provider_id, "name": name, "kind": kind},
        )
        # A canonical default config owns its stable provider name and kind.
        if provider_id not in default_provider_ids and kind:
            provider["kind"] = kind

        model_catalog = _model_metadata(profile)
        model_ids = _string_list(profile.get("models"))
        model_ids.extend(model for model in model_catalog if model not in model_ids)
        default_model = str(profile.get("default_model") or "").strip()
        if default_model and default_model not in model_ids:
            model_ids.append(default_model)

        source_url = str(profile.get("source_url") or "").strip()
        all_voice_metadata = profile.get("voice_metadata")
        for model_id in model_ids:
            key = (provider_id, model_id)
            row = metadata.setdefault(key, {})
            explicit = model_catalog.get(model_id, {})
            row["_adapter"] = str(profile.get("adapter") or "")
            for field in (
                "label",
                "name",
                "family",
                "family_label",
                "category",
                "description",
                "voice_mode",
                "supported_languages",
                "capabilities",
                "pandrator_features",
                "upstream_features",
                "recommended_for",
                "license",
                "package_availability",
            ):
                if field in explicit:
                    row[field] = copy.deepcopy(explicit[field])
            profile_modes = profile.get("model_voice_modes")
            if isinstance(profile_modes, Mapping) and model_id in profile_modes:
                row.setdefault("voice_mode", str(profile_modes[model_id] or ""))
            row_sources = _string_list(explicit.get("sources"))
            if not row_sources and explicit.get("source_url"):
                row_sources = _string_list([explicit["source_url"]])
            if not row_sources and source_url:
                row_sources = [source_url]
            if row_sources:
                row["sources"] = list(dict.fromkeys([*row.get("sources", []), *row_sources]))
            if (
                str(profile.get("adapter") or "") == _AZURE_SPEECH_ADAPTER
                and profile.get("supports_prebuilt_voices") is True
            ):
                row.setdefault("voice_mode", "prebuilt")
            if isinstance(all_voice_metadata, dict):
                model_voices = {
                    key: copy.deepcopy(value)
                    for key, value in all_voice_metadata.items()
                    if isinstance(value, dict) and value.get("model") == model_id
                }
                if model_voices:
                    row["voice_metadata"] = model_voices
            if model_id == default_model and not row.get("recommended_for"):
                row["recommended_for"] = "Default starting model"
    return providers, metadata


def _normalized_voice_mode(
    model_id: str,
    model_metadata: Mapping[str, Any],
    config: Mapping[str, Any] | None,
    *,
    allow_provider_defaults: bool,
) -> str:
    explicit = str(model_metadata.get("voice_mode") or "").strip()
    if explicit:
        return explicit

    if config is None:
        return "unknown"
    modes = config.get("model_voice_modes")
    if isinstance(modes, Mapping) and model_id in modes:
        mode = str(modes[model_id] or "").strip()
        if mode:
            return mode

    # Only the canonical model IDs in _default_service_configs() reach this
    # fallback. Arbitrary provider profiles must state per-model metadata.
    if not allow_provider_defaults:
        return "unknown"
    supports_prebuilt = config.get("supports_prebuilt_voices")
    supports_cloning = config.get("supports_voice_cloning")
    has_prebuilt = supports_prebuilt is True
    has_cloning = supports_cloning is True
    if has_prebuilt and has_cloning:
        return "hybrid"
    if has_prebuilt:
        return "prebuilt"
    if has_cloning:
        return "cloning"
    return "unknown"


def _feature_capabilities(
    model_id: str,
    *,
    provider_id: str,
    adapter: str,
    family: str,
    voice_mode: str,
    model_metadata: Mapping[str, Any],
    config: Mapping[str, Any] | None,
    allow_provider_defaults: bool,
) -> tuple[list[str], dict[str, Any], dict[str, Any], dict[str, Any]]:
    control_profile = capabilities_for_endpoint_model(
        model_id,
        config or {"adapter": adapter, "provider": provider_id},
        family=family,
        voice_mode=voice_mode,
    )

    capabilities = set(_string_list(model_metadata.get("capabilities"))) & _IMPLEMENTED_CAPABILITIES
    capabilities.difference_update(
        {
            "prebuilt_voices",
            "voice_cloning",
            "instructions",
            "emotion_control",
            "voice_design",
            "vocal_events",
            "semantic_context",
            "acoustic_context",
        }
    )
    if voice_mode in {"prebuilt", "hybrid"}:
        capabilities.add("prebuilt_voices")
    if voice_mode in {"cloning", "optional_cloning", "hybrid"}:
        capabilities.add("voice_cloning")
    if control_profile.get("instructions") not in {None, "", "none"}:
        capabilities.add("instructions")
    emotion = control_profile.get("emotion")
    if isinstance(emotion, Mapping) and emotion.get("mode") not in {None, "", "none"}:
        capabilities.add("emotion_control")
    if control_profile.get("voice_design") is True:
        capabilities.add("voice_design")

    if control_profile.get("event_tags"):
        capabilities.add("vocal_events")
    if control_profile.get("semantic_context") not in {None, "", "none"}:
        capabilities.add("semantic_context")

    # Preserve only feature claims explicitly attached to this model or
    # backed by one of the canonical provider documentation profiles.
    upstream = model_metadata.get("upstream_features")
    if isinstance(upstream, dict):
        upstream_features = copy.deepcopy(upstream)
    else:
        upstream_features = {}
        if (provider_id == "openai" and model_id.startswith("gpt-4o-mini-tts")) or (
            provider_id in {"gemini", "vertex_ai"} and model_id in _KNOWN_GEMINI_MODELS
        ):
            upstream_features.update(instructions=True, emotion_control=True)
            if provider_id in {"gemini", "vertex_ai"} and model_id in {
                "gemini-3.8-flash-tts",
                "gemini-3.8-flash-lite-tts",
            }:
                upstream_features.update(voice_design=True, voice_cloning=True)
        elif provider_id == "azure" and adapter == _AZURE_SPEECH_ADAPTER:
            voice_metadata = model_metadata.get("voice_metadata")
            if isinstance(voice_metadata, dict) and any(
                isinstance(value, dict) and value.get("styles") for value in voice_metadata.values()
            ):
                upstream_features["emotion_control"] = True

    pandrator = model_metadata.get("pandrator_features")
    pandrator_features: dict[str, Any]
    if isinstance(pandrator, dict):
        pandrator_features = copy.deepcopy(pandrator)
    else:
        pandrator_features = {}
    pandrator_features.setdefault("speech_generation", "request_supported")
    pandrator_features["instructions"] = control_profile.get("instructions", "none")
    pandrator_features["voice_design"] = (
        "documented" if control_profile.get("voice_design") else "none"
    )
    pandrator_features["emotion_control"] = (
        emotion.get("mode", "none") if isinstance(emotion, Mapping) else "none"
    )
    if control_profile.get("event_tags"):
        pandrator_features["vocal_events"] = ", ".join(control_profile["event_tags"].keys())
    else:
        pandrator_features["vocal_events"] = "none"

    if provider_id == "azure" and adapter == _AZURE_SPEECH_ADAPTER:
        # MAI Voice exposes SSML expressive styles; capabilities_for_model has
        # no Azure route yet, so project the exact adapter's documented
        # discrete-style control without widening other Azure profiles.
        has_styles = upstream_features.get("emotion_control") is True
        if has_styles:
            capabilities.add("emotion_control")
            pandrator_features["emotion_control"] = "discrete_styles"
            azure_style_note = "Expressive styles are selected with azure_speech_style and are available only on voices that advertise them; this does not imply general pSSML support or styles on every voice."
        else:
            pandrator_features["emotion_control"] = "none"
            azure_style_note = ""
        pandrator_features.update(
            instructions="none",
            voice_design="none",
            vocal_events="none",
        )
        capabilities.difference_update(
            {"instructions", "voice_design", "voice_cloning", "vocal_events"}
        )
    else:
        azure_style_note = ""

    # A generic profile's coarse service-level flags do not establish support
    # for its individual model. It may retain explicit model_catalog claims.
    explicit_model_mode = bool(str(model_metadata.get("voice_mode") or "").strip())
    if (
        not allow_provider_defaults
        and not model_metadata.get("capabilities")
        and not control_profile.get("upstream_model_id")
    ):
        if not explicit_model_mode:
            capabilities.difference_update({"prebuilt_voices", "voice_cloning", "voice_design"})
        capabilities.difference_update({"instructions", "emotion_control", "vocal_events"})
        if not model_metadata.get("upstream_features"):
            upstream_features = {}
        if not isinstance(model_metadata.get("pandrator_features"), dict):
            pandrator_features.update(
                instructions="none",
                voice_design="none",
                emotion_control="none",
                vocal_events="none",
            )

    instruction_scope = control_profile.get("instruction_scope")
    instruction_scope_text = (
        ", ".join(str(scope).strip() for scope in instruction_scope if str(scope).strip())
        if isinstance(instruction_scope, (list, tuple))
        else ""
    )
    capability_notes = _capability_notes(
        control_profile.get("notes"),
        pandrator_features.get("capability_notes"),
        [azure_style_note] if azure_style_note else [],
    )
    if provider_id == "elevenlabs" and model_id == "eleven_turbo_v2_5":
        capability_notes = _capability_notes(
            capability_notes,
            [
                "Upstream marks this model deprecated and recommends eleven_flash_v2_5 for new selections."
            ],
        )
    if control_profile.get("voice_design_workflow") == "resource_creation":
        pandrator_features["voice_design"] = "request_supported"
        capabilities.add("voice_design")
        capability_notes = _capability_notes(
            capability_notes,
            [
                "Create a voice from a description in Pandrator's Voice Library using Gemini or Vertex. Its Google identity and description are saved for reuse with both Gemini 3.8 TTS models. Existing replicated voices can also be used by ID.",
                "Before/after context is sent as unspoken performance guidance; the model receives the selected transcript separately.",
            ],
        )
    pandrator_features.update(
        instruction_scope=instruction_scope_text or "none",
        semantic_context=str(control_profile.get("semantic_context") or "none"),
        capability_notes=capability_notes,
    )

    return sorted(capabilities), pandrator_features, upstream_features, control_profile


def _build_item(
    *,
    provider_id: str,
    provider_name: str,
    provider_kind: str,
    model_id: str,
    model_metadata: Mapping[str, Any],
    config: Mapping[str, Any] | None = None,
    adapter: str = "",
    allow_provider_defaults: bool = False,
) -> dict[str, Any]:
    family = str(model_metadata.get("family") or provider_id)
    family_label = str(
        model_metadata.get("family_label") or model_metadata.get("display_name") or provider_name
    )
    voice_mode = _normalized_voice_mode(
        model_id,
        model_metadata,
        config,
        allow_provider_defaults=allow_provider_defaults,
    )
    effective_adapter = adapter or str((config or {}).get("adapter") or "")
    capabilities, pandrator_features, upstream_features, control_profile = _feature_capabilities(
        model_id,
        provider_id=provider_id,
        adapter=effective_adapter,
        family=family,
        voice_mode=voice_mode,
        model_metadata=model_metadata,
        config=config,
        allow_provider_defaults=allow_provider_defaults,
    )
    if config is not None and config.get("kind") == "local":
        availability = {
            "status": "managed_service",
            "reason": "Manage via this Pandrator provider.",
        }
    else:
        availability = {
            "status": "external_service",
            "reason": "External provider; credential and provider setup may be required.",
        }
    if isinstance(model_metadata.get("package_availability"), dict):
        availability = copy.deepcopy(model_metadata["package_availability"])

    sources = _string_list(model_metadata.get("sources"))
    if not sources and provider_id in _OFFICIAL_PROVIDER_SOURCES:
        sources = list(_OFFICIAL_PROVIDER_SOURCES[provider_id])
    if not sources and provider_id == "azure" and effective_adapter == _AZURE_SPEECH_ADAPTER:
        sources = [_AZURE_TTS_SOURCE]
    if provider_id == "azure" and effective_adapter == _AZURE_SPEECH_ADAPTER:
        sources = list(dict.fromkeys([_AZURE_TTS_SOURCE, *sources]))

    discovery = model_metadata.get("discovery", "static")
    language_support = tts_language_support(
        provider_id,
        model_id,
        adapter=effective_adapter,
        metadata=model_metadata,
        operation="tts",
        discovery=discovery if isinstance(discovery, str) else "static",
    )
    result: dict[str, Any] = {
        "id": model_id,
        "entry_role": "model",
        "provider_id": provider_id,
        "provider_name": provider_name,
        "provider_kind": provider_kind,
        "catalogue_id": f"{provider_id}:{model_id}",
        "family": family,
        "family_label": family_label,
        "label": str(model_metadata.get("label") or model_metadata.get("name") or model_id),
        "category": str(model_metadata.get("category") or "tts"),
        "voice_mode": voice_mode,
        "capabilities": capabilities,
        "language_support": language_support,
        "supported_languages": copy.deepcopy(language_support["languages"]),
        "pandrator_features": copy.deepcopy(pandrator_features),
        "expressive_capabilities": control_profile,
        "package_availability": availability,
        "commercial_use": str(
            (model_metadata.get("license") or {}).get("commercial_use", "unknown")
            if isinstance(model_metadata.get("license"), dict)
            else model_metadata.get("commercial_use", "unknown")
        ),
        "recommended_for": str(model_metadata.get("recommended_for") or ""),
        "request_aliases": [],
        "sources": sources,
    }
    if upstream_features:
        result["upstream_features"] = copy.deepcopy(upstream_features)
    for field in (
        "description",
        "upstream_status",
        "tasks",
        "precision",
        "language_note",
        "license",
        "reference_audio",
        "reference_text",
        "estimated_download_bytes",
        "repository_license",
    ):
        if field in model_metadata:
            result[field] = copy.deepcopy(model_metadata[field])
    if result["category"] == "tts":
        from .tts_generation_limits import generation_limit_metadata

        result["generation_limits"] = generation_limit_metadata(
            service=provider_id, model=model_id, family=family, adapter=effective_adapter
        )
    return result


@lru_cache(maxsize=1)
def _catalogue_rows() -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    from .tts_handler import _default_service_configs
    from .tts_provider_profiles import list_tts_provider_profiles

    configs = [
        item for item in _default_service_configs() if isinstance(item, dict) and item.get("id")
    ]
    default_provider_ids = {str(item["id"]) for item in configs}
    profile_providers, profile_metadata = _profile_rows(
        list_tts_provider_profiles(), default_provider_ids
    )

    rows: dict[tuple[str, str], dict[str, Any]] = {}
    providers: dict[str, dict[str, str]] = {}

    def add_provider(provider_id: str, name: str, kind: str) -> None:
        providers.setdefault(
            provider_id,
            {"id": provider_id, "name": name, "kind": kind},
        )

    # audio.cpp packages are static inventory entries; preserve their
    # canonical package metadata without copying the connection profile.
    for package in audio_cpp_inventory().get("packages", []):
        model_id = str(package.get("id") or "")
        if not model_id or package.get("entry_role", "model") == "component":
            continue
        raw = package_metadata(model_id)
        if raw.get("entry_role") == "component":
            continue
        metadata = copy.deepcopy(raw)
        if figures := measured(model_id):
            metadata["measured"] = figures
        control_profile = capabilities_for_model(
            model_id,
            backend="audio_cpp",
            family=str(metadata.get("family") or ""),
            voice_mode=str(metadata.get("voice_mode") or ""),
            backend_version=str(audio_cpp_inventory().get("runtime_version") or ""),
        )
        metadata["expressive_capabilities"] = control_profile
        capabilities = set(_string_list(metadata.get("capabilities"))) & _IMPLEMENTED_CAPABILITIES
        capabilities.difference_update(
            {
                "instructions",
                "emotion_control",
                "voice_design",
                "vocal_events",
                "semantic_context",
                "acoustic_context",
            }
        )
        if control_profile["instructions"] != "none":
            capabilities.add("instructions")
        if control_profile["emotion"]["mode"] != "none":
            capabilities.add("emotion_control")
        if control_profile["voice_design"]:
            capabilities.add("voice_design")
        if control_profile["event_tags"]:
            capabilities.add("vocal_events")
        if control_profile["semantic_context"] != "none":
            capabilities.add("semantic_context")
        metadata["capabilities"] = sorted(capabilities)
        features = metadata.setdefault("pandrator_features", {})
        features.update(
            instructions=control_profile["instructions"],
            instruction_scope=", ".join(control_profile["instruction_scope"]) or "none",
            voice_design="documented" if control_profile["voice_design"] else "none",
            emotion_control=control_profile["emotion"]["mode"],
            vocal_events=", ".join(control_profile["event_tags"]) or "none",
            semantic_context=control_profile["semantic_context"],
        )
        provider_id = "audio_cpp"
        provider_name = "audio.cpp"
        provider_kind = "local"
        add_provider(provider_id, provider_name, provider_kind)
        metadata["commercial_use"] = str(
            (metadata.get("license") or {}).get("commercial_use", "unknown")
            if isinstance(metadata.get("license"), dict)
            else "unknown"
        )
        metadata.update(
            provider_id=provider_id,
            provider_name=provider_name,
            provider_kind=provider_kind,
            catalogue_id=f"{provider_id}:{model_id}",
        )
        if metadata.get("category") == "tts":
            from .tts_generation_limits import generation_limit_metadata

            metadata["generation_limits"] = generation_limit_metadata(
                service=provider_id,
                model=model_id,
                family=str(metadata.get("family") or ""),
                adapter="audio_cpp",
            )
        rows[(provider_id, model_id)] = metadata

    for config in configs:
        provider_id = str(config["id"])
        # audio.cpp is represented above from its pinned package inventory.
        if provider_id == "audio_cpp":
            continue
        provider_name = str(config.get("name") or provider_id)
        provider_kind = str(config.get("kind") or "unknown")
        add_provider(provider_id, provider_name, provider_kind)
        model_catalog = _model_metadata(config)
        model_ids = _string_list(config.get("models"))
        model_ids.extend(model for model in model_catalog if model not in model_ids)
        default_model = str(config.get("default_model") or "").strip()
        if default_model and default_model not in model_ids:
            model_ids.append(default_model)
        for model_id in model_ids:
            profile_meta = profile_metadata.get((provider_id, model_id), {})
            metadata = {**profile_meta, **model_catalog.get(model_id, {})}
            if provider_id == "elevenlabs" and model_id in _KNOWN_ELEVENLABS_MODELS:
                for field, value in _KNOWN_ELEVENLABS_MODELS[model_id].items():
                    metadata.setdefault(field, value)
                metadata.setdefault("family", "elevenlabs_tts")
                metadata.setdefault("family_label", "ElevenLabs TTS")
            if provider_id in {"gemini", "vertex_ai"} and model_id in {
                "gemini-3.8-flash-tts",
                "gemini-3.8-flash-lite-tts",
            }:
                metadata.setdefault(
                    "description",
                    "High-throughput, lower-cost speech generation for everyday narration."
                    if "lite" in model_id
                    else "Expressive speech generation for audiobooks, acting and regional dialects.",
                )
                metadata["sources"] = [
                    _VERTEX_38_TTS_SOURCE if provider_id == "vertex_ai" else _GEMINI_TTS_SOURCE
                ]
                if provider_id == "vertex_ai":
                    metadata["upstream_status"] = "preview"
                if "lite" in model_id:
                    metadata.setdefault("recommended_for", "Lower-cost, high-volume narration")
            elif provider_id == "gemini" and model_id in _KNOWN_GEMINI_MODELS:
                metadata.setdefault(
                    "description", "Legacy TTS model. Choose a 3.8 model for new work."
                )
                metadata["upstream_status"] = "deprecated"
            if provider_id == "openai" and model_id in {
                "gpt-4o-mini-tts",
                "gpt-4o-mini-tts-2025-12-15",
                "gpt-4o-mini-tts-2025-03-20",
                "tts-1",
                "tts-1-hd",
            }:
                metadata["upstream_status"] = "deprecated"
                metadata.setdefault(
                    "description",
                    "Deprecated by OpenAI; scheduled shutdown 6 January 2027. Existing selections remain supported until the provider removes them.",
                )
                metadata["sources"] = ["https://developers.openai.com/api/docs/deprecations"]
            if model_id == default_model and not metadata.get("recommended_for"):
                metadata["recommended_for"] = "Default starting model"
            if provider_id in _OFFICIAL_PROVIDER_SOURCES and not metadata.get("sources"):
                metadata["sources"] = list(_OFFICIAL_PROVIDER_SOURCES[provider_id])
            adapter = str(
                config.get("adapter")
                or profile_meta.get("_adapter")
                or config.get("provider")
                or provider_id
            )
            rows[(provider_id, model_id)] = _build_item(
                provider_id=provider_id,
                provider_name=provider_name,
                provider_kind=provider_kind,
                model_id=model_id,
                model_metadata=metadata,
                config=config,
                adapter=adapter,
                allow_provider_defaults=True,
            )

    # Keep the stable native ElevenLabs model IDs searchable even when a fresh
    # local configuration only carries the provider's current default model.
    elevenlabs_provider = "elevenlabs"
    add_provider(elevenlabs_provider, "ElevenLabs", "commercial")
    for model_id, model_info in _KNOWN_ELEVENLABS_MODELS.items():
        key = (elevenlabs_provider, model_id)
        if key not in rows:
            rows[key] = _build_item(
                provider_id=elevenlabs_provider,
                provider_name="ElevenLabs",
                provider_kind="commercial",
                model_id=model_id,
                model_metadata={
                    **model_info,
                    "family": "elevenlabs_tts",
                    "family_label": "ElevenLabs TTS",
                    "voice_mode": "prebuilt",
                    "sources": [_ELEVENLABS_TTS_SOURCE],
                    "pandrator_features": {
                        "capability_notes": [
                            "Upstream marks this model deprecated and recommends eleven_flash_v2_5 for new selections."
                        ]
                    }
                    if model_id == "eleven_turbo_v2_5"
                    else {},
                },
                adapter=_ELEVENLABS_ADAPTER,
                allow_provider_defaults=True,
            )
        rows[key]["sources"] = list(
            dict.fromkeys([_ELEVENLABS_TTS_SOURCE, *rows[key].get("sources", [])])
        )
        if model_id == "eleven_turbo_v2_5":
            rows[key]["upstream_status"] = "deprecated"
            rows[key]["recommended_for"] = ""
            features = rows[key].setdefault("pandrator_features", {})
            features["capability_notes"] = _capability_notes(
                features.get("capability_notes"),
                [
                    "Upstream marks this model deprecated and recommends eleven_flash_v2_5 for new selections."
                ],
            )

    # Provider profiles absent from canonical defaults remain discoverable by
    # their stable profile ID. Model IDs and optional model_catalog metadata
    # are all that enter the response; endpoints and auth data never do.
    for (provider_id, model_id), metadata in profile_metadata.items():
        if (provider_id, model_id) in rows:
            # Canonical defaults own provider identity; profile metadata above
            # already contributes documented sources and exact model claims.
            continue
        provider = profile_providers.get(provider_id)
        if provider is None:
            continue
        add_provider(provider_id, provider["name"], provider["kind"])
        adapter = str(metadata.get("_adapter") or "")
        rows[(provider_id, model_id)] = _build_item(
            provider_id=provider_id,
            provider_name=provider["name"],
            provider_kind=provider["kind"],
            model_id=model_id,
            model_metadata=metadata,
            adapter=adapter,
            allow_provider_defaults=adapter == _AZURE_SPEECH_ADAPTER,
        )

    for identity in _NON_MODEL_REQUEST_SELECTORS:
        rows.pop(identity, None)

    for (provider_id, model_id), aliases in _REQUEST_MODEL_ALIASES.items():
        canonical = rows.get((provider_id, model_id))
        if canonical is None:
            raise RuntimeError(f"Model catalogue alias target {provider_id}:{model_id} is missing.")
        canonical["request_aliases"] = sorted(
            set([*_string_list(canonical.get("request_aliases")), *aliases])
        )
        for alias in aliases:
            rows.pop((provider_id, alias), None)

    rows_list = list(rows.values())
    rows_list.sort(
        key=lambda row: (
            row["provider_name"].casefold(),
            row["family"].casefold(),
            row["label"].casefold(),
            row["id"].casefold(),
            row["id"],
        )
    )
    provider_list = sorted(
        providers.values(),
        key=lambda row: (row["name"].casefold(), row["id"].casefold(), row["id"]),
    )
    return rows_list, provider_list


@lru_cache(maxsize=1)
def _catalogue_facets(
    rows: tuple[tuple[str, str, str, tuple[str, ...]], ...],
) -> tuple[list[dict[str, str]], list[str]]:
    """Cache global facets by immutable inventory values."""
    from .language_capabilities import canonical_language_tag

    families: dict[str, dict[str, str]] = {}
    languages: set[str] = set()
    for family, label, category, supported_languages in rows:
        families.setdefault(
            family,
            {
                "id": family,
                "display_name": label,
                "category": category,
            },
        )
        for raw in supported_languages:
            try:
                tag = canonical_language_tag(raw)
            except ValueError:
                continue
            if tag and tag not in {"mul", "zxx", "any", "all"}:
                languages.add(tag)
    family_list = sorted(
        families.values(),
        key=lambda row: (row["display_name"].casefold(), row["id"].casefold(), row["id"]),
    )
    return family_list, sorted(languages)


def catalogue_page(
    *,
    category: str = "",
    family: str = "",
    query: str = "",
    language: str = "",
    capability: str = "",
    provider: str = "",
    commercial_use: str = "",
    recommended_only: bool = False,
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    """Return one deterministic page from the static cross-provider catalogue."""
    if not 1 <= limit <= 100 or offset < 0:
        raise ValueError("Catalogue limit must be 1–100 and offset must not be negative.")
    if commercial_use not in {"", "permitted", "noncommercial", "conditional", "unknown"}:
        raise ValueError("Unknown commercial-use filter.")

    all_rows, providers = _catalogue_rows()
    families, languages = _catalogue_facets(
        tuple(
            (row["family"], row["family_label"], row["category"], tuple(row["supported_languages"]))
            for row in all_rows
        )
    )
    normalized_capability = {"emotions": "emotion_control"}.get(capability, capability)
    selected: list[dict[str, Any]] = []
    for row in all_rows:
        if provider and row["provider_id"] != provider:
            continue
        if category and row["category"] != category:
            continue
        if family and row["family"] != family:
            continue
        if recommended_only and not row.get("recommended_for"):
            continue
        if language:
            from .language_capabilities import language_matches

            if not any(
                language_matches(str(value), language) for value in row["supported_languages"]
            ):
                continue
        permission = row.get("commercial_use", "unknown")
        if (
            commercial_use
            and permission != commercial_use
            and not (commercial_use == "permitted" and permission == "permitted_with_attribution")
        ):
            continue
        if normalized_capability and normalized_capability not in row.get("capabilities", []):
            continue
        searchable = " ".join(
            str(row.get(key, ""))
            for key in (
                "provider_id",
                "provider_name",
                "id",
                "label",
                "family",
                "family_label",
                "description",
                "recommended_for",
                "supported_languages",
            )
        )
        searchable += " " + " ".join(_string_list(row.get("request_aliases")))
        if query and query.casefold() not in searchable.casefold():
            continue
        selected.append(row)

    total = len(selected)
    return {
        "schema_version": 1,
        "runtime_version": audio_cpp_inventory().get("runtime_version", ""),
        "total": total,
        "offset": offset,
        "limit": limit,
        "next_offset": offset + limit if offset + limit < total else None,
        "items": copy.deepcopy(selected[offset : offset + limit]),
        "families": copy.deepcopy(families),
        "languages": list(languages),
        "providers": copy.deepcopy(providers),
    }
