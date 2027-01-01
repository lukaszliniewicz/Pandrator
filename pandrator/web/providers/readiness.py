"""Who can read aloud, transcribe and answer as a language model here.

One answer for Home, the setup list, Quick Transcribe and projects, so that they
cannot contradict each other. It is made of what is saved and what is on disk;
no service is asked, so it never waits for one.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from typing import Any

from pandrator.constants import LANGUAGE_DISPLAY_NAMES
from pandrator.logic.dubbing.stt_backends import (
    STT_BACKEND_LABELS,
    STT_ENGINE_AUTO,
    normalize_stt_backend,
)
from pandrator.logic.dubbing.stt_languages import (
    alias_stt_language,
    normalize_stt_language,
    validate_stt_language,
)
from pandrator.logic.dubbing.stt_provider_profiles import CLOUD_STT_ENGINE_IDS
from pandrator.logic.dubbing.stt_routing import STTRoutingError, resolve_stt_route

from ..credentials.managed_services import normalize_tts_provider_id

READY = "ready"
MISSING = "missing"
UNKNOWN = "unknown"

THIS_COMPUTER = "this_computer"
ACCOUNT = "account"
SERVER = "server"

_LOCAL_ENGINES = ("parakeet", "qwen3", "whisper", "moss")


def _summary(items: list[dict[str, Any]], *, unsure: bool = False) -> dict[str, Any]:
    return {"state": READY if items else UNKNOWN if unsure else MISSING, "by": items}


def speech_readiness(
    services: Iterable[Mapping[str, Any]],
    manager: Mapping[str, Any],
    configured: Collection[str],
    *,
    has_spoken: bool = False,
) -> dict[str, Any]:
    """Which speech services somebody has set up.

    ``configured`` holds the services with a saved connection. ``has_spoken``
    covers one that is used at its standard address without ever being saved.
    """
    ready: list[dict[str, Any]] = []
    unsure = False
    for service in services:
        service_id = normalize_tts_provider_id(service.get("id") or service.get("name"))
        if service.get("credential_required"):
            place = ACCOUNT if service.get("credential_configured") else ""
        elif service.get("connection_mode") == "managed_local":
            if not service.get("manager_available"):
                # The Manager is there but did not answer: say nothing yet.
                unsure = unsure or bool(manager.get("configured"))
                continue
            installed = service.get("manager_component_state") in {"present", "degraded"}
            if service.get("manager_component_id") == "audio_cpp":
                # The engine alone has no voice; a model has to be there too.
                installed = installed and bool(service.get("models"))
            place = THIS_COMPUTER if installed else ""
        else:
            known = service_id in configured or service.get("online") is True
            place = SERVER if known else ""
        if place:
            ready.append(
                {
                    "id": service_id,
                    "name": str(service.get("name") or service_id),
                    "place": place,
                    # None while nobody has asked it since Pandrator started.
                    "answering": service.get("online"),
                }
            )
    if not ready and has_spoken:
        return {"state": READY, "by": []}
    return _summary(ready, unsure=unsure)


def _connected_stt_services(records: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "id": str(record["id"]),
            "name": str(record.get("label") or record.get("name") or record["id"]),
            "place": ACCOUNT,
        }
        for record in records
        if record.get("id")
        and record.get("enabled") is not False
        and record.get("credential_configured")
    ]


def _usable_engines(capabilities: Mapping[str, Any]) -> list[str]:
    models = (capabilities.get("stt") or {}).get("models") or {}
    return [engine for engine in _LOCAL_ENGINES if (models.get(engine) or {}).get("available")]


def transcription_readiness(
    capabilities: Mapping[str, Any], records: Iterable[Mapping[str, Any]]
) -> dict[str, Any]:
    """Which transcription there is, whatever a project has chosen."""
    engines = _usable_engines(capabilities)
    local = (
        [{"id": "crispasr", "name": "CrispASR", "place": THIS_COMPUTER, "engines": engines}]
        if engines
        else []
    )
    return _summary([*local, *_connected_stt_services(records)])


def _language_name(code: str) -> str:
    return str(LANGUAGE_DISPLAY_NAMES.get(code, code))


def _handles(engine: str, language: str, *, word_times: bool) -> bool:
    try:
        resolve_stt_route(
            {"stt_engine": engine, "stt_language": language},
            require_word_timestamps=word_times,
        )
    except (STTRoutingError, ValueError):
        return False
    if engine == "qwen3" and word_times:
        from pandrator.logic.dubbing.qwen_asr import timed_supported_languages

        return alias_stt_language(language, "qwen3") in timed_supported_languages()
    return True


def _must_fetch(
    settings: Mapping[str, Any], engine: str, *, word_times: bool, may_download: bool
) -> bool:
    """Whether a run with this engine needs a file that is not here yet.

    A run that may not download takes another way where there is one.
    """
    from pandrator.logic.dubbing.transcription_readiness import (
        ADMINISTRATOR_DOWNLOAD,
        diagnose_transcription_readiness,
        has_pending_download,
        withhold_downloads,
    )

    chosen = {**settings, "stt_engine": engine}
    files = diagnose_transcription_readiness(chosen, word_times=word_times)
    if not may_download:
        files = withhold_downloads(files, chosen)
    return has_pending_download(files) or any(
        asset.get("status") == "missing"
        and (
            asset.get("kind") in {"asr", "aligner", "lid"}
            or asset.get("download") == ADMINISTRATOR_DOWNLOAD
        )
        for asset in files.get("assets") or []
    )


def assess_transcription(
    settings: Mapping[str, Any],
    capabilities: Mapping[str, Any],
    records: Iterable[Mapping[str, Any]],
    *,
    word_times: bool = True,
    may_download: bool = True,
) -> dict[str, Any]:
    """Whether a transcription with these settings can start, before anything is sent.

    ``code`` is empty when it can. ``alternatives`` holds what is ready to use
    instead, so the page can offer it with one press.
    """
    stt = capabilities.get("stt") or {}
    engines = _usable_engines(capabilities)
    services = _connected_stt_services(records)
    chosen = normalize_stt_backend(
        str(settings.get("stt_engine") or settings.get("stt_backend") or "")
    )
    language = normalize_stt_language(
        str(settings.get("stt_language") or settings.get("whisper_language") or "auto")
    )
    named = language not in {"", "auto", "und", "unknown"}

    def label(engine: str) -> str:
        return str(STT_BACKEND_LABELS.get(engine, engine))

    def answer(code: str = "", message: str = "", *, download: bool = False) -> dict[str, Any]:
        others = [
            {"id": engine, "name": label(engine), "place": THIS_COMPUTER}
            for engine in (engines if code else [])
            if engine != chosen
            and (not named or _handles(engine, language, word_times=word_times))
            and (
                may_download
                or not _must_fetch(settings, engine, word_times=word_times, may_download=False)
            )
        ]
        return {
            "state": MISSING if code else READY,
            "code": code,
            "message": message,
            "engine": chosen,
            "engine_name": "" if chosen == STT_ENGINE_AUTO else label(chosen),
            "download": download,
            "alternatives": [
                *others,
                *(service for service in services if code and service["id"] != chosen),
            ],
        }

    if chosen in CLOUD_STT_ENGINE_IDS:
        if any(service["id"] == chosen for service in services):
            return answer()
        return answer("key_missing", f"{label(chosen)} needs an API key before it can transcribe.")
    if not engines:
        return answer(
            "engine_missing", "No transcription engine is installed on this computer yet."
        )
    if chosen != STT_ENGINE_AUTO and chosen not in engines:
        reason = str(((stt.get("models") or {}).get(chosen) or {}).get("reason") or "")
        return answer(
            "engine_missing",
            f"{label(chosen)} is not ready on this computer. {reason}".strip(),
        )
    engine = chosen
    if named:
        try:
            validate_stt_language(chosen, alias_stt_language(language, chosen))
            route = resolve_stt_route(
                settings,
                require_word_timestamps=word_times,
                runtime_statuses={item: {"runtime_usable": True} for item in engines},
            )
            engine = route.engine
            fits = chosen == STT_ENGINE_AUTO or _handles(chosen, language, word_times=word_times)
        except (STTRoutingError, ValueError):
            fits = False
        if not fits:
            what = f"transcribe {_language_name(language)}" + (
                " with the time of each word" if word_times else ""
            )
            return answer(
                "language_unsupported",
                f"No installed engine can {what}."
                if chosen == STT_ENGINE_AUTO
                else f"{label(chosen)} cannot {what}.",
            )
    elif chosen == STT_ENGINE_AUTO:
        # The language is recognised first; which model follows is known then.
        return answer()

    absent = _must_fetch(settings, engine, word_times=word_times, may_download=may_download)
    if absent and not may_download:
        return answer(
            "model_needs_administrator",
            f"The model of {label(engine)} is not on this computer yet, and only an "
            "Administrator can download it.",
        )
    return answer(download=absent)


def language_model_readiness(providers: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Which language models are connected: with a key, or on somebody's own server."""
    return _summary(
        [
            {
                "id": str(provider.get("id") or ""),
                "name": str(provider.get("label") or provider.get("provider_key") or ""),
                "place": SERVER if provider.get("own_server") else ACCOUNT,
            }
            for provider in providers
            if provider.get("own_server") or provider.get("credential_configured")
        ]
    )
