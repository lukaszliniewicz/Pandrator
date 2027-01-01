"""MCP handlers for the normalized voice catalog and managed voice lifecycle."""

from __future__ import annotations

import inspect
import json
from collections.abc import Sequence
from itertools import islice
from typing import Annotated, Any, Callable

from ..briefly import known, languages
from ..context import McpRuntime
from ..errors import NextAction, PandratorMcpError
from ..next_steps import follow_work, voice_in_catalog
from ..results import ToolOutcome
from ..schemas import VoiceCatalogInput
from ..schemas.common import WarningMessage
from ..schemas.voice_lifecycle import (
    VOICE_CATALOG_COMPACT_FIELDS,
    AuditionVoiceInput,
    CreateVoiceCollectionInput,
    DesignGoogleVoiceInput,
    GetVoiceSamplesInput,
    ImportVoiceReferenceInput,
    ListVoiceCollectionsInput,
    PromoteVoiceDesignInput,
    PublishVoiceInput,
    ReviewVoiceTranscriptInput,
    TranscribeVoiceSampleInput,
    UnpublishVoiceInput,
    UpdateCatalogVoiceMetadataInput,
    UpdateVoiceCollectionInput,
    VoiceCatalogCapabilitiesInput,
    VoiceCatalogField,
    VoiceCreateInput,
)
from ..work_mapping import application_work_reference

_TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "canceled"})
_SAFE_PROFILE_MAX_BYTES = 64 * 1024
_PROFILE_MAX_ITEMS = 100
_PROFILE_TEXT_MAX = 400
_TRAIT_EVIDENCE_SOURCES = frozenset({"user", "provider", "design_request", "audition_review"})
_TRAIT_EVIDENCE_STATUSES = frozenset({"requested", "described", "reviewed"})


def _service_identity(value: Any) -> str:
    normalized = str(value or "").strip().casefold().replace("-", "_").replace(" ", "_")
    return {
        "qwen": "kobold_qwen",
        "qwen3": "kobold_qwen",
        "qwen3_tts": "kobold_qwen",
        "kobold_qwen3": "kobold_qwen",
        "audio.cpp": "audio_cpp",
        "audiocpp": "audio_cpp",
    }.get(normalized, normalized)


def safe_scope_projection(value: Any) -> dict[str, Any]:
    payload = value if isinstance(value, dict) else {}
    result: dict[str, Any] = {}
    workspace_id = payload.get("workspace_id")
    if type(workspace_id) is str and workspace_id.strip():
        result["workspace_id"] = workspace_id
    can_edit = payload.get("can_edit")
    if type(can_edit) is bool:
        result["can_edit"] = can_edit
    return result


def _safe_reference(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, Any] = {}
    for key in ("kind", "voice_id", "service_id", "model", "voice"):
        if key in value and value[key] is not None:
            result[key] = value[key]
    return result or None


def _safe_profile_text(value: Any, *, maximum: int = _PROFILE_TEXT_MAX) -> str | None:
    return value if isinstance(value, str) and len(value) <= maximum else None


def _safe_string_list(value: Any) -> list[str] | None:
    if not isinstance(value, list):
        return None
    return [
        item
        for item in value[:_PROFILE_MAX_ITEMS]
        if isinstance(item, str) and len(item) <= _PROFILE_TEXT_MAX
    ]


def _safe_trait_evidence(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    source = value.get("source")
    status = value.get("status")
    if (
        not isinstance(source, str)
        or source not in _TRAIT_EVIDENCE_SOURCES
        or not isinstance(status, str)
        or status not in _TRAIT_EVIDENCE_STATUSES
    ):
        return None
    result = {"source": source, "status": status}
    artifact_id = _safe_profile_text(value.get("artifact_id"), maximum=160)
    note = _safe_profile_text(value.get("note"), maximum=400)
    if artifact_id:
        result["artifact_id"] = artifact_id
    if note is not None:
        result["note"] = note
    return result


def _safe_evidence(value: Any) -> dict[str, dict[str, str]]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, dict[str, str]] = {}
    for raw_name, raw_evidence in islice(value.items(), _PROFILE_MAX_ITEMS):
        name = _safe_profile_text(raw_name, maximum=80)
        evidence = _safe_trait_evidence(raw_evidence)
        if name and evidence is not None:
            result[name] = evidence
    return result


def _safe_language(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    result: dict[str, Any] = {}
    for key in ("language", "locale", "accent", "detail"):
        text = _safe_profile_text(value.get(key))
        if text is not None:
            result[key] = text
    evidence = _safe_trait_evidence(value.get("evidence"))
    if evidence is not None:
        result["evidence"] = evidence
    return result or None


def _safe_languages(value: Any) -> list[dict[str, Any]] | None:
    if not isinstance(value, list):
        return None
    languages: list[dict[str, Any]] = []
    for raw_language in value[:_PROFILE_MAX_ITEMS]:
        language = _safe_language(raw_language)
        if language is not None:
            languages.append(language)
    return languages


def _safe_profile(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, Any] = {}
    schema_version = value.get("schema_version")
    if type(schema_version) is int:
        result["schema_version"] = schema_version
    for key in ("pitch", "perceived_age"):
        text = _safe_profile_text(value.get(key))
        if text is not None:
            result[key] = text
    for key in ("textures", "delivery_presets", "use_cases", "tags"):
        items = _safe_string_list(value.get(key))
        if items is not None:
            result[key] = items
    languages = _safe_languages(value.get("languages"))
    if languages is not None:
        result["languages"] = languages
    if isinstance(value.get("evidence"), dict):
        result["evidence"] = _safe_evidence(value["evidence"])
    try:
        encoded = json.dumps(
            result,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        return {}
    return result if len(encoded) <= _SAFE_PROFILE_MAX_BYTES else {}


def safe_voice_projection(
    value: Any,
    fields: Sequence[VoiceCatalogField] | None = None,
) -> dict[str, Any]:
    """Project one backend catalog item without arbitrary provider metadata."""

    item = value if isinstance(value, dict) else {}
    if fields is not None:
        profile_value = item.get("profile")
        profile = _safe_profile(profile_value)
        result: dict[str, Any] = {}
        for key in fields:
            if key == "reference":
                if "reference" in item:
                    result[key] = _safe_reference(item.get("reference"))
            elif key == "profile":
                if "profile" in item:
                    result[key] = profile
            elif key == "evidence":
                evidence = item.get("evidence")
                if isinstance(evidence, dict):
                    result[key] = _safe_evidence(evidence)
                elif isinstance(profile.get("evidence"), dict):
                    result[key] = profile["evidence"]
            elif key == "safe_artifact_id":
                if "safe_artifact_id" in item or "preview_artifact_id" in item:
                    result[key] = item.get("safe_artifact_id") or item.get("preview_artifact_id")
            elif key in item:
                result[key] = item.get(key)
        return result

    profile = _safe_profile(item.get("profile"))
    return {
        key: item.get(key)
        for key in (
            "key",
            "id",
            "kind",
            "name",
            "description",
            "language",
            "voice_category",
            "origin",
            "revision",
            "collections",
            "compatibility",
            "sample_count",
            "created_at",
            "updated_at",
            "bundled",
            "match_reasons",
        )
        if key in item
    } | {
        "reference": _safe_reference(item.get("reference")),
        "profile": profile,
        "evidence": _safe_evidence(item.get("evidence"))
        if isinstance(item.get("evidence"), dict)
        else profile.get("evidence", {}),
        "safe_artifact_id": item.get("safe_artifact_id") or item.get("preview_artifact_id"),
    }


def safe_samples_projection(value: Any) -> dict[str, Any]:
    payload = value if isinstance(value, dict) else {}
    result: dict[str, Any] = {}
    for key in (
        "id",
        "voice_id",
        "status",
        "state",
        "artifact_id",
        "duration_ms",
        "transcript",
        "language",
        "transcript_reviewed",
        "created_at",
        "updated_at",
        "revision",
    ):
        if key in payload:
            result[key] = payload.get(key)
    if "voice_revision" in payload:
        result["voice_revision"] = payload.get("voice_revision")
    items = payload.get("items")
    result["items"] = []
    if isinstance(items, list):
        for raw in items:
            if not isinstance(raw, dict):
                continue
            result["items"].append(safe_sample_projection(raw))
    return result


def safe_sample_projection(value: Any) -> dict[str, Any]:
    item = value if isinstance(value, dict) else {}
    return {
        key: item.get(key)
        for key in (
            "id",
            "voice_id",
            "status",
            "state",
            "artifact_id",
            "duration_ms",
            "transcript",
            "transcript_language",
            "sample_sha256",
            "file_status",
            "available",
            "language",
            "transcript_reviewed",
            "created_at",
            "updated_at",
            "revision",
            "voice_revision",
        )
        if key in item
    }


def safe_collection_projection(value: Any) -> dict[str, Any]:
    item = value if isinstance(value, dict) else {}
    result = {
        key: item.get(key)
        for key in ("id", "name", "description", "revision", "created_at", "updated_at")
        if key in item
    }
    members: list[dict[str, Any]] = []
    for raw in item.get("members") or []:
        if not isinstance(raw, dict):
            continue
        member = {"key": raw.get("key"), "reference": _safe_reference(raw.get("reference"))}
        if member["key"] is not None or member["reference"] is not None:
            members.append(member)
    result["members"] = members
    if "member_count" in item:
        result["member_count"] = item.get("member_count")
    return result


def _safe_job(value: Any) -> dict[str, Any]:
    """Retain only work identity/status and safe lifecycle receipts."""

    item = value if isinstance(value, dict) else {}
    allowed = (
        "id",
        "job_id",
        "work_id",
        "state",
        "status",
        "progress",
        "detail",
        "cancellable",
        "poll_after_ms",
        "created_at",
        "updated_at",
        "finished_at",
        "error",
        "artifact_id",
        "sample_id",
        "voice_id",
        "voice_revision",
        "service_id",
        "model",
        "voice",
        "language",
        "transcript",
        "transcript_language",
        "word_timestamps_artifact_id",
    )
    result = {key: item.get(key) for key in allowed if key in item}
    error = result.get("error")
    if isinstance(error, dict):
        result["error"] = {
            key: str(error.get(key) or "")[:2_000]
            for key in ("code", "message")
            if error.get(key) is not None
        }
    elif "error" in result:
        result.pop("error", None)
    nested_result = item.get("result")
    if isinstance(nested_result, dict):
        for key in (
            "artifact_id",
            "sample_id",
            "voice_id",
            "voice_revision",
            "service_id",
            "model",
            "voice",
            "language",
            "transcript",
            "transcript_language",
            "word_timestamps_artifact_id",
        ):
            if key in nested_result and key not in result:
                result[key] = nested_result[key]
    transcript = result.get("transcript")
    transcript_language = result.get("transcript_language")
    if isinstance(transcript, str):
        result["transcript"] = transcript[:64_000]
    if isinstance(transcript_language, str):
        result["transcript_language"] = transcript_language[:40]
    return result


def _job_id(payload: dict[str, Any]) -> str:
    value = payload.get("work_id") or payload.get("job_id") or payload.get("id")
    job_id = str(value or "").strip()
    if not job_id:
        raise PandratorMcpError(
            "downstream_unavailable",
            "Pandrator returned durable work without an identifier.",
        )
    return job_id


def _job_outcome(
    runtime: McpRuntime,
    payload: dict[str, Any],
    *,
    next_actions: list[NextAction] | None = None,
) -> ToolOutcome:
    job_id = _job_id(payload)
    state = str(payload.get("state") or payload.get("status") or "").casefold()
    actions = list(next_actions or [])
    if state not in _TERMINAL_STATES and not any(
        action.tool == "pandrator_get_work" for action in actions
    ):
        actions.insert(
            0,
            follow_work(
                job_id, reason="Poll the durable voice operation until it reaches a terminal state."
            ),
        )
    return ToolOutcome(
        result={"schema_version": "1", **_safe_job(payload)},
        work=application_work_reference(payload),
        next_actions=actions,
    )


def _voice_line(voice: dict[str, Any]) -> dict[str, Any]:
    """A voice in a list. What each of its models can do, fields=["compatibility"] tells."""

    return known(voice) | {
        "compatibility": [
            known(
                {
                    **{
                        key: item.get(key)
                        for key in (
                            "service_id",
                            "model",
                            "voice",
                            "ready",
                            "prepared",
                            "status",
                            "availability_reason",
                        )
                    },
                    "languages": languages(item.get("supported_languages")),
                }
            )
            for item in voice.get("compatibility") or []
            if isinstance(item, dict)
        ]
    }


def voice_catalog(
    runtime: McpRuntime, arguments: VoiceCatalogInput
) -> dict[str, Any] | ToolOutcome:
    forwarded_arguments = arguments.model_dump(mode="json", exclude_none=True)
    forwarded_arguments.pop("view", None)
    forwarded_arguments.pop("fields", None)
    payload = runtime.require_application().voice_catalog(**forwarded_arguments)
    is_legacy_full = arguments.view == "full" and arguments.fields is None
    fields = arguments.fields
    short = arguments.view == "compact" and fields is None
    if short:
        fields = list(VOICE_CATALOG_COMPACT_FIELDS)
    envelope_fields = ("facets", "taxonomy") if is_legacy_full else ()
    result = {
        key: payload.get(key)
        for key in (
            "schema_version",
            "catalog_revision",
            "total",
            "next_cursor",
            "cursor_reset",
        )
        + envelope_fields
        if key in payload
    }
    result["schema_version"] = str(result.get("schema_version") or "1")
    items = [
        safe_voice_projection(item, fields)
        for item in (payload.get("items") or [])
        if isinstance(item, dict)
    ]
    result["items"] = [_voice_line(item) for item in items] if short else items
    collections = payload.get("collections") if is_legacy_full else None
    if isinstance(collections, list):
        result["collections"] = [
            {
                key: item.get(key)
                for key in ("id", "name", "revision", "member_count")
                if key in item
            }
            for item in collections
            if isinstance(item, dict)
        ]
    result |= safe_scope_projection(payload)
    if not arguments.ready_only or payload.get("total") != 0:
        return result
    # A service that was not asked just now counts as unknown, however well it works.
    # A cursor belongs to the filters it came from.
    without = arguments.model_dump(
        mode="json", exclude_defaults=True, exclude={"ready_only", "cursor"}
    )
    return ToolOutcome(
        result=result,
        warnings=[
            WarningMessage(
                code="no_service_known_ready",
                message=(
                    "ready_only keeps only voices whose service has just said that it is ready. "
                    "Ask without it: a voice whose status is unknown may work as well."
                ),
            )
        ],
        next_actions=[
            NextAction(
                tool="pandrator_get_voice_catalog",
                arguments=without,
                reason="List the voices whatever is known about their services.",
            )
        ],
    )


def voice_catalog_capabilities(
    runtime: McpRuntime,
    arguments: VoiceCatalogCapabilitiesInput,
) -> dict[str, Any]:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    if arguments.session_id is not None:
        scope_arguments["session_id"] = arguments.session_id
    payload = runtime.require_application().voice_catalog_capabilities(
        service_id=arguments.service_id,
        model=arguments.model,
        **scope_arguments,
    )
    requested_service = _service_identity(arguments.service_id) if arguments.service_id else None
    requested_model = arguments.model.casefold() if arguments.model else None
    result = {
        key: payload.get(key)
        for key in (
            "schema_version",
            "voice_profile_schema_version",
            "features",
            "markup",
        )
        if key in payload
    }
    models: list[dict[str, Any]] = []
    for item in payload.get("models") or []:
        if not isinstance(item, dict):
            continue
        if requested_service and _service_identity(item.get("service_id")) != requested_service:
            continue
        if requested_model and str(item.get("model") or "").casefold() != requested_model:
            continue
        models.append(
            {
                key: item.get(key)
                for key in (
                    "service_id",
                    "model",
                    "available",
                    "listed",
                    "availability_reason",
                    "modes",
                    "languages",
                    "license",
                    "usage_note",
                )
                if key in item
            }
        )
    result.setdefault("schema_version", "1")
    return result | _capabilities_asked_for(models, arguments) | safe_scope_projection(payload)


def _abilities(model: dict[str, Any]) -> list[str]:
    modes = model.get("modes") or {}
    return [
        name
        for name in (
            "prebuilt",
            "cloning",
            "design",
            "instructions",
            "reference_with_instructions",
            "vocal_events",
        )
        if modes.get(name) not in (None, False, "none", [])
    ]


def _capabilities_asked_for(
    models: list[dict[str, Any]], arguments: VoiceCatalogCapabilitiesInput
) -> dict[str, Any]:
    """Everything about one model, a line for each of a service, or a line for each service."""

    if arguments.model:
        return {"models": models}
    if arguments.service_id:
        return {
            "models": [
                known(
                    {
                        "service_id": item.get("service_id"),
                        "model": item.get("model"),
                        "available": item.get("available"),
                        "availability_reason": item.get("availability_reason"),
                        "can": _abilities(item),
                        "languages": languages(item.get("languages")),
                        "commercial_use": (item.get("license") or {}).get("commercial_use"),
                    }
                )
                for item in models
            ],
            "more": "Name a model for its languages, licence and voice modes.",
        }
    services: dict[str, list[dict[str, Any]]] = {}
    for item in models:
        services.setdefault(str(item.get("service_id")), []).append(item)
    return {
        "services": [
            known(
                {
                    "service_id": service,
                    "models": len(rows),
                    "available": [row.get("model") for row in rows if row.get("available")][:20],
                    "can": {
                        ability: count
                        for ability in ("prebuilt", "cloning", "design")
                        if (count := sum(ability in _abilities(row) for row in rows))
                    },
                }
            )
            for service, rows in services.items()
        ],
        "more": "Name a service_id for its models, and a model for everything about it.",
    }


def create_voice(runtime: McpRuntime, arguments: VoiceCreateInput) -> ToolOutcome:
    application = runtime.require_application()
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    result = application.create_voice(
        name=arguments.name,
        language=arguments.language,
        description=arguments.description,
        voice_category=arguments.voice_category,
        profile=arguments.profile,
        idempotency_key=arguments.idempotency_key,
        **scope_arguments,
    )
    scope = safe_scope_projection(result)
    next_workspace_id = scope.get("workspace_id")
    if next_workspace_id is None:
        next_workspace_id = arguments.workspace_id
    return ToolOutcome(
        result=safe_voice_projection(result) | scope,
        next_actions=[
            voice_in_catalog(
                result.get("id") or result.get("voice_id"),
                next_workspace_id,
                reason="Inspect the created managed voice in the normalized catalog.",
            )
        ],
    )


def design_google_voice(
    runtime: McpRuntime,
    arguments: DesignGoogleVoiceInput,
) -> ToolOutcome:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    result = runtime.require_application().design_google_voice(
        service_id=arguments.service_id,
        model=arguments.model,
        name=arguments.name,
        prompt=arguments.prompt,
        language=arguments.language,
        voice_category=arguments.voice_category,
        idempotency_key=arguments.idempotency_key,
        **scope_arguments,
    )
    voice_id = result.get("voice_id")
    if not isinstance(voice_id, str) and isinstance(result.get("result"), dict):
        voice_id = result["result"].get("voice_id")
    scope = safe_scope_projection(result)
    next_workspace_id = scope.get("workspace_id")
    if next_workspace_id is None:
        next_workspace_id = arguments.workspace_id
    catalog_arguments: dict[str, str] = {
        "query": voice_id if isinstance(voice_id, str) else "",
        "kind": "managed",
    }
    if next_workspace_id is not None:
        catalog_arguments["workspace_id"] = next_workspace_id
    actions = [
        NextAction(
            tool="pandrator_get_voice_catalog",
            arguments=catalog_arguments,
            reason="Inspect the saved Google voice after creation completes.",
        )
    ]
    outcome = _job_outcome(runtime, result, next_actions=actions)
    outcome.result = outcome.result | scope
    return outcome


def get_voice_samples(runtime: McpRuntime, arguments: GetVoiceSamplesInput) -> dict[str, Any]:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    payload = runtime.require_application().get_voice_samples(
        arguments.voice_id,
        **scope_arguments,
    )
    return safe_samples_projection(payload) | safe_scope_projection(payload)


def promote_voice_design(
    runtime: McpRuntime,
    arguments: PromoteVoiceDesignInput,
) -> ToolOutcome:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    result = runtime.require_application().promote_voice_design(
        arguments.voice_id,
        artifact_id=arguments.artifact_id,
        transcript=arguments.transcript,
        language=arguments.language,
        expected_voice_revision=arguments.expected_voice_revision,
        idempotency_key=arguments.idempotency_key,
        **scope_arguments,
    )
    scope = safe_scope_projection(result)
    next_workspace_id = scope.get("workspace_id")
    if next_workspace_id is None:
        next_workspace_id = arguments.workspace_id
    sample_arguments: dict[str, str] = {"voice_id": arguments.voice_id}
    if next_workspace_id is not None:
        sample_arguments["workspace_id"] = next_workspace_id
    if result.get("status") == "ready":
        return ToolOutcome(
            result={
                key: result[key]
                for key in (
                    "status",
                    "sample_id",
                    "artifact_id",
                    "sample_sha256",
                    "voice_revision",
                    "reused_reference",
                )
                if key in result
            }
            | scope,
            next_actions=[
                NextAction(
                    tool="pandrator_get_voice_samples",
                    arguments=sample_arguments,
                    reason="Inspect the reused immutable normalized voice reference.",
                )
            ],
        )
    outcome = _job_outcome(
        runtime,
        result,
        next_actions=[
            NextAction(
                tool="pandrator_get_voice_samples",
                arguments=sample_arguments,
                reason="Inspect the normalized sample after the durable promotion completes.",
            ),
        ],
    )
    outcome.result.update(scope)
    return outcome


def import_voice_reference(
    runtime: McpRuntime,
    arguments: ImportVoiceReferenceInput,
) -> ToolOutcome:
    crop: dict[str, float] = {}
    if "start_seconds" in arguments.model_fields_set:
        crop["start_seconds"] = arguments.start_seconds
    if "end_seconds" in arguments.model_fields_set and arguments.end_seconds is not None:
        crop["end_seconds"] = arguments.end_seconds
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    forwarded_arguments: dict[str, Any] = crop | scope_arguments
    result = runtime.require_application().import_voice_reference(
        arguments.voice_id,
        artifact_id=arguments.artifact_id,
        transcript=arguments.transcript,
        language=arguments.language,
        transcript_reviewed=arguments.transcript_reviewed,
        expected_voice_revision=arguments.expected_voice_revision,
        idempotency_key=arguments.idempotency_key,
        **forwarded_arguments,
    )
    scope = safe_scope_projection(result)
    next_workspace_id = scope.get("workspace_id")
    if next_workspace_id is None:
        next_workspace_id = arguments.workspace_id
    sample_arguments: dict[str, str] = {"voice_id": arguments.voice_id}
    if next_workspace_id is not None:
        sample_arguments["workspace_id"] = next_workspace_id
    outcome = _job_outcome(
        runtime,
        result,
        next_actions=[
            NextAction(
                tool="pandrator_get_voice_samples",
                arguments=sample_arguments,
                reason="Inspect the imported managed sample after normalization completes.",
            ),
        ],
    )
    outcome.result.update(scope)
    return outcome


def transcribe_voice_sample(
    runtime: McpRuntime,
    arguments: TranscribeVoiceSampleInput,
) -> ToolOutcome:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    result = runtime.require_application().transcribe_voice_sample(
        arguments.voice_id,
        arguments.sample_id,
        settings=arguments.settings,
        idempotency_key=arguments.idempotency_key,
        **scope_arguments,
    )
    scope = safe_scope_projection(result)
    next_workspace_id = scope.get("workspace_id")
    if next_workspace_id is None:
        next_workspace_id = arguments.workspace_id
    sample_arguments: dict[str, str] = {"voice_id": arguments.voice_id}
    if next_workspace_id is not None:
        sample_arguments["workspace_id"] = next_workspace_id
    outcome = _job_outcome(
        runtime,
        result,
        next_actions=[
            follow_work(
                _job_id(result),
                reason="Read the bounded transcript and artifact IDs when transcription completes.",
            ),
            NextAction(
                tool="pandrator_get_voice_samples",
                arguments=sample_arguments,
                reason="Review the sample transcript after transcription completes.",
            ),
        ],
    )
    outcome.result.update(scope)
    return outcome


def review_voice_transcript(
    runtime: McpRuntime,
    arguments: ReviewVoiceTranscriptInput,
) -> ToolOutcome:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    result = runtime.require_application().review_voice_transcript(
        arguments.voice_id,
        arguments.sample_id,
        transcript=arguments.transcript,
        language=arguments.language,
        expected_voice_revision=arguments.expected_voice_revision,
        idempotency_key=arguments.idempotency_key,
        **scope_arguments,
    )
    scope = safe_scope_projection(result)
    next_workspace_id = scope.get("workspace_id")
    if next_workspace_id is None:
        next_workspace_id = arguments.workspace_id
    sample_arguments: dict[str, str] = {"voice_id": arguments.voice_id}
    if next_workspace_id is not None:
        sample_arguments["workspace_id"] = next_workspace_id
    return ToolOutcome(
        result=safe_samples_projection(result) | scope,
        next_actions=[
            NextAction(
                tool="pandrator_get_voice_samples",
                arguments=sample_arguments,
                reason="Confirm the reviewed transcript and current voice revision.",
            )
        ],
    )


def publish_voice(runtime: McpRuntime, arguments: PublishVoiceInput) -> ToolOutcome:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    result = runtime.require_application().publish_voice(
        arguments.voice_id,
        arguments.service_id,
        expected_revision=arguments.expected_revision,
        idempotency_key=arguments.idempotency_key,
        **scope_arguments,
    )
    scope = safe_scope_projection(result)
    next_workspace_id = scope.get("workspace_id")
    if next_workspace_id is None:
        next_workspace_id = arguments.workspace_id
    outcome = _job_outcome(
        runtime,
        result,
        next_actions=[
            voice_in_catalog(
                arguments.voice_id,
                next_workspace_id,
                reason="Inspect provider compatibility after publication completes.",
            )
        ],
    )
    outcome.result = outcome.result | scope
    return outcome


def unpublish_voice(runtime: McpRuntime, arguments: UnpublishVoiceInput) -> ToolOutcome:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    result = runtime.require_application().unpublish_voice(
        arguments.voice_id,
        arguments.service_id,
        expected_revision=arguments.expected_revision,
        idempotency_key=arguments.idempotency_key,
        **scope_arguments,
    )
    scope = safe_scope_projection(result)
    next_workspace_id = scope.get("workspace_id")
    if next_workspace_id is None:
        next_workspace_id = arguments.workspace_id
    outcome = _job_outcome(
        runtime,
        result,
        next_actions=[
            voice_in_catalog(
                arguments.voice_id,
                next_workspace_id,
                reason="Inspect provider compatibility after removal completes.",
            )
        ],
    )
    outcome.result = outcome.result | scope
    return outcome


def audition_voice(runtime: McpRuntime, arguments: AuditionVoiceInput) -> ToolOutcome:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    voice_arguments: dict[str, str] = {}
    if arguments.voice_id is not None:
        voice_arguments["voice_id"] = arguments.voice_id
    result = runtime.require_application().audition_voice(
        service_id=arguments.service_id,
        text=arguments.text,
        model=arguments.model,
        voice=arguments.voice,
        language=arguments.language,
        generation_prompt=arguments.generation_prompt,
        seed=arguments.seed,
        idempotency_key=arguments.idempotency_key,
        **scope_arguments,
        **voice_arguments,
    )
    outcome = _job_outcome(runtime, result)
    outcome.result = outcome.result | safe_scope_projection(result)
    return outcome


def list_voice_collections(
    runtime: McpRuntime,
    arguments: ListVoiceCollectionsInput,
) -> dict[str, Any]:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    if arguments.session_id is not None:
        scope_arguments["session_id"] = arguments.session_id
    payload = runtime.require_application().list_voice_collections(**scope_arguments)
    return {
        "schema_version": str(payload.get("schema_version") or "1"),
        "items": [
            safe_collection_projection(item)
            for item in (payload.get("items") or [])
            if isinstance(item, dict)
        ],
    } | safe_scope_projection(payload)


def create_voice_collection(
    runtime: McpRuntime,
    arguments: CreateVoiceCollectionInput,
) -> dict[str, Any]:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    result = runtime.require_application().create_voice_collection(
        name=arguments.name,
        description=arguments.description,
        idempotency_key=arguments.idempotency_key,
        **scope_arguments,
    )
    return safe_collection_projection(result) | safe_scope_projection(result)


def update_voice_collection(
    runtime: McpRuntime,
    arguments: UpdateVoiceCollectionInput,
) -> dict[str, Any]:
    values = arguments.model_dump(mode="json", exclude_unset=True)
    values.pop("collection_id", None)
    values.pop("idempotency_key", None)
    values.pop("workspace_id", None)
    values["add_members"] = [
        item.model_dump(mode="json", exclude_none=True) for item in arguments.add_members
    ]
    values["remove_members"] = [
        item.model_dump(mode="json", exclude_none=True) for item in arguments.remove_members
    ]
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    result = runtime.require_application().update_voice_collection(
        arguments.collection_id,
        expected_revision=arguments.expected_revision,
        name=arguments.name,
        description=arguments.description,
        include_description="description" in arguments.model_fields_set,
        add_members=values["add_members"],
        remove_members=values["remove_members"],
        idempotency_key=arguments.idempotency_key,
        **scope_arguments,
    )
    return safe_collection_projection(result) | safe_scope_projection(result)


def update_catalog_voice_metadata(
    runtime: McpRuntime,
    arguments: UpdateCatalogVoiceMetadataInput,
) -> dict[str, Any]:
    scope_arguments: dict[str, str] = {}
    if arguments.workspace_id is not None:
        scope_arguments["workspace_id"] = arguments.workspace_id
    result = runtime.require_application().update_catalog_voice_metadata(
        reference=arguments.reference.model_dump(mode="json", exclude_none=True),
        expected_revision=arguments.expected_revision,
        changes=arguments.changes.model_dump(mode="json", exclude_unset=True),
        idempotency_key=arguments.idempotency_key,
        **scope_arguments,
    )
    return safe_voice_projection(result) | safe_scope_projection(result)


def register_voice_lifecycle_tools(
    server: Any,
    runtime: McpRuntime,
    validated_call: Callable[..., dict[str, Any]],
    *,
    read_only: Any,
    write_action: Any,
) -> None:
    """Register lifecycle tools with flat typed signatures derived from inputs."""

    registrations = (
        (
            "pandrator_get_voice_capabilities",
            "Inspect voice design and cloning capabilities",
            "Find out what a speech service or model can do with voices here: clone from "
            "a sample, design from a description, take directions. Ask before you create, "
            "design or publish a voice.",
            voice_catalog_capabilities,
            VoiceCatalogCapabilitiesInput,
            read_only,
        ),
        (
            "pandrator_create_voice",
            "Create a managed voice",
            "Add an empty voice to the library: a name, language, category and notes. It "
            "speaks only once it has a sample (pandrator_import_voice_reference) or a "
            "design.",
            create_voice,
            VoiceCreateInput,
            write_action,
        ),
        (
            "pandrator_design_google_voice",
            "Create and save a Gemini or Vertex designed voice",
            "Have Gemini or Vertex make a voice from a description and save it in the "
            "library. Answers with a job; the service charges for it. Listen with "
            "pandrator_audition_voice.",
            design_google_voice,
            DesignGoogleVoiceInput,
            write_action,
        ),
        (
            "pandrator_get_voice_samples",
            "Inspect managed voice samples",
            "List the samples of a voice of the library with their transcripts, whether "
            "those were reviewed, and where the voice is published.",
            get_voice_samples,
            GetVoiceSamplesInput,
            read_only,
        ),
        (
            "pandrator_promote_voice_design",
            "Promote a reviewed voice-design preview",
            "Make a design you have listened to the sample of its voice. artifact_id is "
            "the preview, transcript the exact words spoken in it.",
            promote_voice_design,
            PromoteVoiceDesignInput,
            write_action,
        ),
        (
            "pandrator_import_voice_reference",
            "Import a reviewed managed voice reference",
            "Give a voice of the library a sample to be cloned from. artifact_id comes "
            "from pandrator_import_audio_reference with target=voice_reference; "
            "start_seconds and end_seconds cut it. Set transcript_reviewed only if "
            "somebody compared the words with the recording.",
            import_voice_reference,
            ImportVoiceReferenceInput,
            write_action,
        ),
        (
            "pandrator_transcribe_voice_sample",
            "Transcribe one managed voice sample",
            "Write down what is said in a sample, as a job. Check the words against the "
            "recording, then confirm them with pandrator_review_voice_transcript.",
            transcribe_voice_sample,
            TranscribeVoiceSampleInput,
            write_action,
        ),
        (
            "pandrator_review_voice_transcript",
            "Review one managed voice transcript",
            "Confirm or correct the words of a sample after listening. Models that clone "
            "from a sample need words that match it exactly.",
            review_voice_transcript,
            ReviewVoiceTranscriptInput,
            write_action,
        ),
        (
            "pandrator_publish_voice",
            "Publish one managed voice to a provider",
            "Send a voice's sample to a speech service, so that its models can speak with "
            "it. The recording leaves this computer if the service is in the cloud; have "
            "the consent of the person whose voice it is. Answers with a job.",
            publish_voice,
            PublishVoiceInput,
            write_action,
        ),
        (
            "pandrator_unpublish_voice",
            "Remove one managed provider voice copy",
            "Delete the copy of a voice at a speech service. The voice and its samples "
            "stay in the library.",
            unpublish_voice,
            UnpublishVoiceInput,
            write_action,
        ),
        (
            "pandrator_audition_voice",
            "Queue one bounded voice audition",
            "Let a voice speak up to 1,000 characters, to hear it before a long "
            "narration. Give voice (the service's own) or voice_id (from the library). "
            "Answers with a job; a cloud service charges for it.",
            audition_voice,
            AuditionVoiceInput,
            write_action,
        ),
        (
            "pandrator_list_voice_collections",
            "List voice collections",
            "List the named groups of voices, with their members and revision.",
            list_voice_collections,
            ListVoiceCollectionsInput,
            read_only,
        ),
        (
            "pandrator_create_voice_collection",
            "Create a voice collection",
            "Make an empty named group of voices, such as a cast or a shortlist. Fill it "
            "with pandrator_update_voice_collection.",
            create_voice_collection,
            CreateVoiceCollectionInput,
            write_action,
        ),
        (
            "pandrator_update_voice_collection",
            "Update a voice collection",
            "Rename a group of voices, or add and remove members: voices of the library "
            "or ready-made ones of a service.",
            update_voice_collection,
            UpdateVoiceCollectionInput,
            write_action,
        ),
        (
            "pandrator_update_catalog_voice_metadata",
            "Update provider voice catalog metadata",
            "Put your own name, category and notes on a service's ready-made voice, so "
            "that pandrator_get_voice_catalog finds it by them. For a voice of the "
            "library use pandrator_update_voice_metadata.",
            update_catalog_voice_metadata,
            UpdateCatalogVoiceMetadataInput,
            write_action,
        ),
    )
    for name, title, description, function, model, tool_annotations in registrations:

        def invoke(*, _function=function, _model=model, **values) -> dict[str, Any]:
            return validated_call(_function, runtime, _model, values)

        parameters: list[inspect.Parameter] = []
        signature_annotations: dict[str, Any] = {"return": dict[str, Any]}
        for field_name, field in model.model_fields.items():
            annotation = Annotated[field.annotation, field]
            signature_annotations[field_name] = annotation
            parameters.append(
                inspect.Parameter(
                    field_name,
                    inspect.Parameter.KEYWORD_ONLY,
                    annotation=annotation,
                    default=inspect.Parameter.empty if field.is_required() else field.default,
                )
            )
        invoke.__name__ = name
        invoke.__doc__ = description
        invoke.__annotations__ = signature_annotations
        invoke.__signature__ = inspect.Signature(parameters, return_annotation=dict[str, Any])
        server.tool(name=name, title=title, annotations=tool_annotations)(invoke)


__all__ = [
    "audition_voice",
    "create_voice",
    "create_voice_collection",
    "design_google_voice",
    "get_voice_samples",
    "import_voice_reference",
    "list_voice_collections",
    "promote_voice_design",
    "publish_voice",
    "register_voice_lifecycle_tools",
    "review_voice_transcript",
    "safe_collection_projection",
    "safe_samples_projection",
    "safe_sample_projection",
    "safe_scope_projection",
    "safe_voice_projection",
    "transcribe_voice_sample",
    "update_catalog_voice_metadata",
    "update_voice_collection",
    "voice_catalog",
    "voice_catalog_capabilities",
]
