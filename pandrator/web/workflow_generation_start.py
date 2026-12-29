"""Reviewable generation plan and run start with explicit dependencies."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from .credentials import redact_inline_secrets
from .database import Database
from .jobs import JobQueue
from .models import Artifact, GenerationPlan, GenerationPlanRevision, GenerationRun, utcnow
from .workflow_generation_binding import GenerationPlanStoreProtocol

Progress = Callable[[float, str | None], None]


@dataclass(frozen=True, slots=True)
class GenerationStartContext:
    database: Database
    _resolve_input: Callable[[str], tuple[Artifact, Path]]
    _generation_language: Callable[[str, Artifact, dict[str, Any]], str]
    _materialize_subtitle_generation_plan: Callable[[str, Artifact, Path, dict[str, Any], str], str]
    _store_generation_plan: GenerationPlanStoreProtocol
    run_generation: Callable[[dict[str, Any], Progress, threading.Event], dict[str, Any]]
    _secret_free_tts_settings: Callable[[dict[str, Any]], dict[str, Any]]


def run_settings_snapshot(
    secret_free: Callable[[dict[str, Any]], dict[str, Any]],
    settings: dict[str, Any],
    resolved_snapshot: Any,
    *,
    source_artifact: Artifact,
    plan_revision_id: str,
) -> dict[str, Any]:
    """The settings a workflow run records with, before its plan is frozen into them."""

    snapshot = (
        deepcopy(resolved_snapshot) if isinstance(resolved_snapshot, dict) else {}
    )
    snapshot = redact_inline_secrets(secret_free(snapshot))
    # The resolved sections are the immutable source of truth. Merge the
    # flattened stage values as compatibility aliases so direct Run Now
    # choices (service, model, voice, and language) cannot be lost.
    safe_settings = redact_inline_secrets(secret_free(settings))
    snapshot["tts"] = {**dict(snapshot.get("tts") or {}), **safe_settings}
    snapshot["audio"] = {**dict(snapshot.get("audio") or {}), **safe_settings}
    snapshot["text"] = {
        **dict(snapshot.get("text") or {}),
        "llm_tts_optimization": bool(settings.get("llm_tts_optimization")),
        "apply_reviewed_pronunciations": settings.get(
            "apply_reviewed_pronunciations", True
        ),
        "use_existing_speech_plans": source_artifact.role == "tts_optimized",
    }
    snapshot["source_artifact_id"] = source_artifact.id
    snapshot["speech_plan_revision_id"] = plan_revision_id
    return snapshot


def count_recorded_with_other_settings(
    database: Database,
    secret_free: Callable[[dict[str, Any]], dict[str, Any]],
    settings: dict[str, Any],
    resolved_snapshot: Any,
    *,
    source_artifact: Artifact,
    plan_revision_id: str,
    preserve_take_ids: dict[str, str],
    stopped_run_id: str,
) -> int:
    """How many kept recordings a continuation with these settings would make again."""

    from .generation_audio_identity import plan_audio_identities
    from .generation_selection import recorded_with_other_settings
    from .speech_plan_workspace import freeze_speech_snapshot

    if not preserve_take_ids:
        return 0
    snapshot = run_settings_snapshot(
        secret_free,
        settings,
        resolved_snapshot,
        source_artifact=source_artifact,
        plan_revision_id=plan_revision_id,
    )
    with database.session() as session:
        freeze_speech_snapshot(session, plan_revision_id, snapshot)
        identities = plan_audio_identities(
            session, plan_revision_id, snapshot, segment_ids=list(preserve_take_ids)
        )
        return len(recorded_with_other_settings(
            session, preserve_take_ids, identities, stopped_run_id
        ))


def run_reviewable_generation(
    context: GenerationStartContext,
    payload: dict[str, Any],
    progress: Progress,
    cancel_event: threading.Event,
    *,
    resolved_snapshot: Any = None,
    job_id: str | None = None,
) -> dict[str, Any]:
    """Create/resolve the segment plan and generate takes without assembly.

        The workflow card and the generation drawer must describe the same
        operation.  The former compatibility path generated a combined WAV in
        the workflow job, leaving no GenerationRun for the drawer to observe.
        This boundary deliberately stops after immutable per-segment takes;
        output assembly remains an explicit review action.
        """
    session_id = str(payload.get("session_id") or "")
    source_artifact, source_path = context._resolve_input(
        str(payload.get("source_artifact_id") or "")
    )
    settings = dict(payload.get("settings") or {})
    language = context._generation_language(session_id, source_artifact, settings)
    settings = {**settings, "language": language, "target_language": language}
    top_level_revision_id = str(
        payload.get("speech_plan_revision_id") or ""
    ).strip()
    settings_revision_id = str(
        settings.get("speech_plan_revision_id") or ""
    ).strip()
    from .settings_policy import RevisionConflict
    from .speech_plan_source import revision_source_compatibility

    if (
        top_level_revision_id
        and settings_revision_id
        and top_level_revision_id != settings_revision_id
    ):
        raise RevisionConflict(
            "The requested speech plan revision conflicts with the selected revision."
        )
    expected_revision_id = top_level_revision_id or settings_revision_id

    def assert_current_revision(session, revision_id: str):
        plan = session.scalar(
            select(GenerationPlan).where(
                GenerationPlan.session_id == session_id
            )
        )
        revision = session.get(GenerationPlanRevision, revision_id)
        if (
            plan is None
            or revision is None
            or revision.plan_id != plan.id
            or plan.active_revision_id != revision_id
        ):
            raise RevisionConflict(
                "The selected speech plan revision is no longer available in this session."
            )
        revision_settings = (
            revision.settings_json
            if isinstance(revision.settings_json, dict)
            else {}
        )
        planned_source_id = str(
            revision_settings.get("_source_artifact_id") or ""
        )
        if (
            planned_source_id
            and planned_source_id != source_artifact.id
            # A replacement with the same spoken text (a timing-only edit, or
            # an identical copy) keeps the reviewed plan, as the binding does.
            and revision_source_compatibility(
                session, revision_settings, session.get(Artifact, source_artifact.id)
            )
            == "incompatible"
        ):
            raise RevisionConflict(
                "The selected speech plan revision belongs to a different generation input."
            )
        return revision

    if expected_revision_id:
        settings["speech_plan_revision_id"] = expected_revision_id
        with context.database.session() as session:
            assert_current_revision(session, expected_revision_id)
    progress(0.0, "Preparing generation segments")

    plan_revision_id: str | None = None
    if source_path.suffix.lower() == ".srt":
        plan_revision_id = context._materialize_subtitle_generation_plan(
            session_id,
            source_artifact,
            source_path,
            settings,
            language,
        )
    elif source_path.suffix.lower() == ".json":
        # Segment narration already creates a plan. Preserve any edits the
        # user made in the drawer. A separately reviewed optimization
        # artifact, however, is a new source and therefore a new plan.
        with context.database.session() as session:
            plan = session.scalar(
                select(GenerationPlan).where(
                    GenerationPlan.session_id == session_id
                )
            )
            if plan is not None and (
                source_artifact.role == "prepared_text" or expected_revision_id
            ):
                active_revision_id = str(plan.active_revision_id or "")
                if active_revision_id:
                    assert_current_revision(session, active_revision_id)
                    if (
                        expected_revision_id
                        and active_revision_id != expected_revision_id
                    ):
                        raise RevisionConflict(
                            "The selected speech plan revision changed before JSON narration reuse."
                        )
                    plan_revision_id = active_revision_id
        if not plan_revision_id:
            records = json.loads(source_path.read_text(encoding="utf-8-sig"))
            if not isinstance(records, list) or not records:
                raise ValueError("No narration segments were found.")
            plan_revision_id, _ = context._store_generation_plan(
                session_id,
                records,
                settings=settings,
                source_revision_id=str(
                    (source_artifact.metadata_json or {}).get("revision_id") or ""
                )
                or None,
                source_artifact_id=source_artifact.id,
            )
    else:
        raise ValueError(
            "Audio generation requires subtitle cues or segmented narration."
        )

    if not plan_revision_id:
        raise ValueError(
            "Create generation segments before starting audio generation."
        )

    snapshot = run_settings_snapshot(
        context._secret_free_tts_settings,
        settings,
        resolved_snapshot,
        source_artifact=source_artifact,
        plan_revision_id=plan_revision_id,
    )
    missing_only = bool(payload.get("missing_only"))
    completes_generation_run_id = str(
        payload.get("completes_generation_run_id") or ""
    )
    if missing_only:
        # A continuation of an interrupted voiceover speaks only what is
        # missing and completes the run that stopped.
        snapshot["missing_only"] = True
        if completes_generation_run_id:
            snapshot["completes_generation_run_id"] = completes_generation_run_id
        # Without a run to complete (the plan was edited since it stopped),
        # this run takes its place as the voiceover of the whole plan.
        snapshot["generation_selection_scope"] = (
            "completion" if completes_generation_run_id else "plan"
        )
    else:
        # A workflow run voices the whole plan, so a later "Continue
        # unfinished audio" completes one voiceover and gets its timing repair.
        snapshot["generation_selection_scope"] = "plan"
    if expected_revision_id and expected_revision_id != plan_revision_id:
        raise RevisionConflict(
            "The selected speech plan revision changed before workflow generation could start."
        )
    from .generation_audio_identity import plan_audio_identities
    from .generation_start_preparation import require_snapshot_guard, snapshot_guard
    from .speech_plan_workspace import freeze_speech_snapshot

    # The freeze and the audio identity pass read the whole plan and can take
    # minutes on a long cast plan; under the writer they would stop every other
    # write, audit rows and job heartbeats included. Prepare them in a plain
    # session, as generation admission does: the guard is taken first, so any
    # input change during the pass fails the recheck under the writer below.
    with context.database.session() as session:
        assert_current_revision(session, plan_revision_id)
        guard = snapshot_guard(session, session_id, plan_revision_id)
        freeze_speech_snapshot(
            session, plan_revision_id, snapshot, guard_revision=bool(expected_revision_id)
        )
        snapshot["generation_audio_identities"] = plan_audio_identities(session, plan_revision_id, snapshot)
    with context.database.immediate_session() as session:
        if cancel_event.is_set():
            # Stop before the run exists, so a cancel during the pass leaves no
            # run behind to be marked failed.
            from .media_process import MediaProcessCancelled

            raise MediaProcessCancelled("Audio generation was canceled.")
        assert_current_revision(session, plan_revision_id)
        require_snapshot_guard(session, session_id, plan_revision_id, guard)
        from .generation_edit_audio import capture_selection_guards

        snapshot["generation_selection_guards"] = capture_selection_guards(
            session, plan_revision_id
        )
        generate_segment_ids: list[str] = []
        if missing_only:
            from .generation_selection import (
                compute_selection,
                recorded_with_other_settings,
            )

            selection = compute_selection(
                session, plan_revision_id, snapshot, "missing"
            )
            # A recording made with another voice or settings is made again
            # with the missing ones, so that the voiceover has one voice.
            wanted = set(selection["generate_segment_ids"]) | recorded_with_other_settings(
                session,
                selection["preserve_take_ids"],
                snapshot["generation_audio_identities"],
                completes_generation_run_id,
            )
            blocks = selection["row_state"]["segments"]
            generate_segment_ids = sorted(wanted, key=lambda key: blocks[key]["ordinal"])
            snapshot["generation_request_segment_ids"] = list(generate_segment_ids)
            if not generate_segment_ids and not selection["total_count"]:
                # A run that speaks nothing has a use only where it finishes the
                # voiceover that stopped: its status and its timing repair.
                raise ValueError(
                    selection["blocked_reason"]
                    or "There are no speech blocks to generate."
                )
        # Hash the frozen snapshot only after its selection guards and request
        # ids are recorded, in the same order as the generation workspace.
        frozen_hash = hashlib.sha256(
            json.dumps(
                snapshot, ensure_ascii=False, sort_keys=True, default=str
            ).encode("utf-8")
        ).hexdigest()
        sequence_number = (
            int(
                session.scalar(
                    select(func.max(GenerationRun.sequence_number)).where(
                        GenerationRun.session_id == session_id
                    )
                )
                or 0
            )
            + 1
        )
        run = GenerationRun(
            session_id=session_id,
            plan_revision_id=plan_revision_id,
            job_id=job_id,
            sequence_number=sequence_number,
            operation="generate",
            status="queued",
            output_generation_run_id=completes_generation_run_id or None,
            settings_snapshot_json=snapshot,
            settings_hash=frozen_hash,
        )
        session.add(run)
        session.flush()
        run_id = run.id

    progress(0.03, "Generation segments ready")
    try:
        return context.run_generation(
            {
                "generation_run_id": run_id,
                "segment_ids": generate_segment_ids,
                "operation": "generate",
                # The running job's heartbeats read pace and retries from the
                # progress state opened under this ID.
                **({"_job_id": job_id} if job_id else {}),
            },
            lambda value, detail=None: progress(
                0.03 + max(0.0, min(1.0, float(value))) * 0.97, detail
            ),
            cancel_event,
        )
    except Exception:
        with context.database.immediate_session() as session:
            failed = session.get(GenerationRun, run_id)
            # A late reporting error must not replace a finished domain result.
            if failed is not None and failed.status in JobQueue.GENERATION_ACTIVE_STATUSES:
                failed.status = "failed"
                failed.updated_at = utcnow()
        raise
