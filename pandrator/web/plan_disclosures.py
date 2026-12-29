"""The services that a plan sends a project's text, recordings and voices to.

A person can only agree to something definite, so a plan names the provider, the model
and the address of every step that it will run, found the way the step itself finds them.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable, Mapping
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pandrator.logic.tts_service_identity import SERVICE_ADDRESS_SETTINGS, normalize_service_id
from pandrator.runtime import DataPaths

from .database import Database
from .provider_settings import build_llm_settings, requested_llm_model

# Used where a provider has no address of its own in the settings.
LOCAL_PROVIDER_IDS = frozenset(
    {
        "audio.cpp",
        "audio_cpp",
        "chatterbox",
        "crispasr",
        "faster-whisper",
        "fishs2",
        "kokoro",
        "kobold_qwen",
        "koboldcpp",
        "local",
        "lm-studio",
        "magpie",
        "moss",
        "ollama",
        "parakeet",
        "silero",
        "stable-ts",
        "voxcpm",
        "voxtral",
        "whisper",
        "xtts",
    }
)

# The steps in which a language model reads the text: the settings section a person
# knows the choice by, and the setting names that hold it.
_LLM_STEPS = {
    "clean_source": ("source_cleaning", "source_cleaning"),
    "correct": ("correction", "correction"),
    "translate": ("translation", "translation"),
    "optimize_tts": ("text", "tts_optimization"),
}
UNRESOLVED = "unresolved"


def safe_endpoint(value: object) -> str | None:
    """Return a disclosure-safe origin/path without credentials or queries."""

    raw = str(value or "").strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    if not parsed.scheme or not parsed.hostname:
        return None
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = f":{parsed.port}" if parsed.port is not None else ""
    except ValueError:
        return None
    return urlunsplit(
        (
            parsed.scheme.lower(),
            f"{host.lower()}{port}",
            parsed.path or "",
            "",
            "",
        )
    )


def is_external(service: Mapping[str, Any]) -> bool:
    """Whether what is sent there leaves this computer and its network."""
    base_url = str(service.get("base_url") or "").strip()
    if base_url:
        host = str(urlsplit(base_url).hostname or "")
        try:
            address = ipaddress.ip_address(host)
            return not (address.is_loopback or address.is_private)
        except ValueError:
            return host not in {"localhost", "host.docker.internal"}
    provider = str(service.get("provider") or "").strip().lower()
    return bool(provider and provider not in LOCAL_PROVIDER_IDS)


def _service(section: str, provider: object, model: object, base_url: object) -> dict[str, Any]:
    return {
        "section": section,
        "provider": str(provider or "").strip() or None,
        "model": str(model or "").strip() or None,
        "base_url": safe_endpoint(base_url),
    }


def speech_service(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The speech service of these settings, at the address that belongs to it.

    A project's settings can hold the addresses of several services.
    """
    from pandrator.logic.tts_language_preflight import selected_speech_route

    service, model, address = selected_speech_route(settings)
    own = SERVICE_ADDRESS_SETTINGS.get(normalize_service_id(service), "")
    return _service("tts", service, model, settings.get(own) or address)


def _recognition_service(settings: Mapping[str, Any]) -> dict[str, Any] | None:
    def first(*names: str) -> str:
        return next((str(settings[name]).strip() for name in names if settings.get(name)), "")

    provider = first("provider", "provider_id", "service", "stt_engine", "stt_backend", "backend")
    model = first("model", "model_id")
    address = first("base_url", "api_base", "endpoint") or next(
        (
            str(value)
            for key, value in sorted(settings.items())
            if key.endswith(("_base_url", "_server_url")) and str(value or "").strip()
        ),
        "",
    )
    return _service("stt", provider, model, address) if provider or model or address else None


def _language_model(
    database: Database,
    paths: DataPaths | None,
    section: str,
    purpose: str,
    settings: Mapping[str, Any],
    session_id: str,
) -> dict[str, Any]:
    from pandrator.logic import llm_handler

    if section == "translation" and str(
        settings.get("backend") or settings.get("translation_backend") or ""
    ).strip().lower() == "deepl":
        return _service(section, "deepl", None, None)
    try:
        if paths is None:
            raise ValueError("The connections cannot be read here.")
        configured, model = build_llm_settings(
            database,
            paths,
            requested_model=requested_llm_model(settings, purpose),
            session_id=session_id,
        )
        route = llm_handler._resolve_model_request_details(model, configured)
    except ValueError:
        # Nothing usable is configured: the step will say so. Until then it could be anything.
        return {**_service(section, UNRESOLVED, None, None), "classification": "unknown"}
    provider = route["provider_key"]
    if route["is_custom"]:
        provider = (route["provider_config"] or {}).get("name") or provider
    return _service(
        section, provider, route["model"], route["request_overrides"].get("api_base")
    )


def uses_language_model(stage: str, settings: Mapping[str, Any]) -> bool:
    """Whether this step, with these settings, has a language model read the text."""
    if stage == "clean_source":
        return bool(settings.get("agentic"))
    if stage == "generate_audio":
        return bool(settings.get("llm_tts_optimization"))
    return stage in _LLM_STEPS


def step_services(
    database: Database,
    paths: DataPaths | None,
    steps: Mapping[str, Mapping[str, Any]],
    *,
    session_id: str,
) -> list[dict[str, Any]]:
    """Every service that the steps of a plan will use, each with its own settings."""
    services: list[dict[str, Any]] = []
    for stage, settings in steps.items():
        if stage == "transcribe":
            recognition = _recognition_service(settings)
            if recognition is not None:
                services.append(recognition)
        if uses_language_model(stage, settings):
            section, purpose = _LLM_STEPS.get(stage, _LLM_STEPS["optimize_tts"])
            services.append(
                _language_model(database, paths, section, purpose, settings, session_id)
            )
        if stage == "generate_audio":
            services.append(speech_service(settings))
    return sorted(services, key=lambda item: str(item["section"]))


def data_sent(steps: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """What the steps of a plan give to their services."""
    kinds: list[str] = []
    if any(uses_language_model(stage, settings) for stage, settings in steps.items()):
        kinds.append("document_or_subtitle_text")
    if "transcribe" in steps:
        kinds.append("source_audio_or_video")
    if "generate_audio" in steps:
        kinds += ["narration_text", "voice_reference_if_configured"]
    return kinds


def required_confirmations(services: Iterable[Mapping[str, Any]]) -> list[str]:
    """What a person has to agree to before these services are used."""
    if any(is_external(item) for item in services):
        return ["external_provider", "estimated_cost_unknown"]
    return []
