"""Refresh a translation branch's outputs from its reviewed translation (S6)."""

from __future__ import annotations

import math
import threading
from collections.abc import Callable
from copy import deepcopy
from pathlib import Path
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..artifacts.translation_selection_guard import TranslationMoved
from ..db.models import (
    Artifact,
    AudioTake,
    DocumentRevision,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    Job,
    OutputAssembly,
    PerformancePlan,
    Segment,
    SessionRecord,
    SpeechPlanReview,
    TranslationProjectBranch,
    TranslationProjectOperation,
    utcnow,
)
from ..jobs.job_lease_fence import require_inline_job_lease
from ..jobs.review_holds import ReviewHoldActive, hold_overrides_cover, live_holds_for_branch
from ..plans.speech_plan_context import plan_signature, signature_matches
from ..plans.speech_plan_source import TIMING_ONLY_WARNING, revision_source_compatibility
from ..settings.settings_policy import RevisionConflict, stable_hash
from .translation_projects import (
    selected_translation_artifact,
    selected_translation_payload,
)

REFRESH_OUTPUTS = ("dub_audio", "dub_video", "subtitles")


class VideoTailDecisionRequired(Exception):
    """A dub video overruns the video and its tail policy is ask."""

    code = "video_tail_decision_required"

    def __init__(self, state: dict[str, Any]) -> None:
        self.details = state
        super().__init__(video_tail_decision_message(state))


def video_tail_decision_message(state: dict[str, Any]) -> str:
    return (
        "The dub runs "
        f"{float(state['overrun_ms']) / 1000:.2f} seconds past the end of the video. "
        "Set video_tail_extension_policy to extend to hold the last frame, or leave "
        "dub_video out of this refresh."
    )


class RefreshHoldActive(ReviewHoldActive):
    """A review hold appeared after the refresh job was claimed."""

    def __init__(self, holds: list[dict[str, Any]]) -> None:
        super().__init__(holds)
        self.details = {"holds": holds}


class RefreshVideoTargetRequired(RevisionConflict):
    """The media target cannot produce the requested dub video."""

    code = "video_target_required"


def video_target_receipt(paths: Any, artifact: Artifact) -> dict[str, str | None] | None:
    """Probe one media artifact and identify exactly what was verified."""
    from ..exports import soundtrack_export

    try:
        media_path = paths.managed_path(artifact.relative_path)
        probed = soundtrack_export.probe_soundtrack_media(media_path)
    except Exception:
        return None
    if not probed.get("has_video"):
        return None
    return {"artifact_id": artifact.id, "content_hash": artifact.content_hash}


def translation_revision_number(session: Session, artifact: Artifact | None) -> int | None:
    """The document revision number stored on a translation artifact, if any."""
    if artifact is None:
        return None
    revision_id = str((artifact.metadata_json or {}).get("revision_id") or "")
    revision = session.get(DocumentRevision, revision_id) if revision_id else None
    return int(revision.revision_number) if revision is not None else None


def speech_plan_state(
    session: Session,
    session_id: str,
    translation_artifact: Artifact | None,
) -> dict[str, Any]:
    """Report the active speech plan's review and fit for the selected translation."""
    plan = session.scalar(select(GenerationPlan).where(GenerationPlan.session_id == session_id))
    revision_id = plan.active_revision_id if plan is not None else None
    revision = session.get(GenerationPlanRevision, revision_id) if revision_id is not None else None
    if plan is None or revision is None or revision.plan_id != plan.id:
        return {
            "revision_id": None,
            "reviewed": False,
            "matches": False,
            "compatibility": "incompatible",
            "content_signature": None,
            "warnings": [],
        }
    live_signature = plan_signature(session, revision.id)
    review = session.get(SpeechPlanReview, revision.id)
    reviewed = bool(
        review is not None
        and signature_matches(session, revision.id, review.content_hash, live=live_signature)
    )
    frozen = revision.settings_json if isinstance(revision.settings_json, dict) else {}
    compatibility = revision_source_compatibility(session, frozen, translation_artifact)
    matches = bool(frozen.get("_source_artifact_id")) and compatibility != "incompatible"
    warnings = [TIMING_ONLY_WARNING] if compatibility == "timing_only" else []
    return {
        "revision_id": revision.id,
        "reviewed": reviewed,
        "matches": matches,
        "compatibility": compatibility,
        "content_signature": live_signature,
        "warnings": warnings,
    }


def public_speech_plan(state: dict[str, Any]) -> dict[str, Any]:
    return {
        "revision_id": state.get("revision_id"),
        "reviewed": bool(state.get("reviewed")),
        "matches": bool(state.get("matches")),
    }


def refresh_selection_view(
    services: Any,
    session_id: str,
    speech_plan_revision_id: str,
    *,
    resolved_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The generation service's own stale-only reuse selection, without writes."""
    return services.generation.preview_selection(
        session_id,
        speech_plan_revision_id=speech_plan_revision_id,
        stale_only=True,
        **({"resolved_snapshot": resolved_snapshot} if resolved_snapshot is not None else {}),
    )


def _boundary_snapshot_for_projection(
    session: Session,
    plan_revision_id: str,
    audio_settings: dict[str, Any],
    tts_settings: dict[str, Any] | None,
) -> dict[str, Any]:
    snapshot: dict[str, Any] = {"audio": dict(audio_settings or {})}
    try:
        if tts_settings and (
            tts_settings.get("casting_enabled") or tts_settings.get("performance_enabled")
        ):
            adopted = session.scalar(
                select(PerformancePlan.id).where(
                    PerformancePlan.plan_revision_id == plan_revision_id,
                    PerformancePlan.status == "adopted",
                )
            )
            if adopted is not None:
                from ..plans.performance_plans import freeze_performance_snapshot

                freeze_performance_snapshot(session, plan_revision_id, snapshot)
        if "speech_boundaries" not in snapshot:
            from ..plans.speech_boundaries import freeze_boundaries

            freeze_boundaries(session, plan_revision_id, snapshot, strict_ids=())
    except (KeyError, TypeError, ValueError):
        snapshot.pop("speech_boundaries", None)
    return snapshot


def _timed_assembly_projection_ms(
    rows: list[tuple[GenerationSegment, AudioTake, int, Artifact | None]],
    source_timing_by_ref: dict[str, tuple[int, int, int]],
    audio_settings: dict[str, Any],
) -> int | None:
    from pandrator.logic.dubbing.audio_sync import (
        alignment_adjustment,
        min_block_gap_ms_from_settings,
        sentence_gap_ms_from_settings,
        slowdown_enabled_from_settings,
        trim_silence_enabled_from_settings,
    )

    if trim_silence_enabled_from_settings(audio_settings):
        # Without the renderer's trim-aware duration, the untrimmed take is
        # not proof of an overrun; the actual assembled duration is checked
        # before the video export.
        return None
    blocks: list[dict[str, Any]] = []
    previous_group: str | None = None
    for segment, _take, duration_ms, _artifact in rows:
        timings = sorted(
            {
                source_timing_by_ref[str(reference)]
                for reference in (segment.source_segment_ids_json or [])
                if str(reference) in source_timing_by_ref
            },
            key=lambda value: (value[0], value[1], value[2]),
        )
        if not timings:
            return None
        group = str(segment.alignment_group or "").strip() or None
        subtitles = [value[2] for value in timings]
        block = {
            "start_ms": int(timings[0][0]),
            "end_ms": int(timings[-1][1]),
            "number": str(len(blocks) + 1).zfill(4),
            "subtitles": subtitles,
            "durations": [int(duration_ms)],
            "group": group,
        }
        if blocks:
            previous = blocks[-1]
            same_group = bool(group and previous_group and group == previous_group)
            shared_boundary = bool(
                not group and not previous_group and previous["subtitles"][-1:] == subtitles[:1]
            )
            if same_group or shared_boundary:
                previous["end_ms"] = max(previous["end_ms"], block["end_ms"])
                previous["number"] = f"{previous['number']}-{block['number']}"
                previous["subtitles"] = sorted({*previous["subtitles"], *subtitles})
                previous["durations"].extend(block["durations"])
                previous_group = group if group else previous_group
                continue
        blocks.append(block)
        previous_group = group
    ordered = sorted(blocks, key=lambda item: (item["start_ms"], item["end_ms"], item["number"]))
    if not ordered:
        return None
    sentence_gap = max(0, min(5000, int(sentence_gap_ms_from_settings(audio_settings))))
    block_gap = max(0, min(5000, int(min_block_gap_ms_from_settings(audio_settings))))
    raw_speed = float(audio_settings.get("synchronization_speed") or 1.0)
    speed_up_percent = round(raw_speed * 100 if raw_speed <= 10 else raw_speed)
    maximum_speed = min(4.0, max(1.0, float(speed_up_percent) / 100.0))
    delay_start_ms = max(0, int(audio_settings.get("synchronization_delay_ms") or 0))
    allow_slowdown = slowdown_enabled_from_settings(audio_settings)
    current_time = 0
    for index, block in enumerate(ordered):
        start_ms = max(0, int(block["start_ms"]))
        if index < len(ordered) - 1:
            slot_end_ms = max(start_ms + 1, int(ordered[index + 1]["start_ms"]))
        else:
            slot_end_ms = max(start_ms + 1, int(block["end_ms"]))
        window_duration = slot_end_ms - start_ms
        speech_window = max(1, int(block["end_ms"]) - start_ms)
        effective_gap = block_gap if index < len(ordered) - 1 else 0
        original_duration = sum(block["durations"]) + sentence_gap * max(
            0, len(block["durations"]) - 1
        )
        if current_time < start_ms:
            current_time = start_ms
        drift_at_start = max(0, current_time - start_ms)
        adjustment = alignment_adjustment(
            original_duration,
            window_duration,
            drift_at_start,
            delay_start_ms=delay_start_ms,
            max_speed_factor=maximum_speed,
            allow_slowdown=allow_slowdown,
            speech_window_duration_ms=speech_window,
            min_block_gap_ms=effective_gap,
        )
        processed_duration = original_duration
        if original_duration > adjustment.available_ms and adjustment.speed_factor > 1.0001:
            processed_duration = int(math.ceil(original_duration / adjustment.speed_factor))
        if allow_slowdown and adjustment.speed_factor < 0.9999:
            candidate = int(math.ceil(original_duration / max(adjustment.speed_factor, 0.0001)))
            speech_limit = min(
                adjustment.available_ms,
                max(0, speech_window - adjustment.drift_ms),
            )
            if candidate + adjustment.start_delay_ms <= speech_limit:
                processed_duration = candidate
            else:
                processed_duration = original_duration
        current_time += adjustment.start_delay_ms + processed_duration
        silence_after_ms = max(effective_gap, slot_end_ms - current_time)
        current_time += silence_after_ms
    return max(0, current_time) or None


def _cached_assembly_duration_ms(
    assemblies: list[OutputAssembly],
    plan_revision_id: str,
    rows: list[tuple[GenerationSegment, AudioTake, int, Artifact | None]],
    audio_settings: dict[str, Any],
) -> int | None:
    from ..exports.output_assembly import OUTPUT_ASSEMBLY_ALGORITHM_VERSION

    if not rows:
        return None
    for assembly in assemblies:
        settings = assembly.settings_json if isinstance(assembly.settings_json, dict) else {}
        if str(settings.get("plan_revision_id") or "") != plan_revision_id:
            continue
        duration = settings.get("duration_ms")
        if not isinstance(duration, int) or isinstance(duration, bool) or duration <= 0:
            continue
        manifest = settings.get("takes")
        if not isinstance(manifest, list) or len(manifest) != len(rows):
            continue
        matched = True
        for (segment, take, _duration_ms, artifact), item in zip(rows, manifest, strict=True):
            if not isinstance(item, dict):
                matched = False
                break
            if str(item.get("segment_id") or "") != segment.id:
                matched = False
                break
            if str(item.get("take_id") or "") != take.id:
                matched = False
                break
            listed_artifact = item.get("artifact_id")
            if listed_artifact and (artifact is None or str(listed_artifact) != artifact.id):
                matched = False
                break
            if artifact is None or artifact.state != "current":
                matched = False
                break
        if not matched:
            continue
        resolved = settings.get("resolved")
        if not isinstance(resolved, dict):
            continue
        if resolved.get("assembly_algorithm") != OUTPUT_ASSEMBLY_ALGORITHM_VERSION:
            continue
        stored_audio = resolved.get("audio")
        if not isinstance(stored_audio, dict) or stored_audio != (audio_settings or {}):
            continue
        return duration
    return None


def _projected_assembly_duration_ms(
    session: Session,
    session_id: str,
    plan_revision_id: str,
    *,
    audio_settings: dict[str, Any] | None = None,
    tts_settings: dict[str, Any] | None = None,
) -> int | None:
    assemblies = list(
        session.scalars(
            select(OutputAssembly)
            .where(
                OutputAssembly.session_id == session_id,
                OutputAssembly.status == "completed",
            )
            .order_by(OutputAssembly.created_at.desc(), OutputAssembly.id.desc())
        ).all()
    )
    segments = list(
        session.scalars(
            select(GenerationSegment)
            .where(
                GenerationSegment.plan_revision_id == plan_revision_id,
                GenerationSegment.removed.is_(False),
            )
            .order_by(GenerationSegment.ordinal, GenerationSegment.id)
        ).all()
    )
    if not segments:
        return None
    segment_ids = [segment.id for segment in segments]
    selected_takes: dict[str, AudioTake] = {}
    for offset in range(0, len(segment_ids), 500):
        chunk = segment_ids[offset : offset + 500]
        ranked_takes = (
            select(
                AudioTake.id.label("take_id"),
                AudioTake.generation_segment_id.label("segment_id"),
                func.row_number()
                .over(
                    partition_by=AudioTake.generation_segment_id,
                    order_by=(AudioTake.created_at.desc(), AudioTake.id.desc()),
                )
                .label("take_rank"),
            )
            .where(
                AudioTake.generation_segment_id.in_(chunk),
                AudioTake.is_active.is_(True),
                AudioTake.status == "completed",
            )
            .subquery()
        )
        for take in session.scalars(
            select(AudioTake)
            .join(ranked_takes, ranked_takes.c.take_id == AudioTake.id)
            .where(ranked_takes.c.take_rank == 1)
        ):
            selected_takes[take.generation_segment_id] = take
    rows: list[tuple[GenerationSegment, AudioTake, int, Artifact | None]] = []
    for segment in segments:
        take = selected_takes.get(segment.id)
        if (
            take is None
            or not isinstance(take.duration_ms, int)
            or isinstance(take.duration_ms, bool)
            or take.duration_ms <= 0
        ):
            return None
        rows.append((segment, take, take.duration_ms, None))
    artifact_ids = sorted(
        {take.artifact_id for _segment, take, _duration, _artifact in rows if take.artifact_id}
    )
    artifacts: dict[str, Artifact] = {}
    for offset in range(0, len(artifact_ids), 500):
        chunk = artifact_ids[offset : offset + 500]
        for artifact in session.scalars(select(Artifact).where(Artifact.id.in_(chunk))):
            artifacts[artifact.id] = artifact
    rows = [
        (
            segment,
            take,
            duration_ms,
            artifacts.get(take.artifact_id) if take.artifact_id else None,
        )
        for segment, take, duration_ms, _artifact in rows
    ]
    resolved_audio = dict(audio_settings or {})
    cached = _cached_assembly_duration_ms(assemblies, plan_revision_id, rows, resolved_audio)
    if cached is not None:
        return cached
    revision = session.get(GenerationPlanRevision, plan_revision_id)
    source_timings: list[tuple[str, int, int | None, int | None]] = []
    if revision is not None and revision.source_revision_id:
        source_timings = [
            (item.id, item.ordinal, item.start_ms, item.end_ms)
            for item in session.scalars(
                select(Segment)
                .where(Segment.revision_id == revision.source_revision_id)
                .order_by(Segment.ordinal)
            ).all()
        ]
    source_timing_by_ref: dict[str, tuple[int, int, int]] = {}
    for source_id, ordinal, start_ms, end_ms in source_timings:
        if start_ms is None or end_ms is None:
            continue
        timing = (int(start_ms), int(end_ms), int(ordinal) + 1)
        source_timing_by_ref[str(source_id)] = timing
        source_timing_by_ref[str(int(ordinal) + 1)] = timing
    subtitle_timed = bool(source_timing_by_ref) and any(
        segment.node_kind == "subtitle_cue" for segment, *_rest in rows
    )
    if subtitle_timed:
        return _timed_assembly_projection_ms(rows, source_timing_by_ref, resolved_audio)
    from pandrator.logic.media.audio_assembly import AudioAssemblyPart, build_audio_assembly_plan

    from ..cast.assembly_silences import render_part_silences
    from ..plans.speech_boundaries import assembly_pause

    record = session.get(SessionRecord, session_id)
    boundary_snapshot = _boundary_snapshot_for_projection(
        session, plan_revision_id, resolved_audio, tts_settings
    )
    parts = []
    for index, (segment, _take, duration_ms, artifact) in enumerate(rows):
        pause = assembly_pause(segment, boundary_snapshot) if index < len(rows) - 1 else 0
        internal_silences = (
            render_part_silences(
                artifact.metadata_json if artifact is not None else {},
                resolved_audio,
            )
            if record is not None and record.workflow_kind == "audiobook"
            else ()
        )
        parts.append(
            AudioAssemblyPart(
                path=Path("projected-take.wav"),
                expected_duration_ms=duration_ms,
                silence_after_ms=pause,
                internal_silences=internal_silences,
            )
        )
    try:
        plan = build_audio_assembly_plan(parts, output_format="wav")
    except ValueError:
        return None
    return plan.expected_duration_ms or None


def _tail_overrun_state(
    duration_ms: int,
    probed: dict[str, Any],
    policy: str,
    *,
    tolerance_seconds: float,
) -> dict[str, Any] | None:
    if probed.get("has_video") is False:
        return None
    try:
        reference_duration = float(probed.get("video_duration") or probed.get("duration") or 0)
    except (TypeError, ValueError):
        return None
    if reference_duration <= 0:
        return None
    overrun = duration_ms / 1000 - reference_duration
    if overrun <= tolerance_seconds:
        return None
    return {
        "policy": policy,
        "generated_duration_ms": duration_ms,
        "source_duration_ms": round(reference_duration * 1000),
        "overrun_ms": round(overrun * 1000),
    }


def refresh_video_tail_state_for_duration(
    database: Any,
    workspace_settings: Any,
    paths: Any,
    session_id: str,
    duration_ms: int | None,
    *,
    resolved_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Overrun state for one concrete assembled duration under policy ask."""
    if not isinstance(duration_ms, int) or isinstance(duration_ms, bool) or duration_ms <= 0:
        return None
    from ..artifacts.source_resolution import resolve_media_source
    from ..exports import soundtrack_export

    with database.snapshot_session() as session:
        if resolved_snapshot is not None:
            output_settings = dict(resolved_snapshot.get("output") or {})
        else:
            output_settings = workspace_settings.get_in_session(session, session_id, "output")[
                "effective"
            ]
        if output_settings.get("audio_match_source_duration", True) is False:
            return None
        policy = str(output_settings.get("video_tail_extension_policy") or "ask")
        if policy != "ask":
            return None
        media = resolve_media_source(session, session_id).artifact
        if media is None:
            return None
        try:
            media_path = paths.managed_path(media.relative_path)
        except (AttributeError, OSError, ValueError):
            return None
    try:
        probed = soundtrack_export.probe_soundtrack_media(media_path)
    except Exception:
        return None
    return _tail_overrun_state(
        duration_ms,
        probed,
        policy,
        tolerance_seconds=soundtrack_export.OVERRUN_TOLERANCE_SECONDS,
    )


def refresh_video_tail_state(
    services: Any,
    session_id: str,
    plan_revision_id: str,
    outputs: list[str],
    *,
    resolved_snapshot: dict[str, Any] | None = None,
    selection: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Refuse a dub_video refresh preview the export would ask about."""
    if "dub_video" not in outputs:
        return None
    from ..artifacts.source_resolution import resolve_media_source
    from ..exports import soundtrack_export

    with services.database.snapshot_session() as session:
        if resolved_snapshot is not None:
            output_settings = dict(resolved_snapshot.get("output") or {})
            audio_settings = dict(resolved_snapshot.get("audio") or {})
            tts_settings = dict(resolved_snapshot.get("tts") or {})
        else:
            output_settings = services.workspace_settings.get_in_session(
                session, session_id, "output"
            )["effective"]
            audio_settings = services.workspace_settings.get_in_session(
                session, session_id, "audio"
            )["effective"]
            tts_settings = services.workspace_settings.get_in_session(session, session_id, "tts")[
                "effective"
            ]
        if output_settings.get("audio_match_source_duration", True) is False:
            return None
        policy = str(output_settings.get("video_tail_extension_policy") or "ask")
        if policy != "ask":
            return None
        if selection is not None and int(selection.get("generate_count") or 0) > 0:
            # A replacement's duration is unknown until it is rendered.
            return None
        duration_ms = _projected_assembly_duration_ms(
            session,
            session_id,
            plan_revision_id,
            audio_settings=audio_settings,
            tts_settings=tts_settings,
        )
        if duration_ms is None:
            return None
        media = resolve_media_source(session, session_id).artifact
        if media is None:
            return None
        try:
            media_path = services.paths.managed_path(media.relative_path)
        except (AttributeError, OSError, ValueError):
            return None
    try:
        probed = soundtrack_export.probe_soundtrack_media(media_path)
    except Exception:
        return None
    return _tail_overrun_state(
        duration_ms,
        probed,
        policy,
        tolerance_seconds=soundtrack_export.OVERRUN_TOLERANCE_SECONDS,
    )


def refresh_makes_speech(outputs: list[str]) -> bool:
    """Whether these outputs contain the spoken translation; subtitles are only its text."""
    return bool({"dub_audio", "dub_video"} & set(outputs))


def refresh_estimate(
    services: Any,
    session_id: str,
    blocks_to_generate: int,
    *,
    resolved_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Estimate synthesis time for the blocks this refresh would generate."""
    if blocks_to_generate <= 0:
        return None
    from ..generation.generation_estimates import plan_time_estimate
    from ..ownership.settings_identity import settings_workspace_id

    with services.database.snapshot_session() as session:
        if resolved_snapshot is not None:
            snapshot = resolved_snapshot
        else:
            snapshot, _settings_hash = services.workspace_settings.resolve_in_session(
                session, session_id
            )
        workspace_id = settings_workspace_id(session, session_id=session_id)
        return plan_time_estimate(
            session,
            workspace_id=workspace_id,
            settings={"tts": dict(snapshot.get("tts") or {})},
            blocks=blocks_to_generate,
        )


def stamp_refresh_output(
    database: Any,
    artifact_id: str,
    *,
    branch_id: str,
    translation_id: str,
    translation_revision: int | None,
    operation_id: str,
) -> None:
    """Check an output's own lineage and record its refresh operation."""
    with database.immediate_session() as session:
        artifact = session.get(Artifact, artifact_id)
        if artifact is None:
            return
        metadata = dict(artifact.metadata_json or {})
        if metadata.get("source_translation_artifact_id") != translation_id:
            branch = session.get(TranslationProjectBranch, branch_id)
            selected = (
                selected_translation_artifact(session, branch) if branch is not None else None
            )
            raise TranslationMoved(selected_translation_payload(session, selected))
        metadata["operation_id"] = operation_id
        if metadata.get("source_translation_revision") is None:
            metadata["source_translation_revision"] = translation_revision
        artifact.metadata_json = metadata


def _stamp_refresh_export_outputs(
    handler: Any,
    *,
    job_id: str,
    kind: str,
    artifact_ids: list[str],
    branch_id: str,
    translation_id: str,
    translation_revision: int | None,
    operation_id: str,
    session_id: str,
) -> list[str]:
    """Stamp one completed export and persist its receipt atomically.

    The receipt transaction re-proves the worker's live lease before it
    changes anything, and stamps only artifacts that are still current.
    Returns exactly the IDs it validated and stamped.
    """
    with handler.database.immediate_session() as session:
        require_inline_job_lease(session, session_id, job_id)
        stamped: list[str] = []
        for artifact_id in artifact_ids:
            artifact = session.get(Artifact, str(artifact_id))
            if artifact is None or artifact.state != "current":
                raise RevisionConflict("A refresh output is no longer current.")
            metadata = dict(artifact.metadata_json or {})
            if metadata.get("source_translation_artifact_id") != translation_id:
                branch = session.get(TranslationProjectBranch, branch_id)
                selected = (
                    selected_translation_artifact(session, branch) if branch is not None else None
                )
                raise TranslationMoved(selected_translation_payload(session, selected))
            metadata["operation_id"] = operation_id
            if metadata.get("source_translation_revision") is None:
                metadata["source_translation_revision"] = translation_revision
            artifact.metadata_json = metadata
            stamped.append(artifact.id)
        job = session.get(Job, job_id)
        if job is None:
            raise RevisionConflict("The refresh job is no longer available.")
        result = dict(job.result_json) if isinstance(job.result_json, dict) else {}
        receipts = result.get("refresh_export_receipts")
        receipts = dict(receipts) if isinstance(receipts, dict) else {}
        receipts[kind] = stamped
        result["refresh_export_receipts"] = receipts
        job.result_json = result
        job.updated_at = utcnow()
        return stamped


def _load_refresh_export_receipts(
    handler: Any,
    *,
    job_id: str,
    operation_id: str,
    session_id: str,
    translation_id: str,
    outputs: list[str],
) -> dict[str, list[str]]:
    """Return only currently valid published-export receipts."""
    requested = [kind for kind in ("dub_video", "subtitles") if kind in outputs]
    if not requested:
        return {}
    from .translation_branch_outputs import output_kind_for_role

    with handler.database.snapshot_session() as session:
        job = session.get(Job, job_id)
        result = job.result_json if job is not None else None
        stored = result.get("refresh_export_receipts") if isinstance(result, dict) else None
        stored = stored if isinstance(stored, dict) else {}
        receipts: dict[str, list[str]] = {}
        for kind in requested:
            raw_ids = stored.get(kind)
            if not isinstance(raw_ids, list) or not raw_ids:
                continue
            validated: list[str] = []
            for raw_id in raw_ids:
                if not isinstance(raw_id, str) or not raw_id:
                    validated = []
                    break
                artifact = session.get(Artifact, raw_id)
                metadata = (
                    artifact.metadata_json
                    if artifact is not None and isinstance(artifact.metadata_json, dict)
                    else {}
                )
                if (
                    artifact is None
                    or artifact.state != "current"
                    or artifact.session_id != session_id
                    or metadata.get("operation_id") != operation_id
                    or metadata.get("source_translation_artifact_id") != translation_id
                    or output_kind_for_role(artifact.role, metadata) != kind
                ):
                    validated = []
                    break
                validated.append(raw_id)
            if validated:
                receipts[kind] = validated
        return receipts


def _validate_refresh_job_state(
    session: Session,
    payload: dict[str, Any],
    paths: Any | None = None,
) -> tuple[TranslationProjectBranch, Artifact, dict[str, Any]]:
    session_id = str(payload.get("session_id") or "")
    branch_id = str(payload.get("branch_id") or "")
    operation_id = str(payload.get("operation_id") or "")
    translation_id = str(payload.get("translation_artifact_id") or "")
    expected_revision_id = str(payload.get("speech_plan_revision_id") or "")
    branch = session.get(TranslationProjectBranch, branch_id)
    if branch is None or branch.session_id != session_id:
        raise RevisionConflict("The branch for this refresh is no longer available.")
    operation = session.get(TranslationProjectOperation, operation_id)
    if operation is None or operation.project_id != branch.project_id:
        raise RevisionConflict("The refresh operation is no longer available.")
    translation = selected_translation_artifact(session, branch)
    if translation is None or translation.id != translation_id:
        raise TranslationMoved(selected_translation_payload(session, translation))
    holds = live_holds_for_branch(session, branch_id)
    if not hold_overrides_cover(
        holds,
        payload.get("override_hold_ids"),
        payload.get("override_note"),
    ):
        raise RefreshHoldActive(holds)
    plan_state = speech_plan_state(session, session_id, translation)
    if (
        plan_state["revision_id"] != expected_revision_id
        or not plan_state["reviewed"]
        or not plan_state["matches"]
    ):
        raise RevisionConflict(
            "The reviewed speech plan changed or no longer matches the selected translation."
        )
    if plan_state["content_signature"] != payload.get("speech_plan_signature"):
        raise RevisionConflict("The reviewed speech plan changed after the refresh preview.")
    if "dub_video" in [str(value) for value in (payload.get("outputs") or [])]:
        from ..artifacts.source_resolution import resolve_media_source

        media_resolution = resolve_media_source(session, session_id)
        artifact = media_resolution.artifact
        if artifact is None or not media_resolution.has_video:
            raise RefreshVideoTargetRequired("A dub_video refresh requires a video media target.")
        expected = payload.get("video_target")
        if (
            isinstance(expected, dict)
            and expected
            and (
                expected.get("artifact_id") != artifact.id
                or expected.get("content_hash") != artifact.content_hash
            )
        ):
            raise RefreshVideoTargetRequired(
                "The video media target changed after the refresh preview."
            )
        if paths is None or video_target_receipt(paths, artifact) is None:
            raise RefreshVideoTargetRequired(
                "A dub_video refresh requires a video media target with a video stream."
            )
    return branch, translation, plan_state


def refresh_settings_fingerprint(settings_service: Any, session: Session, session_id: str) -> str:
    """Fingerprint the stored audio and output choices an approval fixed.

    Effective output settings also depend on whether generated speech already
    exists, so the resolved snapshot changes when implementation succeeds. The
    persisted default and session layers do not: they change only when someone
    edits a setting that a resumed assembly or export would use.
    """
    layers: dict[str, dict[str, Any]] = {}
    for section in ("audio", "output"):
        snapshot = settings_service.get_in_session(session, session_id, section)
        layers[section] = {
            "global": dict(snapshot.get("global") or {}),
            "override": dict(snapshot.get("override") or {}),
        }
    return stable_hash(layers)


def capture_refresh_settings(
    settings_service: Any, session: Session, session_id: str
) -> tuple[dict[str, Any], str]:
    """Resolve settings and fingerprint their stored layers in one session.

    Callers pass a snapshot (or writer) session, so the resolved snapshot
    and the fingerprint always describe the same committed settings version.
    """
    resolved, _settings_hash = settings_service.resolve_in_session(session, session_id)
    fingerprint = refresh_settings_fingerprint(settings_service, session, session_id)
    return resolved, fingerprint


def _validated_refresh_settings_snapshot(
    handler: Any, session_id: str, payload: dict[str, Any]
) -> dict[str, Any]:
    """Resolve and validate one stage's settings in a single snapshot."""
    resolved, _subtitle_layers = _validated_refresh_settings_capture(handler, session_id, payload)
    return resolved


def _validated_refresh_settings_capture(
    handler: Any, session_id: str, payload: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve and validate one stage's settings in a single snapshot.

    The resolved snapshot is returned for the stage to use verbatim, so a
    settings edit committing after this snapshot cannot change what the
    stage publishes. The stored-layer fingerprint is compared in the same
    snapshot, keeping synthesis from invalidating the approval by changing
    derived effective defaults. The stored subtitle layers are read in the
    same snapshot, so the export's subtitle provenance names where the
    frozen values came from.
    """
    expected = str(payload.get("settings_fingerprint") or "")
    from ..settings.workspace_settings import WorkspaceSettingsService

    settings_service = WorkspaceSettingsService(handler.database)
    with handler.database.snapshot_session() as session:
        resolved, current = capture_refresh_settings(settings_service, session, session_id)
        if expected and current != expected:
            raise RevisionConflict("The refresh settings changed after the refresh preview.")
        subtitle_layers = settings_service.get_in_session(session, session_id, "subtitles")
    return deepcopy(resolved), deepcopy(subtitle_layers)


def _export_payload_for(
    handler: Any,
    *,
    session_id: str,
    job_id: str,
    lease_generation: int,
    overrides: dict[str, Any],
    assembly_artifact_id: str | None,
    translation_id: str,
    translation_revision: int | None,
    branch_id: str,
    generation_run_id: str | None = None,
    resolved_snapshot: dict[str, Any] | None = None,
    subtitle_settings_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from ..subtitles.export_contract import export_uses_generated_audio
    from ..workflow.workflows import WorkflowService

    workflow = WorkflowService(handler.database, handler.jobs)
    stage_settings = dict(overrides)
    if generation_run_id:
        stage_settings["generation_run_id"] = generation_run_id
    resolved = workflow.resolve_stage(
        session_id,
        "export",
        stage_settings,
        continuation=False,
        resolved_snapshot=resolved_snapshot,
        subtitle_settings_snapshot=subtitle_settings_snapshot,
    )
    export_payload = dict(resolved.payload)
    export_payload["_job_id"] = job_id
    export_payload["_lease_generation"] = lease_generation
    export_payload["source_translation_lineage"] = {
        "artifact_id": translation_id,
        "revision": translation_revision,
    }
    export_payload["refresh_translation_pin"] = {
        "branch_id": branch_id,
        "translation_artifact_id": translation_id,
    }
    with handler.database.session() as session:
        translation = session.get(Artifact, translation_id)
        if translation is None:
            raise RevisionConflict(
                "The branch's selected translation moved after the refresh preview."
            )
        revision_id = str((translation.metadata_json or {}).get("revision_id") or "")
        translation_track = {
            "role": "translation",
            "artifact_id": translation.id,
            "content_hash": translation.content_hash,
            "revision_id": revision_id or None,
        }
    snapshot = export_payload.get("subtitle_track_snapshot")
    if isinstance(snapshot, dict) and isinstance(snapshot.get("tracks"), list):
        export_payload["subtitle_track_snapshot"] = {
            "version": 1,
            "tracks": [
                track
                for track in snapshot["tracks"]
                if not (isinstance(track, dict) and track.get("role") == "translation")
            ]
            + [translation_track],
        }
    settings = export_payload.get("settings")
    settings = settings if isinstance(settings, dict) else {}
    if assembly_artifact_id and export_uses_generated_audio(
        workflow_kind=resolved.workflow_kind, settings=settings
    ):
        export_payload["expected_assembly_artifact_id"] = assembly_artifact_id
    return export_payload


def _load_refresh_generation_checkpoint(
    handler: Any,
    *,
    job_id: str,
    session_id: str,
    plan_revision_id: str,
) -> str | None:
    with handler.database.snapshot_session() as session:
        job = session.get(Job, job_id)
        result = job.result_json if job is not None else None
        if not isinstance(result, dict):
            return None
        candidate = result.get("refresh_generation_run_id")
        if not isinstance(candidate, str) or not candidate:
            return None
        run = session.get(GenerationRun, candidate)
        if (
            run is None
            or run.session_id != session_id
            or run.job_id != job_id
            or run.plan_revision_id != plan_revision_id
            or run.status != "completed"
        ):
            return None
        return run.id


def _persist_refresh_generation_checkpoint(handler: Any, job_id: str, run_id: str) -> None:
    with handler.database.immediate_session() as session:
        job = session.get(Job, job_id)
        if job is None:
            return
        result = dict(job.result_json) if isinstance(job.result_json, dict) else {}
        result["refresh_generation_run_id"] = run_id
        job.result_json = result
        job.updated_at = utcnow()


def _refresh_assembly_checkpoint(
    handler: Any,
    *,
    session_id: str,
    job_id: str,
    generation_run_id: str | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Return a reusable queued assembly ID or completed assembly result."""
    with handler.database.snapshot_session() as session:
        statement = select(OutputAssembly).where(
            OutputAssembly.session_id == session_id,
            OutputAssembly.job_id == job_id,
        )
        if generation_run_id is None:
            statement = statement.where(OutputAssembly.generation_run_id.is_(None))
        else:
            statement = statement.where(OutputAssembly.generation_run_id == generation_run_id)
        assembly = session.scalar(
            statement.order_by(OutputAssembly.created_at.desc(), OutputAssembly.id.desc())
        )
        if assembly is None:
            return None, None
        if assembly.status == "completed" and assembly.artifact_id:
            artifact = session.get(Artifact, assembly.artifact_id)
            if artifact is None or artifact.state != "current":
                return None, None
            settings = assembly.settings_json if isinstance(assembly.settings_json, dict) else {}
            duration = settings.get("duration_ms")
            if not isinstance(duration, int) or isinstance(duration, bool):
                duration = (artifact.metadata_json or {}).get("duration_ms")
            return None, {
                "output_assembly_id": assembly.id,
                "artifact_id": assembly.artifact_id,
                "duration_ms": duration,
            }
        if assembly.status in {"queued", "running"}:
            return assembly.id, None
        return None, None


def _refresh_speech(
    handler: Any,
    payload: dict[str, Any],
    progress: Callable[[float, str | None], None],
    cancel_event: threading.Event,
    *,
    validated_settings: dict[str, Any],
    translation_revision: int | None,
    job_id: str,
    lease_generation: int,
) -> tuple[str | None, dict[str, Any]] | None:
    """Generate what has no reusable recording and assemble it; None once cancelled."""
    from ..exports.output_assembly import OutputAssemblyService
    from ..generation.generation_service import GenerationService
    from ..settings.workspace_settings import WorkspaceSettingsService

    session_id = str(payload.get("session_id") or "")
    branch_id = str(payload.get("branch_id") or "")
    operation_id = str(payload.get("operation_id") or "")
    translation_id = str(payload.get("translation_artifact_id") or "")
    speech_plan_revision_id = str(payload.get("speech_plan_revision_id") or "")
    selection_hash = str(payload.get("selection_hash") or "")
    settings = WorkspaceSettingsService(handler.database)
    generation = GenerationService(
        handler.database, handler.jobs, settings, artifacts=handler.artifacts
    )
    assemblies = OutputAssemblyService(handler.database, handler.jobs, settings, handler.artifacts)
    generate_count = 0
    new_run_id: str | None = _load_refresh_generation_checkpoint(
        handler,
        job_id=job_id,
        session_id=session_id,
        plan_revision_id=speech_plan_revision_id,
    )
    if new_run_id is not None:
        progress(0.56, "Resuming from completed speech")
    else:
        selection = generation.preview_selection(
            session_id,
            speech_plan_revision_id=speech_plan_revision_id,
            stale_only=True,
            resolved_snapshot=validated_settings,
        )
        if selection.get("selection_hash") != selection_hash:
            raise RevisionConflict(
                "The speech plan, audio selection, or settings changed after the refresh preview."
            )
        generate_count = int(selection.get("generate_count") or 0)
    if new_run_id is None and generate_count > 0:
        progress(0.04, "Preparing required speech blocks")
        prepared = generation.prepare_start(
            session_id,
            speech_plan_revision_id=speech_plan_revision_id,
            stale_only=True,
            expected_selection_hash=selection_hash,
            retain_speech_inputs=False,
            resolved_snapshot=validated_settings,
        )
        # The assembly below and a resumed job both expect this revision, so
        # no optional pass may replace it (``start_in_session``).
        prepared["pinned_plan"] = True
        run = None
        try:
            with handler.database.immediate_session() as session:
                run = generation.start_in_session(
                    session,
                    session_id,
                    prepared=prepared,
                    include_history=False,
                    existing_job_id=job_id,
                )
        finally:
            generation.cleanup_prepared_start(prepared)
        if not isinstance(run, dict) or not run.get("id"):
            raise RuntimeError("The refresh could not create its generation run.")
        new_run_id = str(run["id"])
        if cancel_event.is_set():
            return None
        progress(0.08, "Generating only the blocks without reusable audio")
        generation_payload = {
            "generation_run_id": new_run_id,
            "segment_ids": list(prepared.get("requested_segment_ids") or []),
            "operation": "generate",
            "_job_id": job_id,
            "_lease_generation": lease_generation,
        }
        try:
            generated = handler.run_generation(
                generation_payload,
                lambda value, detail=None: progress(
                    0.08 + max(0.0, min(1.0, float(value))) * 0.52, detail
                ),
                cancel_event,
            )
        except Exception:
            with handler.database.immediate_session() as session:
                run_row = session.get(GenerationRun, new_run_id)
                if run_row is not None and run_row.status in {
                    "queued",
                    "running",
                    "pausing",
                    "pause_requested",
                    "cancel_requested",
                }:
                    run_row.status = "canceled" if cancel_event.is_set() else "failed"
            raise
        if cancel_event.is_set():
            return None
        if str(generated.get("status") or "") != "completed":
            raise ValueError(
                "Refresh speech generation did not complete: "
                f"{generated.get('status') or 'unknown'}."
            )
        _persist_refresh_generation_checkpoint(handler, job_id, new_run_id)

    if cancel_event.is_set():
        return None
    assembly_settings_snapshot = _validated_refresh_settings_snapshot(handler, session_id, payload)
    queued_assembly_id, assembled = _refresh_assembly_checkpoint(
        handler,
        session_id=session_id,
        job_id=job_id,
        generation_run_id=new_run_id,
    )
    assembly_id = queued_assembly_id
    if assembled is None:
        if assembly_id is None:
            progress(0.62, "Assembling dub audio")
            prepared_assembly = assemblies.prepare(
                session_id,
                generation_run_id=new_run_id,
                audio_version_side="after",
                source_translation_lineage=(translation_id, translation_revision),
                refresh_translation_pin={
                    "branch_id": branch_id,
                    "translation_artifact_id": translation_id,
                },
                resolved_snapshot=assembly_settings_snapshot,
            )
            with handler.database.immediate_session() as session:
                if new_run_id is None:
                    from ..artifacts.output_assembly_lifecycle import mark_output_assemblies_stale

                    require_inline_job_lease(session, session_id, job_id)
                    mark_output_assemblies_stale(session, session_id)
                assembly = assemblies.create_in_session(
                    session,
                    session_id,
                    generation_run_id=new_run_id,
                    prepared=prepared_assembly,
                    existing_job_id=job_id,
                )
            assembly_id = str(assembly["id"])
        assembled = handler.assemble_generation_output(
            {
                "output_assembly_id": assembly_id,
                "_job_id": job_id,
                "_lease_generation": lease_generation,
            },
            lambda value, detail=None: progress(
                0.62 + max(0.0, min(1.0, float(value))) * 0.16, detail
            ),
            cancel_event,
        )
    if cancel_event.is_set():
        return None
    assembly_artifact_id = str((assembled or {}).get("artifact_id") or "")
    if assembled is None or not assembly_artifact_id:
        raise ValueError("The refresh could not assemble dub audio.")
    stamp_refresh_output(
        handler.database,
        assembly_artifact_id,
        branch_id=branch_id,
        translation_id=translation_id,
        translation_revision=translation_revision,
        operation_id=operation_id,
    )
    return new_run_id, assembled


def run_refresh_outputs(
    handler: Any,
    payload: dict[str, Any],
    progress: Callable[[float, str | None], None],
    cancel_event: threading.Event,
) -> dict[str, Any]:
    """Make the requested outputs; speech is renewed only for those that contain it."""
    from ..access.delivery_execution_policy import (
        capture_delivery_execution,
        delivery_child_scope,
    )
    from ..db.job_execution import current_job_lease
    from ..settings.workspace_settings import WorkspaceSettingsService

    session_id = str(payload.get("session_id") or "")
    branch_id = str(payload.get("branch_id") or "")
    operation_id = str(payload.get("operation_id") or "")
    translation_id = str(payload.get("translation_artifact_id") or "")
    outputs = list(payload.get("outputs") or [])
    audio_mode = str(payload.get("audio_mode") or "")
    if audio_mode not in {"dubbing_only", "mixed"}:
        audio_mode = "dubbing_only"
    lease = current_job_lease.get() or {}
    job_id = str(payload.get("_job_id") or lease.get("job_id") or "")
    raw_generation = payload.get("_lease_generation", lease.get("lease_generation"))
    if not isinstance(raw_generation, int) or raw_generation <= 0:
        raise ValueError("The refresh job lease is incomplete.")
    lease_generation = raw_generation
    if not job_id:
        raise ValueError("The refresh job is missing its work identity.")

    progress(0.01, "Checking the reviewed translation")
    with handler.database.session() as session:
        branch, translation, _plan_state = _validate_refresh_job_state(
            session, payload, handler.paths
        )
        translation_revision = translation_revision_number(session, translation)
    validated_settings = _validated_refresh_settings_snapshot(handler, session_id, payload)

    if cancel_event.is_set():
        return {}
    new_run_id: str | None = None
    assembled: dict[str, Any] | None = None
    assembly_artifact_id: str | None = None
    if refresh_makes_speech(outputs):
        spoken = _refresh_speech(
            handler,
            payload,
            progress,
            cancel_event,
            validated_settings=validated_settings,
            translation_revision=translation_revision,
            job_id=job_id,
            lease_generation=lease_generation,
        )
        if spoken is None:
            return {}
        new_run_id, assembled = spoken
        assembly_artifact_id = str(assembled["artifact_id"])
    if "dub_video" in outputs:
        actual_duration = assembled.get("duration_ms") if isinstance(assembled, dict) else None
        if not isinstance(actual_duration, int) or isinstance(actual_duration, bool):
            with handler.database.snapshot_session() as session:
                artifact = session.get(Artifact, assembly_artifact_id)
                metadata = artifact.metadata_json if artifact is not None else {}
                actual_duration = (metadata or {}).get("duration_ms")
        tail_settings_snapshot = _validated_refresh_settings_snapshot(handler, session_id, payload)
        tail_state = refresh_video_tail_state_for_duration(
            handler.database,
            WorkspaceSettingsService(handler.database),
            handler.paths,
            session_id,
            actual_duration,
            resolved_snapshot=tail_settings_snapshot,
        )
        if tail_state is not None:
            raise VideoTailDecisionRequired(tail_state)

    with handler.database.snapshot_session() as session:
        delivery = capture_delivery_execution(session, payload, entry="refresh_outputs")

    produced: list[dict[str, Any]] = []
    if "dub_audio" in outputs:
        produced.append({"kind": "dub_audio", "artifact_id": assembly_artifact_id})

    def export(
        kind: str,
        overrides: dict[str, Any],
        start: float,
        *,
        generation_run_id: str | None = None,
    ) -> list[str]:
        with handler.database.session() as session:
            _validate_refresh_job_state(session, payload, handler.paths)
        export_settings_snapshot, export_subtitle_layers = _validated_refresh_settings_capture(
            handler, session_id, payload
        )
        export_payload = _export_payload_for(
            handler,
            session_id=session_id,
            job_id=job_id,
            lease_generation=lease_generation,
            overrides=overrides,
            assembly_artifact_id=assembly_artifact_id,
            translation_id=translation_id,
            translation_revision=translation_revision,
            branch_id=branch_id,
            generation_run_id=generation_run_id,
            resolved_snapshot=export_settings_snapshot,
            subtitle_settings_snapshot=export_subtitle_layers,
        )
        with delivery_child_scope(delivery, "export", export_payload):
            exported = handler.export(
                export_payload,
                lambda value, detail=None: progress(
                    start + max(0.0, min(1.0, float(value))) * (0.96 - start), detail
                ),
                cancel_event,
            )
        if cancel_event.is_set():
            return []
        result = exported if isinstance(exported, dict) else {}
        artifact_ids = result.get("artifact_ids")
        if not isinstance(artifact_ids, list):
            artifact_ids = [result["artifact_id"]] if result.get("artifact_id") else []
        if not artifact_ids:
            raise ValueError(f"The refresh produced no {kind} artifact.")
        artifact_ids = [str(artifact_id) for artifact_id in artifact_ids]
        if kind == "dub_video":
            from .translation_branch_outputs import output_kind_for_role

            with handler.database.snapshot_session() as session:
                produced_artifacts = [
                    session.get(Artifact, str(artifact_id)) for artifact_id in artifact_ids
                ]
            if not any(
                artifact is not None
                and output_kind_for_role(artifact.role, artifact.metadata_json) == "dub_video"
                for artifact in produced_artifacts
            ):
                raise ValueError("The dub_video refresh produced no video artifact.")
        stamped_ids = _stamp_refresh_export_outputs(
            handler,
            job_id=job_id,
            kind=kind,
            artifact_ids=artifact_ids,
            branch_id=branch_id,
            translation_id=translation_id,
            translation_revision=translation_revision,
            operation_id=operation_id,
            session_id=session_id,
        )
        return stamped_ids

    receipts = _load_refresh_export_receipts(
        handler,
        job_id=job_id,
        operation_id=operation_id,
        session_id=session_id,
        translation_id=translation_id,
        outputs=outputs,
    )
    if "dub_video" in outputs:
        receipt_ids = receipts.get("dub_video")
        if receipt_ids is None:
            receipt_ids = export(
                "dub_video",
                {
                    "export_mode": "media",
                    "audio_mode": audio_mode,
                    "subtitle_text_source": "selected_artifact",
                },
                0.78,
                generation_run_id=new_run_id,
            )
        else:
            with handler.database.session() as session:
                _validate_refresh_job_state(session, payload, handler.paths)
            _validated_refresh_settings_snapshot(handler, session_id, payload)
        produced.extend(
            {"kind": "dub_video", "artifact_id": artifact_id} for artifact_id in receipt_ids
        )
    if "subtitles" in outputs:
        receipt_ids = receipts.get("subtitles")
        if receipt_ids is None:
            receipt_ids = export(
                "subtitles",
                {
                    "export_mode": "subtitles",
                    "subtitle_mode": "translation",
                    "subtitle_format": "srt",
                    "subtitle_selection": "translation",
                    "subtitle_text_source": "selected_artifact",
                },
                0.86,
            )
        else:
            with handler.database.session() as session:
                _validate_refresh_job_state(session, payload, handler.paths)
            _validated_refresh_settings_snapshot(handler, session_id, payload)
        produced.extend(
            {"kind": "subtitles", "artifact_id": artifact_id} for artifact_id in receipt_ids
        )
    progress(1.0, "Refresh outputs ready")
    return {
        "outputs": produced,
        "operation_id": operation_id,
        "translation_artifact_id": translation_id,
        "translation_revision": translation_revision,
        "generation_run_id": new_run_id,
        "assembly_artifact_id": assembly_artifact_id,
    }
