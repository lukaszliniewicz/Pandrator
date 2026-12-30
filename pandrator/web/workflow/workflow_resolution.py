"""Resolve source-aware queue input inside the caller's read snapshot."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.languages import (
    require_distinct_translation_languages,
    translation_source_language_from_settings,
)
from pandrator.logic.tts_service_identity import normalize_service_id

from ..artifacts.artifact_selection import selected_artifacts
from ..artifacts.source_resolution import resolve_media_source
from ..db.database import Database
from ..db.models import (
    Artifact,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    MediaEditPlan,
    MediaEditPlanRevision,
    OutcomePlan,
    SessionRecord,
)
from ..exports.generation_subtitles import capture_display_subtitle_snapshot
from ..generation.workflow_generation_preflight import (
    validate_generation_language_payload_for_session,
)
from ..jobs.workflow_inputs import workflow_transformations
from ..plans.speech_plan_state import (
    plan_has_edits,
    plan_is_reviewed,
    prepare_text_flat_settings,
    refuse_outdated_edited_plan,
)
from ..settings.host_field_trust import require_inline_host_fields_match
from ..settings.outcome_plans import outcome_includes, resolve_workflow_inputs
from ..settings.workflow_resolution_types import ResolvedWorkflowStage
from ..settings.workflow_stage_types import stage_settings_from_input
from ..settings.workflow_stages import (
    _attached_source_artifact_ids,
    _workflow_primary_source,
    definitions,
    matches_active_media_edit_revision,
    resource_keys,
    usable_input,
)
from ..subtitles.export_contract import (
    assembled_format_refusal,
    build_export_contract,
    export_requires_generation_assembly,
    export_target_audio_format,
    exports_current_recordings,
    normalize_export_mode,
)


def stage_speech_choice(settings: dict[str, Any] | None) -> dict[str, Any]:
    """The speech service, model and voice a stage's run values name, in any of their shapes."""
    values = settings or {}
    stages = values.get("stage_settings")
    narration = stages.get("generate_audio") if isinstance(stages, dict) else None
    chosen: dict[str, Any] = {}
    for source in (values.get("tts"), narration, values):
        if not isinstance(source, dict):
            continue
        for name, key in (
            ("service", "service"),
            ("tts_service", "service"),
            ("model", "model"),
            ("xtts_model", "model"),
            ("voice", "voice"),
            ("speaker", "voice"),
        ):
            if str(source.get(name) or "").strip():
                chosen[key] = source[name]
    return chosen


def _flat_speech_values(values: dict[str, Any], resolved_tts: dict[str, Any]) -> dict[str, Any]:
    """A run's flat speech values, without a blank model for the project's audio.cpp.

    A voice dialog that was opened and closed again sends the unset model and
    voice as empty texts. audio.cpp has no default of its own to fall back on,
    so they must not erase what the project resolves to.
    """
    from ..settings.settings_policy import flat_speech_override

    result = flat_speech_override(values)
    service = result.get("service") or result.get("tts_service") or resolved_tts.get("service")
    if not str(result.get("model") or result.get("xtts_model") or "").strip() and (
        normalize_service_id(service)
        == normalize_service_id(resolved_tts.get("service"))
        == "audio_cpp"
    ):
        for key in ("model", "xtts_model", "voice", "speaker"):
            if not str(result.get(key) or "").strip():
                result.pop(key, None)
    return result


# Sections whose provider is chosen while they are resolved: an override on
# top of an already resolved snapshot would skip that choice.
_PROVIDER_RESOLVED_SECTIONS = frozenset({"tts", "stt"})


def stage_settings_from_snapshot(
    resolved_snapshot: Any,
    requested_sections: list[str],
    structured_override: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], str]:
    """Apply one stage's overrides to an already resolved settings snapshot.

    The sections merge as live resolution merges them (nested values
    included) and the hash is taken the same way, so a stage given a
    snapshot resolves what it would have resolved from those settings.
    """
    from ..settings.settings_policy import (
        _merge,
        _secret_free,
        normalize_subtitle_limit_override,
        stable_hash,
    )

    if not isinstance(resolved_snapshot, dict):
        raise ValueError("A resolved settings snapshot is required.")
    provider_overrides = sorted(
        section for section in _PROVIDER_RESOLVED_SECTIONS if structured_override.get(section)
    )
    if provider_overrides:
        raise ValueError(
            "A resolved settings snapshot cannot take overrides for "
            f"{', '.join(provider_overrides)}: their provider is chosen at resolution."
        )
    resolved: dict[str, Any] = {}
    for section in requested_sections:
        supplied = resolved_snapshot.get(section)
        if not isinstance(supplied, dict):
            raise ValueError(f"The resolved settings snapshot has no {section} section.")
        section_override = structured_override.get(section) or {}
        if section == "subtitles":
            section_override = normalize_subtitle_limit_override(section_override)
        resolved[section] = _merge(supplied, section_override)
    safe = _secret_free(resolved)
    return safe, stable_hash(safe)


STAGE_SETTING_SECTIONS: dict[str, tuple[str, ...]] = {
    "transcribe": ("stt", "subtitles"),
    "correct": ("correction", "subtitles", "source_passages"),
    "translate": ("translation", "subtitles", "source_passages"),
    "optimize_tts": ("text",),
    "clean_source": ("source_cleaning", "text"),
    # TTS is part of the immutable prepare snapshot because the
    # provider-aware chunk policy depends on it.  It is copied into a
    # private setting rather than flattened into text runtime parameters
    # consumed by the preprocessor.
    "prepare_text": ("text", "audio", "tts"),
    "generate_audio": ("text", "tts", "audio", "rvc", "output"),
    "export": ("output", "audio", "subtitles"),
}


def stage_requested_sections(stage_key: str) -> list[str]:
    """Sections a stage resolves; its flat settings are flattened from them."""
    if stage_key == "generate_audio":
        return sorted(
            {
                section
                for key in (
                    "transcribe",
                    "correct",
                    "translate",
                    "clean_source",
                    "prepare_text",
                    "optimize_tts",
                    "generate_audio",
                )
                for section in STAGE_SETTING_SECTIONS[key]
            }
        )
    return list(STAGE_SETTING_SECTIONS.get(stage_key, ()))


def _language_model_ahead(
    session_id: str,
    record: SessionRecord,
    target_stage: str,
    artifacts: list[Artifact],
    inputs: dict[str, Any],
    transformations: dict[str, Any],
    settings: dict[str, dict[str, Any]],
    *,
    reuse_stages: list[str],
    rerun_stages: list[str],
) -> bool:
    """Whether a run up to this stage still has work for a language model.

    The run then holds the model as a single translation does, so that two jobs do not
    ask one model on this computer at the same time.
    """
    from .workflow_prerequisites import WorkflowPrerequisiteService as Prerequisites

    if target_stage == "generate_audio" and transformations.get("llm_tts_optimization"):
        return True
    stages = definitions(record, artifacts)
    ahead = Prerequisites._continuation_stage_keys(
        record.included_stages_json or [],
        Prerequisites._continuation_required_stages(
            record.workflow_kind,
            target_stage,
            all(item.key != "transcribe" for item in stages),
            inputs,
            transformations,
        ),
    )
    made = {item.role for item in artifacts if item.state == "current"}
    for stage in stages:
        if stage.key == target_stage:
            return False
        if (
            stage.key in ahead
            # The worker makes a result again when its settings or its source no
            # longer match, so only a reuse that was asked for is sure.
            and not (
                stage.key in reuse_stages
                and stage.key not in rerun_stages
                and stage.output_role in made
            )
            and "service:llm" in resource_keys(session_id, stage.key, settings.get(stage.key) or {})
        ):
            return True
    return False


def resolve_workflow_stage_in_session(
    database: Database,
    session: Session,
    session_id: str,
    stage_key: str,
    settings: dict[str, Any] | None,
    *,
    continuation: bool,
    resolved_snapshot: dict[str, Any] | None = None,
    subtitle_settings_snapshot: dict[str, Any] | None = None,
) -> ResolvedWorkflowStage:

    # Resolve persisted defaults before the run is enqueued.  The resulting
    # snapshot is immutable job input: later settings edits affect only
    # future runs, and Run Now values still take highest precedence.
    from ..settings.settings_policy import (
        adapt_runtime_settings,
        normalize_subtitle_limit_override,
    )
    from ..settings.source_narration_settings import validate_source_narration_settings
    from ..settings.workspace_settings import WorkspaceSettingsService

    section_map = STAGE_SETTING_SECTIONS
    requested_sections = stage_requested_sections(stage_key)
    run_values = normalize_subtitle_limit_override(dict(settings or {}), runtime=True)
    # The server owns this immutable snapshot. Never accept a caller-supplied
    # contract and accidentally make it authoritative.
    run_values.pop("export_contract", None)
    requested_source_artifact_id = str(run_values.pop("source_artifact_id", "") or "")
    explicit_requested_source = bool(requested_source_artifact_id)
    provided_stage_settings = run_values.pop("stage_settings", {})
    if isinstance(provided_stage_settings, dict):
        provided_stage_settings = stage_settings_from_input(provided_stage_settings)
    reuse_stages = [
        str(value) for value in (run_values.pop("reuse_stages", []) or []) if str(value)
    ]
    rerun_stages = [
        str(value) for value in (run_values.pop("rerun_stages", []) or []) if str(value)
    ]
    structured_override = {
        section: dict(run_values.get(section) or {})
        for section in requested_sections
        if isinstance(run_values.get(section), dict)
    }
    if resolved_snapshot is not None:
        # Live resolution checks host fields itself; a snapshot was checked
        # when it was resolved, so only this stage's own overrides are new.
        require_inline_host_fields_match(
            structured_override, resolved_snapshot, where=f"stage_run.{stage_key}"
        )
        resolved, settings_hash = stage_settings_from_snapshot(
            resolved_snapshot, requested_sections, structured_override
        )
    else:
        resolved, settings_hash = WorkspaceSettingsService(database).resolve_in_session(
            session,
            session_id,
            requested_sections,
            structured_override,
        )
    flattened: dict[str, Any] = {}
    for section in requested_sections:
        if stage_key == "prepare_text" and section == "tts":
            continue
        flattened.update(adapt_runtime_settings(section, resolved.get(section, {})))
    if stage_key == "translate" and not requested_source_artifact_id:
        requested_source_artifact_id = str(flattened.get("source_artifact_id") or "")
    # Existing stage dialogs submit flat values.  Preserve that contract
    # while accepting the newer section-shaped override form as well.
    flat_values = {key: value for key, value in run_values.items() if key not in requested_sections}
    if stage_key == "generate_audio":
        flat_values = _flat_speech_values(flat_values, resolved.get("tts", {}))
    # A run uses a host executable or file path only as resolved from
    # trusted layers; a flat value may repeat it but not change it.
    require_inline_host_fields_match(flat_values, flattened, where=f"stage_run.{stage_key}")
    flattened.update(flat_values)
    if stage_key == "prepare_text":
        tts_snapshot = deepcopy(resolved.get("tts", {}))
        # Flat legacy stage submissions may contain provider fields.  The
        # immutable resolved TTS section is authoritative; keep those
        # fields out of the preprocessor settings and pass one private
        # captured snapshot to the worker instead.
        for key in tts_snapshot:
            flattened.pop(key, None)
        flattened["_audiobook_tts_settings"] = deepcopy(tts_snapshot)
    # Flat Run Now overrides use stable web service IDs (for example
    # ``kokoro``).  Re-adapt after applying them so the legacy synthesis
    # boundary receives its canonical dispatcher label (``Kokoro``).
    if stage_key == "generate_audio":
        flattened = adapt_runtime_settings("tts", flattened)
    resolved_stage_settings: dict[str, dict[str, Any]] = {}
    for key, sections in section_map.items():
        stage_value: dict[str, Any] = {}
        for section in sections:
            if key == "prepare_text" and section == "tts":
                continue
            stage_value.update(adapt_runtime_settings(section, resolved.get(section, {})))
        if key == "prepare_text":
            stage_value["_audiobook_tts_settings"] = deepcopy(resolved.get("tts", {}))
        supplied = (
            provided_stage_settings.get(key, {})
            if isinstance(provided_stage_settings, dict)
            else {}
        )
        supplied_values = normalize_subtitle_limit_override(
            supplied if isinstance(supplied, dict) else {},
            runtime=True,
        )
        if key == "generate_audio":
            supplied_values = _flat_speech_values(supplied_values, resolved.get("tts", {}))
        require_inline_host_fields_match(
            supplied_values, stage_value, where=f"stage_settings.{key}"
        )
        resolved_stage_settings[key] = {**stage_value, **supplied_values}
        if key == "prepare_text":
            # Caller-supplied stage settings cannot replace the captured
            # provider snapshot or flatten its fields into preprocessing.
            captured_tts = stage_value["_audiobook_tts_settings"]
            for field in captured_tts:
                resolved_stage_settings[key].pop(field, None)
            resolved_stage_settings[key]["_audiobook_tts_settings"] = deepcopy(captured_tts)
        if key == "generate_audio":
            resolved_stage_settings[key] = adapt_runtime_settings(
                "tts", resolved_stage_settings[key]
            )

    if stage_key == "clean_source":
        validate_source_narration_settings(flattened)
    if stage_key == "clean_source" or continuation:
        validate_source_narration_settings(resolved_stage_settings["clean_source"])

    record = session.get(SessionRecord, session_id)
    if record is None:
        raise KeyError(session_id)
    if stage_key == "translate":
        require_distinct_translation_languages(
            translation_source_language_from_settings(flattened, record.source_language),
            str(flattened.get("target_language") or record.target_language or ""),
        )
    if (
        stage_key == "export"
        and record.workflow_kind == "audiobook"
        and flattened.get("export_mode") in {"video_book", "subtitles"}
    ):
        from ..settings.settings_policy import (
            BUILTIN_DEFAULTS,
            stable_hash,
            validate_output_settings,
        )

        validate_output_settings(flattened)
        # Text timing is measured against lossless PCM. Preserve the selected
        # audio export format in the stored profile; freeze WAV for this job.
        resolved = deepcopy(resolved)
        resolved["output"].update(
            {key: flattened[key] for key in BUILTIN_DEFAULTS["output"] if key in flattened}
        )
        resolved["output"]["format"] = "wav"
        flattened["format"] = "wav"
        flattened.setdefault("stt_compute_backend", "cpu")
        flattened.setdefault("qwen_aligner_backend", "cpu")
        flattened.setdefault("stt_threads", 4)
        settings_hash = stable_hash(resolved)
    media_edit_plan = (
        session.scalar(select(MediaEditPlan).where(MediaEditPlan.session_id == session_id))
        if record.workflow_kind in {"media_edit", "voiceover"}
        else None
    )
    active_media_edit_revision = (
        session.get(MediaEditPlanRevision, media_edit_plan.active_revision_id)
        if media_edit_plan is not None and media_edit_plan.active_revision_id
        else None
    )
    from ..artifacts.artifact_selection import ROLE_TO_STAGE

    primary_source = _workflow_primary_source(session, session_id)
    attached_sources = [primary_source.artifact] if primary_source.artifact else []
    # Whether the source is a subtitle file decides which stages there are. The
    # attached source counts first: that of a language can belong to another project.
    upload = session.scalar(
        select(Artifact)
        .where(
            Artifact.session_id == session_id,
            Artifact.role == "upload",
            Artifact.state == "current",
        )
        .order_by(Artifact.created_at.desc())
        .limit(1)
    )
    definition = next(
        (
            item
            for item in definitions(record, [*attached_sources, *([upload] if upload else [])])
            if item.key == stage_key
        ),
        None,
    )
    if definition is None or not definition.executable or not definition.job_kind:
        raise ValueError(f"Stage '{stage_key}' cannot be run directly.")
    prerequisite_roles = definition.prerequisite_roles
    # Take and export artifacts cannot be this stage's input; only the upload,
    # stage-output roles and this stage's own prerequisites are read.
    relevant_roles = {*ROLE_TO_STAGE, *prerequisite_roles, "upload", "assembled_audio"}
    all_artifacts = list(
        session.scalars(
            select(Artifact)
            .where(
                Artifact.session_id == session_id,
                Artifact.role.in_(relevant_roles),
            )
            .order_by(Artifact.created_at.desc())
        ).all()
    )
    attached_ids = {artifact.id for artifact in attached_sources}
    attached_source_ids = _attached_source_artifact_ids(session, session_id)
    all_artifacts = [
        *attached_sources,
        *(artifact for artifact in all_artifacts if artifact.id not in attached_ids),
    ]
    outcome = session.scalar(select(OutcomePlan).where(OutcomePlan.session_id == session_id))
    transformations = workflow_transformations(session, session_id, outcome, database)
    inputs = resolve_workflow_inputs(
        record,
        outcome.value_json
        if outcome is not None and isinstance(outcome.value_json, dict)
        else None,
    )
    if stage_key == "translate" and str(inputs.get("translation") or "source") != "correction":
        prerequisite_roles = (
            ("media_edit_subtitles",)
            if record.workflow_kind == "media_edit"
            else ("transcription", "upload")
        )
    elif stage_key in {"optimize_tts", "generate_audio"}:
        if stage_key == "generate_audio" and bool(
            transformations.get("llm_tts_document_optimization")
        ):
            prerequisite_roles = ("tts_optimized",)
        elif record.workflow_kind == "audiobook":
            prerequisite_roles = ("prepared_text",)
        else:
            prerequisite_roles = {
                "translation": ("translation",),
                "correction": ("correction",),
                "media_edit": ("media_edit_subtitles",),
                "source": ("transcription", "upload"),
            }.get(
                str(inputs.get("generation") or "source"),
                prerequisite_roles,
            )
    selections = selected_artifacts(session, session_id, all_artifacts)
    by_role: dict[str, Artifact] = {}
    for selected in selections.values():
        if matches_active_media_edit_revision(selected, active_media_edit_revision):
            by_role.setdefault(selected.role, selected)
    for attached in attached_sources:
        by_role.setdefault("upload", attached)
    for candidate in all_artifacts:
        if candidate.state == "current" and matches_active_media_edit_revision(
            candidate, active_media_edit_revision
        ):
            by_role.setdefault(candidate.role, candidate)
    source = None
    if requested_source_artifact_id:
        requested = session.get(Artifact, requested_source_artifact_id)
        allowed_requested_roles = (
            {
                "media_edit_subtitles",
                "transcription",
                "correction",
                "upload",
            }
            if stage_key == "translate"
            else set(prerequisite_roles)
        )
        if (
            requested is None
            or requested.state == "deleted"
            or requested.role not in allowed_requested_roles
            or (requested.session_id != session_id and requested.id not in attached_source_ids)
            or not usable_input(definition, requested, record.workflow_kind)
            or not matches_active_media_edit_revision(requested, active_media_edit_revision)
        ):
            if explicit_requested_source:
                raise ValueError(f"The selected artifact cannot be used by stage '{stage_key}'.")
        else:
            source = requested
    if source is None:
        source = next(
            (
                by_role[role]
                for role in prerequisite_roles
                if role in by_role and usable_input(definition, by_role[role], record.workflow_kind)
            ),
            None,
        )
    generation_input_selected = source is not None
    # The primary automatic-generation action is allowed to enqueue
    # before its exact derived input exists: workflow.continue creates
    # those missing prerequisites in order. Individual stage controls
    # remain locked by snapshot.status == unavailable.
    if source is None and stage_key == "generate_audio":
        source = next(
            (artifact for artifact in attached_sources),
            None,
        )
        if source is None and "tts_optimized" in prerequisite_roles:
            # Captions imported without a recording: the text that is optimized
            # first stands for the source.
            chosen = str(inputs.get("generation") or "source")
            source = by_role.get("transcription" if chosen == "source" else chosen)
    deferred_export_assembly = False
    if stage_key == "export":
        deferred_export_assembly = export_requires_generation_assembly(
            workflow_kind=record.workflow_kind,
            settings=flattened,
        )
        if deferred_export_assembly and exports_current_recordings(flattened):
            from ..artifacts.export_audio_version import require_current_recordings
            from ..exports.output_assembly import find_current_recordings_assembly

            require_current_recordings(session, session_id)
            matching_assembly = find_current_recordings_assembly(
                session,
                session_id=session_id,
                resolved_settings_snapshot=resolved,
                tts_settings=WorkspaceSettingsService(database).resolve_in_session(
                    session, session_id, ["tts"]
                )[0]["tts"],
            )[0]
            source = (
                session.get(Artifact, matching_assembly.artifact_id)
                if matching_assembly is not None
                else None
            )
        elif deferred_export_assembly:
            export_generation_run_id = str(flattened.get("generation_run_id") or "").strip()
            generation_run = session.get(
                GenerationRun,
                export_generation_run_id,
            )
            if generation_run is None or generation_run.session_id != session_id:
                raise ValueError("The selected generation run does not belong to this session.")
            if generation_run.status != "completed" and generation_run.audio_version_json is None:
                raise ValueError("Only a completed generation run can be exported.")
            from ..exports.output_assembly import find_matching_output_assembly

            matching_assembly, _assembly_snapshot, _assembly_hash = find_matching_output_assembly(
                session,
                session_id=session_id,
                run=generation_run,
                resolved_settings_snapshot=resolved,
                audio_version_side=str(flattened.get("audio_version_side") or "after"),
            )
            source = (
                session.get(Artifact, matching_assembly.artifact_id)
                if matching_assembly is not None and matching_assembly.artifact_id
                else None
            )
    if prerequisite_roles and source is None and not deferred_export_assembly:
        if record.workflow_kind == "media_edit" and stage_key == "export":
            raise ValueError("Render and review the active media edit before exporting it.")
        raise ValueError(f"Stage '{stage_key}' is missing a required input artifact.")
    payload: dict[str, Any] = {
        "session_id": session_id,
        "source_artifact_id": source.id if source else None,
        "settings": flattened,
        "resolved_settings_snapshot": resolved,
        "settings_hash": settings_hash,
    }
    if stage_key == "generate_audio":
        generation_plan = session.scalar(
            select(GenerationPlan).where(GenerationPlan.session_id == session_id)
        )
        generation_revision = (
            session.get(GenerationPlanRevision, generation_plan.active_revision_id)
            if generation_plan and generation_plan.active_revision_id
            else None
        )
        if (
            generation_input_selected
            and generation_revision is not None
            and (
                plan_is_reviewed(session, generation_revision)
                or plan_has_edits(session, generation_revision)
            )
        ):
            payload["speech_plan_revision_id"] = generation_revision.id
    if stage_key == "export":
        from ..settings.workspace_settings import subtitle_settings_provenance
        from ..subtitles.export_subtitle_selection import capture_subtitle_track_snapshot
        from ..subtitles.export_subtitles import subtitle_profile

        # A caller that froze its settings also froze the subtitle layers they
        # came from, so the provenance describes the values the export uses.
        subtitle_snapshot = (
            subtitle_settings_snapshot
            if subtitle_settings_snapshot is not None
            else WorkspaceSettingsService(database).get_in_session(session, session_id, "subtitles")
        )
        original_run = dict(settings or {})
        structured_subtitles = original_run.get("subtitles")
        provenance = subtitle_settings_provenance(
            subtitle_snapshot,
            structured=structured_subtitles if isinstance(structured_subtitles, dict) else {},
            flat=original_run,
        )
        payload["subtitle_settings_provenance"] = provenance
        payload["subtitle_profiles"] = {
            "source": subtitle_profile(
                flattened,
                provenance,
                language=str(record.source_language or ""),
                language_origin="session_source_language",
            ),
            "target": subtitle_profile(
                flattened,
                provenance,
                language=str(record.target_language or ""),
                language_origin="session_target_language",
            )
            if record.target_language
            else None,
        }
        payload["subtitle_profile_scope"] = "source_target_alternatives"
        payload["subtitle_track_snapshot"] = capture_subtitle_track_snapshot(session, session_id)
        payload["display_subtitle_snapshot"] = capture_display_subtitle_snapshot(
            session, session_id, flattened
        )
        from ..artifacts.export_audio_version import (
            bind_expected_assembly,
            describe_export_audio,
            named_version_artifact_id,
        )
        from ..subtitles.export_contract import export_uses_generated_audio

        # The current recordings are bound by the export job, once it has assembled them.
        if not exports_current_recordings(flattened) and export_uses_generated_audio(
            workflow_kind=record.workflow_kind, settings=flattened
        ):
            # The worker resolves the current assembly for an export that names
            # no run; bind the one resolved here so a replaced assembly is
            # refused instead of rendered unreviewed.
            audio_description = describe_export_audio(session, session_id)
            bind_expected_assembly(
                payload,
                flattened,
                named_version_artifact_id(audio_description),
            )
            if not str(flattened.get("generation_run_id") or "").strip():
                version = audio_description.get("version")
                artifact_id = version.get("artifact_id") if isinstance(version, dict) else None
                refusal = assembled_format_refusal(
                    session.get(Artifact, artifact_id) if artifact_id else None,
                    export_target_audio_format(
                        workflow_kind=record.workflow_kind, settings=flattened
                    ),
                )
                if refusal:
                    raise ValueError(refusal)
        export_source = resolve_media_source(session, session_id)
        # Converting an edited recording to voiceover retains its cut
        # timeline. Export must keep using the matching render.
        voiceover_media_export = record.workflow_kind == "voiceover" and normalize_export_mode(
            flattened.get("export_mode"),
            workflow_kind=record.workflow_kind,
        ) in {"media", "audio"}
        if record.workflow_kind == "media_edit" or (
            voiceover_media_export and media_edit_plan is not None
        ):
            from ..artifacts.output_media_source import resolve_output_media_source

            if media_edit_plan is None:
                raise ValueError("Render and review the media edit before exporting it.")
            export_source = resolve_output_media_source(session, session_id).source
        elif voiceover_media_export:
            # A session without an edit plan (a fork that left the media
            # assets behind, for instance) still speaks over the cut its
            # subtitle was made from: export that edit's render, or refuse
            # rather than muxing the uncut recording.
            from ..artifacts.artifact_lineage import plan_source_artifact_id
            from ..artifacts.output_media_source import render_source
            from ..subtitles.export_contract import resolve_export_audio_mode
            from ..subtitles.subtitle_media import is_cut_derived, resolve_subtitle_media

            # The audio is timed to the plan of the run being exported, which
            # may be older than the active plan.
            exported_run_id = str(flattened.get("generation_run_id") or "").strip()
            exported_run = session.get(GenerationRun, exported_run_id) if exported_run_id else None
            if exported_run is not None and exported_run.session_id == session_id:
                speech_revision_id = exported_run.plan_revision_id
            else:
                speech_plan = session.scalar(
                    select(GenerationPlan).where(GenerationPlan.session_id == session_id)
                )
                speech_revision_id = (
                    speech_plan.active_revision_id if speech_plan is not None else None
                )
            subtitle_id = plan_source_artifact_id(session, speech_revision_id or None)
            subtitle = session.get(Artifact, subtitle_id) if subtitle_id else None
            cut_derived = False
            if subtitle is not None:
                try:
                    cut_derived = is_cut_derived(session, session_id, subtitle)
                except ValueError:
                    # A broken provenance chain (a deleted or unattached
                    # parent) counts as a cut only when the plan's subtitle
                    # is the cut's own, as voiceover regrouping decides.
                    cut_derived = subtitle.role == "media_edit_subtitles"
            if subtitle is not None and cut_derived:
                # Voiceover only audio takes nothing from the recording but
                # its length, so a missing render does not stop it; the
                # picture and the original sound must come from the cut.
                uses_recording = normalize_export_mode(
                    flattened.get("export_mode"),
                    workflow_kind=record.workflow_kind,
                ) == "media" or resolve_export_audio_mode(
                    workflow_kind=record.workflow_kind, settings=flattened
                ) in {"preserve", "mixed"}
                try:
                    export_source = render_source(
                        resolve_subtitle_media(session, session_id, subtitle)
                    )
                except ValueError:
                    if uses_recording:
                        raise
        payload["export_contract"] = build_export_contract(
            workflow_kind=record.workflow_kind,
            settings=flattened,
            source=export_source,
        )
        from pathlib import Path

        from ..subtitles.subtitle_selection import (
            export_requires_captions,
            resolve_subtitle_selection,
        )

        # Validate precisely the frozen roles the worker will consume, plus
        # the attached SRT frozen by the export contract. No file reads or
        # fresh role lookup may replace a missing captured component.
        track_roles = {track["role"] for track in payload["subtitle_track_snapshot"]["tracks"]}
        source_available = bool(
            track_roles.intersection({"correction", "media_edit_subtitles", "transcription"})
        ) or bool(
            export_source.artifact is not None
            and Path(export_source.artifact.relative_path).suffix.lower() == ".srt"
        )
        resolve_subtitle_selection(
            flattened,
            source_available=source_available,
            translation_available="translation" in track_roles,
            captions_required=export_requires_captions(
                workflow_kind=record.workflow_kind,
                export_mode=payload["export_contract"]["export_mode"],
                subtitle_mode=str(flattened.get("subtitle_mode") or "none").lower(),
                source_is_video=export_source.has_video,
            ),
        )
    if stage_key == "generate_audio" or continuation:
        translation_wanted = (
            "translate" in (record.included_stages_json or [])
            or outcome_includes(transformations, "translate")
            or str(inputs.get("generation") or "") == "translation"
        )
        if (
            stage_key in {"generate_audio", "export"}
            and record.workflow_kind != "audiobook"
            and translation_wanted
            and "translate" not in selections
        ):
            # Refused before anything is queued, not after a long transcription.
            translation_values = resolved_stage_settings.get("translate") or {}
            require_distinct_translation_languages(
                translation_source_language_from_settings(
                    translation_values, record.source_language
                ),
                str(translation_values.get("target_language") or record.target_language or ""),
            )
        payload.update({"target_stage": stage_key, "stage_settings": resolved_stage_settings})
        if stage_key == "generate_audio":
            payload["_tts_language_preflight_input_selected"] = generation_input_selected
        if reuse_stages:
            payload["reuse_stages"] = reuse_stages
        if rerun_stages:
            payload["rerun_stages"] = rerun_stages
        if stage_key == "generate_audio":
            refuse_outdated_edited_plan(
                session,
                session_id,
                prepare_text_flat_settings(flattened, resolved.get("tts")),
                reuse_stages=reuse_stages,
                rerun_stages=rerun_stages,
            )
        stage_resource_keys = resource_keys(session_id, stage_key, flattened)
        upload = next(iter(attached_sources), None) or next(
            (
                artifact
                for artifact in all_artifacts
                if artifact.state == "current" and artifact.role == "upload"
            ),
            None,
        )
        if upload is not None and record.workflow_kind != "audiobook":
            filename = str(
                (upload.metadata_json or {}).get("original_filename") or upload.relative_path
            ).lower()
            if not filename.endswith((".srt", ".vtt")) and not any(
                artifact.state == "current" and artifact.role == "transcription"
                for artifact in all_artifacts
            ):
                from ..jobs.stt_resources import stt_resource_keys

                stage_resource_keys.extend(stt_resource_keys(flattened))
        if _language_model_ahead(
            session_id,
            record,
            stage_key,
            all_artifacts,
            inputs,
            transformations,
            resolved_stage_settings,
            reuse_stages=reuse_stages,
            rerun_stages=rerun_stages,
        ):
            stage_resource_keys.append("service:llm")
        if stage_key == "generate_audio":
            validate_generation_language_payload_for_session(session, payload)
        return ResolvedWorkflowStage(
            job_kind="workflow.continue",
            payload=payload,
            resource_keys=tuple(dict.fromkeys(stage_resource_keys)),
            session_revision=record.revision,
            workflow_kind=record.workflow_kind,
            source_artifact_id=source.id if source else None,
            source_content_hash=(source.content_hash if source else None),
            outcome_revision=outcome.revision if outcome else 0,
        )
    # Direct one-click export must assemble first when the selected
    # generation run needs it. The frontend submits a single runStage call;
    # routing to export.variant keeps assembly and export pinned to the
    # same resolved intent instead of requiring a second click.
    job_kind = (
        "export.variant"
        if stage_key == "export" and deferred_export_assembly
        else definition.job_kind
    )
    return ResolvedWorkflowStage(
        job_kind=job_kind,
        payload=payload,
        resource_keys=tuple(
            resource_keys(
                session_id,
                stage_key,
                flattened,
            )
        ),
        session_revision=record.revision,
        workflow_kind=record.workflow_kind,
        source_artifact_id=source.id if source else None,
        source_content_hash=source.content_hash if source else None,
        outcome_revision=outcome.revision if outcome else 0,
    )
