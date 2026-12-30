"""What a guest with a project link may choose, and what stays with the owner.

A link opens one project. The services, models and voices the owner chose for it
come with it; the other connections and the voice library of the workspace do
not. A guest may send a choice again as it is, and picks freely among the voices
built into the project's model. Anything else is refused where it is sent, so a
job that a guest started has nothing left to check.

This module only compares and refuses. ``guest_choices`` reads what a project
resolves to.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from typing import Any
from xml.etree import ElementTree as ET

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.logic import tts_handler
from pandrator.logic.dubbing.stt_backends import normalize_stt_backend
from pandrator.logic.tts_service_identity import normalize_service_id

from .accounts.execution_actor import UserActor, current_execution_actor
from .connection_fields import (
    CONNECTION_FIELD_KEYS,
    ConnectionScopeDenied,
    FieldPath,
    lookup,
)
from .job_execution import current_job_lease
from .models import GenerationPlan, GenerationSegment
from .projects.speech_reference_models import ProjectSpeechReference

SERVICES_STAY = (
    "This link works with the services and models chosen for this project. "
    "Ask its owner to change them."
)
VOICES_STAY = (
    "This link works with the voices chosen for this project and those built into its model."
)

# The settings under which one choice is kept, by section. The names of a run
# stand beside those of the settings page.
_SAME_CHOICE: dict[str, tuple[tuple[str, ...], ...]] = {
    "tts": (("model", "xtts_model"),),
    "stt": (("stt_engine", "stt_backend", "engine"),),
    "rvc": (("model", "rvc_model"),),
    "text": (("tts_optimization_model", "llm_model", "model_name"),),
    "source_cleaning": (("model_name", "default_model"),),
    "correction": (("model_name", "correction_model", "correct_model"),),
    "translation": (
        ("model_name", "translation_model", "translate_model"),
        ("backend", "translation_backend"),
    ),
}
_SPEECH_ROUTE_KEYS = frozenset(
    {"service", "tts_service", "service_id", "preview_service_id", "openai_audio_endpoint"}
)
# The part of the computer a local engine runs on, and how a book's text is
# laid over its recording: neither is a service.
_NO_SERVICE = frozenset(
    {"stt_compute_backend", "compute_backend", "audio_cpp_backend", "book_alignment_engine"}
)
_SERVICE_KEY = re.compile(
    r"(?:^|_)(?:service|service_id|provider|provider_id|engine|backend|endpoint|adapter"
    r"|model|model_name|model_id|quantization)$"
)
_VOICE_KEY = re.compile(r"(?:^|_)(?:voice|voice_id)$|^speaker$")


class ProjectChoiceDenied(ConnectionScopeDenied):
    """A guest asked for a service, model or voice that is not the project's."""

    code = "project_choice_denied"

    def __init__(self, message: str, fields: Iterable[str] = ()) -> None:
        super().__init__(tuple(fields), where="project_link")
        self.args = (message,)

    def details(self) -> dict[str, Any]:
        return {"fields": list(self.fields[:50])}


def acts_for_guest() -> bool:
    """Whether a guest is asking, or started the job that is."""
    actor = current_execution_actor.get()
    return type(actor) is UserActor and actor.principal_kind == "project_link"


def guest_is_asking() -> bool:
    """Whether this request is a guest's. What a job uses was checked with its request."""
    return acts_for_guest() and current_job_lease.get() is None


def _text(value: Any) -> str:
    return "" if value is None or isinstance(value, bool) else str(value).strip()


def speech_route(tts: Mapping[str, Any]) -> str:
    """The connection these speech settings reach, under one name for all its names."""
    explicit = normalize_service_id(tts.get("preview_service_id") or tts.get("service_id"))
    if explicit:
        return explicit
    service = normalize_service_id(tts.get("service") or tts.get("tts_service"))
    if service in {"custom", "openai_compatible"}:
        endpoint, _problem = tts_handler.resolve_openai_audio_endpoint(dict(tts))
        named = (endpoint or {}).get("id") or tts.get("openai_audio_endpoint")
        return normalize_service_id(named) or service
    return service


def _choices(value: Any, path: FieldPath = ()) -> Iterator[tuple[FieldPath, str, Any]]:
    """Every service, model or voice named in ``value``, however deep it lies."""
    if isinstance(value, Mapping):
        for name, item in value.items():
            key = str(name).strip().lower()
            if key in CONNECTION_FIELD_KEYS:
                continue
            if isinstance(item, (Mapping, list, tuple)):
                yield from _choices(item, (*path, str(name)))
            elif key not in _NO_SERVICE and (_SERVICE_KEY.search(key) or _VOICE_KEY.search(key)):
                yield (*path, str(name)), key, item
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            yield from _choices(item, (*path, index))


def _same(section: str, key: str, left: Any, right: Any) -> bool:
    first, second = _text(left), _text(right)
    if first == second:
        return True
    if section == "stt" and key in _group("stt", "stt_engine"):
        # Only an engine goes by several names; a model or a quantisation does not.
        return bool(first and second) and normalize_stt_backend(first) == normalize_stt_backend(
            second
        )
    # Both leave the choice to the workspace's default model.
    return {first, second} == {"", "default"}


def _group(section: str, key: str) -> tuple[str, ...]:
    return next((names for names in _SAME_CHOICE.get(section, ()) if key in names), ())


def _held(section: str, key: str, path: FieldPath, settings: Mapping[str, Any]) -> list[Any]:
    """What the project has under this setting, whichever of its names it is kept by."""
    if len(path) > 1:
        found = lookup(settings, path)
        return [found if isinstance(found, (str, int, float)) else None]
    names = _group(section, key) or (key,)
    if (
        section == "tts"
        and key.endswith("_model")
        and not _group(section, key)
        and not _text(settings.get(key))
    ):
        # A service's own name for the model, where the project keeps the common one.
        names = ("model",)
    return [settings[name] for name in names if _text(settings.get(name))] or [None]


def _is_kept(
    key: str, path: FieldPath, item: Any, resolved: Mapping[str, Mapping[str, Any]]
) -> bool:
    """Whether ``item`` leaves this choice as the project has it."""

    def same(section: str) -> bool:
        return any(
            _same(section, key, item, held)
            for held in _held(section, key, path, resolved[section])
        )

    sections = [section for section in resolved if section != "rvc" or key != "model"]
    sections = sections or list(resolved)
    if len(path) > 1:
        return any(same(section) for section in sections)
    # A setting that stands beside those of several sections reaches each that has it.
    if holding := [section for section in sections if key in resolved[section]]:
        return all(same(section) for section in holding)
    if naming := [section for section in sections if _group(section, key)]:
        return same(naming[0])
    return same(sections[0]) if sections else not _text(item)


def _speech_default_model(tts: Mapping[str, Any]) -> str:
    service = str(tts.get("service") or tts.get("tts_service") or "")
    found = tts_handler.get_service_config(dict(tts), service) or {}
    return _text(found.get("default_model"))


def same_speech_route(values: Mapping[str, Any], tts: Mapping[str, Any]) -> bool:
    """Whether the names ``values`` gives a service still lead where the project's do."""
    route = {key: values[key] for key in _SPEECH_ROUTE_KEYS if key in values}
    held = speech_route(tts)
    result = {**tts, **route}
    if service := route.get("service") or route.get("tts_service"):
        result["service"] = service
        for key in ("service_id", "preview_service_id"):
            if key not in route:
                result.pop(key, None)
    elif held and ({"service", "tts_service"} & route.keys()):
        return False
    if speech_route(result) != held:
        return False
    # An endpoint named beside another service would be used after a change of it.
    endpoint = _text(route.get("openai_audio_endpoint"))
    return (
        not endpoint
        or endpoint == _text(tts.get("openai_audio_endpoint"))
        or normalize_service_id(endpoint) == held
    )


def refused_choices(
    values: Mapping[str, Any],
    resolved: Mapping[str, Mapping[str, Any]],
    *,
    keeps_unset_model: bool = False,
) -> tuple[list[str], list[tuple[str, str, str]]]:
    """Compare what a guest sends with ``resolved``, the sections it may belong to.

    Returns the settings that would change a service or a model, and each voice
    named as ``(setting, name, id)``. ``keeps_unset_model`` says that an empty
    speech model leaves the project's in place.
    """
    refused: list[str] = []
    voices: list[tuple[str, str, str]] = []
    tts = resolved.get("tts")
    if tts is not None and not same_speech_route(values, tts):
        refused.extend(sorted(key for key in _SPEECH_ROUTE_KEYS if key in values))
    for path, key, item in _choices(values):
        name = ".".join(str(part) for part in path)
        if _VOICE_KEY.search(key):
            if tts is not None and (text := _text(item)):
                voices.append((name, "", text) if key.endswith("voice_id") else (name, text, ""))
            continue
        if tts is not None and len(path) == 1:
            if key in _SPEECH_ROUTE_KEYS:
                continue
            if (
                key in {"model", "xtts_model"}
                and not _text(item)
                and (keeps_unset_model or _speech_default_model(tts) == _text(tts.get("model")))
            ):
                continue
        if not _is_kept(key, path, item, resolved):
            refused.append(name)
    return refused, voices


def require_kept_choices(
    section: str, before: Mapping[str, Any], after: Mapping[str, Any]
) -> list[tuple[str, str, str]]:
    """Refuse a saved section that resolves to another service or model than it did.

    Returns the voices it names now and did not name before.
    """
    refused, voices = refused_choices(after, {section: before})
    left_out, named = refused_choices(before, {section: after})
    refused.extend(name for name in left_out if name not in refused)
    if refused:
        raise ProjectChoiceDenied(VOICES_STAY if section == "rvc" else SERVICES_STAY, refused)
    known = {(name, voice_id) for _field, name, voice_id in named}
    return [voice for voice in voices if voice[1:] not in known]


def require_same_choices(
    section: str, held: Mapping[str, Any], values: Mapping[str, Any]
) -> None:
    """Refuse values that name another service or model than the project has."""
    if refused := refused_choices(values, {section: held})[0]:
        raise ProjectChoiceDenied(SERVICES_STAY, refused)


def builtin_voices(tts: Mapping[str, Any]) -> frozenset[str]:
    """The names of the voices the project's speech model has of its own."""
    service = str(tts.get("service") or tts.get("tts_service") or "")
    route = speech_route(tts)
    found = tts_handler.get_service_config(dict(tts), route or service) or {}
    model = _text(tts.get("model") or tts.get("xtts_model") or found.get("default_model"))
    names: set[str] = set()

    def add(value: Any) -> None:
        if isinstance(value, str):
            names.add(value.strip())
        elif isinstance(value, Mapping):
            for item in value.values():
                add(item)
        elif isinstance(value, Iterable):
            for item in value:
                add(item)

    catalogues = found.get("voice_catalogues")
    if isinstance(catalogues, Mapping) and model in catalogues:
        add(catalogues[model])
    elif not catalogues:
        # A service that keeps one list for all its models.
        add(found.get("voices"))
    for key in ("default_voices", "default_voices_by_language"):
        defaults = found.get(key)
        if isinstance(defaults, Mapping):
            add(defaults.get(model))
    add(found.get("default_voice"))
    names.discard("")
    return frozenset(names)


def _project_voices(
    session: Session, session_id: str, tts: Mapping[str, Any], cast: Any
) -> frozenset[str]:
    """The names and ids of the voices the project has: its copies and what was set in it."""
    found = {_text(item) for _path, key, item in _choices(tts) if _VOICE_KEY.search(key)}
    with session.no_autoflush:
        for selector, binding in session.execute(
            select(ProjectSpeechReference.selector_json, ProjectSpeechReference.binding_json).where(
                ProjectSpeechReference.session_id == session_id
            )
        ):
            for value in (selector or {}, binding or {}):
                found.update(_text(value.get(key)) for key in ("voice", "voice_id"))
        for voice, voice_id in session.execute(
            select(GenerationSegment.voice, GenerationSegment.voice_id)
            .join(
                GenerationPlan,
                GenerationPlan.active_revision_id == GenerationSegment.plan_revision_id,
            )
            .where(GenerationPlan.session_id == session_id)
            .distinct()
        ):
            found.update((_text(voice), _text(voice_id)))
    found.update(_text(item) for _path, key, item in _choices(cast) if _VOICE_KEY.search(key))
    found.discard("")
    return frozenset(found)


def require_project_voices(
    session: Session,
    session_id: str,
    tts: Mapping[str, Any],
    voices: Iterable[tuple[str, str, str]],
    *,
    cast: Any = None,
) -> None:
    """Refuse a voice that is neither the project's nor built into its model.

    The answer is the same whether or not the library has a voice of that name.
    """
    wanted = list(voices)
    if not wanted:
        return
    known = _project_voices(session, session_id, tts, cast)
    builtin = builtin_voices(tts)
    refused = [
        field
        for field, name, voice_id in wanted
        if (voice_id and voice_id not in known)
        or (name and name not in known and name not in builtin)
    ]
    if refused:
        raise ProjectChoiceDenied(VOICES_STAY, refused)


def markup_voices(markup: Any) -> list[tuple[str, str, str]]:
    """The voices speech markup names; broken markup is left to its own check."""
    if not isinstance(markup, str) or "voice" not in markup or "<!" in markup:
        return []
    try:
        root = ET.fromstring(markup)
    except ET.ParseError:
        return []
    return [
        ("speech_xml", name, "")
        for name in dict.fromkeys(_text(item.attrib.get("voice")) for item in root.iter())
        if name
    ]


__all__ = [
    "SERVICES_STAY",
    "VOICES_STAY",
    "ProjectChoiceDenied",
    "acts_for_guest",
    "builtin_voices",
    "guest_is_asking",
    "markup_voices",
    "refused_choices",
    "require_kept_choices",
    "require_project_voices",
    "require_same_choices",
    "same_speech_route",
    "speech_route",
]
