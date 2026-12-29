"""Immutable workflow previews and atomic execute-once submissions."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from sqlalchemy import or_, select
from sqlalchemy.orm import Session, load_only

from pandrator.logic.dubbing.languages import (
    require_distinct_translation_languages,
    translation_source_language_from_settings,
)

from .access.contracts import AccessContext, AccessDenied, ProjectAction
from .access.session_policy import require_session_access
from .accounts.execution_actor import UserActor, actor_from_principal, execution_actor_scope
from .auth import Principal
from .credentials import contains_inline_secret, is_sensitive_field
from .database import Database
from .export_audio_version import (
    active_plan_assemblies,
    bind_expected_assembly,
    describe_export_audio,
    named_version_artifact_id,
    run_can_be_exported,
    utc_aware,
    utc_iso,
)
from .export_contract import (
    export_requires_generation_assembly,
    export_uses_generated_audio,
)
from .generation_audio_versions import audio_version_take_ids
from .generation_history_reads import GenerationHistoryReader
from .idempotency import IdempotencyService
from .installed_speech_model import SpeechVoiceNotChosen
from .jobs import JobQueue
from .models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    OutcomePlan,
    OutputAssembly,
    Provider,
    ProviderModel,
    SessionRecord,
    SessionSetting,
    SessionSource,
    SessionStageSelection,
    SourceAsset,
    WorkflowExecutionPlan,
    WorkspaceSetting,
    generation_revision_blocks_table,
    utcnow,
)
from .outcome_plans import resolve_workflow_inputs
from .provider_identity import provider_namespace
from .speech_plan_state import PreparationSettingsChanged
from .work import WorkService
from .workflow_generation_preflight import GenerationPreflightError
from .workflow_inputs import workflow_transformations
from .workflow_prerequisites import WorkflowPrerequisiteService
from .workflow_resolution import STAGE_SETTING_SECTIONS
from .workflow_resolution_types import ResolvedWorkflowStage
from .workflow_stage_types import stage_key_from_input, stage_settings_from_input
from .workflow_stages import _workflow_primary_source
from .workflows import WorkflowService

logger = logging.getLogger(__name__)

PLAN_SCHEMA_VERSION = "1"
# Export plans may all be executed side by side: an export resolves its output
# assembly and file names at execution, so the outputs a sibling export added
# never change what this plan produces. Plans stored before this variant
# existed carry no marker and keep comparing against the full snapshot.
FINGERPRINT_FULL = "full"
FINGERPRINT_EXPORT = "export_outputs_ignored"
EXPORT_PLAN_TARGET_STAGE = "export"
# Roles an export job registers for its own files; "export" is the generic
# output and soundtrack/subtitle tracks add a suffix.
EXPORT_OUTPUT_ROLE = "export"
EXPORT_OUTPUT_ROLE_PREFIX = "export_"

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


def canonical_json(value: Any) -> str:
    """Serialize a plan deterministically for hashing and comparison."""

    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def canonical_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


# Step decisions whose work the executor performs rather than reusing a
# stored artifact.
_RUN_DECISIONS = frozenset({"run", "rerun_explicit"})


def _step_will_run(step: dict[str, Any]) -> bool:
    """Return whether the plan will perform this step instead of reusing."""

    return str(step.get("decision") or "") in _RUN_DECISIONS


def _cleans_source(steps: list[dict[str, Any]]) -> bool:
    """Return whether the plan cleans the book, and so uses what was put back."""

    return any(step.get("stage") == "clean_source" and _step_will_run(step) for step in steps)


# The step that writes the text which speech reads.
_SPEECH_INPUT_STAGES = {
    "source": "transcribe",
    "media_edit": "edit_media",
    "correction": "correct",
    "translation": "translate",
    "prepared_text": "prepare_text",
    "tts_optimized": "optimize_tts",
}


def _usable_language_value(value: object) -> str:
    normalized = str(value or "").strip()
    return "" if normalized.lower() in {"", "auto", "und", "unknown"} else normalized


def _safe_endpoint(value: object) -> str | None:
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


def _contains_url_credentials(value: Any) -> bool:
    if isinstance(value, dict):
        return any(_contains_url_credentials(item) for item in value.values())
    if isinstance(value, list):
        return any(_contains_url_credentials(item) for item in value)
    if not isinstance(value, str) or "://" not in value:
        return False
    parsed = urlsplit(value)
    return bool(
        parsed.username
        or parsed.password
        or any(
            is_sensitive_field(key)
            for key, _item in parse_qsl(
                parsed.query,
                keep_blank_values=True,
            )
        )
    )


def _is_export_execution_output(artifact, assembly_artifact_ids: set[str]) -> bool:
    """Return whether an export execution itself can add this artifact.

    Export files carry the generic "export" role or an "export_" prefix. An
    export that must assemble its generation run also publishes the assembly's
    audio artifact, so the artifact an output assembly points at counts too.
    A mixed export caches its soundtrack master, which is derived output, not
    a reviewed input.
    """

    role = str(getattr(artifact, "role", "") or "")
    if role == EXPORT_OUTPUT_ROLE or role.startswith(EXPORT_OUTPUT_ROLE_PREFIX):
        return True
    if role == "soundtrack_master":
        return True
    return artifact.id in assembly_artifact_ids


_EXPORT_OUTPUT_KEYS = (
    "audio_mode",
    "export_mode",
    "subtitle_mode",
    "subtitle_selection",
    "video_tail_extension_policy",
)
_EXPORT_AUDIO_KEYS = ("synchronization_speed",)
# The keys that decide what the transcription and speech stages will do. A plan
# reports them with their origin so an inherited engine or voice route cannot
# pass unseen.
_STT_DECISION_KEYS = ("stt_engine", "stt_model_quantization", "stt_language")
_TTS_DECISION_KEYS = (
    "service",
    "model",
    "voice",
    "language",
    "tts_concurrent_requests",
)


def _flat_speech_override_of(
    overrides: dict[str, Any], payload: dict[str, Any]
) -> dict[str, Any]:
    """Return the speech settings this run alone changes with flat values.

    They reach the stage's settings and not the resolved snapshot. Only the caller's
    own values are taken: the stage's settings hold other sections' fields as well.
    """

    from .settings_policy import flat_speech_override

    if payload.get("target_stage") == "generate_audio":
        sections = STAGE_SETTING_SECTIONS["generate_audio"]
        supplied: Any = {
            key: value
            for key, value in overrides.items()
            if key not in sections and key not in {"stage_settings", "reuse_stages"}
        }
    else:
        stages = overrides.get("stage_settings")
        stages = stage_settings_from_input(stages) if isinstance(stages, dict) else {}
        supplied = stages.get("generate_audio")
    return flat_speech_override(supplied) if isinstance(supplied, dict) else {}


def _resolved_section(
    snapshot: dict[str, Any], section: str, keys: tuple[str, ...]
) -> dict[str, Any] | None:
    """Return the resolved section, or its flat equivalent when there is none.

    A section that supplies nothing is not authoritative, so it reports nothing
    and the caller falls back to the layered session snapshot.
    """

    value = snapshot.get(section)
    if isinstance(value, dict) and value:
        return value
    selected = {key: snapshot[key] for key in keys if key in snapshot}
    return selected or None


def _effective_output_flag(
    resolved_snapshot: dict[str, Any],
    snapshot: dict[str, Any],
    key: str,
    default: bool,
) -> bool:
    """Read a boolean output setting the plan did not project.

    The plan's own resolution wins over the layered session snapshot, which in
    turn wins over the built-in default the resolver starts from.
    """

    resolved_output = resolved_snapshot.get("output")
    if isinstance(resolved_output, dict) and key in resolved_output:
        return bool(resolved_output[key])
    for candidate in (snapshot.get("effective"), snapshot.get("builtin")):
        if isinstance(candidate, dict) and key in candidate:
            return bool(candidate[key])
    return default


def _synchronization_multiplier(value: Any) -> float | None:
    """Interpret a stored speed the way alignment does: multiplier or percent."""

    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    return number if number <= 10 else number / 100


def _reviewable_settings(value: Any) -> Any:
    """Project resolved settings without secrets or bulky runtime catalogues."""

    if isinstance(value, dict):
        omitted_runtime_catalogues = {
            "provider_configs",
            "voice_catalogues",
            "voice_metadata",
            "model_catalog",
        }
        return {
            str(key): _reviewable_settings(item)
            for key, item in value.items()
            if not is_sensitive_field(key)
            and str(key) not in omitted_runtime_catalogues
        }
    if isinstance(value, list):
        return [_reviewable_settings(item) for item in value]
    if isinstance(value, str) and "://" in value:
        return _safe_endpoint(value) or "[configured endpoint]"
    return value


class WorkflowPlanError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        status_code: int = 409,
        *,
        details: dict[str, Any] | None = None,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details
        self.retryable = retryable


class WorkflowExecutionPlanService:
    """Persist previews and atomically consume an unchanged exact plan."""

    def __init__(
        self,
        database: Database,
        workflows: WorkflowService,
        jobs: JobQueue,
        work: WorkService,
        idempotency: IdempotencyService,
        handlers: Any | None = None,
    ) -> None:
        self.database = database
        self.workflows = workflows
        self.jobs = jobs
        self.work = work
        self.idempotency = idempotency
        self.handlers = handlers

    @staticmethod
    def _context(principal: Principal) -> AccessContext:
        try:
            actor = actor_from_principal(principal)
        except (TypeError, ValueError):
            raise AccessDenied() from None
        if type(actor) is not UserActor:
            raise AccessDenied()
        return AccessContext(actor)

    def _owned(self, db_session: Session, plan_id: str, principal: Principal, action: ProjectAction) -> WorkflowExecutionPlan:
        context = self._context(principal)
        row = db_session.execute(
            select(WorkflowExecutionPlan.session_id, WorkflowExecutionPlan.principal_subject)
            .where(WorkflowExecutionPlan.id == plan_id)
        ).one_or_none()
        if row is None or row.principal_subject != principal.subject:
            raise WorkflowPlanError("not_found", "Workflow execution plan not found.", 404)
        require_session_access(db_session, context, row.session_id, action)
        record = db_session.get(WorkflowExecutionPlan, plan_id)
        if record is None:
            raise WorkflowPlanError("not_found", "Workflow execution plan not found.", 404)
        return record

    @staticmethod
    def _state_snapshot(
        db_session,
        session_id: str,
        *,
        fingerprint_variant: str = FINGERPRINT_FULL,
        left_out_choices: bool = False,
        chosen_takes: bool = False,
    ) -> dict[str, Any]:
        record = db_session.get(SessionRecord, session_id)
        if record is None:
            raise KeyError(session_id)
        namespace = provider_namespace(db_session, session_id=session_id)
        outcome = db_session.get(OutcomePlan, session_id)
        selections = list(
            db_session.scalars(
                select(SessionStageSelection)
                .where(SessionStageSelection.session_id == session_id)
                .order_by(SessionStageSelection.stage_key)
            ).all()
        )
        attachments = list(
            db_session.execute(
                select(SessionSource, SourceAsset)
                .join(
                    SourceAsset,
                    SourceAsset.id == SessionSource.source_asset_id,
                )
                .options(load_only(
                    SourceAsset.id, SourceAsset.revision, SourceAsset.state,
                    SourceAsset.artifact_id, SourceAsset.content_hash, raiseload=True,
                ))
                .where(SessionSource.session_id == session_id)
                .order_by(
                    SessionSource.role,
                    SessionSource.source_asset_id,
                )
            ).all()
        )
        selected_ids = {
            str(item.artifact_id) for item in selections if item.artifact_id
        }
        attached_artifact_ids = {
            str(asset.artifact_id)
            for _attachment, asset in attachments
            if asset.artifact_id
        }
        artifact_filter = Artifact.state == "current"
        included_ids = selected_ids | attached_artifact_ids
        if included_ids:
            artifact_filter = or_(
                artifact_filter,
                Artifact.id.in_(included_ids),
            )
        artifacts = list(
            db_session.scalars(
                select(Artifact)
                .where(
                    Artifact.session_id == session_id,
                    artifact_filter,
                )
                .order_by(Artifact.id)
            ).all()
        )
        session_settings = list(
            db_session.scalars(
                select(SessionSetting)
                .where(
                    SessionSetting.session_id == session_id,
                    # Only a cleaning reads which passages were put back.
                    SessionSetting.section != ("" if left_out_choices else "left_out_choices"),
                )
                .order_by(SessionSetting.section)
            ).all()
        )
        app_settings = list(
            db_session.scalars(
                select(WorkspaceSetting)
                .where(
                    WorkspaceSetting.workspace_id == namespace.workspace_id,
                    or_(
                        WorkspaceSetting.key.like("defaults.%"),
                        WorkspaceSetting.key.like("services.%"),
                    )
                )
                .order_by(WorkspaceSetting.key)
            ).all()
        )
        providers = list(
            db_session.scalars(
                select(Provider)
                .where(Provider.workspace_id == namespace.workspace_id)
                .order_by(Provider.id)
                .execution_options(populate_existing=True)
            ).all()
        )
        provider_models = list(
            db_session.scalars(
                select(ProviderModel)
                .join(Provider, Provider.id == ProviderModel.provider_id)
                .where(Provider.workspace_id == namespace.workspace_id)
                .order_by(ProviderModel.id)
                .execution_options(populate_existing=True)
            ).all()
        )
        generation_plan = db_session.scalar(
            select(GenerationPlan).where(GenerationPlan.session_id == session_id)
        )
        generation_revision = (
            db_session.get(
                GenerationPlanRevision,
                generation_plan.active_revision_id,
            )
            if generation_plan and generation_plan.active_revision_id
            else None
        )
        generation_runs = list(
            db_session.scalars(
                select(GenerationRun)
                .where(GenerationRun.session_id == session_id)
                .order_by(GenerationRun.id)
            ).all()
        )
        output_assemblies = list(
            db_session.scalars(
                select(OutputAssembly)
                .where(OutputAssembly.session_id == session_id)
                .order_by(OutputAssembly.id)
            ).all()
        )
        export_variant = fingerprint_variant == FINGERPRINT_EXPORT
        if export_variant:
            assembly_artifact_ids = {
                item.artifact_id for item in output_assemblies if item.artifact_id
            }
            artifacts = [
                artifact
                for artifact in artifacts
                if not _is_export_execution_output(artifact, assembly_artifact_ids)
            ]
        snapshot = {
            "session": {
                "id": record.id,
                "workflow_kind": record.workflow_kind,
                "source_language": record.source_language,
                "target_language": record.target_language,
                "workflow_preset": record.workflow_preset,
                "included_stages": list(record.included_stages_json or []),
                "status": record.status,
                "revision": record.revision,
                "trashed_at": utc_iso(record.trashed_at),
            },
            "outcome": {
                "revision": outcome.revision if outcome else 0,
                "value_digest": canonical_digest(outcome.value_json if outcome else {}),
            },
            "selections": [
                {
                    "stage_key": item.stage_key,
                    "artifact_id": item.artifact_id,
                    "revision": item.revision,
                }
                for item in selections
            ],
            "attachments": [
                {
                    "id": attachment.id,
                    "role": attachment.role,
                    "current": attachment.is_current,
                    "revision": attachment.revision,
                    "source_asset_id": asset.id,
                    "source_revision": asset.revision,
                    "source_state": asset.state,
                    "artifact_id": asset.artifact_id,
                    "content_hash": asset.content_hash,
                }
                for attachment, asset in attachments
            ],
            "artifacts": [
                {
                    "id": artifact.id,
                    "role": artifact.role,
                    "kind": artifact.kind,
                    "state": artifact.state,
                    "content_hash": artifact.content_hash,
                    "settings_hash": artifact.settings_hash,
                }
                for artifact in artifacts
            ],
            "session_settings": [
                {
                    "section": item.section,
                    "revision": item.revision,
                    "value_digest": canonical_digest(item.value_json),
                }
                for item in session_settings
            ],
            "app_settings": [
                {
                    "key": item.key,
                    "revision": item.revision,
                    "value_digest": canonical_digest(item.value_json),
                }
                for item in app_settings
            ],
            "providers": [
                {
                    "id": item.id,
                    "kind": item.kind,
                    "provider_key": item.provider_key,
                    "enabled": item.enabled,
                    "base_url": item.base_url,
                    "secret_configured": bool(item.secret_ref),
                    "options_digest": canonical_digest(item.options_json or {}),
                    "revision": item.revision,
                }
                for item in providers
            ],
            "provider_models": [
                {
                    "id": item.id,
                    "provider_id": item.provider_id,
                    "model_id": item.model_id,
                    "active": item.is_active,
                    "default": item.is_default,
                    "revision": item.revision,
                }
                for item in provider_models
            ],
            "generation_plan": {
                "id": generation_plan.id if generation_plan else None,
                "updated_at": (
                    utc_iso(generation_plan.updated_at) if generation_plan else None
                ),
                "active_revision_id": (
                    generation_plan.active_revision_id if generation_plan else None
                ),
                "active_revision_number": (
                    generation_revision.revision_number if generation_revision else None
                ),
                "active_source_revision_id": (
                    generation_revision.source_revision_id
                    if generation_revision
                    else None
                ),
                "active_content_hash": (
                    generation_revision.content_hash if generation_revision else None
                ),
                "active_settings_digest": (
                    canonical_digest(generation_revision.settings_json)
                    if generation_revision
                    else None
                ),
            },
            "generation_runs": [
                {
                    "id": item.id,
                    "plan_revision_id": item.plan_revision_id,
                    "sequence_number": item.sequence_number,
                    "status": item.status,
                    "settings_digest": canonical_digest(
                        item.settings_snapshot_json or {}
                    ),
                    "updated_at": utc_iso(item.updated_at),
                }
                for item in generation_runs
            ],
            "output_assemblies": [
                {
                    "id": item.id,
                    "generation_run_id": item.generation_run_id,
                    "status": item.status,
                    "artifact_id": item.artifact_id,
                    "settings_hash": item.settings_hash,
                    "settings_digest": canonical_digest(item.settings_json or {}),
                    "updated_at": utc_iso(item.updated_at),
                }
                for item in output_assemblies
            ],
        }
        if chosen_takes and generation_revision is not None:
            listing = generation_revision_blocks_table
            snapshot["chosen_takes"] = canonical_digest(
                [
                    list(row)
                    for row in db_session.execute(
                        select(AudioTake.generation_segment_id, AudioTake.id)
                        .join(listing, listing.c.block_id == AudioTake.generation_segment_id)
                        .where(
                            listing.c.revision_id == generation_revision.id,
                            AudioTake.is_active.is_(True),
                        )
                        .order_by(AudioTake.generation_segment_id, AudioTake.id)
                    )
                ]
            )
        if export_variant:
            # Both are resolved again when the export executes.
            snapshot.pop("output_assemblies")
        return snapshot

    @classmethod
    def _state_fingerprint(
        cls,
        db_session,
        session_id: str,
        *,
        fingerprint_variant: str = FINGERPRINT_FULL,
        left_out_choices: bool = False,
        chosen_takes: bool = False,
    ) -> str:
        return canonical_digest(
            cls._state_snapshot(
                db_session,
                session_id,
                fingerprint_variant=fingerprint_variant,
                left_out_choices=left_out_choices,
                chosen_takes=chosen_takes,
            )
        )

    @staticmethod
    def _plan_fingerprint_variant(target_stage: str) -> str:
        """Return the snapshot variant a plan for this target stage compares with.

        Only an export target can execute an export step, so only that variant
        ignores what a sibling export execution added.
        """

        return (
            FINGERPRINT_EXPORT
            if target_stage == EXPORT_PLAN_TARGET_STAGE
            else FINGERPRINT_FULL
        )

    @staticmethod
    def _provider_disclosures(
        resolved: ResolvedWorkflowStage,
    ) -> list[dict[str, Any]]:
        snapshot = resolved.payload.get("resolved_settings_snapshot")
        if not isinstance(snapshot, dict):
            return []
        active_service_kinds = {
            value.split(":", 2)[1]
            for value in resolved.resource_keys
            if value.startswith("service:") and len(value.split(":", 2)) >= 2
        }
        section_service_kind = {
            "stt": "stt",
            "tts": "tts",
            "translation": "llm",
            "correction": "llm",
            "source_cleaning": "llm",
            "text": "llm",
        }
        disclosures: list[dict[str, Any]] = []
        for section, raw in sorted(snapshot.items()):
            if not isinstance(raw, dict):
                continue
            required_kind = section_service_kind.get(str(section))
            if required_kind and required_kind not in active_service_kinds:
                continue
            provider = str(
                raw.get("provider")
                or raw.get("provider_id")
                or raw.get("service")
                or raw.get("tts_service")
                or raw.get("stt_engine")
                or raw.get("stt_backend")
                or raw.get("backend")
                or ""
            ).strip()
            model = str(
                raw.get("model") or raw.get("model_id") or raw.get("llm_model") or ""
            ).strip()
            base_url = str(
                raw.get("base_url")
                or raw.get("api_base")
                or raw.get("endpoint")
                or next(
                    (
                        value
                        for key, value in sorted(raw.items())
                        if key.endswith(("_base_url", "_server_url"))
                        and isinstance(value, str)
                        and value.strip()
                    ),
                    "",
                )
                or ""
            ).strip()
            if not any((provider, model, base_url)):
                continue
            disclosures.append(
                {
                    "section": str(section),
                    "provider": provider or None,
                    "model": model or None,
                    "base_url": _safe_endpoint(base_url),
                }
            )
        return disclosures

    @staticmethod
    def _is_external(disclosure: dict[str, Any]) -> bool:
        provider = str(disclosure.get("provider") or "").strip().lower()
        base_url = str(disclosure.get("base_url") or "").strip()
        if base_url:
            host = str(urlsplit(base_url).hostname or "")
            try:
                address = ipaddress.ip_address(host)
                return not (address.is_loopback or address.is_private)
            except ValueError:
                return host not in {"localhost", "host.docker.internal"}
        return bool(provider and provider not in LOCAL_PROVIDER_IDS)

    def _may_download_models(self, context: AccessContext) -> bool:
        """Whether a run by this plan's actor may fetch a missing model.

        It mirrors the acquisition gate the run itself passes
        (``model_acquisition_for_actor``): only an Administrator, or the host.
        """

        from .accounts.model_acquisition import may_acquire_models

        return may_acquire_models(self.database, context.actor)

    def _transcription_readiness(
        self,
        *,
        session_id: str,
        resolved: ResolvedWorkflowStage,
        target_stage: str,
    ) -> dict[str, Any]:
        """Add an informational local-file summary without gating the plan."""

        from pandrator.logic.dubbing.transcription_readiness import (
            diagnose_transcription_readiness,
        )

        from .settings_policy import adapt_runtime_settings
        from .workspace_settings import WorkspaceSettingsService

        try:
            payload = resolved.payload if isinstance(resolved.payload, dict) else {}
            snapshot = payload.get("resolved_settings_snapshot")
            stt_snapshot = snapshot.get("stt") if isinstance(snapshot, dict) else None
            if isinstance(stt_snapshot, dict):
                settings = adapt_runtime_settings("stt", stt_snapshot)
            else:
                stored = WorkspaceSettingsService(self.database).get(
                    session_id, "stt"
                )
                settings = adapt_runtime_settings(
                    "stt", dict(stored.get("effective") or {})
                )

            stage_settings = payload.get("stage_settings")
            if isinstance(stage_settings, dict) and isinstance(
                stage_settings.get("transcribe"), dict
            ):
                settings.update(stage_settings["transcribe"])
            if target_stage == "transcribe" and isinstance(
                payload.get("settings"), dict
            ):
                settings.update(payload["settings"])
            return diagnose_transcription_readiness(settings)
        except Exception:
            # This field is a hint only. A filesystem or selection diagnostic
            # must never block creation or execution of an otherwise valid plan.
            return {
                "schema_version": "1",
                "scope": "local_model_files",
                "status": "unresolved",
                "ready": None,
                "engine": "unresolved",
                "assets": [],
                "runtime_check_required": True,
            }

    @staticmethod
    def _export_uses_audio(workflow_kind: str, settings: dict[str, Any]) -> bool:
        """Whether an export consumes generated speech; an unset mode is conservative."""

        try:
            return export_uses_generated_audio(
                workflow_kind=workflow_kind, settings=settings
            )
        except ValueError:
            return True

    def _ordered_steps(
        self,
        *,
        session_id: str,
        target_stage: str,
        reuse_stages: set[str],
        rerun_stages: set[str] | None = None,
        mismatched_stages: dict[str, Any] | None = None,
        stage_freshness: dict[str, dict[str, Any]] | None = None,
        upstream_reruns: dict[str, str] | None = None,
        export_settings: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Decide, stage by stage, what a continuation plan runs or reuses.

        ``upstream_reruns``, when given, receives each stage that runs only
        because the plan replaces its input, mapped to the stage that does.
        """

        rerun_stages = set(rerun_stages or ())
        stage_freshness = stage_freshness or {}
        mismatched_stages = mismatched_stages or {}
        snapshot = self.workflows.snapshot(session_id)
        stages = list(snapshot.get("stages") or [])
        target_index = next(
            (
                index
                for index, item in enumerate(stages)
                if item.get("key") == target_stage
            ),
            None,
        )
        if target_index is None:
            raise WorkflowPlanError(
                "validation_error",
                f"Stage '{target_stage}' is not available in this workflow.",
                422,
            )
        with self.database.session() as db_session:
            record = db_session.get(SessionRecord, session_id)
            if record is None:
                raise KeyError(session_id)
            outcome = db_session.scalar(
                select(OutcomePlan).where(OutcomePlan.session_id == session_id)
            )
            plan_value = (
                outcome.value_json
                if outcome is not None and isinstance(outcome.value_json, dict)
                else None
            )
            input_choices = resolve_workflow_inputs(record, plan_value)
            transformations = workflow_transformations(
                db_session, session_id, outcome, self.database
            )
            workflow_kind = str(record.workflow_kind or "voiceover")
            primary = _workflow_primary_source(db_session, session_id)
            primary_artifact = primary.artifact
            is_srt_source = False
            if record.workflow_kind != "audiobook" and primary_artifact is not None:
                metadata = (
                    primary_artifact.metadata_json
                    if isinstance(primary_artifact.metadata_json, dict)
                    else {}
                )
                filename = str(
                    metadata.get("original_filename")
                    or primary_artifact.relative_path
                ).lower()
                is_srt_source = filename.endswith((".srt", ".vtt"))
            required = WorkflowPrerequisiteService._continuation_required_stages(
                record.workflow_kind,
                target_stage,
                is_srt_source,
                input_choices,
                transformations,
            )
            allowed_keys = WorkflowPrerequisiteService._continuation_stage_keys(
                record.included_stages_json or [], required
            )
        includable_stages: set[str] = set()
        for item in stages[:target_index]:
            key = str(item.get("key") or "")
            if key in allowed_keys and item.get("executable"):
                includable_stages.add(key)
        unavailable = sorted(rerun_stages - includable_stages - {target_stage})
        if unavailable:
            raise WorkflowPlanError(
                "validation_error",
                f"Stage '{unavailable[0]}' cannot run in this plan.",
                422,
            )
        steps: list[dict[str, Any]] = []
        # Results this plan replaces, by the stage that replaces them.
        replaced_by: dict[str, str] = {}
        for item in stages[: target_index + 1]:
            key = str(item.get("key") or "")
            if key not in allowed_keys or not item.get("executable"):
                continue
            if (
                target_stage == "export"
                and key in {"generate_audio", "optimize_tts"}
                and export_settings is not None
                and not self._export_uses_audio(workflow_kind, export_settings)
            ):
                # An export of subtitles alone or of the original sound voices
                # nothing: its speech stages must not spend money.
                continue
            status = str(item.get("status") or "unknown")
            selected_id = item.get("selected_artifact_id")
            compared_input = str(
                (stage_freshness.get(key) or {}).get(
                    "source_artifact_id"
                )
                or ""
            )
            if key == target_stage:
                decision = "run"
            elif key in rerun_stages:
                decision = "rerun_explicit"
            elif key in reuse_stages and selected_id:
                # Only an explicit request keeps a result across an upstream run.
                decision = "reuse_explicit"
            elif status == "completed" and selected_id:
                if key in mismatched_stages:
                    decision = "run"
                elif compared_input in replaced_by:
                    # The result matches today's input, which this plan
                    # replaces before the stage would be skipped.
                    decision = "run"
                    if upstream_reruns is not None:
                        upstream_reruns[key] = replaced_by[compared_input]
                else:
                    decision = "reuse_if_unchanged"
            elif item.get("included") or status in {
                "ready",
                "stale",
                "failed",
            }:
                decision = "run"
            else:
                continue
            if selected_id and decision in {"run", "rerun_explicit"}:
                replaced_by[str(selected_id)] = key
            step = {
                "order": len(steps) + 1,
                "stage": key,
                "title": str(item.get("title") or key),
                "decision": decision,
                "current_status": status,
                "artifact_id": selected_id,
            }
            if decision.startswith("reuse"):
                if decision == "reuse_explicit":
                    step["reuse_basis"] = "explicit"
                else:
                    evaluated = stage_freshness.get(key)
                    step["reuse_basis"] = (
                        evaluated.get("settings_evidence")
                        if evaluated is not None
                        else "no_prior_check"
                    )
            steps.append(step)
        if not steps or steps[-1]["stage"] != target_stage:
            steps.append(
                {
                    "order": len(steps) + 1,
                    "stage": target_stage,
                    "title": target_stage.replace("_", " ").title(),
                    "decision": "run",
                    "current_status": "ready",
                    "artifact_id": None,
                }
            )
        return steps

    def _direct_steps(
        self,
        *,
        session_id: str,
        target_stage: str,
        resolved: ResolvedWorkflowStage,
    ) -> tuple[list[dict[str, Any]], str]:
        """Describe a direct target-stage plan without implying prerequisite reruns."""

        steps: list[dict[str, Any]] = []
        execution_job_kind = resolved.job_kind
        settings = resolved.payload.get("settings")
        settings = settings if isinstance(settings, dict) else {}
        generation_run_id = str(settings.get("generation_run_id") or "").strip()
        needs_assembly = export_requires_generation_assembly(
            workflow_kind=resolved.workflow_kind,
            settings=settings,
        )
        if target_stage == "export" and needs_assembly:
            snapshot = resolved.payload.get("resolved_settings_snapshot")
            snapshot = snapshot if isinstance(snapshot, dict) else {}
            from .workspace import find_matching_output_assembly

            with self.database.session() as db_session:
                generation_run = db_session.get(GenerationRun, generation_run_id)
                if generation_run is None or generation_run.session_id != session_id:
                    raise WorkflowPlanError(
                        "validation_error",
                        "The selected generation run does not belong to this session.",
                        422,
                    )
                if generation_run.status != "completed" and generation_run.audio_version_json is None:
                    raise WorkflowPlanError(
                        "generation_run_not_ready",
                        "Only a completed generation run can be exported.",
                        409,
                    )
                assembly, _assembly_snapshot, _assembly_hash = (
                    find_matching_output_assembly(
                        db_session,
                        session_id=session_id,
                        run=generation_run,
                        resolved_settings_snapshot=snapshot,
                        audio_version_side=str(settings.get("audio_version_side") or "after"),
                    )
                )
            steps.append(
                {
                    "order": 1,
                    "stage": "assemble_audio",
                    "title": "Assemble audio",
                    "decision": "reuse_if_unchanged" if assembly else "run",
                    "current_status": "completed" if assembly else "ready",
                    "artifact_id": assembly.artifact_id if assembly else None,
                    "generation_run_id": generation_run_id,
                }
            )
            execution_job_kind = "export.variant"
        steps.append(
            {
                "order": len(steps) + 1,
                "stage": target_stage,
                "title": target_stage.replace("_", " ").title(),
                "decision": "run",
                "current_status": "ready",
                "artifact_id": None,
            }
        )
        return steps, execution_job_kind

    def _export_effective_settings(
        self,
        session_id: str,
        overrides: dict[str, Any],
        resolved: ResolvedWorkflowStage,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any], dict[str, Any]]:
        """Report the export settings this plan resolved, and their raw snapshot.

        The third value is the layered output snapshot, which carries values
        this report does not project, such as ``audio_match_source_duration``.
        """

        from .workspace_settings import WorkspaceSettingsService, settings_provenance

        output_override = overrides.get("output")
        audio_override = overrides.get("audio")
        service = WorkspaceSettingsService(self.database)
        with self.database.snapshot_session() as db_session:
            output = service.get_in_session(db_session, session_id, "output")
            audio = service.get_in_session(db_session, session_id, "audio")
            record = db_session.get(SessionRecord, session_id)
            context = (
                service._output_context(db_session, record)
                if record is not None
                else {}
            )
        resolved_snapshot = resolved.payload.get("resolved_settings_snapshot")
        resolved_snapshot = (
            resolved_snapshot if isinstance(resolved_snapshot, dict) else {}
        )
        effective = {
            **settings_provenance(
                output,
                _EXPORT_OUTPUT_KEYS,
                output_override if isinstance(output_override, dict) else None,
                _resolved_section(resolved_snapshot, "output", _EXPORT_OUTPUT_KEYS),
            ),
            **settings_provenance(
                audio,
                _EXPORT_AUDIO_KEYS,
                audio_override if isinstance(audio_override, dict) else None,
                _resolved_section(resolved_snapshot, "audio", _EXPORT_AUDIO_KEYS),
            ),
        }
        return effective, context, output

    def _export_speech_timing(
        self,
        session_id: str,
        resolved: ResolvedWorkflowStage,
        effective: dict[str, dict[str, Any]],
        output_snapshot: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Report the measured speech timing of the assembly this plan reuses.

        The figures appear once an assembly exists: an assembly is the only
        place placement is measured against the source recording's timeline.
        A plan that names a run reuses that run's matching assembly; one that
        names none exports the session's current assembly.
        """

        settings = resolved.payload.get("settings")
        settings = settings if isinstance(settings, dict) else {}
        run_id = str(settings.get("generation_run_id") or "").strip()
        if not export_uses_generated_audio(
            workflow_kind=resolved.workflow_kind, settings=settings
        ):
            return None
        from pandrator.logic.dubbing.timing_drift import block_lag_metrics

        from .source_resolution import resolve_media_source

        resolved_snapshot = resolved.payload.get("resolved_settings_snapshot")
        resolved_snapshot = (
            resolved_snapshot if isinstance(resolved_snapshot, dict) else {}
        )
        assembly_id = ""
        assembly_artifact_id = ""
        duration_ms = 0
        timing_drift: dict[str, Any] | None = None
        source_id = ""
        try:
            with self.database.snapshot_session() as db_session:
                if run_id:
                    run = db_session.get(GenerationRun, run_id)
                    if run is None or run.session_id != session_id:
                        return None
                    from .workspace import find_matching_output_assembly

                    assembly, _snapshot, _hash = find_matching_output_assembly(
                        db_session,
                        session_id=session_id,
                        run=run,
                        resolved_settings_snapshot=resolved_snapshot,
                        audio_version_side=str(
                            settings.get("audio_version_side") or "after"
                        ),
                    )
                else:
                    assembly = self._current_session_assembly(db_session, session_id)
                if assembly is None:
                    return None
                assembly_id = assembly.id
                assembly_artifact_id = str(assembly.artifact_id or "")
                stored = (
                    assembly.settings_json
                    if isinstance(assembly.settings_json, dict)
                    else {}
                )
                duration_ms = int(stored.get("duration_ms") or 0)
                synchronization = stored.get("synchronization")
                if isinstance(synchronization, dict):
                    summary = synchronization.get("timing_drift")
                    if isinstance(summary, dict):
                        timing_drift = dict(summary)
                    elif isinstance(synchronization.get("blocks"), list):
                        timing_drift = block_lag_metrics(synchronization["blocks"])
                # Measure against the recording the export will render: the
                # contract binds the edited render when the session was cut,
                # and the attached source would be the longer, uncut one.
                contract = resolved.payload.get("export_contract")
                source_id = (
                    str(contract.get("source_artifact_id") or "")
                    if isinstance(contract, dict)
                    else ""
                )
                if not source_id:
                    source = resolve_media_source(db_session, session_id).artifact
                    source_id = source.id if source is not None else ""
        except Exception:
            # A plan is a preview. A hint must never stop an otherwise valid
            # export plan from being prepared and reviewed.
            logger.warning(
                "Speech timing could not be reported for session %s",
                session_id,
                exc_info=True,
            )
            return None
        return {
            "assembly_id": assembly_id,
            # Private: create() binds a no-run export to it, then drops it.
            "_assembly_artifact_id": assembly_artifact_id,
            "assembly_duration_ms": duration_ms,
            "timing_drift": timing_drift,
            "tail": self._export_tail_projection(
                effective=effective,
                resolved_snapshot=resolved_snapshot,
                output_snapshot=output_snapshot,
                source_id=source_id,
                generated_duration_ms=duration_ms,
            ),
        }

    def _repaired_since(self, db_session: Session, run: GenerationRun) -> str | None:
        """The run with the timing repairs made to the audio ``run`` uses.

        None once passages were voiced again into that audio after the repair,
        since the repaired run is without them. This is advice: a failure here
        must not take the audio version from the plan.
        """
        owner_id = run.output_generation_run_id or run.id
        try:
            owner = db_session.get(GenerationRun, owner_id)
            if owner is None:
                return None
            repaired_id = GenerationHistoryReader(self.database).repair_result(
                db_session, owner
            )
            newest_id = db_session.scalar(
                select(GenerationRun.id)
                .where(
                    GenerationRun.session_id == run.session_id,
                    or_(
                        GenerationRun.id == repaired_id,
                        GenerationRun.output_generation_run_id == owner_id,
                    ),
                )
                .order_by(GenerationRun.sequence_number.desc())
                .limit(1)
            )
        except Exception:
            logger.warning(
                "The timing repairs of run %s could not be read", run.id, exc_info=True
            )
            return None
        return repaired_id if newest_id == repaired_id != owner_id else None

    def _export_audio_version(
        self,
        session_id: str,
        resolved: ResolvedWorkflowStage,
    ) -> dict[str, Any] | None:
        """Name the audio version this export plan will use, or its candidates.

        A plan that names a run reports that run; one that names none reports
        what ``describe_export_audio`` finds, the same read the Output page
        uses and the same narrowing the export applies.
        """

        settings = resolved.payload.get("settings")
        settings = settings if isinstance(settings, dict) else {}
        if not export_uses_generated_audio(
            workflow_kind=resolved.workflow_kind, settings=settings
        ):
            return None
        run_id = str(settings.get("generation_run_id") or "").strip()
        resolved_snapshot = resolved.payload.get("resolved_settings_snapshot")
        resolved_snapshot = (
            resolved_snapshot if isinstance(resolved_snapshot, dict) else {}
        )
        try:
            with self.database.snapshot_session() as db_session:
                if not run_id:
                    described = describe_export_audio(db_session, session_id)
                    version = described["version"] or {}
                    run = (
                        db_session.get(GenerationRun, version["generation_run_id"])
                        if version.get("generation_run_id")
                        else None
                    )
                    if run is not None:
                        described["version"] = {
                            **version,
                            "repaired_generation_run_id": self._repaired_since(
                                db_session, run
                            ),
                        }
                    return described
                run = db_session.get(GenerationRun, run_id)
                if run is None or run.session_id != session_id:
                    return None
                from .workspace import find_matching_output_assembly

                side = str(settings.get("audio_version_side") or "after")
                assembly, _snapshot, _hash = find_matching_output_assembly(
                    db_session,
                    session_id=session_id,
                    run=run,
                    resolved_settings_snapshot=resolved_snapshot,
                    audio_version_side=side,
                )
                # A regenerate may write its audio into another run; that run
                # is the one to choose, if it can be exported.
                output_run = (
                    db_session.get(GenerationRun, run.output_generation_run_id)
                    if run.output_generation_run_id
                    else None
                )
                revision_number = db_session.scalar(
                    select(GenerationPlanRevision.revision_number).where(
                        GenerationPlanRevision.id == run.plan_revision_id
                    )
                )
                return {
                    "status": "chosen_run",
                    "version": None,
                    "candidates": [],
                    "chosen_run": {
                        "generation_run_id": run.id,
                        "run_sequence_number": run.sequence_number,
                        "plan_revision_id": run.plan_revision_id,
                        "plan_revision_number": revision_number,
                        "audio_version_side": (
                            side if audio_version_take_ids(run, side) is not None else None
                        ),
                        "output_generation_run_id": (
                            output_run.id if output_run is not None else None
                        ),
                        "output_run_sequence_number": (
                            output_run.sequence_number if output_run is not None else None
                        ),
                        # Each regenerate leaves its own result on the run it wrote
                        # into, so that run may no longer be one export accepts.
                        "output_run_status": (
                            output_run.status if output_run is not None else None
                        ),
                        "output_run_exportable": (
                            run_can_be_exported(output_run)
                            if output_run is not None
                            else None
                        ),
                        # The run with the passages split or combined since to
                        # fit the timing; this one's own audio is without them.
                        "repaired_generation_run_id": self._repaired_since(
                            db_session, run
                        ),
                        "assembly_id": assembly.id if assembly is not None else None,
                        "assembled_at": (
                            utc_iso(assembly.created_at) if assembly is not None else None
                        ),
                    },
                }
        except Exception:
            # A plan is a preview; naming the version must never stop it.
            logger.warning(
                "The audio version could not be named for session %s",
                session_id,
                exc_info=True,
            )
            return None

    @staticmethod
    def _current_session_assembly(
        db_session: Session, session_id: str
    ) -> OutputAssembly | None:
        """The assembly an export that names no run would use, if it is one."""

        candidates = active_plan_assemblies(
            db_session,
            session_id,
            tuple(
                db_session.scalars(
                    select(Artifact).where(
                        Artifact.session_id == session_id,
                        Artifact.role == "assembled_audio",
                        Artifact.state == "current",
                    )
                )
            ),
        )
        if len(candidates) != 1:
            return None
        return db_session.scalar(
            select(OutputAssembly)
            .where(
                OutputAssembly.session_id == session_id,
                OutputAssembly.artifact_id == candidates[0].id,
                OutputAssembly.status == "completed",
            )
            .order_by(OutputAssembly.created_at.desc(), OutputAssembly.id.desc())
            .limit(1)
        )

    def _export_tail_projection(
        self,
        *,
        effective: dict[str, dict[str, Any]],
        resolved_snapshot: dict[str, Any],
        output_snapshot: dict[str, Any],
        source_id: str,
        generated_duration_ms: int,
    ) -> dict[str, Any] | None:
        """Predict the export's own tail decision, or say why it cannot."""

        export_mode = str(
            (effective.get("export_mode") or {}).get("effective") or ""
        ).lower()
        if export_mode not in {"media", "audio"}:
            return None
        if not _effective_output_flag(
            resolved_snapshot,
            output_snapshot,
            "audio_match_source_duration",
            True,
        ):
            return None
        if not source_id:
            return {
                "checked": False,
                "reason": "This session has no source recording to measure against.",
            }
        if self.handlers is None:
            return {
                "checked": False,
                "reason": "The source recording could not be resolved.",
            }
        from .soundtrack_export import (
            OVERRUN_TOLERANCE_SECONDS,
            ceil_tail_extension_seconds,
            probe_soundtrack_media,
        )

        try:
            _artifact, source_path = self.handlers._resolve_input(source_id)
        except Exception:
            return {
                "checked": False,
                "reason": "The source recording could not be resolved.",
            }
        from .source_resolution import VIDEO_EXTENSIONS

        # A media export only renders video when an attached source is a video
        # file; otherwise the worker copies the generated speech as audio and
        # nothing is extended or cut. This mirrors the renderer's media choice.
        audio_only_media = (
            export_mode == "media"
            and Path(source_path).suffix.lower() not in VIDEO_EXTENSIONS
        )
        try:
            probed = probe_soundtrack_media(source_path)
        except Exception:
            return {
                "checked": False,
                "reason": "The source recording's duration could not be probed.",
            }
        try:
            # The export measures against the video stream first.
            source_duration = float(
                probed.get("video_duration") or probed.get("duration") or 0
            )
        except (TypeError, ValueError):
            source_duration = 0.0
        if source_duration <= 0:
            return {
                "checked": False,
                "reason": "The source recording's duration could not be probed.",
            }
        overrun_seconds = generated_duration_ms / 1000 - source_duration
        extension_ms = 0
        if overrun_seconds > OVERRUN_TOLERANCE_SECONDS:
            extension_ms = round(
                ceil_tail_extension_seconds(overrun_seconds, probed.get("fps")) * 1000
            )
        policy = str(
            (effective.get("video_tail_extension_policy") or {}).get("effective")
            or "ask"
        )
        if overrun_seconds <= OVERRUN_TOLERANCE_SECONDS:
            outcome = "fits"
        elif export_mode == "audio":
            # An audio export never cuts speech, so it cannot extend or stop.
            outcome = "fails"
        elif audio_only_media:
            # The worker copies the whole speech file, so an overrun makes the
            # exported audio longer and never stops the export.
            outcome = "extend"
        elif policy == "extend":
            outcome = "extend"
        else:
            outcome = "stops"
        tail = {
            "checked": True,
            "source_duration_ms": round(source_duration * 1000),
            "overrun_ms": round(overrun_seconds * 1000),
            "policy": policy,
            "extension_ms": extension_ms,
            "outcome": outcome,
        }
        if audio_only_media:
            tail["audio_only"] = True
        return tail

    def _document_optimisation_warnings(
        self,
        session_id: str,
        steps: list[dict[str, Any]],
    ) -> list[str]:
        """Say that document speech optimisation reads the text, not the plan."""
        if not any(
            step.get("stage") == "optimize_tts"
            and str(step.get("decision") or "")
            in {"run", "rerun_explicit"}
            for step in steps
        ):
            return []
        with self.database.snapshot_session() as db_session:
            record = db_session.get(SessionRecord, session_id)
            outcome = db_session.scalar(
                select(OutcomePlan).where(OutcomePlan.session_id == session_id)
            )
            if record is None:
                return []
            transformations = workflow_transformations(
                db_session, session_id, outcome, self.database
            )
        if not bool(transformations.get("llm_tts_document_optimization")):
            return []
        return [
            "Document speech optimisation reads the text before speech planning, "
            "not the speech plan, so edits, removals and chapter marks made in the "
            "speech plan are not part of its input."
        ]

    def _reusable_takes_warnings(
        self,
        steps: list[dict[str, Any]],
        session_id: str,
        supplied: dict[str, Any],
        *,
        chosen_source_artifact_id: str | None = None,
    ) -> list[str]:
        """Say when a run would synthesise takes the speech plan already holds.

        Preparing the plan again after a timing-only subtitle change keeps
        every take, but a new run synthesises every block. Assembling the
        current takes keeps them. Reuse is counted against the saved settings,
        so a plan that overrides speech settings is not judged by it.
        """

        if supplied.get("tts") or not any(
            step["stage"] == "generate_audio" and _step_will_run(step)
            for step in steps
        ):
            return []
        from .generation_review import revision_history

        try:
            with self.database.snapshot_session() as db_session:
                active_revision_id = db_session.scalar(
                    select(GenerationPlan.active_revision_id).where(
                        GenerationPlan.session_id == session_id
                    )
                )
            if not active_revision_id:
                return []
            history = revision_history(
                self.database, session_id, revision_ids=[active_revision_id], limit=1
            )
        except Exception:
            # A plan is a preview; a hint must never stop it.
            logger.warning(
                "Take reuse could not be checked for session %s",
                session_id,
                exc_info=True,
            )
            return []
        item = next(iter(history.get("items") or []), {})
        stored_source = str(item.get("source_artifact_id") or "")
        if (
            chosen_source_artifact_id
            and stored_source
            and stored_source != chosen_source_artifact_id
        ):
            return []
        active = int(item.get("active_segment_count") or 0)
        if not active or item.get("reusable_segment_count") != active:
            return []
        return [
            f"Every block of the current speech plan ({active}) already has a "
            "reusable take, and generating synthesises them all again. To keep "
            "them, assemble the current takes without naming a generation run, "
            "then export without one."
        ]

    def _speech_input_report(
        self,
        *,
        session_id: str,
        resolved: ResolvedWorkflowStage,
        effective_stage: dict[str, dict[str, Any]],
        stages_to_run: set[str],
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """Name the text speech will read and warn about a translation or language gap.

        A text that an earlier step of this plan still has to write has no
        artifact yet: the report says ``pending`` instead of naming the text
        that step replaces.
        """
        source_id = str(resolved.source_artifact_id or "")
        if not source_id:
            return None, []
        with self.database.snapshot_session() as db_session:
            record = db_session.get(SessionRecord, session_id)
            artifact = db_session.get(Artifact, source_id)
            if record is None or artifact is None:
                return None, []
            translation = db_session.scalar(
                select(Artifact)
                .where(
                    Artifact.session_id == session_id,
                    Artifact.role == "translation",
                    Artifact.state == "current",
                )
                .order_by(Artifact.created_at.desc())
                .limit(1)
            )
            metadata = dict(artifact.metadata_json or {})
            artifact_id = artifact.id
            artifact_role = str(artifact.role or "source")
            translation_id = translation.id if translation is not None else None
            target_language = record.target_language
            source_language = record.source_language
            # Older optimised texts did not copy the language of what they were made from.
            made_from = (
                db_session.get(Artifact, str(metadata["source_artifact_id"]))
                if artifact_role == "tts_optimized"
                and metadata.get("source_artifact_id")
                and not metadata.get("language")
                else None
            )
            if made_from is not None:
                metadata["language"] = (made_from.metadata_json or {}).get("language")
            outcome = db_session.get(OutcomePlan, session_id)
            chosen = resolve_workflow_inputs(
                record, outcome.value_json if outcome is not None else None
            )["generation"]
            spoken_role = "prepared_text" if record.workflow_kind == "audiobook" else chosen
            if workflow_transformations(
                db_session, session_id, outcome, self.database
            ).get("llm_tts_document_optimization"):
                spoken_role = "tts_optimized"
        reads_translation = chosen == "translation" and spoken_role in {
            "translation",
            "tts_optimized",
        }
        pending = _SPEECH_INPUT_STAGES.get(spoken_role) in stages_to_run
        if artifact_role == "tts_optimized" and not pending:
            reads_translation = bool(
                translation_id and metadata.get("source_artifact_id") == translation_id
            )
        role = (
            "source"
            if artifact_role in {"transcription", "upload", "media_edit_subtitles"}
            else artifact_role
        )
        if pending:
            role = spoken_role
            metadata = {}
        language = _usable_language_value(metadata.get("language"))
        if not language and (role == "translation" or reads_translation):
            language = _usable_language_value(target_language)
        if not language and role in {
            "source", "correction", "media_edit", "prepared_text", "tts_optimized",
        }:
            language = _usable_language_value(source_language)
        if not language:
            snapshot = resolved.payload.get("resolved_settings_snapshot")
            tts = snapshot.get("tts") if isinstance(snapshot, dict) else None
            if isinstance(tts, dict):
                language = _usable_language_value(tts.get("language"))
        report = {
            "role": role,
            "artifact_id": None if pending else artifact_id,
            "language": language or None,
            **({"pending": True} if pending else {}),
        }
        warnings: list[str] = []
        if translation_id and not reads_translation and artifact_id != translation_id:
            spoken = role if pending else f"{role} (artifact {artifact_id})"
            remedy = (
                "optimize the text for speech again with the translation as the "
                "generation input."
                if role == "tts_optimized"
                else "choose it as the generation input with "
                "pandrator_select_workflow_input."
            )
            warnings.append(
                f"The current translation (artifact {translation_id}) is not used for "
                f"speech: the generation input is {spoken}. To speak the translation, "
                + remedy
            )
        voice_language = _usable_language_value(
            (effective_stage.get("language") or {}).get("effective")
        )
        if (
            language
            and voice_language
            and language.casefold().split("-")[0]
            != voice_language.casefold().split("-")[0]
        ):
            warnings.append(
                f"The voice language ({voice_language}) differs from the text language "
                f"({language}). Choose a {language} voice or change the text before "
                "generation."
            )
        return report, warnings

    def _apply_generation_estimate(
        self,
        steps: list[dict[str, Any]],
        *,
        session_id: str,
        resolved: ResolvedWorkflowStage,
        supplied: dict[str, Any],
    ) -> None:
        """Tell the plan how long synthesis should take, when history can say.

        The pace comes from the takes of this workspace's most recent
        completed run on the same service, model and concurrency, so it already
        reflects parallel requests.
        """

        from .generation_estimates import block_count, plan_time_estimate
        from .settings_identity import settings_workspace_id

        snapshot = resolved.payload.get("resolved_settings_snapshot")
        snapshot = snapshot if isinstance(snapshot, dict) else {}
        sections = resolved.payload.get("settings")
        sections = sections if isinstance(sections, dict) else {}
        tts_override = supplied.get("tts")
        tts = dict(sections.get("tts") or {})
        if isinstance(tts_override, dict):
            tts.update(tts_override)
        if not tts:
            tts = dict(snapshot.get("tts") or {})
        with self.database.snapshot_session() as session:
            blocks = block_count(session, session_id)
            estimate = plan_time_estimate(
                session,
                workspace_id=settings_workspace_id(session, session_id=session_id),
                settings={"tts": tts},
                blocks=blocks,
            )
        for step in steps:
            if step["stage"] == "generate_audio" and _step_will_run(step):
                step["estimated_seconds"] = estimate["estimated_seconds"]
                step["estimate_basis"] = estimate["estimate_basis"]

    @staticmethod
    def _speech_timing_warnings(
        speech_timing: dict[str, Any] | None,
        effective: dict[str, dict[str, Any]],
    ) -> list[str]:
        """Name a measured drift or tail overrun before the export is queued."""

        if not isinstance(speech_timing, dict):
            return []
        from pandrator.logic.dubbing.timing_drift import drift_warnings

        warnings: list[str] = []
        metrics = speech_timing.get("timing_drift")
        if isinstance(metrics, dict):
            speed = (effective.get("synchronization_speed") or {}).get("effective")
            warnings.extend(drift_warnings(metrics, speed=speed))
        tail = speech_timing.get("tail")
        if not isinstance(tail, dict) or not tail.get("checked"):
            return warnings
        overrun = float(tail.get("overrun_ms") or 0) / 1000
        extension = float(tail.get("extension_ms") or 0) / 1000
        outcome = str(tail.get("outcome") or "")
        if outcome == "extend":
            if tail.get("audio_only"):
                warnings.append(
                    f"Speech runs {overrun:.2f} s past the end of the source audio; "
                    "the exported audio is that much longer."
                )
            else:
                warnings.append(
                    f"The video will be {extension:.2f} s longer: its last frame is "
                    "held so the speech can finish. Usually only that tail is encoded."
                )
        elif outcome == "stops":
            warnings.append(
                f"Speech runs {overrun:.2f} s past the end of the video, so this export "
                "will stop before rendering. Set video_tail_extension_policy=extend to "
                "hold the last frame (usually only that tail is encoded), or raise "
                "synchronization_speed."
            )
        elif outcome == "fails":
            warnings.append(
                f"Speech runs {overrun:.2f} s past the end of the recording, and an "
                "audio export never cuts speech, so this export will fail. Turn off "
                "audio_match_source_duration to export the full speech, or export media "
                "with video_tail_extension_policy=extend."
            )
        return warnings

    def _stage_effective_settings(
        self,
        session_id: str,
        overrides: dict[str, Any],
        resolved: ResolvedWorkflowStage,
        stages: set[str],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
        """Report the decisive keys of the stages this plan runs, with origins.

        The values are read from the plan's resolved snapshot, as the export
        block does, so a run override is reflected; the layers come from the
        session settings read, which is the only place that knows the service
        connection and provider default layers.
        """

        from .workspace_settings import WorkspaceSettingsService, settings_provenance

        wanted: list[tuple[str, tuple[str, ...]]] = []
        if "transcribe" in stages:
            wanted.append(("stt", _STT_DECISION_KEYS))
        if "generate_audio" in stages:
            wanted.append(("tts", _TTS_DECISION_KEYS))
        if not wanted:
            return {}, None
        resolved_snapshot = resolved.payload.get("resolved_settings_snapshot")
        resolved_snapshot = (
            resolved_snapshot if isinstance(resolved_snapshot, dict) else {}
        )
        flat_speech = _flat_speech_override_of(overrides, resolved.payload)
        service = WorkspaceSettingsService(self.database)
        effective: dict[str, dict[str, Any]] = {}
        fallbacks: dict[str, dict[str, Any]] = {}
        with self.database.snapshot_session() as db_session:
            for section, keys in wanted:
                snapshot = service.get_in_session(db_session, session_id, section)
                fallbacks[section] = dict(snapshot.get("effective") or {})
                override = overrides.get(section)
                override = override if isinstance(override, dict) else None
                section_values = _resolved_section(resolved_snapshot, section, keys)
                if section == "tts" and flat_speech:
                    override = {**(override or {}), **flat_speech}
                    section_values = {
                        **(section_values or fallbacks[section]),
                        **flat_speech,
                    }
                effective.update(
                    settings_provenance(snapshot, keys, override, section_values)
                )
        support: dict[str, Any] | None = None
        if "generate_audio" in stages:
            from pandrator.logic.tts_language_preflight import (
                selected_tts_model_lifecycle,
                tts_language_support_decision,
            )
            from pandrator.logic.tts_model_lifecycle import lifecycle_warning

            resolved_tts = resolved_snapshot.get("tts")
            route = dict(fallbacks.get("tts", {}))
            if isinstance(resolved_tts, dict):
                route.update(resolved_tts)
            route.update(flat_speech)
            support = tts_language_support_decision(route)
            support["lifecycle_warning"] = lifecycle_warning(
                selected_tts_model_lifecycle(route)
            )
            effective["language_support"] = {
                "effective": support["decision"],
                "origin": "derived",
                "language": support["language"],
            }
        return effective, support

    @staticmethod
    def _stage_disclosure_warnings(
        effective: dict[str, dict[str, Any]],
        language_support: dict[str, Any] | None,
    ) -> list[str]:
        """Warn about an inherited engine, a voice route or a retiring model.

        None of these blocks the plan.
        """

        from .settings_policy import BUILTIN_DEFAULTS

        warnings: list[str] = []
        engine = effective.get("stt_engine") or {}
        engine_origin = str(engine.get("origin") or "")
        engine_value = str(engine.get("effective") or "").strip()
        builtin_engine = str(BUILTIN_DEFAULTS["stt"].get("stt_engine") or "auto")
        if (
            engine_origin in {"global", "service", "provider"}
            and engine_value
            and engine_value.casefold() != builtin_engine.casefold()
        ):
            warnings.append(
                f"Speech recognition will use {engine_value}, inherited from the "
                f"{engine_origin} settings; the built-in default is "
                f"{builtin_engine}. Set stt.stt_engine on this session to choose "
                "explicitly."
            )
        if language_support is None:
            return warnings
        if language_support.get("lifecycle_warning"):
            warnings.append(str(language_support["lifecycle_warning"]))
        if language_support.get("decision") != "unverified":
            return warnings
        from .workspace_settings import TTS_ROUTE_KEYS, inherited_tts_route_warning

        language = str(language_support.get("language") or "").strip() or str(
            (effective.get("language") or {}).get("effective") or ""
        ).strip()
        warning = inherited_tts_route_warning(
            {key: (effective.get(key) or {}).get("effective") for key in TTS_ROUTE_KEYS},
            {
                key: str((effective.get(key) or {}).get("origin") or "")
                for key in TTS_ROUTE_KEYS
            },
            language_support="unverified",
            language=language,
        )
        if warning:
            warnings.append(warning)
        return warnings

    @staticmethod
    def _effective_export_warnings(
        *,
        workflow_kind: str,
        effective: dict[str, dict[str, Any]],
        context: dict[str, Any],
    ) -> list[str]:
        """Warn about export choices that are valid but easy to misread."""

        warnings: list[str] = []
        audio_mode = effective.get("audio_mode") or {}
        export_mode = str(
            (effective.get("export_mode") or {}).get("effective") or ""
        ).lower()
        generates_speech = workflow_kind == "voiceover" or (
            workflow_kind == "media_edit" and bool(context.get("has_generated_voiceover"))
        )
        if (
            generates_speech
            and export_mode in {"media", "audio"}
            and context.get("has_source_audio")
            and str(audio_mode.get("effective") or "").lower() == "dubbing_only"
        ):
            warnings.append(
                "This export replaces the original soundtrack with the voiceover only "
                f"(audio_mode=dubbing_only, from {audio_mode.get('origin')}). "
                "Set audio_mode=mixed to keep the original under the voice."
            )
        speed = effective.get("synchronization_speed") or {}
        multiplier = _synchronization_multiplier(speed.get("effective"))
        if multiplier is not None and multiplier > 1.2:
            warnings.append(
                f"Synchronization speed {speed.get('effective')} may sound rushed; "
                "above 1.2× is not recommended."
            )
        return warnings

    def create(
        self,
        *,
        principal: Principal,
        target_identity: dict[str, Any],
        session_id: str,
        target_stage: str,
        overrides: dict[str, Any] | None = None,
        continuation: bool = True,
        expires_in_minutes: int = 30,
        reuse_stages: list[str] | None = None,
        rerun_stages: list[str] | None = None,
    ) -> dict[str, Any]:
        context = self._context(principal)
        target_stage = stage_key_from_input(target_stage)
        supplied = dict(overrides or {})
        if contains_inline_secret(supplied) or _contains_url_credentials(supplied):
            raise WorkflowPlanError(
                "validation_error",
                "Credentials cannot be embedded in workflow overrides.",
                422,
            )
        with self.database.session() as db_session:
            require_session_access(db_session, context, session_id, ProjectAction.RUN)
        try:
            # Before the fingerprint: the plan is bound to the model it names.
            with execution_actor_scope(context.actor):
                self.workflows.keep_installed_model(session_id, target_stage, supplied)
        except SpeechVoiceNotChosen as error:
            raise WorkflowPlanError(
                error.code, str(error), 409, details=error.details
            ) from error
        with self.database.session() as db_session:
            require_session_access(db_session, context, session_id, ProjectAction.RUN)
            fingerprint_variant = self._plan_fingerprint_variant(target_stage)
            before = self._state_fingerprint(
                db_session,
                session_id,
                fingerprint_variant=fingerprint_variant,
            )
        requested_reuse_stages = {
            stage_key_from_input(str(value)) for value in (reuse_stages or []) if str(value)
        }
        # A rerun written among the overrides is planned like one given on its own:
        # the run would honour it, so the plan has to show it.
        requested_rerun_stages = {
            stage_key_from_input(str(value))
            for value in (*(rerun_stages or ()), *(supplied.pop("rerun_stages", None) or ()))
            if str(value)
        }
        if not continuation and (requested_reuse_stages or requested_rerun_stages):
            raise WorkflowPlanError(
                "validation_error",
                "reuse_stages and rerun_stages apply only to continuation plans.",
                422,
            )
        if requested_reuse_stages & requested_rerun_stages:
            conflict = sorted(requested_reuse_stages & requested_rerun_stages)[0]
            raise WorkflowPlanError(
                "validation_error",
                f"Stage '{conflict}' cannot be both reused and re-run.",
                422,
            )
        if target_stage in requested_reuse_stages:
            raise WorkflowPlanError(
                "validation_error",
                f"The target stage '{target_stage}' always runs; "
                "remove it from reuse_stages.",
                422,
            )
        planned_reuse_stages = (
            requested_reuse_stages
            | {
                stage_key_from_input(str(value))
                for value in supplied.get("reuse_stages", []) or []
                if str(value)
            }
        ) - requested_rerun_stages
        planned_rerun_stages = requested_rerun_stages - {target_stage}
        if planned_reuse_stages or planned_rerun_stages:
            snapshot = self.workflows.snapshot(session_id)
            workflow_stages = {
                str(item.get("key") or "")
                for item in snapshot.get("stages") or []
                if item.get("key")
            }
            unknown = sorted(
                (planned_reuse_stages | planned_rerun_stages) - workflow_stages
            )
            if unknown:
                raise WorkflowPlanError(
                    "validation_error",
                    f"Unknown workflow stage '{unknown[0]}'. Valid stages: "
                    + ", ".join(sorted(workflow_stages))
                    + ".",
                    422,
                )
        resolve_supplied = {
            **supplied,
            **(
                {"reuse_stages": sorted(planned_reuse_stages)}
                if planned_reuse_stages
                else {}
            ),
            **(
                {"rerun_stages": sorted(planned_rerun_stages)}
                if planned_rerun_stages
                else {}
            ),
        }
        try:
            resolved = self.workflows.resolve_stage(
                session_id,
                target_stage,
                resolve_supplied,
                continuation=continuation,
                access_context=context,
            )
        except GenerationPreflightError as error:
            raise WorkflowPlanError(
                "generation_preflight_required",
                str(error),
                409,
            ) from error
        except PreparationSettingsChanged as error:
            raise WorkflowPlanError(
                error.code, str(error), 409, details=error.details
            ) from error
        if _contains_url_credentials(resolved.payload):
            raise WorkflowPlanError(
                "validation_error",
                "Resolved workflow settings contain an endpoint with embedded credentials.",
                422,
            )
        if resolved.source_artifact_id and not resolved.source_content_hash:
            raise WorkflowPlanError(
                "source_hash_unavailable",
                "The selected source has no content hash and cannot be bound to an exact execution plan.",
                409,
            )
        effective_export: dict[str, dict[str, Any]] | None = None
        export_context: dict[str, Any] = {}
        export_output_snapshot: dict[str, Any] = {}
        speech_timing: dict[str, Any] | None = None
        export_audio: dict[str, Any] | None = None
        if target_stage == "export":
            # Settings reads check access against the execution actor, so read
            # them as the plan's principal, not as an ambient caller.
            with execution_actor_scope(context.actor):
                (
                    effective_export,
                    export_context,
                    export_output_snapshot,
                ) = self._export_effective_settings(
                    session_id, supplied, resolved
                )
                # The measured figures appear once an assembly exists; before
                # that, a plan has nothing placed to report.
                speech_timing = self._export_speech_timing(
                    session_id, resolved, effective_export, export_output_snapshot
                )
                export_audio = self._export_audio_version(session_id, resolved)
        reviewed_assembly_artifact_id = (
            str(speech_timing.pop("_assembly_artifact_id", "") or "")
            if speech_timing is not None
            else ""
        )
        named_artifact_id = named_version_artifact_id(export_audio)
        if named_artifact_id:
            # Bind the export to the version the plan names, also when the
            # timing figures could not be read. Figures measured on another
            # assembly (one replaced between the two reads) are dropped.
            if (
                reviewed_assembly_artifact_id
                and reviewed_assembly_artifact_id != named_artifact_id
            ):
                speech_timing = None
            reviewed_assembly_artifact_id = named_artifact_id
        elif export_audio is not None and export_audio.get("status") in {
            "named",
            "ambiguous",
            "none",
        }:
            # The version read found no single version with an assembly (one
            # was added or removed after the figures were measured): the
            # figures and their binding describe none of what the plan lists.
            speech_timing = None
            reviewed_assembly_artifact_id = ""
        chosen_run = (
            export_audio.get("chosen_run")
            if export_audio is not None and export_audio.get("status") == "chosen_run"
            else None
        )
        if isinstance(chosen_run, dict) and speech_timing is not None:
            # Two reads of the chosen run's assembly: drop figures measured on
            # another one than the plan names (one assembled between them).
            if str(chosen_run.get("assembly_id") or "") != str(
                speech_timing.get("assembly_id") or ""
            ):
                speech_timing = None
        disclosures = self._provider_disclosures(resolved)
        external = [item for item in disclosures if self._is_external(item)]
        resource_services = [
            value.split(":", 1)[1]
            for value in resolved.resource_keys
            if value.startswith("service:")
        ]
        data_categories: list[str] = []
        if any(value.startswith("llm") for value in resource_services):
            data_categories.append("document_or_subtitle_text")
        if any(value.startswith("stt") for value in resource_services):
            data_categories.append("source_audio_or_video")
        if any(value.startswith("tts") for value in resource_services):
            data_categories.extend(["narration_text", "voice_reference_if_configured"])
        network_services = {
            value.split(":", 1)[0]
            for value in resource_services
            if value.split(":", 1)[0] in {"llm", "stt", "tts"}
        }
        disclosed_sections = {str(item.get("section") or "") for item in disclosures}
        for service in sorted(network_services):
            if not any(service in section for section in disclosed_sections):
                external.append(
                    {
                        "section": service,
                        "provider": "unresolved",
                        "model": None,
                        "base_url": None,
                        "classification": "unknown",
                    }
                )
        confirmations: list[str] = []
        if external:
            confirmations.append("external_provider")
        if external or any(value.startswith("llm") for value in resource_services):
            confirmations.append("estimated_cost_unknown")
        plan_id = str(uuid.uuid4())
        now = utcnow()
        expires_at = now + timedelta(minutes=max(1, min(int(expires_in_minutes), 60)))
        warnings: list[str] = []
        freshness: list[dict[str, Any]] = []
        if continuation and self.handlers is not None:
            try:
                resolved_stage_settings = resolved.payload.get("stage_settings")
                freshness = self.handlers.prerequisite_freshness(
                    session_id,
                    target_stage,
                    stage_settings=(
                        resolved_stage_settings
                        if isinstance(resolved_stage_settings, dict)
                        else None
                    ),
                )
            except Exception:
                logger.exception(
                    "Workflow prerequisite freshness could not be checked for session %s",
                    session_id,
                )
                freshness = []
                warnings.append(
                    "Prerequisite freshness could not be checked; existing "
                    "prerequisite results are reused without verification."
                )
        stage_freshness = {
            item["stage"]: item
            for item in freshness
            if isinstance(item, dict) and "stage" in item
        }
        mismatched_stages = {
            stage: item
            for stage, item in stage_freshness.items()
            if not (item["settings_match"] and item["source_match"])
        }
        upstream_reruns: dict[str, str] = {}
        if continuation:
            with execution_actor_scope(context.actor):
                steps = self._ordered_steps(
                    session_id=session_id,
                    target_stage=target_stage,
                    reuse_stages=planned_reuse_stages,
                    rerun_stages=planned_rerun_stages,
                    mismatched_stages=mismatched_stages,
                    stage_freshness=stage_freshness,
                    upstream_reruns=upstream_reruns,
                    export_settings=(
                        resolved.payload.get("settings")
                        if isinstance(resolved.payload.get("settings"), dict)
                        else None
                    ),
                )
            if any(
                step.get("stage") == "translate" and _step_will_run(step)
                for step in steps
            ):
                translate_settings = {
                    **((resolved.payload.get("stage_settings") or {}).get("translate") or {}),
                    **(
                        (resolved.payload.get("settings") or {})
                        if target_stage == "translate"
                        else {}
                    ),
                }
                with self.database.session() as db_session:
                    record = db_session.get(SessionRecord, session_id)
                require_distinct_translation_languages(
                    translation_source_language_from_settings(
                        translate_settings,
                        record.source_language if record is not None else "",
                    ),
                    str(
                        translate_settings.get("target_language")
                        or (record.target_language if record is not None else "")
                        or ""
                    ),
                )
            unusable_reuse = sorted(
                stage
                for stage in planned_reuse_stages
                if not any(
                    step.get("stage") == stage
                    and str(step.get("decision") or "").startswith("reuse")
                    and step.get("artifact_id")
                    for step in steps
                )
            )
            if unusable_reuse:
                # The queued payload only carries reuse for stages that have an
                # artifact, so an honoured request would vanish silently.
                raise WorkflowPlanError(
                    "reuse_unavailable",
                    f"Nothing from {unusable_reuse[0]} can be reused here; "
                    "remove it from reuse_stages or let it run.",
                    422,
                )
            generation = next(
                (
                    step
                    for step in steps
                    if step.get("stage") == "generate_audio" and _step_will_run(step)
                ),
                None,
            )
            export_settings = resolved.payload.get("settings")
            if (
                target_stage == "export"
                and generation
                and export_uses_generated_audio(
                    workflow_kind=resolved.workflow_kind,
                    settings=(
                        export_settings if isinstance(export_settings, dict) else {}
                    ),
                )
            ):
                # Generation inside a continuation stops at takes; only an
                # assembly reaches an export, and assembling stays a review
                # step. Such an export would render the audio assembled before,
                # or the run it names, after synthesising every block for
                # nothing (or fail for want of any audio). The stage keeps no
                # result of its own, so reuse_stages cannot skip it; a direct
                # export plan runs no prerequisite and assembles a named run.
                status = (export_audio or {}).get("status")
                existing = {
                    "chosen_run": " To export the chosen run as it is, plan the "
                    "export with continuation set to false.",
                    "named": " To export the audio assembled now, plan the "
                    "export with continuation set to false.",
                    "ambiguous": " To export audio generated earlier, plan the "
                    "export with continuation set to false and the "
                    "generation_run_id of the run you want.",
                }.get(str(status or ""), "")
                raise WorkflowPlanError(
                    "export_excludes_generation",
                    "This plan generates speech and then exports, but the "
                    "export cannot contain the new takes: an export uses "
                    "assembled audio, and new takes are assembled only after "
                    f"review.{existing} To export new audio, plan the "
                    "'generate_audio' stage, then plan the export of its run "
                    "with continuation set to false and that generation_run_id.",
                    422,
                    details={"stage": "generate_audio"},
                )
            execution_job_kind = resolved.job_kind
        else:
            steps, execution_job_kind = self._direct_steps(
                session_id=session_id,
                target_stage=target_stage,
                resolved=resolved,
            )
        warnings.extend(self._document_optimisation_warnings(session_id, steps))
        for step in steps:
            if step["decision"] == "run" and step["stage"] in upstream_reruns:
                warnings.append(
                    f"Prerequisite stage '{step['stage']}' will be re-run because "
                    f"'{upstream_reruns[step['stage']]}' runs first in this plan. "
                    "To keep the existing result instead, include "
                    f"'{step['stage']}' in reuse_stages."
                )
            elif (
                step["stage"] in mismatched_stages
                and step["decision"] == "run"
                and step["stage"] != target_stage
            ):
                mismatch_info = mismatched_stages[step["stage"]]
                reasons = ", ".join(
                    str(r)
                    for r in mismatch_info.get("reasons")
                    or ["settings or source mismatch"]
                )
                warnings.append(
                    f"Prerequisite stage '{step['stage']}' will be re-run ({reasons}). "
                    f"To preserve the existing artifact instead, include '{step['stage']}' in reuse_stages."
                )
            elif (
                str(step.get("decision") or "").startswith("reuse")
                and step.get("reuse_basis") == "current_settings_unavailable"
            ):
                warnings.append(
                    f"Prerequisite stage '{step['stage']}' is reused, but its settings "
                    "could not be compared with the current configuration. Include "
                    f"'{step['stage']}' in rerun_stages to run it again."
                )
        if effective_export is not None:
            warnings.extend(
                self._effective_export_warnings(
                    workflow_kind=resolved.workflow_kind,
                    effective=effective_export,
                    context=export_context,
                )
            )
            warnings.extend(
                self._speech_timing_warnings(speech_timing, effective_export)
            )
            used = chosen_run or (export_audio or {}).get("version")
            if isinstance(used, dict) and used.get("repaired_generation_run_id"):
                run_text = "chosen run" if chosen_run else "run this audio comes from"
                warnings.append(
                    f"The timing of the {run_text} was repaired afterwards by splitting "
                    "or combining passages, and this export uses its audio without "
                    "those changes. To export the repaired version, plan the export "
                    f"with generation_run_id {used['repaired_generation_run_id']}."
                )
        if speech_timing is not None:
            tail = speech_timing.get("tail")
            if (
                isinstance(tail, dict)
                and tail.get("outcome") == "extend"
                and not tail.get("audio_only")
            ):
                for step in steps:
                    if step["stage"] == target_stage:
                        step["tail_extension"] = tail
        reusable_takes: list[str] = []
        if any(step["stage"] == "generate_audio" for step in steps):
            self._apply_generation_estimate(
                steps,
                session_id=session_id,
                resolved=resolved,
                supplied=supplied,
            )
            with execution_actor_scope(context.actor):
                reusable_takes = self._reusable_takes_warnings(
                    steps,
                    session_id,
                    supplied,
                    chosen_source_artifact_id=(
                        resolved.source_artifact_id
                        if target_stage == "generate_audio"
                        else None
                    ),
                )
                warnings.extend(reusable_takes)
        effective_stage: dict[str, dict[str, Any]] = {}
        stage_support: dict[str, Any] | None = None
        with execution_actor_scope(context.actor):
            effective_stage, stage_support = self._stage_effective_settings(
                session_id,
                supplied,
                resolved,
                {
                    str(step.get("stage") or "")
                    for step in steps
                    if _step_will_run(step)
                },
            )
        if effective_stage:
            warnings.extend(
                self._stage_disclosure_warnings(effective_stage, stage_support)
            )
        speech_input: dict[str, Any] | None = None
        if target_stage == "generate_audio":
            with execution_actor_scope(context.actor):
                speech_input, speech_warnings = self._speech_input_report(
                    session_id=session_id,
                    resolved=resolved,
                    effective_stage=effective_stage,
                    stages_to_run={
                        str(step.get("stage") or "")
                        for step in steps
                        if _step_will_run(step)
                    },
                )
            warnings.extend(speech_warnings)
        effective_settings = {**effective_stage, **(effective_export or {})}
        public_plan = {
            "schema_version": PLAN_SCHEMA_VERSION,
            "plan_id": plan_id,
            "warnings": warnings,
            "target": {
                "instance_id": str(target_identity.get("instance_id") or ""),
                "canonical_origin": str(target_identity.get("canonical_origin") or ""),
                "application_version": str(
                    target_identity.get("application_version") or ""
                ),
            },
            "session": {
                "id": session_id,
                "revision": resolved.session_revision,
                "workflow_kind": resolved.workflow_kind,
            },
            "target_stage": target_stage,
            "execution_mode": "continuation" if continuation else "direct",
            **({"speech_input": speech_input} if speech_input is not None else {}),
            "source": {
                "artifact_id": resolved.source_artifact_id,
                "content_hash": resolved.source_content_hash,
            },
            "outcome_plan_revision": resolved.outcome_revision,
            "settings": {
                "hash": str(resolved.payload.get("settings_hash") or ""),
                "resolved_snapshot": _reviewable_settings(
                    resolved.payload.get("resolved_settings_snapshot") or {}
                ),
                **(
                    {"effective": effective_settings}
                    if effective_settings
                    else {}
                ),
            },
            **({"subtitle_review": {
                "provenance": resolved.payload.get("subtitle_settings_provenance", {"status": "unknown/historical_snapshot"}),
                "profiles": resolved.payload.get("subtitle_profiles", {}),
                "profile_scope": resolved.payload.get("subtitle_profile_scope", "source_target_alternatives"),
                "counts_status": "available_after_render",
            }} if target_stage == "export" else {}),
            **(
                {"speech_timing": speech_timing}
                if target_stage == "export"
                else {}
            ),
            **({"export_audio": export_audio} if export_audio is not None else {}),
            "ordered_steps": steps,
            "reuse_decisions": [
                {
                    "stage": item["stage"],
                    "decision": item["decision"],
                    "artifact_id": item["artifact_id"],
                }
                for item in steps
                if item["decision"].startswith("reuse")
            ],
            "selected_providers": disclosures,
            "resource_locks": list(resolved.resource_keys),
            "external_services": external,
            "data_categories": list(dict.fromkeys(data_categories)),
            "estimated_cost": {
                "currency": "USD",
                "amount": None,
                "status": (
                    "unknown"
                    if "estimated_cost_unknown" in confirmations
                    else "not_applicable_or_local"
                ),
            },
            "required_confirmations": confirmations,
            "creator": {
                "subject": principal.subject,
                "kind": principal.kind,
            },
            "created_at": utc_iso(now),
            "expires_at": utc_iso(expires_at),
        }
        if any(
            step.get("stage") == "transcribe" and _step_will_run(step)
            for step in steps
        ):
            from pandrator.logic.dubbing.transcription_readiness import (
                has_pending_download,
                transcription_readiness_warnings,
                withhold_downloads,
            )

            readiness = self._transcription_readiness(
                session_id=session_id,
                resolved=resolved,
                target_stage=target_stage,
            )
            if has_pending_download(readiness) and not self._may_download_models(context):
                readiness = withhold_downloads(readiness)
            public_plan["transcription_readiness"] = readiness
            warnings.extend(transcription_readiness_warnings(readiness))
        unfinished: dict[str, Any] = {}
        if continuation and target_stage == "generate_audio" and not planned_rerun_stages:
            from .generation_completion import interrupted_run_to_complete
            from .generation_selection import compute_selection

            with self.database.session() as db_session:
                active_revision = db_session.scalar(
                    select(GenerationPlan.active_revision_id).where(
                        GenerationPlan.session_id == session_id
                    )
                )
                revision_id = str(
                    resolved.payload.get("speech_plan_revision_id")
                    or active_revision
                    or ""
                )
                completes = interrupted_run_to_complete(
                    db_session, session_id, revision_id
                )
                selection = (
                    compute_selection(db_session, revision_id, {}, "missing")
                    if completes
                    else None
                )
                # A run of an earlier revision cannot take these takes: the
                # continuation then has a run of its own.
                same_revision = completes and revision_id == db_session.scalar(
                    select(GenerationRun.plan_revision_id).where(
                        GenerationRun.id == completes
                    )
                )
            if completes and selection is not None:
                unfinished["missing_only"] = True
                if same_revision:
                    unfinished["completes_generation_run_id"] = completes
                    public_plan["completes_generation_run_id"] = completes
                again = 0
                if self.handlers is not None and resolved.source_artifact_id:
                    try:
                        again = self.handlers.continuation_records_again(
                            resolved.payload,
                            source_artifact_id=str(resolved.source_artifact_id),
                            plan_revision_id=revision_id,
                            preserve_take_ids=selection["preserve_take_ids"],
                            stopped_run_id=str(
                                unfinished.get("completes_generation_run_id") or ""
                            ),
                        )
                    except ValueError:
                        # The run is refused for the same reason, and says it.
                        logger.warning(
                            "Could not compare the recordings of %s with the settings "
                            "of its continuation.", session_id, exc_info=True,
                        )
                # Nothing else is synthesised again, whatever the plan could reuse.
                warnings[:] = [item for item in warnings if item not in reusable_takes]
                missing = selection["generate_count"]
                if again:
                    warnings.append(
                        "Continuing unfinished audio: "
                        + (
                            "the missing passages will be spoken, and "
                            if missing
                            else ""
                        )
                        + f"{again} recorded passage{'s' if again != 1 else ''} will be "
                        f"spoken again because {'their' if again != 1 else 'its'} voice "
                        "or speech settings differ from the ones chosen now. Use 'Replace all' to record "
                        "everything again."
                    )
                else:
                    warnings.append(
                        "Continuing unfinished audio: only the missing passages "
                        "will be spoken. Use 'Replace all' to record everything again."
                        if missing
                        else "Continuing unfinished audio: every passage has its recording "
                        "by now, so the voiceover is finished without speaking anything. "
                        "Use 'Replace all' to record everything again."
                    )
        execution_payload = {**resolved.payload, **unfinished}
        planned_settings = execution_payload.get("settings")
        # The direct resolution binds what it reads; this plan decides again
        # from its own reads, so a binding it does not stand behind is dropped.
        execution_payload.pop("expected_assembly_artifact_id", None)
        bind_expected_assembly(
            execution_payload,
            planned_settings if isinstance(planned_settings, dict) else {},
            reviewed_assembly_artifact_id,
        )
        if continuation:
            reused = {
                str(item["stage"])
                for item in steps
                if str(item.get("decision") or "").startswith("reuse")
                and item.get("artifact_id")
            }
            if reused:
                execution_payload["reuse_stages"] = sorted(reused)
            else:
                # A legacy overrides.reuse_stages entry must not survive a plan
                # that decided to re-run the stage.
                execution_payload.pop("reuse_stages", None)
            rerun = {
                str(item["stage"])
                for item in steps
                if item.get("decision") == "rerun_explicit"
            }
            if rerun:
                execution_payload["rerun_stages"] = sorted(rerun)
        stored_plan = {
            **public_plan,
            "_execution": {
                "job_kind": execution_job_kind,
                "payload": execution_payload,
                "resource_keys": list(resolved.resource_keys),
            },
        }
        digest = canonical_digest(public_plan)
        with self.database.immediate_session() as db_session:
            require_session_access(db_session, context, session_id, ProjectAction.RUN)
            after = self._state_fingerprint(
                db_session,
                session_id,
                fingerprint_variant=fingerprint_variant,
            )
            if not hmac.compare_digest(before, after):
                raise WorkflowPlanError(
                    "planning_conflict",
                    "The workflow changed while its plan was being created.",
                    retryable=True,
                )
            keeps_takes = bool(execution_payload.get("missing_only"))
            if _cleans_source(steps) or keeps_takes:
                after = self._state_fingerprint(
                    db_session,
                    session_id,
                    fingerprint_variant=fingerprint_variant,
                    left_out_choices=_cleans_source(steps),
                    chosen_takes=keeps_takes,
                )
            db_session.add(
                WorkflowExecutionPlan(
                    id=plan_id,
                    session_id=session_id,
                    principal_subject=principal.subject,
                    target_instance_id=str(target_identity.get("instance_id") or ""),
                    plan_digest=digest,
                    plan_json=stored_plan,
                    state_fingerprint=after,
                    required_confirmations_json=confirmations,
                    expires_at=expires_at,
                )
            )
        return {"plan_digest": digest, **public_plan}

    @staticmethod
    def _public_plan(record: WorkflowExecutionPlan) -> dict[str, Any]:
        return {
            key: value
            for key, value in dict(record.plan_json or {}).items()
            if key != "_execution"
        }

    def get(
        self,
        plan_id: str,
        *,
        principal: Principal,
    ) -> dict[str, Any]:
        with self.database.snapshot_session() as db_session:
            record = self._owned(db_session, plan_id, principal, ProjectAction.READ)
            public_plan = self._public_plan(record)
            return {
                "plan_digest": record.plan_digest,
                **public_plan,
                "consumed_at": utc_iso(record.consumed_at),
                "resulting_work_id": record.resulting_job_id,
            }

    def execute(
        self,
        *,
        principal: Principal,
        target_identity: dict[str, Any],
        plan_id: str,
        supplied_digest: str,
        accepted_confirmations: list[str],
        idempotency_key: object,
        execution_guard: Callable[[Session], None] | None = None,
        authorization_guard: Callable[[Session], None] | None = None,
    ) -> tuple[dict[str, Any], int, bool]:
        operation_payload = {
            "plan_id": plan_id,
            "plan_digest": supplied_digest,
            "accepted_confirmations": sorted(set(accepted_confirmations)),
        }
        with self.database.immediate_session() as db_session:
            record = self._owned(db_session, plan_id, principal, ProjectAction.RUN)
            if authorization_guard is not None:
                authorization_guard(db_session)
            reservation = self.idempotency.begin(
                db_session,
                principal=principal,
                operation_id="executeWorkflowPlan",
                idempotency_key=idempotency_key,
                payload=operation_payload,
            )
            if reservation.replayed:
                replay = reservation.response
                assert replay is not None
                payload, status_code = replay
                return payload, status_code, True
            record = db_session.get(WorkflowExecutionPlan, plan_id)
            if record is None or record.principal_subject != principal.subject:
                raise WorkflowPlanError(
                    "not_found",
                    "Workflow execution plan not found.",
                    404,
                )
            if record.target_instance_id != str(
                target_identity.get("instance_id") or ""
            ):
                raise WorkflowPlanError(
                    "target_identity_mismatch",
                    "The workflow plan belongs to another Pandrator instance.",
                )
            if not hmac.compare_digest(
                record.plan_digest,
                str(supplied_digest or ""),
            ):
                raise WorkflowPlanError(
                    "plan_digest_mismatch",
                    "The supplied workflow plan digest does not match.",
                )
            if utc_aware(record.expires_at) <= utcnow():
                raise WorkflowPlanError(
                    "plan_expired",
                    "The workflow plan expired and must be recreated.",
                )
            missing = sorted(
                set(record.required_confirmations_json or [])
                - set(accepted_confirmations)
            )
            if missing:
                raise WorkflowPlanError(
                    "confirmation_required",
                    "The workflow plan requires additional confirmations.",
                    details={"required_confirmations": missing},
                )
            if record.consumed_at is not None:
                raise WorkflowPlanError(
                    "plan_consumed",
                    "The workflow plan was already consumed by another request.",
                )
            current_fingerprint = self._state_fingerprint(
                db_session,
                record.session_id,
                fingerprint_variant=self._plan_fingerprint_variant(
                    str(record.plan_json.get("target_stage") or "")
                ),
                left_out_choices=_cleans_source(
                    record.plan_json.get("ordered_steps") or []
                ),
                # What it promises to keep are the recordings chosen when it was made.
                chosen_takes=bool(
                    ((record.plan_json.get("_execution") or {}).get("payload") or {}).get(
                        "missing_only"
                    )
                ),
            )
            if not hmac.compare_digest(
                record.state_fingerprint,
                current_fingerprint,
            ):
                raise WorkflowPlanError(
                    "plan_stale",
                    "Relevant workflow state changed after planning.",
                )
            plan = self._public_plan(record)
            if not hmac.compare_digest(
                record.plan_digest,
                canonical_digest(plan),
            ):
                raise WorkflowPlanError(
                    "plan_invalid",
                    "The stored workflow plan failed its integrity check.",
                )
            planned_target = plan.get("target")
            if (
                not isinstance(planned_target, dict)
                or planned_target.get("canonical_origin")
                != target_identity.get("canonical_origin")
                or planned_target.get("application_version")
                != target_identity.get("application_version")
            ):
                raise WorkflowPlanError(
                    "plan_stale",
                    "The target origin or application version changed.",
                )
            execution = dict(record.plan_json or {}).get("_execution")
            if not isinstance(execution, dict):
                raise WorkflowPlanError(
                    "plan_invalid",
                    "The stored workflow plan is incomplete.",
                )
            execution_payload = execution.get("payload")
            resource_keys = execution.get("resource_keys")
            if not isinstance(execution_payload, dict) or not isinstance(
                resource_keys,
                list,
            ):
                raise WorkflowPlanError(
                    "plan_invalid",
                    "The stored workflow execution input is invalid.",
                )
            expected_assembly = str(
                execution_payload.get("expected_assembly_artifact_id") or ""
            )
            if expected_assembly:
                current_assembly = self._current_session_assembly(
                    db_session, record.session_id
                )
                if (
                    current_assembly is None
                    or current_assembly.artifact_id != expected_assembly
                ):
                    raise WorkflowPlanError(
                        "plan_stale",
                        "The assembled audio this export plan measured was "
                        "replaced or removed. Plan the export again.",
                    )
            if execution_guard is not None:
                execution_guard(db_session)
            if (
                str(execution_payload.get("target_stage") or "")
                == "generate_audio"
                and execution_payload.get(
                    "_tts_language_preflight_input_selected"
                )
            ):
                try:
                    with self.database.snapshot_session() as preflight_session:
                        self.workflows.validate_generation_language_payload(
                            preflight_session, execution_payload
                        )
                except GenerationPreflightError as error:
                    raise WorkflowPlanError(
                        "generation_preflight_required",
                        str(error),
                        409,
                    ) from error
            from .workflows import _require_idle_stage

            target_stage = str(execution_payload.get("target_stage") or "generate_audio")
            if target_stage != "export":
                session_record = db_session.get(SessionRecord, record.session_id)
                _require_idle_stage(
                    db_session,
                    record.session_id,
                    target_stage,
                    str(session_record.workflow_kind)
                    if session_record is not None
                    else "voiceover",
                )
            with execution_actor_scope(self._context(principal).actor):
                job = self.jobs.enqueue_in_session(
                    db_session,
                    str(execution.get("job_kind") or "workflow.continue"),
                    execution_payload,
                    session_id=record.session_id,
                    resource_keys=[str(value) for value in resource_keys],
                )
            record.consumed_at = utcnow()
            record.resulting_job_id = job.id
            response = self.work.project_job(
                job, context=self._context(principal)
            ).model_dump(mode="json")
            self.idempotency.complete(
                db_session,
                reservation,
                response=response,
                status_code=202,
                resource_kind="work",
                resource_id=job.id,
            )
            return response, 202, False
