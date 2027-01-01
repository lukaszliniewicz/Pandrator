"""Sessionless transcription with private, bounded, expiring file storage."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import shutil
import threading
import time
import wave
from datetime import UTC, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select

from pandrator.logic.cancellable_process import ProcessCancelled, run_cancellable
from pandrator.logic.dubbing.cloud_stt import CloudSTTConfigurationError, CloudSTTFileError
from pandrator.logic.dubbing.crispasr import (
    MODELS,
    normalize_compute_backend,
    normalize_model_quantization,
    normalize_model_quantization_alias,
    validate_model_quantization,
)
from pandrator.logic.dubbing.stt_backends import normalize_stt_backend
from pandrator.logic.dubbing.stt_languages import (
    alias_stt_language,
    validate_stt_language,
)
from pandrator.logic.dubbing.stt_provider_profiles import CLOUD_STT_ENGINE_IDS, is_cloud_stt_engine
from pandrator.logic.dubbing.transcript_normalization import load_transcript
from pandrator.logic.dubbing.transcription import transcribe_source_file_with_metadata
from pandrator.logic.job_failures import explain_job_failure
from pandrator.logic.media.media_process import resolve_ffmpeg_executable
from pandrator.logic.media_input_policy import LOCAL_MEDIA_INPUT_OPTIONS
from pandrator.logic.model_acquisition import ModelAcquisitionDenied
from pandrator.logic.timeline_audio import timeline_audio_filter, timeline_video_null_output
from pandrator.runtime import DataPaths

from ..access.contracts import AccessContext, AccessDenied
from ..access.private_transcription_policy import (
    PrivateTranscriptionNotFound,
    PrivateWorkAction,
    get_private_transcription,
    require_private_workspace,
)
from ..accounts.administration import AdministratorRequired
from ..accounts.auth import Principal
from ..accounts.execution_actor import UserActor, actor_from_principal, current_execution_actor
from ..accounts.private_work_models import QuickTranscriptionOwner
from ..credentials.credentials import SecretRedactor
from ..db.database import Database
from ..db.maintenance_threads import MaintenanceThread
from ..db.models import Job, QuickTranscription, new_id, utcnow
from ..http.idempotency import IdempotencyService
from ..jobs.jobs import JobQueue
from ..jobs.stt_resources import stt_resource_keys
from ..ownership.credential_identity import credential_namespace
from ..ownership.settings_identity import workspace_setting_in_workspace
from ..settings.connection_fields import HostFieldRefused, reach_fields
from ..settings.host_field_trust import require_trusted_host_fields
from .quick_transcription_execution import (
    REQUEST_SETTINGS,
    SELECTION_KEY,
    merged_cloud_settings,
    prepare_private_transcription_execution,
    selected_stt_provider,
    stt_engine_id,
)
from .quick_transcription_schemas import (
    CHUNK_SIZE,
    INLINE_BYTES,
    TranscriptionCreate,
)

logger = logging.getLogger(__name__)

TERMINAL = {"succeeded", "failed", "canceled", "interrupted"}
MIME_TYPES = {
    "txt": "text/plain",
    "srt": "application/x-subrip",
    "json": "application/json",
}
_SELECTION_KEY = SELECTION_KEY
# Advisories a finished transcript shows with its result (the job's own log is
# not kept for temporary transcriptions).
_WARNINGS_KEY = "_warnings"
_STRICT_QUANTIZATION_KEY = "_strict_stt_model_quantization"
_SAFE_PROVENANCE_TOKEN = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")
_SAFE_LANGUAGE_TOKEN = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_SUPPORTED_MODEL_QUANTIZATIONS = frozenset(
    choice for model in MODELS.values() for choice in model.filenames
)


def _empty_selection() -> dict[str, Any]:
    return {
        "requested": {
            "engine": None,
            "language": None,
            "model_quantization": None,
            "compute_backend": None,
        },
        "resolved": {
            "engine": None,
            "language": None,
            "model": None,
            "model_quantization": None,
            "compute_backend": None,
        },
        "runtime": {
            "engine": None,
            "model": None,
            "model_quantization": None,
            "compute_backend": None,
            "language": None,
        },
        "normalization": {},
    }


def _safe_provenance_token(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    return candidate if _SAFE_PROVENANCE_TOKEN.fullmatch(candidate) else None


def _safe_language_token(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    candidate = value.strip()
    return candidate if _SAFE_LANGUAGE_TOKEN.fullmatch(candidate) else None


def _quantization_normalization(raw_value: Any, canonical: str) -> dict[str, Any]:
    if raw_value == canonical:
        return {}
    original = _safe_provenance_token(raw_value)
    return {
        "model_quantization": {"from": original, "to": canonical},
    }


def _resolved_compute_backend(settings: dict[str, Any], engine: str) -> str:
    if engine in CLOUD_STT_ENGINE_IDS:
        return "remote"
    if engine == "qwen3":
        from pandrator.logic.dubbing.qwen_asr import _normalize_backend

        return _normalize_backend(settings)
    return normalize_compute_backend(settings.get("stt_compute_backend"))


def _validate_requested_quantization(value: str | None, engine: str) -> None:
    if value is None:
        return
    if engine in MODELS:
        try:
            validate_model_quantization(value, engine)
        except ValueError as error:
            raise TranscriptionError("validation_error", str(error), 400) from error
    elif engine == "auto":
        normalized = normalize_model_quantization_alias(value)
        if normalized not in _SUPPORTED_MODEL_QUANTIZATIONS:
            choices = ", ".join(sorted(_SUPPORTED_MODEL_QUANTIZATIONS))
            raise TranscriptionError(
                "validation_error",
                f"Unsupported model quantization {value!r} for auto; valid choices are: {choices}.",
                400,
            )


def with_connection_defaults(
    session, workspace_id: str, settings: dict[str, Any], requested: dict[str, Any]
) -> dict[str, Any]:
    """Place the selected speech connection's defaults in a run's stored settings.

    They rank above the built-in and workspace defaults and below the
    request's own choices, the order a session's resolution gives them
    (``resolve_in_session``). Resolving them at creation, not in the worker,
    lets the job reserve the resources its run will use.
    """
    from ..settings.workspace_settings import stt_provider_defaults

    connections = workspace_setting_in_workspace(session, workspace_id, "services.stt")
    value = (
        connections.value_json
        if connections is not None and isinstance(connections.value_json, dict)
        else {}
    )
    defaults = stt_provider_defaults(value, settings)
    if not defaults:
        return settings
    return {**settings, **copy.deepcopy(defaults), **requested}


def _selection_for_request(
    payload: TranscriptionCreate,
    settings: dict[str, Any],
    engine: str,
    *,
    legacy_quantization: Any,
    explicit_quantization: bool,
) -> dict[str, Any]:
    selection = _empty_selection()
    selection["requested"] = {
        "engine": payload.engine,
        "language": payload.language,
        "model_quantization": payload.model_quantization,
        "compute_backend": payload.compute_backend,
    }
    resolved = selection["resolved"]
    resolved["engine"] = engine
    resolved["language"] = (
        _safe_language_token(settings.get("stt_language") or settings.get("whisper_language"))
        or "auto"
    )
    if engine in MODELS:
        quantization = (
            MODELS[engine].default_quantization
            if engine == "qwen3"
            else normalize_model_quantization(settings.get("stt_model_quantization"), engine)
        )
        if engine == "qwen3":
            resolved["model"] = _safe_provenance_token(
                settings.get("qwen_asr_model") or "qwen3_asr_0_6b"
            )
        else:
            resolved["model"] = MODELS[engine].filename_for(quantization)
        resolved["model_quantization"] = quantization
        if not explicit_quantization and engine != "qwen3" and legacy_quantization is not None:
            selection["normalization"] = _quantization_normalization(
                legacy_quantization, quantization
            )
    resolved["compute_backend"] = _resolved_compute_backend(settings, engine)
    return selection


def _transcription_warnings(metadata: Any) -> list[str]:
    """The advisories a finished transcript should carry to its reader."""

    check = metadata.get("language_check") if isinstance(metadata, dict) else None
    message = check.get("message") if isinstance(check, dict) else None
    return [message] if isinstance(message, str) and message.strip() else []


def _saved_warnings(settings: Any) -> list[str]:
    saved = settings.get(_WARNINGS_KEY) if isinstance(settings, dict) else None
    return (
        [warning for warning in saved if isinstance(warning, str)]
        if isinstance(saved, list)
        else []
    )


def _selection_after_transcription(
    initial: dict[str, Any], settings: dict[str, Any], output: Any, native_payload: Any
) -> dict[str, Any]:
    selection = copy.deepcopy(initial) if isinstance(initial, dict) else _empty_selection()
    route = getattr(output, "routing", None)
    route = route if isinstance(route, dict) else {}
    engine_value = route.get("engine") or getattr(output, "engine", None)
    engine = _safe_provenance_token(engine_value)
    if engine:
        selection["resolved"]["engine"] = engine
    language_value = (
        route.get("resolved_language")
        or getattr(output, "resolved_language", None)
        or settings.get("stt_language")
        or settings.get("whisper_language")
    )
    language = _safe_language_token(language_value) or "auto"
    selection["resolved"]["language"] = language

    native_metadata = native_payload.get("metadata") if isinstance(native_payload, dict) else None
    native_metadata = native_metadata if isinstance(native_metadata, dict) else {}
    if engine in CLOUD_STT_ENGINE_IDS:
        model = _safe_provenance_token(native_metadata.get("model"))
    else:
        model = _safe_provenance_token(route.get("model"))
    selected_quantization = None
    if engine in MODELS:
        if engine == "qwen3":
            selected_quantization = MODELS[engine].default_quantization
        elif settings.get(_STRICT_QUANTIZATION_KEY):
            selected_quantization = validate_model_quantization(
                settings.get("stt_model_quantization"), engine
            )
        else:
            selected_quantization = normalize_model_quantization(
                settings.get("stt_model_quantization"), engine
            )
        if not model and engine == "qwen3":
            model = _safe_provenance_token(settings.get("qwen_asr_model") or "qwen3_asr_0_6b")
        elif not model:
            model = MODELS[engine].filename_for(selected_quantization)
        selection["resolved"]["model_quantization"] = selected_quantization
        legacy_quantization = settings.get("stt_model_quantization")
        if (
            engine != "qwen3"
            and selection["requested"].get("model_quantization") is None
            and legacy_quantization is not None
        ):
            selection["normalization"] = _quantization_normalization(
                legacy_quantization, selected_quantization
            )
    selection["resolved"]["model"] = model

    if engine:
        selection["resolved"]["compute_backend"] = _resolved_compute_backend(settings, engine)

    runtime = selection["runtime"]
    header = native_payload.get("crispasr") if isinstance(native_payload, dict) else None
    header = header if isinstance(header, dict) else {}
    runtime["engine"] = _safe_provenance_token(
        getattr(output, "engine", None) or header.get("backend")
    )
    runtime["model"] = _safe_provenance_token(getattr(output, "model", None) or header.get("model"))
    runtime_quantization = getattr(output, "model_quantization", None) or header.get(
        "model_quantization"
    )
    runtime["model_quantization"] = (
        normalize_model_quantization_alias(runtime_quantization)
        if isinstance(runtime_quantization, str)
        and normalize_model_quantization_alias(runtime_quantization)
        in {choice for model_config in MODELS.values() for choice in model_config.filenames}
        else None
    )
    backend = _safe_provenance_token(getattr(output, "compute_backend", None))
    runtime["compute_backend"] = (
        backend if backend in {*("auto", "cpu", "cuda", "vulkan", "metal", "remote")} else None
    )
    native_language = None
    if isinstance(native_payload, dict):
        native_language = (
            native_payload.get("language")
            or header.get("language_detected")
            or header.get("language")
        )
    runtime["language"] = _safe_language_token(
        getattr(output, "resolved_language", None) or native_language
    )
    return selection


class TranscriptionError(ValueError):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status


# The five causes told on the base branch, with their exact codes and sentences.
_BASE_TOLD_CODES = frozenset(
    {"disk_full", "ffmpeg_missing", "media_too_long", "no_audio_track", "service_unreachable"}
)
_SERVICE_UNREACHABLE_MESSAGE = (
    "The transcription service does not answer. Start it or choose another engine, then try again."
)
# Safe sentences for the new causes. None carries a recording's words, a file
# name, a path, or a provider's answer.
_SAFE_FAILURES: dict[str, str] = {
    "media_unreadable": "The recording could not be read. Check the file and try again.",
    "engine_missing": (
        "The selected speech recognition engine is not installed. "
        "Install it or choose another engine, then try again."
    ),
    "model_download_not_allowed": (
        "The selected model is not on this computer and only an Administrator may "
        "download it. Ask an Administrator to install it, or choose another model."
    ),
    "provider_refused": (
        "The speech service refused the request. Check the provider's settings or try again later."
    ),
}
# Its sentence is the error's own: it names settings and their limits, nothing else.
_SERVICE_SETUP = "service_setup"
_TOLD_FAILURES = _BASE_TOLD_CODES | frozenset(_SAFE_FAILURES) | {_SERVICE_SETUP}
_GENERIC_FAILURE_MESSAGE = "Transcription failed. Check that the media is readable and the selected STT service is available."
_BASE_GENERIC_FAILURE = "Transcription failed. Check the media and configured STT service."
_MEDIA_SUFFIXES = frozenset(
    {".wav", ".mp3", ".mp4", ".m4a", ".flac", ".ogg", ".mkv", ".webm", ".mov", ".avi"}
)
# cloud_stt.py:984 puts the HTTP status into this fixed form.
_CLOUD_STT_STATUS = re.compile(r"Azure Speech request failed with HTTP (401|403|429)\.")
_REFUSED_HTTP_STATUSES = frozenset({401, 403, 429})


def _response_status(error: Exception) -> int | None:
    response = getattr(error, "response", None)
    if response is None:
        return None
    try:
        return int(response.status_code)
    except (AttributeError, TypeError, ValueError):
        return None


def _classify_failure(error: Exception) -> str | None:
    """A new safe code from explicit exception types or a fixed HTTP status, else None."""

    if isinstance(error, (ModelAcquisitionDenied, AdministratorRequired)):
        return "model_download_not_allowed"
    status = _response_status(error)
    if status in _REFUSED_HTTP_STATUSES or _CLOUD_STT_STATUS.search(str(error)):
        return "provider_refused"
    if isinstance(error, (ModuleNotFoundError, ImportError)):
        return "engine_missing"
    if isinstance(error, FileNotFoundError):
        missing = str(error.filename or "")
        suffix = Path(missing).suffix.casefold()
        if suffix in _MEDIA_SUFFIXES:
            return "media_unreadable"
        return "engine_missing" if missing else "media_unreadable"
    known = explain_job_failure(error)
    if known is not None and known.code not in _BASE_TOLD_CODES:
        return "media_unreadable"
    return None


def _told_failure(error: Exception) -> Exception:
    if isinstance(error, TranscriptionError):
        return error
    if isinstance(error, CloudSTTConfigurationError) and not isinstance(error, CloudSTTFileError):
        return TranscriptionError(_SERVICE_SETUP, str(error))
    known = explain_job_failure(error)
    if known is not None and known.code in _BASE_TOLD_CODES:
        message = (
            _SERVICE_UNREACHABLE_MESSAGE if known.code == "service_unreachable" else known.message
        )
        return TranscriptionError(known.code, message)
    code = _classify_failure(error)
    if code is None:
        # Outside the filtered job log, and without any text of the recording.
        logger.warning("Quick transcription failed with %s.", type(error).__name__)
        return RuntimeError(_BASE_GENERIC_FAILURE)
    return TranscriptionError(code, _SAFE_FAILURES[code])


def _aware(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _native_transcript_text(payload: Any) -> str:
    """Read recognizer text even when its segments have no native timing."""

    if not isinstance(payload, dict):
        return ""
    for key in ("segments", "transcription"):
        entries = payload.get(key)
        if not isinstance(entries, list):
            continue
        texts = [
            str(entry.get("text") or "").replace("\n", " ").strip()
            for entry in entries
            if isinstance(entry, dict) and str(entry.get("text") or "").strip()
        ]
        if texts:
            return "\n".join(texts)
    text = payload.get("text")
    return str(text).strip() if isinstance(text, str) else ""


class QuickTranscriptionService:
    def __init__(self, database: Database, paths: DataPaths, jobs: JobQueue):
        self.database = database
        self.paths = paths
        self.jobs = jobs
        self.root = paths.root / "quick-transcriptions"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.idempotency = IdempotencyService(database, SecretRedactor(database, paths))
        self._stop = threading.Event()
        self._thread: MaintenanceThread | None = None

    def _directory(self, identifier: str) -> Path:
        # Identifiers come from a database record, never a caller's path.
        return self.root / identifier

    @staticmethod
    def _context(principal: Principal) -> AccessContext:
        try:
            actor = actor_from_principal(principal)
            if type(actor) is not UserActor:
                raise ValueError("An authenticated user actor is required.")
            return AccessContext(actor)
        except (TypeError, ValueError):
            raise TranscriptionError(
                "scope_denied", "The requested action is not permitted.", 403
            ) from None

    @staticmethod
    def _private_workspace(session, context: AccessContext) -> str:
        try:
            return require_private_workspace(session, context, PrivateWorkAction.RUN)
        except AccessDenied:
            raise TranscriptionError(
                "scope_denied", "The requested action is not permitted.", 403
            ) from None

    def _owned(
        self,
        session,
        identifier: str,
        context: AccessContext,
        *,
        action: PrivateWorkAction = PrivateWorkAction.READ,
        allow_gone=False,
    ):
        try:
            record = get_private_transcription(session, context, identifier, action)
        except PrivateTranscriptionNotFound:
            raise TranscriptionError("not_found", "Transcription not found.", 404) from None
        except AccessDenied:
            raise TranscriptionError(
                "scope_denied", "The requested action is not permitted.", 403
            ) from None
        if not allow_gone and (
            record.state in {"deleted", "expired", "deleting"}
            or _aware(record.expires_at) <= utcnow()
        ):
            raise TranscriptionError(
                "transcription_expired",
                "This temporary transcription has expired or was deleted.",
                410,
            )
        return record

    def create(
        self, principal: Principal, payload: TranscriptionCreate, key: str
    ) -> dict[str, Any]:
        context = self._context(principal)
        with self.database.snapshot_session() as session:
            self._private_workspace(session, context)
        self.cleanup()
        with self.database.immediate_session() as session:
            workspace_id = self._private_workspace(session, context)
            reservation = self.idempotency.begin(
                session,
                principal=principal,
                operation_id="createQuickTranscription",
                idempotency_key=key,
                payload=payload.model_dump(mode="json"),
            )
            if reservation.response is not None:
                identifier = reservation.response[0]["id"]
                record = self._owned(session, identifier, context, action=PrivateWorkAction.RUN)
                return self._snapshot(session, record, include_result=False)
            # Snapshot ordinary non-secret configured defaults, then resolve credentials only in the worker.
            from ..settings.settings_policy import BUILTIN_DEFAULTS

            settings = copy.deepcopy(BUILTIN_DEFAULTS["stt"])
            defaults = workspace_setting_in_workspace(session, workspace_id, "defaults.stt")
            if defaults and isinstance(defaults.value_json, dict):
                settings.update(copy.deepcopy(defaults.value_json))
            # Host executables and paths come only from trusted layers.
            require_trusted_host_fields(
                session,
                workspace_id,
                resolved={"stt": settings},
                inline={},
                stored={"stt": settings},
                where="quick_transcription",
            )
            legacy_quantization = settings.get("stt_model_quantization")
            explicit_quantization = payload.model_quantization is not None
            requested: dict[str, Any] = {}
            for field, setting in REQUEST_SETTINGS.items():
                value = getattr(payload, field)
                if value is not None:
                    settings[setting] = value
                    requested[setting] = value
            settings = with_connection_defaults(session, workspace_id, settings, requested)
            canonical_engine = normalize_stt_backend(
                settings.get("stt_engine") or settings.get("stt_backend")
            )
            _validate_requested_quantization(payload.model_quantization, canonical_engine)
            if explicit_quantization and canonical_engine in {*MODELS, "auto"}:
                settings[_STRICT_QUANTIZATION_KEY] = True
            if canonical_engine == "qwen3":
                if payload.compute_backend is not None:
                    settings["qwen_asr_backend"] = payload.compute_backend
                from pandrator.logic.dubbing.qwen_asr import (
                    QwenASRError,
                    normalize_qwen_asr_language,
                    validate_transcription_settings,
                )

                try:
                    requested_language = normalize_qwen_asr_language(
                        settings.get("stt_language") or settings.get("whisper_language")
                    )
                    validated = validate_transcription_settings(
                        settings,
                        require_word_timestamps=(
                            payload.format != "txt" and requested_language != "auto"
                        ),
                    )
                except QwenASRError as error:
                    raise TranscriptionError("unsupported_language", str(error), 400) from error
                settings["stt_language"] = validated["language"]
            elif canonical_engine not in CLOUD_STT_ENGINE_IDS:
                try:
                    settings["stt_language"] = validate_stt_language(
                        canonical_engine,
                        alias_stt_language(
                            settings.get("stt_language") or settings.get("whisper_language"),
                            canonical_engine,
                        ),
                    )
                except ValueError as error:
                    raise TranscriptionError("unsupported_language", str(error), 400) from error
            selection = _selection_for_request(
                payload,
                settings,
                canonical_engine,
                legacy_quantization=legacy_quantization,
                explicit_quantization=explicit_quantization,
            )
            settings = self.idempotency.redactor.redact_value(settings)
            settings[_SELECTION_KEY] = selection

            active = session.scalars(
                select(QuickTranscription).where(
                    QuickTranscription.id.in_(
                        select(QuickTranscriptionOwner.transcription_id).where(
                            QuickTranscriptionOwner.user_id == context.actor.user_id
                        )
                    ),
                    QuickTranscription.state.not_in(["deleted", "expired"]),
                )
            ).all()
            if len(active) >= 20:
                raise TranscriptionError(
                    "transcription_limit",
                    "Delete an earlier temporary transcription before starting another.",
                    429,
                )
            record = QuickTranscription(
                id=new_id(),
                owner_subject=principal.subject,
                source_suffix=Path(payload.filename).suffix.lower(),
                size_bytes=payload.size_bytes,
                sha256=payload.sha256.lower(),
                format=payload.format,
                settings_json=settings,
                expires_at=utcnow() + timedelta(hours=1),
            )
            session.add(record)
            session.flush()
            session.add(
                QuickTranscriptionOwner(
                    transcription_id=record.id,
                    user_id=context.actor.user_id,
                    workspace_id=workspace_id,
                )
            )
            session.flush()
            result = self._snapshot(session, record, include_result=False)
            # Store only the opaque identity in idempotency history, never result text or input filenames.
            self.idempotency.complete(
                session,
                reservation,
                response={"id": record.id},
                status_code=201,
                resource_kind="quick_transcription",
                resource_id=record.id,
            )
        return result

    def upload_chunk(self, identifier: str, context: AccessContext, index: int, data: bytes):
        if index < 0 or not data or len(data) > CHUNK_SIZE:
            raise TranscriptionError("invalid_chunk", "Chunks must contain 1–8 MiB of audio data.")
        with self.database.immediate_session() as session:
            record = self._owned(session, identifier, context, action=PrivateWorkAction.RUN)
            if record.state != "uploading":
                raise TranscriptionError(
                    "upload_closed",
                    "This transcription has already been submitted.",
                    409,
                )
            directory = self._directory(record.id)
            directory.mkdir(mode=0o700, exist_ok=True)
            path = directory / f"chunk-{index}"
            if index < record.next_chunk_index:
                if (
                    not path.is_file()
                    or hashlib.sha256(path.read_bytes()).digest() != hashlib.sha256(data).digest()
                ):
                    raise TranscriptionError(
                        "chunk_conflict",
                        "This chunk index already contains different bytes.",
                        409,
                    )
                return self._snapshot(session, record, include_result=False)
            if index != record.next_chunk_index:
                raise TranscriptionError(
                    "chunk_out_of_order", "Upload the next expected chunk.", 409
                )
            expected = min(CHUNK_SIZE, record.size_bytes - record.uploaded_bytes)
            if len(data) != expected:
                raise TranscriptionError(
                    "invalid_chunk_size",
                    "Chunk size does not match the declared upload.",
                )
            temporary = path.with_suffix(".partial")
            temporary.write_bytes(data)
            temporary.replace(path)
            record.uploaded_bytes += len(data)
            record.next_chunk_index += 1
            return self._snapshot(session, record, include_result=False)

    def start(self, identifier: str, context: AccessContext):
        with self.database.immediate_session() as session:
            record = self._owned(session, identifier, context, action=PrivateWorkAction.RUN)
            owner = session.get(QuickTranscriptionOwner, record.id)
            assert owner is not None
            if record.job_id:
                return self._snapshot(session, record, include_result=False)
            if record.state != "uploading" or record.uploaded_bytes != record.size_bytes:
                raise TranscriptionError(
                    "upload_incomplete",
                    "Upload the complete source before transcription.",
                    409,
                )
            # Saved settings are checked again before any attempt is spent on
            # them: an upload saved before creation checked host fields keeps
            # what it captured. The worker checks them once more.
            saved = dict(record.settings_json or {})
            saved.pop(_SELECTION_KEY, None)
            saved.pop(_WARNINGS_KEY, None)
            require_trusted_host_fields(
                session,
                owner.workspace_id,
                resolved={"stt": saved},
                inline={},
                stored={"stt": saved},
                where="quick_transcription",
            )
            engine = stt_engine_id(saved)
            if (
                is_cloud_stt_engine(saved.get("stt_engine") or saved.get("stt_backend"))
                and not credential_namespace(session, owner.workspace_id).host_credentials_allowed
            ):
                # The worker runs the selected provider record's settings too.
                selected = selected_stt_provider(session, owner.workspace_id, engine)
                if host := reach_fields(merged_cloud_settings(saved, selected)).host:
                    raise HostFieldRefused(
                        tuple(f"stt.{path}" for path in host), where="quick_transcription"
                    )
            directory = self._directory(record.id)
            source = directory / f"source{record.source_suffix}"
            digest = hashlib.sha256()
            with source.open("wb") as output:
                for index in range(record.next_chunk_index):
                    with (directory / f"chunk-{index}").open("rb") as chunk:
                        while data := chunk.read(1024 * 1024):
                            digest.update(data)
                            output.write(data)
            if digest.hexdigest() != record.sha256:
                source.unlink(missing_ok=True)
                raise TranscriptionError(
                    "source_hash_mismatch",
                    "The uploaded audio does not match its SHA-256 checksum.",
                    409,
                )
            actor_token = current_execution_actor.set(context.actor)
            try:
                job = self.jobs.enqueue_in_session(
                    session,
                    "transcription.quick",
                    {"transcription_id": record.id},
                    workspace_id=owner.workspace_id,
                    resource_keys=stt_resource_keys(record.settings_json),
                    max_attempts=1,
                )
            finally:
                current_execution_actor.reset(actor_token)
            record.job_id = job.id
            record.state = "submitted"
            record.expires_at = utcnow() + timedelta(hours=24)
            # Keep chunks until commit, so an interrupted submit can safely retry.
            return self._snapshot(session, record, include_result=False)

    def _snapshot(self, session, record, *, format=None, include_result=True):
        job = (
            session.get(Job, record.job_id)
            if record.job_id and record.state != "finished"
            else None
        )
        selected = format or record.format
        if selected not in MIME_TYPES:
            raise TranscriptionError("invalid_format", "Choose txt, srt, or json.")
        available_formats = self._available_formats(record.format)
        if selected not in available_formats:
            raise TranscriptionError(
                "timing_not_requested",
                "Word timings were not requested, so an SRT result is unavailable.",
                409,
            )
        status = job.status if job else record.state
        if record.state in {"failed", "canceled"} and status not in TERMINAL:
            status = record.state
        if record.state == "finished":
            status = "succeeded"
        if record.state in {"deleted", "expired", "deleting"}:
            status = record.state
        result = {
            "id": record.id,
            "job_id": record.job_id,
            "status": status,
            "progress": 1.0 if record.state == "finished" else job.progress if job else 0,
            "progress_detail": "Transcript ready"
            if record.state == "finished"
            else job.progress_detail
            if job
            else None,
            "expires_at": _aware(record.expires_at).isoformat(),
            "format": selected,
            "available_formats": available_formats,
            "chunk_size": CHUNK_SIZE,
            "next_chunk_index": record.next_chunk_index,
            "uploaded_bytes": record.uploaded_bytes,
            "size_bytes": record.size_bytes,
            "selection": copy.deepcopy(
                record.settings_json.get(_SELECTION_KEY)
                if isinstance(record.settings_json, dict)
                and isinstance(record.settings_json.get(_SELECTION_KEY), dict)
                else _empty_selection()
            ),
            "warnings": _saved_warnings(record.settings_json),
            "result_available": record.state == "finished"
            and (self._directory(record.id) / f"result.{selected}").is_file(),
            "inline_result": False,
            "result_url": f"/api/v1/transcriptions/{record.id}/result?format={selected}",
        }
        if result["result_available"]:
            path = self._directory(record.id) / f"result.{selected}"
            if include_result and path.stat().st_size <= INLINE_BYTES:
                content = path.read_text(encoding="utf-8")
                result["result"] = {
                    "format": selected,
                    "mime_type": MIME_TYPES[selected],
                    "content": json.loads(content) if selected == "json" else content,
                    "size_bytes": path.stat().st_size,
                }
                result["inline_result"] = True
        if status in {"failed", "interrupted"}:
            code = job.error_code if job is not None else None
            message = job.error_message if job is not None else None
            if code in _TOLD_FAILURES and message:
                result["error"] = {"code": code, "message": message}
            else:
                result["error"] = {
                    "code": "transcription_failed",
                    "message": _GENERIC_FAILURE_MESSAGE,
                }
        return result

    def get(
        self,
        identifier: str,
        context: AccessContext,
        *,
        format=None,
        wait_seconds: float = 0,
        action: PrivateWorkAction = PrivateWorkAction.READ,
    ):
        if action is not PrivateWorkAction.READ and action is not PrivateWorkAction.RUN:
            raise ValueError("Invalid transcription observation action.")
        deadline = time.monotonic() + min(30, max(0, wait_seconds))
        while True:
            with self.database.snapshot_session() as session:
                record = self._owned(session, identifier, context, action=action)
                result = self._snapshot(session, record, format=format)
            if result["status"] in TERMINAL | {"uploading"} or time.monotonic() >= deadline:
                return result
            time.sleep(min(0.2, max(0, deadline - time.monotonic())))

    def result(
        self,
        identifier: str,
        context: AccessContext,
        format: str,
        *,
        action: PrivateWorkAction = PrivateWorkAction.READ,
    ):
        if action is not PrivateWorkAction.READ and action is not PrivateWorkAction.RUN:
            raise ValueError("Invalid transcription observation action.")
        if format not in MIME_TYPES:
            raise TranscriptionError("invalid_format", "Choose txt, srt, or json.")
        # Read under the same short lock used by deletion to avoid a read/delete race.
        with self.database.immediate_session() as session:
            record = self._owned(session, identifier, context, action=action)
            if format not in self._available_formats(record.format):
                raise TranscriptionError(
                    "timing_not_requested",
                    "Word timings were not requested, so an SRT result is unavailable.",
                    409,
                )
            if record.state != "finished":
                raise TranscriptionError(
                    "result_not_ready", "The transcript is not ready yet.", 409
                )
            path = self._directory(record.id) / f"result.{format}"
            if not path.is_file():
                raise TranscriptionError(
                    "result_unavailable",
                    "The temporary transcript is no longer available.",
                    410,
                )
            return path.read_text(encoding="utf-8")

    @staticmethod
    def _available_formats(transcript_format: str) -> list[str]:
        # ``format`` is frozen with the uploaded request and therefore also
        # freezes whether precise word timing and SRT publication were asked for.
        return ["txt", "json"] if transcript_format == "txt" else ["txt", "srt", "json"]

    def cancel(self, identifier: str, context: AccessContext, *, delete=False):
        with self.database.immediate_session() as session:
            record = self._owned(
                session, identifier, context, action=PrivateWorkAction.RUN, allow_gone=True
            )
            job = session.get(Job, record.job_id) if record.job_id else None
            if job and job.status not in TERMINAL:
                job = self.jobs.request_cancel_in_session(session, job.id)
            if delete:
                record.state = "deleting"
            elif not job:
                record.state = "canceled"
                record.expires_at = utcnow() + timedelta(hours=1)
            if not job or job.status in TERMINAL:
                self._remove_inputs(record.id)
                if delete:
                    self._erase(session, record, "deleted")
            return self._snapshot(session, record, include_result=False)

    def _remove_path(self, path: Path):
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink(missing_ok=True)
        except OSError as error:
            # Report the class only; nothing about the file's name or contents.
            logger.warning(
                "Quick transcription cleanup could not remove an item: %s", type(error).__name__
            )

    def _remove_inputs(self, identifier: str):
        directory = self._directory(identifier)
        if directory.is_dir():
            for child in directory.iterdir():
                if not child.name.startswith("result."):
                    self._remove_path(child)

    def _erase(self, session, record, state):
        directory = self._directory(record.id)
        removed = True
        if directory.exists():
            self._remove_path(directory)
            removed = not directory.exists()
        # A held-open folder stays in "deleting" so maintenance tries again,
        # while its settings, hash and job text are cleared immediately.
        record.state = state if removed else "deleting"
        record.settings_json = {}
        record.sha256 = ""
        record.source_suffix = ""
        record.expires_at = utcnow()
        if record.job_id:
            job = session.get(Job, record.job_id)
            if job:
                job.result_json = None
                job.error_message = None

    def cleanup(self):
        with self.database.immediate_session() as session:
            records = session.scalars(
                select(QuickTranscription).where(
                    QuickTranscription.state.not_in(["deleted", "expired"])
                )
            ).all()
            for record in records:
                job = session.get(Job, record.job_id) if record.job_id else None
                expired = _aware(record.expires_at) <= utcnow()
                if record.state == "deleting" or expired:
                    if job and job.status not in TERMINAL:
                        self.jobs.request_cancel_in_session(session, job.id)
                        record.state = "deleting"
                    else:
                        self._erase(session, record, "expired" if expired else "deleted")
                elif job and job.status in TERMINAL:
                    self._remove_inputs(record.id)
                    if record.state == "submitted":
                        # The worker marks a committed result finished itself;
                        # a job that ended without one failed or was canceled.
                        record.state = (
                            "finished"
                            if job.status == "succeeded"
                            else "canceled"
                            if job.status == "canceled"
                            else "failed"
                        )
                        record.expires_at = utcnow() + timedelta(hours=1)
            # Crash-before-commit scratch directories have no record; active records are never swept.
            known = set(session.scalars(select(QuickTranscription.id)).all())
            for directory in self.root.iterdir():
                if directory.is_dir() and directory.name not in known:
                    self._remove_path(directory)

    def start_maintenance(self):
        if self._thread is not None:
            return

        def maintain():
            while not self._stop.is_set():
                try:
                    self.cleanup()
                except Exception:
                    # Retry on the next tick; never put audio or transcript data in maintenance logs.
                    pass
                self._stop.wait(30)

        self._thread = MaintenanceThread(
            target=maintain, name="quick-transcription-cleanup", daemon=True
        )
        self._thread.start()

    def stop_maintenance(self, *, timeout: float | None = 2) -> bool:
        self._stop.set()
        thread = self._thread
        if thread is None:
            return True
        if thread is threading.current_thread():
            return False
        return thread.finish(timeout=timeout)

    def run(self, payload, progress, cancel_event):
        identifier = str(payload["transcription_id"])
        execution = prepare_private_transcription_execution(
            self.database, self.paths, payload, cancel_event
        )
        header = execution.header
        identifier = header.transcription_id
        settings = copy.deepcopy(execution.settings)
        source_suffix = header.source_suffix
        transcript_format = header.format
        generation = header.lease[2]
        initial_selection = settings.pop(_SELECTION_KEY, None)
        settings.pop(_WARNINGS_KEY, None)
        require_word_timestamps = transcript_format != "txt"
        directory = self._directory(identifier)
        suffix = f"-{new_id()}"
        scratch = directory / f"attempt-{generation}{suffix}"
        scratch_owned = False
        committed = False
        moved_outputs: list[Path] = []
        original_progress = progress

        def report_progress(value, detail=None):
            if committed:
                with self.database.snapshot_session() as unit:
                    execution.check_in_session(unit, allow_finished=True)
            else:
                execution.before_io()
            original_progress(value, detail)

        progress = report_progress

        def output_path(value):
            path = Path(value)
            execution.before_io()
            resolved = path.resolve()
            if (
                path.is_symlink()
                or not resolved.is_relative_to(scratch.resolve())
                or not resolved.is_file()
            ):
                raise ValueError(
                    "The transcription output is missing or outside its temporary directory."
                )
            return resolved

        try:
            execution.check_source()
            execution.before_io()
            scratch.mkdir(mode=0o700)
            scratch_owned = True
            progress(0.05, "Preparing audio")
            normalized = scratch / "audio.wav"
            source_path = directory / f"source{source_suffix}"
            execution.before_io()
            run_cancellable(
                [
                    resolve_ffmpeg_executable(),
                    "-nostdin",
                    "-v",
                    "error",
                    "-y",
                    *LOCAL_MEDIA_INPUT_OPTIONS,
                    "-i",
                    str(source_path),
                    "-map",
                    "0:a:0",
                    "-t",
                    "7201",
                    "-vn",
                    "-ac",
                    "1",
                    "-ar",
                    "16000",
                    "-af",
                    timeline_audio_filter(),
                    "-c:a",
                    "pcm_s16le",
                    str(normalized),
                    *timeline_video_null_output(source_path, limit_seconds=7201),
                ],
                cancel_event=cancel_event,
                check=True,
                capture_output=True,
            )
            execution.before_io()
            with wave.open(str(normalized), "rb") as audio:
                if audio.getnframes() / audio.getframerate() > 7200:
                    raise TranscriptionError(
                        "media_too_long",
                        "Quick transcription supports media up to two hours.",
                    )
            settings = execution.runtime_settings(settings)

            def report(value, _detail=None):
                progress(0.15 + 0.8 * value, "Transcribing audio")

            execution.before_io()
            output = transcribe_source_file_with_metadata(
                scratch,
                normalized,
                settings,
                source_is_normalized=True,
                require_word_timestamps=require_word_timestamps,
                cancel_event=cancel_event,
                progress_callback=report,
                before_io=execution.before_io,
                cloud_request_func=execution.cloud_request,
            )
            words_path = output_path(output.word_timestamps_path)
            execution.before_io()
            native_payload = json.loads(words_path.read_text(encoding="utf-8-sig"))
            execution.before_io()
            transcript = load_transcript(words_path)
            canonical = transcript.to_dict()
            canonical["engine"] = output.engine
            canonical["compute_backend"] = output.compute_backend
            transcript_text = "\n".join(
                segment.text.replace("\n", " ").strip() for segment in transcript.segments
            )
            if not require_word_timestamps:
                transcript_text = _native_transcript_text(native_payload) or transcript_text
            canonical["text"] = transcript_text
            source_metadata = (
                native_payload.get("metadata") if isinstance(native_payload, dict) else None
            )
            if isinstance(source_metadata, dict):
                canonical.setdefault("metadata", {}).update(source_metadata)
            selection = _selection_after_transcription(
                initial_selection, settings, output, native_payload
            )
            canonical["selection"] = selection
            warnings = _transcription_warnings(canonical.get("metadata"))
            execution.before_io()
            (scratch / "result.json").write_text(
                json.dumps(canonical, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            execution.before_io()
            (scratch / "result.txt").write_text(canonical["text"], encoding="utf-8")
            available_formats = self._available_formats(transcript_format)
            if require_word_timestamps:
                srt_path = output_path(output.srt_path)
                execution.before_io()
                shutil.copyfile(srt_path, scratch / "result.srt")
            with self.database.immediate_session() as session:
                execution.check_in_session(session)
                record = session.get(QuickTranscription, identifier)
                if cancel_event.is_set():
                    raise ProcessCancelled("Transcription was canceled.")
                assert record is not None
                if any((directory / f"result.{format}").exists() for format in available_formats):
                    raise FileExistsError("A transcription result already exists.")
                for format in available_formats:
                    destination = directory / f"result.{format}"
                    (scratch / f"result.{format}").replace(destination)
                    moved_outputs.append(destination)
                saved_settings = copy.deepcopy(record.settings_json or {})
                saved_settings[_SELECTION_KEY] = selection
                if warnings:
                    saved_settings[_WARNINGS_KEY] = warnings
                else:
                    saved_settings.pop(_WARNINGS_KEY, None)
                record.settings_json = saved_settings
                record.expires_at = utcnow() + timedelta(hours=1)
                record.state = "finished"
                if cancel_event.is_set():
                    raise ProcessCancelled("Transcription was canceled.")
                execution.check_in_session(session, allow_finished=True)
            committed = True
            progress(1, "Transcript ready")
            return {}  # Transcript content is deliberately absent from generic job/event history.
        except ProcessCancelled:
            raise
        except Exception as error:
            execution.raise_if_failed()
            if cancel_event.is_set():
                raise ProcessCancelled("Transcription was canceled.") from None
            raise _told_failure(error) from None
        finally:
            if scratch_owned:
                shutil.rmtree(scratch, ignore_errors=True)
            if moved_outputs and not committed:
                retain = True
                try:
                    with self.database.snapshot_session() as unit:
                        retain = execution.result_is_committed(unit)
                except Exception:
                    pass
                if not retain:
                    for path in moved_outputs:
                        path.unlink(missing_ok=True)
            try:
                with self.database.immediate_session() as unit:
                    if execution.may_cleanup_inputs(unit):
                        self._remove_inputs(identifier)
            except Exception:
                # Uncertain ownership cannot authorize removing uploaded inputs.
                pass
