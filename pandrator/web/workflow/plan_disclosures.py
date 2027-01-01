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

from ..db.database import Database
from ..providers.provider_settings import build_llm_settings, requested_llm_model
from ..settings.settings_policy import selected_translation_backend
from ..sources.web_research import SEARCH_ROOT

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
    try:
        parsed = urlsplit(raw)
    except ValueError:  # An address that cannot be read; the work itself says so.
        return None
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


def _unreadable(address: object) -> bool:
    try:
        _ = urlsplit(str(address or "").strip()).port
    except ValueError:
        return True
    return False


def is_external(service: Mapping[str, Any]) -> bool:
    """Whether what is sent there leaves this computer and its network.

    The address decides, and without one the kind of the service. A name that somebody
    gave a connection is only shown: ``kind`` stands beside it where they differ. What
    could be anywhere (``classification`` "unknown") counts as elsewhere.
    """
    if service.get("classification") == "unknown":
        return True
    base_url = str(service.get("base_url") or "").strip()
    if base_url:
        host = str(urlsplit(base_url).hostname or "")
        try:
            address = ipaddress.ip_address(host)
            return not (address.is_loopback or address.is_private)
        except ValueError:
            return host not in {"localhost", "host.docker.internal"}
    provider = str(service.get("kind") or service.get("provider") or "").strip().lower()
    return bool(provider and provider not in LOCAL_PROVIDER_IDS)


def _service(
    section: str, provider: object, model: object, base_url: object, kind: object = None
) -> dict[str, Any]:
    service = {
        "section": section,
        "provider": str(provider or "").strip() or None,
        "model": str(model or "").strip() or None,
        "base_url": safe_endpoint(base_url),
    }
    resolved = str(kind or "").strip().lower()
    if resolved and resolved != str(service["provider"] or "").lower():
        service["kind"] = resolved
    if _unreadable(base_url):
        service["classification"] = "unknown"
    return service


def speech_service(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The speech service of these settings, at the address that belongs to it.

    A project's settings can hold the addresses of several services.
    """
    from pandrator.logic.tts_language_preflight import selected_speech_route

    service, model, address, kind = selected_speech_route(settings)
    own = SERVICE_ADDRESS_SETTINGS.get(normalize_service_id(service), "")
    return _service("tts", service, model, settings.get(own) or address, kind)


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
    requested_model: str,
    session_id: str,
) -> dict[str, Any]:
    from pandrator.logic import llm_handler

    try:
        if paths is None:
            raise ValueError("The connections cannot be read here.")
        configured, model = build_llm_settings(
            database,
            paths,
            requested_model=requested_model,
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
        section,
        provider,
        route["model"],
        route["request_overrides"].get("api_base"),
        route["provider_key"],
    )


def researches_the_web(stage: str, settings: Mapping[str, Any]) -> bool:
    """Whether names and terms of the text are looked up on the web before this step."""
    if stage == "translate" and selected_translation_backend(settings) != "llm":
        return False  # The step refuses the two together.
    return stage in {"correct", "translate"} and bool(settings.get("web_research_enabled"))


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
            if stage == "translate" and selected_translation_backend(settings) == "deepl":
                services.append(_service(section, "deepl", None, None))
            else:
                model = requested_llm_model(settings, purpose)
                services.append(_language_model(database, paths, section, model, session_id))
        if researches_the_web(stage, settings):
            provider = settings.get("web_research_provider") or "jina"
            services.append(_service("web_research", provider, None, SEARCH_ROOT))
            # Another model may do the research; without one the step's own does.
            if researcher := str(settings.get("web_research_model_name") or "").strip():
                services.append(
                    _language_model(database, paths, "web_research", researcher, session_id)
                )
        if stage == "generate_audio":
            services.append(speech_service(settings))
    return sorted(services, key=lambda item: str(item["section"]))


def data_sent(steps: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """What the steps of a plan give to their services."""
    kinds: list[str] = []
    if any(uses_language_model(stage, settings) for stage, settings in steps.items()):
        kinds.append("document_or_subtitle_text")
    if any(researches_the_web(stage, settings) for stage, settings in steps.items()):
        kinds.append("web_search_terms")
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
