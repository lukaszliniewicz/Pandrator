"""Pinned lifecycle metadata for exact provider and TTS model identities."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import urlsplit

_MODEL_LIFECYCLE: dict[tuple[str, str], dict[str, Any]] = {
    ("openai", "tts-1"): {
        "provider_id": "openai",
        "model_id": "tts-1",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://developers.openai.com/api/docs/deprecations",
        "shutdown_date": "2027-01-06",
        "replacement_model_ids": ["gpt-realtime-2.1-mini"],
        "migration_kind": "different_api",
    },
    ("openai", "tts-1-hd"): {
        "provider_id": "openai",
        "model_id": "tts-1-hd",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://developers.openai.com/api/docs/deprecations",
        "shutdown_date": "2027-01-06",
        "replacement_model_ids": ["gpt-realtime-2.1-mini"],
        "migration_kind": "different_api",
    },
    ("openai", "gpt-4o-mini-tts-2025-03-20"): {
        "provider_id": "openai",
        "model_id": "gpt-4o-mini-tts-2025-03-20",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://developers.openai.com/api/docs/deprecations",
        "shutdown_date": "2027-01-06",
        "replacement_model_ids": ["gpt-realtime-2.1-mini"],
        "migration_kind": "different_api",
    },
    ("openai", "gpt-4o-mini-tts-2025-12-15"): {
        "provider_id": "openai",
        "model_id": "gpt-4o-mini-tts-2025-12-15",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://developers.openai.com/api/docs/deprecations",
        "shutdown_date": "2027-01-06",
        "replacement_model_ids": ["gpt-realtime-2.1-mini"],
        "migration_kind": "different_api",
    },
    ("openai", "gpt-4o-mini-tts"): {
        "provider_id": "openai",
        "model_id": "gpt-4o-mini-tts",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://developers.openai.com/api/docs/deprecations",
        "shutdown_date": "2027-01-06",
        "replacement_model_ids": ["gpt-realtime-2.1-mini"],
        "migration_kind": "different_api",
    },
    ("gemini", "gemini-2.5-flash-preview-tts"): {
        "provider_id": "gemini",
        "model_id": "gemini-2.5-flash-preview-tts",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://ai.google.dev/gemini-api/docs/deprecations",
        "shutdown_date": "2027-01-30",
        "shutdown_is_earliest": True,
        "replacement_model_ids": [
            "gemini-3.8-flash-tts",
            "gemini-3.8-flash-lite-tts",
        ],
        "migration_kind": "tts_model",
    },
    ("gemini", "gemini-2.5-pro-preview-tts"): {
        "provider_id": "gemini",
        "model_id": "gemini-2.5-pro-preview-tts",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://ai.google.dev/gemini-api/docs/deprecations",
        "shutdown_date": "2027-01-30",
        "shutdown_is_earliest": True,
        "replacement_model_ids": [
            "gemini-3.8-flash-tts",
            "gemini-3.8-flash-lite-tts",
        ],
        "migration_kind": "tts_model",
    },
    ("gemini", "gemini-3.1-flash-tts-preview"): {
        "provider_id": "gemini",
        "model_id": "gemini-3.1-flash-tts-preview",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://ai.google.dev/gemini-api/docs/deprecations",
        "shutdown_date": "2027-01-30",
        "shutdown_is_earliest": True,
        "replacement_model_ids": [
            "gemini-3.8-flash-tts",
            "gemini-3.8-flash-lite-tts",
        ],
        "migration_kind": "tts_model",
    },
    ("vertex_ai", "gemini-2.5-flash-lite-preview-tts"): {
        "provider_id": "vertex_ai",
        "model_id": "gemini-2.5-flash-lite-preview-tts",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://docs.cloud.google.com/text-to-speech/docs/gemini-tts",
        "shutdown_date": "2027-01-28",
        "replacement_model_ids": [
            "gemini-3.8-flash-tts",
            "gemini-3.8-flash-lite-tts",
        ],
        "migration_kind": "tts_model",
    },
    ("vertex_ai", "gemini-3.1-flash-tts-preview"): {
        "provider_id": "vertex_ai",
        "model_id": "gemini-3.1-flash-tts-preview",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://docs.cloud.google.com/text-to-speech/docs/gemini-tts",
        "shutdown_date": "2027-02-28",
        "replacement_model_ids": [
            "gemini-3.8-flash-tts",
            "gemini-3.8-flash-lite-tts",
        ],
        "migration_kind": "tts_model",
    },
    ("vertex_ai", "gemini-2.5-flash-tts"): {
        "provider_id": "vertex_ai",
        "model_id": "gemini-2.5-flash-tts",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://docs.cloud.google.com/text-to-speech/docs/gemini-tts",
        "shutdown_date": "2027-06-15",
        "replacement_model_ids": [
            "gemini-3.8-flash-tts",
            "gemini-3.8-flash-lite-tts",
        ],
        "migration_kind": "tts_model",
    },
    ("vertex_ai", "gemini-2.5-pro-tts"): {
        "provider_id": "vertex_ai",
        "model_id": "gemini-2.5-pro-tts",
        "status": "deprecated",
        "reviewed_on": "2026-12-27",
        "source_url": "https://docs.cloud.google.com/text-to-speech/docs/gemini-tts",
        "shutdown_date": "2027-06-15",
        "replacement_model_ids": [
            "gemini-3.8-flash-tts",
            "gemini-3.8-flash-lite-tts",
        ],
        "migration_kind": "tts_model",
    },
    ("elevenlabs", "eleven_turbo_v2"): {
        "provider_id": "elevenlabs",
        "model_id": "eleven_turbo_v2",
        "status": "deprecated",
        "reviewed_on": "2026-10-13",
        "source_url": "https://elevenlabs.io/docs/overview/models",
        "replacement_model_ids": ["eleven_flash_v2"],
        "migration_kind": "tts_model",
    },
    ("elevenlabs", "eleven_turbo_v2_5"): {
        "provider_id": "elevenlabs",
        "model_id": "eleven_turbo_v2_5",
        "status": "deprecated",
        "reviewed_on": "2026-10-13",
        "source_url": "https://elevenlabs.io/docs/overview/models",
        "replacement_model_ids": ["eleven_flash_v2_5"],
        "migration_kind": "tts_model",
    },
}


_PROVIDER_NAMES = {
    "openai": "OpenAI",
    "gemini": "Google",
    "vertex_ai": "Google",
    "elevenlabs": "ElevenLabs",
}
# Regional addresses are subdomains of these.
_PROVIDER_HOSTS = {
    "api.openai.com": "openai",
    "generativelanguage.googleapis.com": "gemini",
    "aiplatform.googleapis.com": "vertex_ai",
    "elevenlabs.io": "elevenlabs",
}


def _today() -> date:
    return datetime.now(UTC).date()


def request_address(provider_id: str, service: Mapping[str, Any]) -> str:
    """Return where a service's speech requests go.

    A ``speech_path`` that is a whole address replaces the service's own, as it does
    in synthesis. Gemini's own route does not read that field.
    """
    path = str(service.get("speech_path") or "").strip()
    if provider_id != "gemini" and path.startswith(("http://", "https://")):
        return path
    return str(service.get("api_base") or service.get("base_url") or "").strip()


def lifecycle_provider(provider_id: str, api_base: object = "") -> str | None:
    """Return the provider whose dates apply: the one the address belongs to.

    Any service can be pointed at another server that answers to the same model names,
    and a custom one at the provider itself. The service's own identity counts only
    while it has no address.
    """
    address = str(api_base or "").strip()
    if not address:
        return provider_id
    try:
        host = urlsplit(address).hostname or ""
    except ValueError:
        return None
    return next(
        (
            provider
            for domain, provider in _PROVIDER_HOSTS.items()
            if host == domain or host.endswith(f".{domain}")
        ),
        None,
    )


def model_lifecycle(
    provider_id: str, model_id: str, *, api_base: object = ""
) -> dict[str, Any] | None:
    """Return pinned lifecycle evidence for one exact provider/model pair.

    ``status`` is ``shut_down`` from the provider's shutdown date on. It is what the
    provider announced, not a check of the model, so callers warn and never block.
    A date that is only the earliest possible one does not say that it happened.
    """
    provider = lifecycle_provider(provider_id, api_base)
    metadata = _MODEL_LIFECYCLE.get((provider, model_id)) if provider else None
    if metadata is None:
        return None
    result = deepcopy(metadata)
    if shutdown_day_has_come(result) and not result.get("shutdown_is_earliest"):
        result["status"] = "shut_down"
    return result


def shutdown_day_has_come(lifecycle: dict[str, Any]) -> bool:
    """Whether the day the provider gave is here, be it certain or the earliest one."""
    day = lifecycle.get("shutdown_date")
    return bool(day) and date.fromisoformat(day) <= _today()


def lifecycle_warning(lifecycle: dict[str, Any] | None) -> str | None:
    """Say when the provider shuts the model down, once it has given a date."""
    if lifecycle is None or not lifecycle.get("shutdown_date"):
        return None
    provider = _PROVIDER_NAMES[lifecycle["provider_id"]]
    model = lifecycle["model_id"]
    day = date.fromisoformat(lifecycle["shutdown_date"])
    when = f"{day.day} {day:%B %Y}"
    earliest = bool(lifecycle.get("shutdown_is_earliest"))
    if lifecycle["migration_kind"] == "tts_model":
        choice = f"{provider} suggests {' or '.join(lifecycle['replacement_model_ids'])}."
    else:
        choice = f"{provider} has no replacement that is certain to read the text word for word."
    if lifecycle["status"] == "shut_down":
        return (
            f"{provider}'s shutdown date for {model} was {when}, so requests to it are "
            f"expected to fail. Choose another speech model or service. {choice}"
        )
    if shutdown_day_has_come(lifecycle):
        return (
            f"{provider} may have shut {model} down: it gave {when} as the earliest date. "
            f"If requests to it fail, choose another speech model or service. {choice}"
        )
    suffix = " at the earliest" if earliest else ""
    return (
        f"{provider} will shut {model} down on {when}{suffix}. Choose another speech model or "
        f"service for work that goes on after that. {choice}"
    )
