"""Whether a transcription can start: for a project, for any file, and as part of the setup."""

from __future__ import annotations

import json
from typing import Any

from flask import jsonify, request

from pandrator.logic.dubbing import crispasr, qwen_alignment, qwen_asr
from pandrator.logic.dubbing.stt_backends import (
    STT_ENGINE_QWEN3_ALIASES,
    normalize_stt_backend,
)
from pandrator.logic.dubbing.stt_provider_profiles import CLOUD_STT_ENGINE_IDS
from pandrator.logic.dubbing.transcription_readiness import (
    is_named_vad_selection,
)

from ..access.contracts import AccessDenied, ProjectAction, WorkspaceNotFound
from ..http.domain_blueprints import DomainBlueprints
from ..http.http_session_access import require_session_action
from ..http.route_context import RouteContext
from ..ownership.settings_identity import settings_workspace_id, workspace_setting_in_workspace
from ..providers.readiness import THIS_COMPUTER, assess_transcription
from ..providers.speech_catalogue_access import SpeechScopeInvalid, require_speech_access
from ..providers.stt_providers import stt_catalogue_settings_in_session, stt_catalogue_snapshot
from ..settings.guest_run_choices import require_guest_run_choices
from ..settings.settings_policy import BUILTIN_DEFAULTS, adapt_runtime_settings
from ..settings.workspace_settings import stt_provider_defaults

MAXIMUM_READINESS_REQUEST_BYTES = 32 * 1024

_ENGINE_FIELDS = ("stt_engine", "stt_backend", "engine")
_QUANTIZATION_FIELDS = (
    "stt_model_quantization",
    "crispasr_model_quantization",
    "parakeet_quantization",
)
_LANGUAGE_FIELDS = ("stt_language", "whisper_language")
_ALLOWED_FIELDS = frozenset(
    {
        *_ENGINE_FIELDS,
        *_QUANTIZATION_FIELDS,
        *_LANGUAGE_FIELDS,
        "stt_lid_backend",
        "crispasr_vad_enabled",
        "crispasr_vad_model",
        "moss_vad_enabled",
        "moss_ctc_alignment_enabled",
        "moss_ctc_aligner_model",
        "qwen_asr_model",
        "qwen_asr_chunk_mode",
        "diarization_enabled",
        "diarization_method",
    }
)
_ENGINE_ALIASES = {
    "auto",
    "automatic",
    "parakeet_preferred",
    "whisper",
    "whisper_cpp",
    "whisperx",
    "faster_whisper",
    "parakeet",
    "parakeet_onnx",
    "onnx_parakeet",
    "parakeet_tdt_0.6b_v3",
    "nemo_parakeet_tdt_0.6b_v3",
    "moss",
    "moss_diarize",
    "moss_transcribe_diarize",
    "moss_transcribe_diarize_0.9b",
    "moss_diarize_0.9b",
    *{
        str(value).strip().lower().replace("-", "_").replace(" ", "_")
        for value in STT_ENGINE_QWEN3_ALIASES
    },
    *CLOUD_STT_ENGINE_IDS,
}
_QUANTIZATION_ALIASES = {
    *crispasr.MODEL_QUANTIZATION_ALIASES,
    *crispasr.MODEL_QUANTIZATION_ALIASES.values(),
    "f16",
}
_LID_BACKENDS = {"", "auto", "whisper", "off", "none", "disabled", "ecapa"}
_MOSS_ALIGNER_ALIASES = {
    "auto",
    "canary-ctc-aligner",
    crispasr.DEFAULT_CTC_ALIGNER_ARTIFACT.filename,
    *qwen_alignment.ALIASES,
}


class ReadinessRequestError(ValueError):
    """A safe, user-independent error for invalid readiness selections."""


def _normalized_token(value: str) -> str:
    return value.strip().lower().replace("-", "_").replace(" ", "_")


def _select_alias(settings: dict[str, Any], fields: tuple[str, ...], label: str) -> Any | None:
    supplied = [settings[field] for field in fields if field in settings]
    if not supplied:
        return None
    first = supplied[0]
    if any(item != first for item in supplied[1:]):
        raise ReadinessRequestError(f"Conflicting {label} selections.")
    return first


def _validate_overrides(supplied: object, stored: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(supplied, dict):
        raise ReadinessRequestError("settings must be an object.")
    if any(not isinstance(key, str) or key not in _ALLOWED_FIELDS for key in supplied):
        raise ReadinessRequestError("Only transcription selection fields are accepted.")

    overrides = dict(supplied)
    for fields, label in (
        (_ENGINE_FIELDS, "engine"),
        (_QUANTIZATION_FIELDS, "quantization"),
        (_LANGUAGE_FIELDS, "language"),
    ):
        selected = _select_alias(overrides, fields, label)
        for field in fields:
            overrides.pop(field, None)
        if selected is not None:
            canonical = fields[0]
            if not isinstance(selected, str) or len(selected) > 80:
                raise ReadinessRequestError(f"Invalid {label} selection.")
            if label == "engine":
                token = _normalized_token(selected)
                if token not in _ENGINE_ALIASES:
                    raise ReadinessRequestError("Invalid engine selection.")
                selected = normalize_stt_backend(selected)
            elif label == "quantization":
                normalized_quant = crispasr.normalize_model_quantization_alias(selected)
                if normalized_quant not in _QUANTIZATION_ALIASES:
                    raise ReadinessRequestError("Invalid quantization selection.")
                selected = normalized_quant
            overrides[canonical] = selected

    for field in (
        "crispasr_vad_enabled",
        "moss_vad_enabled",
        "moss_ctc_alignment_enabled",
        "diarization_enabled",
    ):
        if field in overrides and type(overrides[field]) is not bool:
            raise ReadinessRequestError(f"{field} must be a boolean.")

    for field in ("stt_language", "stt_lid_backend", "diarization_method"):
        if field in overrides and (
            not isinstance(overrides[field], str) or len(overrides[field]) > 80
        ):
            raise ReadinessRequestError(f"Invalid {field} selection.")
    if "stt_lid_backend" in overrides:
        backend = str(overrides["stt_lid_backend"]).strip().lower()
        if backend not in _LID_BACKENDS:
            raise ReadinessRequestError("Invalid language-detection backend selection.")
        overrides["stt_lid_backend"] = backend

    if "crispasr_vad_model" in overrides:
        selection = overrides["crispasr_vad_model"]
        if not isinstance(selection, str) or len(selection) > 4096:
            raise ReadinessRequestError("Invalid VAD selection.")
        if not is_named_vad_selection(selection):
            stored_selection = str(stored.get("crispasr_vad_model") or "silero")
            if selection != stored_selection:
                raise ReadinessRequestError(
                    "Save the custom VAD file selection before assessing it."
                )

    if "moss_ctc_aligner_model" in overrides:
        selection = overrides["moss_ctc_aligner_model"]
        if not isinstance(selection, str) or len(selection) > 4096:
            raise ReadinessRequestError("Invalid aligner selection.")
        if selection.strip().lower() not in _MOSS_ALIGNER_ALIASES:
            stored_selection = str(stored.get("moss_ctc_aligner_model") or "auto")
            if selection != stored_selection:
                raise ReadinessRequestError(
                    "Save the custom aligner selection before assessing it."
                )

    if "qwen_asr_model" in overrides:
        try:
            overrides["qwen_asr_model"] = qwen_asr.normalize_qwen_asr_model(
                overrides["qwen_asr_model"]
            )
        except (TypeError, ValueError, qwen_asr.QwenASRError) as error:
            raise ReadinessRequestError("Invalid Qwen3 model selection.") from error

    if "qwen_asr_chunk_mode" in overrides:
        mode = overrides["qwen_asr_chunk_mode"]
        if not isinstance(mode, str) or mode.strip().lower() not in qwen_asr.QWEN3_CHUNK_MODES:
            raise ReadinessRequestError("Invalid Qwen3 chunk mode selection.")
        overrides["qwen_asr_chunk_mode"] = mode.strip().lower()

    return overrides


class _Refused(Exception):
    def __init__(self, code: str, message: str, status: int):
        super().__init__(message)
        self.answer = (code, message, status)


def _requested() -> tuple[object, bool]:
    """The settings of the request, and whether the time of each word is wanted."""

    too_large = _Refused(
        "request_too_large",
        "The transcription-readiness request exceeds the size limit.",
        413,
    )
    if (
        request.content_length is not None
        and request.content_length > MAXIMUM_READINESS_REQUEST_BYTES
    ):
        raise too_large
    body = request.stream.read(MAXIMUM_READINESS_REQUEST_BYTES + 1)
    if len(body) > MAXIMUM_READINESS_REQUEST_BYTES:
        raise too_large
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
        raise _Refused("validation_error", "The request body must be valid JSON.", 422) from None
    if (
        not isinstance(payload, dict)
        or not {"settings"} <= set(payload) <= {"settings", "word_times"}
        or type(payload.get("word_times", True)) is not bool
    ):
        raise _Refused(
            "validation_error",
            "The request must contain a settings object, and may say word_times.",
            422,
        )
    return payload["settings"], payload.get("word_times", True)


def register_transcription_readiness_routes(app: DomainBlueprints, context: RouteContext) -> None:
    require_scope = context.guards.require_scope
    error_response = context.guards.error_response
    workspace_settings = context.services.workspace_settings
    database = context.services.database

    def assessment(
        selected: dict[str, Any], workspace_id: str, *, word_times: bool, may_download: bool
    ) -> dict[str, Any]:
        connections, _revision = stt_catalogue_snapshot(
            database, context.services.paths, workspace_id=workspace_id
        )
        return assess_transcription(
            selected,
            context.services.capabilities.get(local_mode=False),
            connections["services"],
            word_times=word_times,
            may_download=may_download,
        )

    @app.post("/api/v1/transcription-readiness")
    @require_scope("app.read")
    def transcription_readiness_without_project():
        try:
            supplied, word_times = _requested()
            with database.snapshot_session() as db_session:
                workspace_id = require_speech_access(
                    db_session,
                    context.guards.access_context(),
                    request.args.get("workspace_id"),
                ).workspace.id
                saved = workspace_setting_in_workspace(db_session, workspace_id, "defaults.stt")
                connections, _revision = stt_catalogue_settings_in_session(
                    db_session, workspace_id=workspace_id
                )
            stored = {
                **BUILTIN_DEFAULTS["stt"],
                **(saved.value_json if saved and isinstance(saved.value_json, dict) else {}),
            }
            overrides = _validate_overrides(supplied, stored)
        except _Refused as error:
            return error_response(*error.answer)
        except WorkspaceNotFound:
            return error_response("not_found", "Workspace not found.", 404)
        except (ReadinessRequestError, SpeechScopeInvalid, ValueError) as error:
            return error_response("validation_error", str(error), 422)
        from ..accounts.model_acquisition import may_acquire_models

        # The order a run resolves them in: a chosen connection's own defaults
        # come before the saved ones, and the request before both.
        selected = {**stored, **overrides}
        selected = {**selected, **stt_provider_defaults(connections, selected), **overrides}
        return jsonify(
            assessment(
                adapt_runtime_settings("stt", selected),
                workspace_id,
                word_times=word_times,
                may_download=may_acquire_models(database, context.guards.access_context().actor),
            )
        )

    @app.post("/api/v1/sessions/<session_id>/transcription-readiness")
    @require_scope("app.read")
    @require_session_action(context, ProjectAction.READ)
    def transcription_readiness(session_id: str):
        try:
            supplied, word_times = _requested()
        except _Refused as error:
            return error_response(*error.answer)

        try:
            stored_result = workspace_settings.get(session_id, "stt")
            stored = adapt_runtime_settings("stt", dict(stored_result.get("effective") or {}))
            overrides = _validate_overrides(supplied, stored)
            require_guest_run_choices(database, session_id, {"stt": overrides})
        except KeyError:
            return error_response("not_found", "Project not found.", 404)
        except (ReadinessRequestError, ValueError) as error:
            return error_response("validation_error", str(error), 422)

        from pandrator.logic.dubbing.transcription_readiness import (
            diagnose_transcription_readiness,
            has_pending_download,
            withhold_downloads,
        )

        from ..accounts.model_acquisition import may_acquire_models

        selected = {**stored, **overrides}
        report = diagnose_transcription_readiness(selected)
        # Only an Administrator's run may download a missing model; say so to
        # anyone else instead of promising a download that will be refused.
        may_download = may_acquire_models(database, context.guards.access_context().actor)
        if has_pending_download(report) and not may_download:
            report = withhold_downloads(report, selected)
        with database.snapshot_session() as db_session:
            workspace_id = settings_workspace_id(db_session, session_id=session_id)
            try:
                require_speech_access(db_session, context.guards.access_context(), workspace_id)
                sees_connections = True
            except (AccessDenied, WorkspaceNotFound):
                # A guest of this one project does not learn which services the
                # workspace has connected.
                sees_connections = False
        answer = assessment(
            selected, workspace_id, word_times=word_times, may_download=may_download
        )
        if not sees_connections:
            answer["alternatives"] = [
                item for item in answer["alternatives"] if item["place"] == THIS_COMPUTER
            ]
        report["answer"] = answer
        return jsonify(report)
