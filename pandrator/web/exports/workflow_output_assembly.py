"""Generation output assembly worker workflow."""

from __future__ import annotations

import logging
import os
import stat
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from sqlalchemy import and_, func, select, update
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.models import AudioAlignmentBlock

from ..access.assembly_execution_policy import AssemblyExecutionProof, require_assembly_execution
from ..access.assembly_input_policy import AssemblyCoverInput, require_assembly_cover
from ..artifacts.artifact_lineage import translation_lineage_metadata
from ..artifacts.artifacts import ArtifactService
from ..artifacts.media_types import is_picture
from ..artifacts.output_assembly_lifecycle import SELECTION_CHANGED
from ..artifacts.translation_selection_guard import require_selected_translation
from ..db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    OutputAssembly,
    Segment,
    utcnow,
)
from ..db.storage_admission import StoragePressure
from ..generation.generation_audio_version_assembly import revalidate_audio_version_assembly
from ..generation.generation_audio_versions import audio_version_take_ids
from ..generation.generation_run_selection import resolve_generation_run_take_ids
from ..jobs.output_storage import (
    estimated_assembly_bytes,
    reserve_output_space,
    storage_wait_detail,
)
from ..jobs.workflow_output_context import OutputWorkflowContext
from ..plans.speech_boundaries import assembly_pause
from ..settings.output_settings_snapshot import build_output_settings_snapshot
from ..settings.settings_policy import RevisionConflict

if TYPE_CHECKING:
    from pandrator.logic.media.audio_assembly import (
        AudioAssemblyPart,
        AudioAssemblyResult,
        AudioSilenceInsertion,
    )

# Preserve the historical logger name for existing log filters and dashboards.
logger = logging.getLogger("pandrator.web.workflow.workflow_handlers")

# Repeated media IO may reuse a recent proof so SQL stays constant per assembly.
# Between explicit proofs, reads can continue against the frozen inputs and
# writes stay inside private staging, so a revoked membership or lease is seen
# at the next prove() boundary. Publication always proves again before bytes
# become visible.
_ASSEMBLY_PROOF_REUSE_SECONDS = 30.0


def _assembly_fades(audio_settings: dict[str, Any]) -> tuple[int, int]:
    if not audio_settings.get("fade_enabled", audio_settings.get("enable_fade", False)):
        return 0, 0
    return (
        max(
            0, int(audio_settings.get("fade_in_ms", audio_settings.get("fade_in_duration", 0)) or 0)
        ),
        max(
            0,
            int(audio_settings.get("fade_out_ms", audio_settings.get("fade_out_duration", 0)) or 0),
        ),
    )


def _allows_breath_removal(*texts: str | None) -> bool:
    """Keep deliberate effects, interruptions and expressive endings intact."""
    for value in texts:
        if not isinstance(value, str):
            continue
        end = len(value)
        while end and (value[end - 1].isspace() or value[end - 1] in "\"'’”»」』“«‘"):
            end -= 1
        if value[:end].endswith(
            ("...", "…", "-", "–", "—", "!", "?", "！", "？", "؟", "]", ")", "）", ">")
        ):
            return False
    return True


def _directed_segments(
    session: Session,
    session_id: str,
    selected_run: GenerationRun | None,
    selected: list[tuple[GenerationSegment, AudioTake, Artifact]],
) -> set[str]:
    """Preserve authored vocal events, which can be absent from the spoken text."""
    from ..cast.speech_annotation_records import record_markup

    protected: set[str] = set()

    # Each run's annotation keys are its own segment IDs. A clone may
    # represent a different segment, or several copies of the same source.
    targets: dict[str, dict[str, set[str]]] = {}

    def remember(run_id: str | None, source: str, target: str) -> None:
        if run_id:
            targets.setdefault(run_id, {}).setdefault(source, set()).add(target)

    def executor(take: AudioTake, metadata: object) -> str | None:
        # A partial regenerate can write its takes into the run it repairs;
        # the run that spoke the take, and froze its annotations, is then
        # named in the artifact (see generation_recast._recorded_snapshots).
        task_run_id = metadata.get("generation_task_run_id") if isinstance(metadata, dict) else None
        return task_run_id or take.generation_run_id

    pending: list[tuple[AudioTake, str]] = []
    for segment, take, artifact in selected:
        if selected_run is not None:
            remember(selected_run.id, segment.id, segment.id)
        remember(
            executor(take, artifact.metadata_json),
            take.generation_segment_id,
            segment.id,
        )
        if take.parent_take_id:
            pending.append((take, segment.id))

    # Fetch one generation at a time, not one query per take. A new TTS
    # recording also points to its predecessor, but shares no audio with it.
    seen: set[tuple[str, str]] = set()
    while pending:
        ids = {child.parent_take_id for child, _ in pending if child.parent_take_id}
        parents = {
            take.id: take
            for take in session.scalars(select(AudioTake).where(AudioTake.id.in_(ids)))
        }
        parent_artifacts = {parent.artifact_id for parent in parents.values() if parent.artifact_id}
        metadata = (
            dict(
                session.execute(
                    select(Artifact.id, Artifact.metadata_json).where(
                        Artifact.id.in_(parent_artifacts)
                    )
                ).all()
            )
            if parent_artifacts
            else {}
        )
        current, pending = pending, []
        for child, target in current:
            parent = parents.get(child.parent_take_id or "")
            if parent is None or (parent.id, target) in seen:
                continue
            if child.kind != "rvc" and (
                not child.artifact_id or child.artifact_id != parent.artifact_id
            ):
                continue
            seen.add((parent.id, target))
            remember(
                executor(parent, metadata.get(parent.artifact_id or "")),
                parent.generation_segment_id,
                target,
            )
            if parent.parent_take_id:
                pending.append((parent, target))

    def inspect(snapshot: dict[str, Any], sources: dict[str, set[str]]) -> None:
        annotations = (snapshot.get("performance_snapshot") or {}).get("annotations") or {}
        for source, destinations in sources.items():
            record = (annotations.get(source) or {}).get("annotation") or {}
            if record.get("events") or "<event" in (record_markup(record) or ""):
                protected.update(destinations)

    def inspect_copied(entry: dict[str, Any], destinations: set[str]) -> None:
        if "<event" in str(entry.get("speech_xml") or ""):
            protected.update(destinations)

    if selected_run is not None:
        inspect(selected_run.settings_snapshot_json, targets.pop(selected_run.id, {}))
    if targets:
        rows = (
            select(GenerationRun.id, GenerationRun.settings_snapshot_json)
            .where(
                GenerationRun.session_id == session_id,
                GenerationRun.id.in_(targets.keys()),
            )
            .execution_options(yield_per=1)
        )
        for run_id, snapshot in session.execute(rows):
            inspect(snapshot, targets[run_id])

    # A copied take has no run left to name its executor. Its provenance keeps
    # the authored markup, validated exactly as recast impact reads it.
    from ..cast.recorded_speech_contracts import PROVENANCE_KEY
    from ..generation.generation_recast import copied_evidence_context, copied_recording_entry

    copies = [
        (segment, take, artifact)
        for segment, take, artifact in selected
        if take.generation_run_id is None
        and artifact is not None
        and isinstance(artifact.metadata_json, dict)
        and PROVENANCE_KEY in artifact.metadata_json
    ]
    if copies:
        owner, segments = copied_evidence_context(
            session, session_id, [take for _, take, _ in copies]
        )
        wrappers: dict[str, dict[str, Any] | None] = {}
        for segment, take, artifact in copies:
            copied = copied_recording_entry(
                take, artifact, owner, segments.get(take.generation_segment_id), wrappers
            )
            if copied is not None:
                inspect_copied(copied[1], {segment.id})
    return protected


def _book_tail_settings(
    audiobook: bool,
    segment: GenerationSegment,
    metadata: dict[str, Any],
    audio_settings: dict[str, Any],
    remove_breaths: bool,
) -> tuple[tuple[AudioSilenceInsertion, ...], bool]:
    from pandrator.logic.media.audio_assembly import AudioSilenceInsertion

    from ..cast.assembly_silences import render_part_silences

    if not audiobook:
        return (), False
    pauses = render_part_silences(metadata, audio_settings)
    inspect_tail = remove_breaths and _allows_breath_removal(
        segment.text,
        segment.optimized_text,
        metadata.get("source_text"),
        metadata.get("synthesized_text"),
    )
    render_parts = metadata.get("render_parts")
    if inspect_tail and isinstance(render_parts, list) and len(render_parts) > 1:
        # Only assembly-v1 supplies validated frame coordinates. Preserve
        # the last boundary even when its requested pause is zero.
        last = render_parts[-1]
        if not isinstance(last, dict) or last.get("silence_policy") != "assembly-v1":
            inspect_tail = False
        elif not pauses or pauses[-1].offset_frames != last["start_frame"]:
            pauses += (AudioSilenceInsertion(last["start_frame"], last["sample_rate_hz"], 0),)
    return pauses, inspect_tail


def _breath_summary(assembly_result: AudioAssemblyResult, eligible_count: int) -> dict[str, Any]:
    ranges = [pair for pair in assembly_result.breath_ranges if pair is not None]
    affected_frames = sum(end - start for start, end in ranges)
    return {
        "eligible_count": eligible_count,
        "removed_count": len(ranges),
        "duration_ms": round(affected_frames * 1000 / assembly_result.sample_rate_hz),
        "sample_rate_hz": assembly_result.sample_rate_hz,
        "ranges": [{"start_frame": start, "end_frame": end} for start, end in ranges[:10]],
    }


def _breath_diagnostics(
    enabled: bool,
    result: AudioAssemblyResult,
    parts: list[AudioAssemblyPart],
    manifest: list[dict[str, Any]],
) -> dict[str, Any]:
    if not enabled:
        return {}
    for row, bounds in zip(manifest, result.breath_ranges, strict=True):
        if bounds is not None:
            row["trailing_breath_removal"] = {"start_frame": bounds[0], "end_frame": bounds[1]}
    return {
        "trailing_breath_removal": _breath_summary(
            result, sum(part.remove_breath for part in parts)
        )
    }


def _place_takes_in_speech_frames(
    manifest: list[dict[str, Any]],
    alignment_blocks: list[AudioAlignmentBlock],
    speech_frames: list[tuple[int, int]],
    manifest_indices_by_block: dict[str, list[int]],
    sample_rate_hz: int,
    sentence_gap_ms: int,
) -> None:
    """Write the aligned speech's frame bounds into the takes list.

    Sounds before or after a passage use these frames instead of the subtitle
    times, so an assembly with a start delay or an overrunning passage keeps
    its sounds beside the words that were actually spoken. Merged takes are
    scaled to fill the spoken span: trimming and tempo adjustment change their
    lengths, while their original durations only give their relative shares.
    """

    gap_frames = round(sentence_gap_ms * sample_rate_hz / 1000)
    ordered = sorted(
        alignment_blocks,
        key=lambda item: (item.start_ms, item.end_ms, item.number),
    )
    for block, (block_start, block_end) in zip(ordered, speech_frames, strict=False):
        indices = manifest_indices_by_block.get(block.number) or []
        if not indices:
            continue
        weights = [max(0.0, float(manifest[index].get("duration_ms") or 0)) for index in indices]
        total_weight = sum(weights)
        if total_weight <= 0:
            weights = [1.0] * len(indices)
            total_weight = float(len(indices))
        available = max(0, block_end - block_start - gap_frames * (len(indices) - 1))
        shares = [round(available * weight / total_weight) for weight in weights]
        shares[-1] += available - sum(shares)
        cursor = block_start
        for position, (index, share) in enumerate(zip(indices, shares, strict=True)):
            if position:
                cursor += gap_frames
            end = block_end if position == len(indices) - 1 else cursor + share
            manifest[index]["sample_rate_hz"] = sample_rate_hz
            manifest[index]["start_frame"] = cursor
            manifest[index]["end_frame"] = max(cursor, end)
            cursor = max(cursor, end)


def _require_refresh_translation_pin(session: Session, assembly: OutputAssembly) -> None:
    settings = assembly.settings_json if isinstance(assembly.settings_json, dict) else {}
    pin = settings.get("refresh_translation_pin")
    if not isinstance(pin, dict):
        return
    branch_id = pin.get("branch_id")
    translation_id = pin.get("translation_artifact_id")
    if branch_id and translation_id:
        require_selected_translation(session, str(branch_id), str(translation_id))


def _captured_translation_lineage(
    settings: dict[str, Any],
) -> tuple[str, int | None] | None:
    source_lineage = settings.get("source_translation_lineage")
    if not isinstance(source_lineage, dict) or not source_lineage.get("artifact_id"):
        return None
    revision = source_lineage.get("revision")
    return (
        str(source_lineage["artifact_id"]),
        revision if isinstance(revision, int) and not isinstance(revision, bool) else None,
    )


SelectedRow = tuple[GenerationSegment, AudioTake | None, Artifact | None]


def _rows_of_run(
    session: Session, run: GenerationRun, plan_revision_id: str, captured: AssemblyExecutionProof
) -> list[SelectedRow]:
    """Each segment with the take this run chose for it."""
    selected_take_ids = resolve_generation_run_take_ids(session, run)
    segments = list(
        session.scalars(
            select(GenerationSegment)
            .where(
                GenerationSegment.plan_revision_id == plan_revision_id,
                GenerationSegment.removed.is_(False),
            )
            .order_by(GenerationSegment.ordinal)
        ).all()
    )
    selected_takes = (
        {
            take.id: take
            for take in session.scalars(
                select(AudioTake).where(AudioTake.id.in_(list(selected_take_ids.values())))
            ).all()
        }
        if selected_take_ids
        else {}
    )
    artifact_ids = {take.artifact_id for take in selected_takes.values() if take.artifact_id}
    selected_artifacts = (
        {
            artifact.id: artifact
            for artifact in session.scalars(
                select(Artifact).where(
                    Artifact.id.in_(artifact_ids),
                    Artifact.session_id == captured.session_id,
                    Artifact.project_id == captured.project_id,
                    Artifact.workspace_id == captured.workspace_id,
                )
            ).all()
        }
        if artifact_ids
        else {}
    )
    rows: list[SelectedRow] = []
    for segment in segments:
        take_id = selected_take_ids.get(segment.id)
        take = selected_takes.get(take_id) if take_id else None
        artifact = (
            selected_artifacts.get(take.artifact_id)
            if take is not None and take.artifact_id
            else None
        )
        rows.append((segment, take, artifact))
    return rows


def _rows_of_plan(
    session: Session, plan_revision_id: str, captured: AssemblyExecutionProof
) -> list[SelectedRow]:
    """Each segment with its newest active take."""
    ranked_takes = (
        select(
            AudioTake.id.label("take_id"),
            AudioTake.generation_segment_id.label("segment_id"),
            func.row_number()
            .over(
                partition_by=AudioTake.generation_segment_id,
                order_by=(
                    AudioTake.created_at.desc(),
                    AudioTake.id.desc(),
                ),
            )
            .label("take_rank"),
        )
        .join(
            GenerationSegment,
            AudioTake.generation_segment_id == GenerationSegment.id,
        )
        .where(
            AudioTake.is_active.is_(True),
            AudioTake.status == "completed",
            GenerationSegment.plan_revision_id == plan_revision_id,
            GenerationSegment.removed.is_(False),
        )
        .subquery()
    )
    statement = (
        select(GenerationSegment, AudioTake, Artifact)
        .outerjoin(
            ranked_takes,
            and_(
                ranked_takes.c.segment_id == GenerationSegment.id,
                ranked_takes.c.take_rank == 1,
            ),
        )
        .outerjoin(
            AudioTake,
            AudioTake.id == ranked_takes.c.take_id,
        )
        .outerjoin(
            Artifact,
            and_(
                Artifact.id == AudioTake.artifact_id,
                Artifact.session_id == captured.session_id,
                Artifact.project_id == captured.project_id,
                Artifact.workspace_id == captured.workspace_id,
            ),
        )
        .where(
            GenerationSegment.plan_revision_id == plan_revision_id,
            GenerationSegment.removed.is_(False),
        )
        .order_by(GenerationSegment.ordinal)
    )
    return [(segment, take, artifact) for segment, take, artifact in session.execute(statement)]


def _selected_segments(
    session: Session,
    run: GenerationRun | None,
    plan_revision_id: str,
    captured: AssemblyExecutionProof,
) -> list[tuple[GenerationSegment, AudioTake, Artifact]]:
    """What is spoken, in order; a segment without usable audio is an error."""
    selected_rows = (
        _rows_of_run(session, run, plan_revision_id, captured)
        if run is not None
        else _rows_of_plan(session, plan_revision_id, captured)
    )
    selected: list[tuple[GenerationSegment, AudioTake, Artifact]] = []
    for segment, take, artifact in selected_rows:
        allowed_statuses = {"completed", "stale"} if run is not None else {"completed"}
        if take is None or take.status not in allowed_statuses or not take.artifact_id:
            if run is None:
                raise ValueError(
                    f"Segment {segment.ordinal + 1} has no current completed audio take."
                )
            raise ValueError(
                f"Segment {segment.ordinal + 1} has no available audio take in Run {run.sequence_number}."
            )
        if artifact is None or artifact.state != "current":
            raise ValueError(
                f"Segment {segment.ordinal + 1} references an unavailable audio artifact."
            )
        selected.append((segment, take, artifact))
    return selected


def _validate_loaded_takes(
    *,
    context,
    selected,
    captured,
    session_id: str,
    cancel_event,
    progress,
    prove_once,
) -> tuple[list[tuple[GenerationSegment, AudioTake, Artifact, Path, int]], list[str], int, int]:
    """Read every take's header once and return the highest PCM format."""
    from pandrator.logic.media.audio_assembly import preferred_pcm_format
    from pandrator.logic.media.media_process import MediaProcessCancelled, probe_audio_stream

    loaded: list[tuple[GenerationSegment, AudioTake, Artifact, Path, int]] = []
    parent_ids: list[str] = []
    sample_rate_hz = 0
    channels = 0
    for index, (segment, take, artifact) in enumerate(selected):
        if (
            artifact.session_id != session_id
            or artifact.project_id != captured.project_id
            or artifact.workspace_id != captured.workspace_id
        ):
            raise ValueError("The selected audio input is not owned by this project.")
        if cancel_event.is_set():
            raise MediaProcessCancelled("Audio assembly was canceled.")
        progress(
            0.2 * (index / len(selected)),
            f"Validating audio segment {index + 1} of {len(selected)}",
        )
        path = context.paths.managed_path(artifact.relative_path)
        if not path.is_file():
            raise ValueError(f"Audio take file is missing for segment {segment.ordinal + 1}.")
        part_rate, part_channels = preferred_pcm_format(
            path, cancel_event=cancel_event, before_io=prove_once
        )
        sample_rate_hz = max(sample_rate_hz, part_rate)
        channels = max(channels, part_channels)
        duration_ms = int(
            take.duration_ms or (artifact.metadata_json or {}).get("duration_ms") or 0
        )
        if duration_ms <= 0:
            prove_once()
            duration_ms = probe_audio_stream(path, cancel_event=cancel_event).duration_ms
        loaded.append((segment, take, artifact, path, duration_ms))
        parent_ids.append(artifact.id)
    progress(0.2, f"Validated {len(loaded)} audio segments")
    return loaded, parent_ids, sample_rate_hz, channels


def assemble_generation_output(
    context: OutputWorkflowContext,
    payload: dict[str, Any],
    progress: Callable[[float, str | None], None],
    cancel_event: threading.Event,
) -> dict[str, Any]:
    """Assemble the current selected takes in plan order into an immutable artifact."""
    import tempfile

    from pandrator.logic.dubbing.audio_sync import (
        align_audio_blocks,
        min_block_gap_ms_from_settings,
        sentence_gap_ms_from_settings,
        slowdown_enabled_from_settings,
        trim_silence_enabled_from_settings,
    )
    from pandrator.logic.dubbing.models import AudioAlignmentBlock
    from pandrator.logic.media.audio_assembly import (
        AudioAssemblyPart,
        assemble_audio_plan,
        build_audio_assembly_plan,
        cap_pcm_format,
        check_wav_output_limit,
    )
    from pandrator.logic.media.media_process import MediaProcessCancelled, probe_audio_stream

    with context.database.snapshot_session() as session:
        captured = require_assembly_execution(session, payload)

    cover_input: AssemblyCoverInput | None = None
    phase_proven_at: float | None = None

    def prove(session: Session | None = None) -> None:
        """Prove current authorization and start a new IO phase."""
        nonlocal phase_proven_at
        if session is None:
            with context.database.snapshot_session() as current:
                prove(current)
            return
        require_assembly_execution(session, payload, expected=captured)
        if cover_input is not None:
            require_assembly_cover(session, cover_input.artifact_id, expected=cover_input)
        phase_proven_at = time.monotonic()

    def _prove_once() -> None:
        """Reuse a recent proof for repeated IO, as a cost reduction only.

        IO between explicit proofs may continue against the frozen inputs, and
        writes stay inside private staging. The reuse window only decides
        whether the next _prove_once() call re-proves; it does not interrupt
        reads. Durable boundaries and publication call prove() directly, so a
        revocation is observed before any observable effect and the SQL cost
        does not scale with segment count.
        """
        proven_at = phase_proven_at
        if proven_at is not None and time.monotonic() - proven_at < _ASSEMBLY_PROOF_REUSE_SECONDS:
            return
        prove()

    assembly_id = str(payload.get("output_assembly_id") or "")
    destination: Path | None = None
    requested_destination: Path | None = None
    staging: tempfile.TemporaryDirectory[str] | None = None
    published_path: Path | None = None
    published_identity: tuple[int, int] | None = None
    published_hash: str | None = None
    output_registered = False

    def record_failure(status: str, error: str | None = None) -> None:
        # Terminal bookkeeping belongs to the already-proven attempt. It must
        # remain possible after revocation, without following a retargeted row.
        from ..db.models import SessionRecord
        from ..projects.models import Project

        with context.database.immediate_session() as session:
            current = session.scalar(
                select(OutputAssembly.id)
                .join(SessionRecord, SessionRecord.id == OutputAssembly.session_id)
                .join(Project, Project.id == SessionRecord.project_id)
                .where(
                    OutputAssembly.id == captured.assembly_id,
                    OutputAssembly.session_id == captured.session_id,
                    OutputAssembly.job_id == captured.assembly_job_id,
                    OutputAssembly.generation_run_id == captured.generation_run_id,
                    OutputAssembly.settings_hash == captured.settings_hash,
                    OutputAssembly.status != "completed",
                    Project.id == captured.project_id,
                    Project.workspace_id == captured.workspace_id,
                )
            )
            if current is not None:
                session.execute(
                    update(OutputAssembly)
                    .where(
                        OutputAssembly.id == current,
                        OutputAssembly.status != "completed",
                    )
                    .values(status=status, error_message=error, updated_at=utcnow())
                )

    with context.database.session() as session:
        prove(session)
        assembly_row = session.execute(
            select(OutputAssembly, GenerationPlan)
            .select_from(OutputAssembly)
            .outerjoin(
                GenerationPlan,
                and_(
                    OutputAssembly.generation_run_id.is_(None),
                    GenerationPlan.session_id == OutputAssembly.session_id,
                ),
            )
            .where(OutputAssembly.id == assembly_id)
        ).one_or_none()
        if assembly_row is None:
            raise KeyError(assembly_id)
        assembly, current_plan = assembly_row
        session_id = assembly.session_id
        settings_container = dict(assembly.settings_json or {})
        plan_revision_id = str(settings_container.get("plan_revision_id") or "")
        if (
            cancel_event.is_set()
            or assembly.status in {"stale", "canceled", "cancel_requested"}
            or (
                assembly.generation_run_id is None
                and (
                    current_plan is None
                    or str(current_plan.active_revision_id or "") != plan_revision_id
                )
            )
        ):
            assembly.status = "canceled"
            assembly.error_message = None
            assembly.updated_at = utcnow()
            return {}
        assembly.status = "running"
        if settings_container.pop(SELECTION_CHANGED, None):
            assembly.settings_json = dict(settings_container)
        assembly.error_message = None
        assembly.updated_at = utcnow()
        resolved = settings_container.get("resolved")
        if not isinstance(resolved, dict):
            resolved = {}
        audio_settings = dict(resolved.get("audio") or {})
        output_settings = dict(resolved.get("output") or {})
        selected_run = (
            session.get(GenerationRun, assembly.generation_run_id)
            if assembly.generation_run_id
            else None
        )
        plan_revision = session.get(
            GenerationPlanRevision,
            plan_revision_id,
        )
        source_revision_id = plan_revision.source_revision_id if plan_revision is not None else None

    try:
        with context.database.session() as session:
            prove(session)
            source_timings = []
            if source_revision_id:
                source_timings = [
                    (item.id, item.ordinal, item.start_ms, item.end_ms)
                    for item in session.scalars(
                        select(Segment)
                        .where(Segment.revision_id == source_revision_id)
                        .order_by(Segment.ordinal)
                    ).all()
                ]
            frozen_selection = {
                key: settings_container.get(key)
                for key in (
                    "generation_run_id",
                    "plan_revision_id",
                    "audio_version_side",
                    "audio_version_take_ids",
                    "audio_version_selection_hash",
                )
            }
            is_recast = (
                selected_run is not None and audio_version_take_ids(selected_run) is not None
            )
            if is_recast or settings_container.get("audio_version_take_ids") is not None:
                selected = revalidate_audio_version_assembly(
                    session,
                    session_id,
                    session.get(GenerationRun, assembly.generation_run_id),
                    frozen_selection,
                )
            else:
                selected = _selected_segments(session, selected_run, plan_revision_id, captured)
            directed = (
                _directed_segments(session, session_id, selected_run, selected)
                if audio_settings.get("trailing_breath_removal_enabled") is True
                else set()
            )
        if not selected:
            raise ValueError("No active generation segments are available for assembly.")

        loaded, parent_ids, sample_rate_hz, channels = _validate_loaded_takes(
            context=context,
            selected=selected,
            captured=captured,
            session_id=session_id,
            cancel_event=cancel_event,
            progress=progress,
            prove_once=_prove_once,
        )
        manifest: list[dict[str, Any]] = []
        timeline_metadata: dict[str, Any] = {}
        breath_diagnostics: dict[str, Any] = {}
        chapter_markers: list[tuple[float, str]] = []

        source_timing_by_ref: dict[str, tuple[int, int, int]] = {}
        for source_id, ordinal, start_ms, end_ms in source_timings:
            if start_ms is None or end_ms is None:
                continue
            timing = (int(start_ms), int(end_ms), int(ordinal) + 1)
            source_timing_by_ref[str(source_id)] = timing
            source_timing_by_ref[str(int(ordinal) + 1)] = timing
        subtitle_timed = bool(source_timing_by_ref) and any(
            segment.node_kind == "subtitle_cue" for segment, *_rest in loaded
        )
        alignment_diagnostics: dict[str, Any] = {
            "mode": "sequential",
            "block_count": len(loaded),
            "speed_adjusted_block_count": 0,
            "silence_trimmed_ms": 0,
            "silence_trimmed_block_count": 0,
        }

        prove()
        session_record = context._session_record(session_id)
        output_format = str(output_settings.get("format") or "wav").lower()
        if session_record.workflow_kind != "audiobook" and output_format == "m4b":
            output_format = "wav"
        bitrate = str(output_settings.get("bitrate") or "192k")
        assemblies_dir = context._session_dir(session_id) / "assemblies"
        _prove_once()
        assemblies_dir.mkdir(parents=True, exist_ok=True)
        requested_destination = assemblies_dir / f"assembly-{assembly_id}.{output_format}"
        staging = tempfile.TemporaryDirectory(
            prefix=f".assembly-{assembly_id}-", dir=assemblies_dir
        )
        destination = Path(staging.name) / requested_destination.name
        fade_in_ms, fade_out_ms = _assembly_fades(audio_settings)
        sample_rate_hz, channels = cap_pcm_format(sample_rate_hz, channels)
        # Budget before creating normalized/aligned copies. Caption-timed work
        # can retain both segment WAVs and its complete aligned timeline.
        spoken_ms = sum(item[4] for item in loaded)
        sequential_ms = spoken_ms + sum(assembly_pause(item[0], resolved) for item in loaded[:-1])
        timeline_ms = (
            max((end for _start, end, _ordinal in source_timing_by_ref.values()), default=0)
            if subtitle_timed
            else 0
        )
        # Room on the disk is reserved for the most the work could take.
        duration_bound_ms = sequential_ms + timeline_ms
        # A file timed by subtitles speaks inside their timeline, not after it.
        check_wav_output_limit(
            output_format,
            max(spoken_ms, timeline_ms) if subtitle_timed else sequential_ms,
            sample_rate_hz,
            channels,
        )
        assembly_bytes = estimated_assembly_bytes(duration_bound_ms, sample_rate_hz, channels)
        reserve_output_space(context, assemblies_dir, assembly_bytes, label="assembly")

        if subtitle_timed:
            from pandrator.logic.dubbing.timing_drift import (
                PlacedSpeechBlock,
                block_lag_metrics,
                late_cue_metrics,
            )

            alignment_blocks: list[AudioAlignmentBlock] = []
            # Each final alignment block keeps its display cue windows here (and
            # only here) so placement can be compared with the subtitles after
            # alignment. A window is keyed by its source cue identity, so a cue
            # that two merged segments both reference is counted once instead of
            # twice. The windows are never stored in metadata.
            cues_by_block: dict[str, dict[int, tuple[int, int]]] = {}
            manifest_indices_by_block: dict[str, list[int]] = {}
            previous_alignment_group: str | None = None
            with tempfile.TemporaryDirectory(
                prefix=f".assembly-{assembly_id}-",
                dir=assemblies_dir,
            ) as temporary:
                temporary_path = Path(temporary)
                for index, (
                    segment,
                    take,
                    artifact,
                    source_path,
                    duration_ms,
                ) in enumerate(loaded):
                    timings = sorted(
                        {
                            source_timing_by_ref[str(reference)]
                            for reference in segment.source_segment_ids_json
                            if str(reference) in source_timing_by_ref
                        },
                        key=lambda value: (value[0], value[1], value[2]),
                    )
                    if not timings:
                        raise ValueError(
                            f"Subtitle generation segment {segment.ordinal + 1} has no source timing references. Regenerate its speech-block plan."
                        )
                    cue_windows = {value[2]: (value[0], value[1]) for value in timings}
                    input_path = temporary_path / f"segment-{index + 1:06d}.wav"
                    segment_plan = build_audio_assembly_plan(
                        [
                            AudioAssemblyPart(
                                path=source_path,
                                expected_duration_ms=duration_ms,
                                fade_in_ms=fade_in_ms,
                                fade_out_ms=fade_out_ms,
                            )
                        ],
                        output_format="wav",
                        sample_rate_hz=sample_rate_hz,
                        channels=channels,
                    )
                    segment_result = assemble_audio_plan(
                        segment_plan,
                        input_path,
                        work_dir=temporary_path,
                        cancel_event=cancel_event,
                        before_io=_prove_once,
                    )
                    block = AudioAlignmentBlock(
                        number=str(index + 1).zfill(4),
                        text=segment.text,
                        start_ms=timings[0][0],
                        end_ms=timings[-1][1],
                        audio_files=[input_path],
                        subtitles=[value[2] for value in timings],
                    )
                    alignment_group = str(segment.alignment_group or "").strip() or None
                    same_explicit_group = bool(
                        alignment_blocks
                        and alignment_group
                        and alignment_group == previous_alignment_group
                    )
                    legacy_shared_boundary = bool(
                        alignment_blocks
                        and not alignment_group
                        and not previous_alignment_group
                        and alignment_blocks[-1].subtitles[-1:] == block.subtitles[:1]
                    )
                    if same_explicit_group or legacy_shared_boundary:
                        previous = alignment_blocks[-1]
                        alignment_blocks[-1] = AudioAlignmentBlock(
                            number=f"{previous.number}-{block.number}",
                            text=f"{previous.text} {block.text}".strip(),
                            start_ms=previous.start_ms,
                            end_ms=max(previous.end_ms, block.end_ms),
                            audio_files=[*previous.audio_files, *block.audio_files],
                            subtitles=sorted({*previous.subtitles, *block.subtitles}),
                        )
                        cues_by_block[alignment_blocks[-1].number] = {
                            **cues_by_block.pop(previous.number, {}),
                            **cue_windows,
                        }
                        manifest_indices_by_block[alignment_blocks[-1].number] = [
                            *manifest_indices_by_block.pop(previous.number, []),
                            len(manifest),
                        ]
                    else:
                        alignment_blocks.append(block)
                        cues_by_block[block.number] = dict(cue_windows)
                        manifest_indices_by_block[block.number] = [len(manifest)]
                    previous_alignment_group = alignment_group
                    manifest.append(
                        {
                            "segment_id": segment.id,
                            "segment_revision": segment.revision,
                            "node_kind": segment.node_kind,
                            "speaker": segment.speaker,
                            "alignment_group": alignment_group,
                            "take_id": take.id,
                            "take_revision": take.revision,
                            "artifact_id": artifact.id,
                            "kind": take.kind,
                            "duration_ms": segment_result.part_duration_ms[0],
                            "silence_after_ms": 0,
                            "target_start_ms": timings[0][0],
                            "target_end_ms": timings[-1][1],
                            "source_subtitles": [value[2] for value in timings],
                        }
                    )
                    progress(
                        0.2 + 0.25 * ((index + 1) / len(loaded)),
                        f"Prepared timing block {index + 1} of {len(loaded)}",
                    )
                raw_speed = float(audio_settings.get("synchronization_speed") or 1.0)
                speed_up_percent = round(raw_speed * 100 if raw_speed <= 10 else raw_speed)
                logger.info(
                    "Assembling %s with subtitle timing: blocks=%d max_speed=%.3fx max_delay=%dms sentence_gap=%dms min_block_gap=%dms slowdown=%s trim=%s",
                    assembly_id,
                    len(alignment_blocks),
                    max(1.0, speed_up_percent / 100.0),
                    max(
                        0,
                        int(audio_settings.get("synchronization_delay_ms") or 0),
                    ),
                    sentence_gap_ms_from_settings(audio_settings),
                    min_block_gap_ms_from_settings(audio_settings),
                    slowdown_enabled_from_settings(audio_settings),
                    trim_silence_enabled_from_settings(audio_settings),
                )
                progress(
                    0.48,
                    f"Synchronizing {len(alignment_blocks)} speech blocks",
                )
                prove()
                synchronization_sentence_gap_ms = sentence_gap_ms_from_settings(audio_settings)
                block_speech_frames: list[tuple[int, int]] = []
                aligned_path = Path(
                    align_audio_blocks(
                        alignment_blocks,
                        temporary_path,
                        delay_start_ms=max(
                            0,
                            int(audio_settings.get("synchronization_delay_ms") or 0),
                        ),
                        speed_up_percent=max(100, speed_up_percent),
                        allow_slowdown=slowdown_enabled_from_settings(audio_settings),
                        sentence_gap_ms=synchronization_sentence_gap_ms,
                        min_block_gap_ms=min_block_gap_ms_from_settings(audio_settings),
                        trim_silence=trim_silence_enabled_from_settings(audio_settings),
                        output_path=temporary_path / "aligned.wav",
                        diagnostics=alignment_diagnostics,
                        cancel_event=cancel_event,
                        progress=lambda done, total: progress(
                            0.48 + 0.12 * done / max(1, total),
                            f"Synchronizing {done} of {total} speech blocks",
                        ),
                        speech_frames=block_speech_frames,
                    )
                )
                prove()
                _place_takes_in_speech_frames(
                    manifest,
                    alignment_blocks,
                    block_speech_frames,
                    manifest_indices_by_block,
                    sample_rate_hz,
                    synchronization_sentence_gap_ms,
                )
                # Placement is known now, so the cue windows can say how many
                # subtitles appear after their words were spoken, and the block
                # details can be summarised for the export plan. Both stay out
                # of the CLI path: only this assembly worker records them.
                for detail in alignment_diagnostics.get("blocks") or []:
                    speech_start = int(detail.get("speech_start_ms") or 0)
                    speech_end = int(detail.get("speech_end_ms") or 0)
                    cues = list(cues_by_block.get(str(detail.get("block")), {}).values())
                    cue_metrics = late_cue_metrics(
                        [PlacedSpeechBlock(speech_start, speech_end, cues)]
                    )
                    detail["late_cue_count"] = cue_metrics["late_cues"]
                    detail["worst_cue_lag_ms"] = cue_metrics["worst_lag_ms"]
                    detail["cue_count"] = cue_metrics["cues"]
                alignment_diagnostics["timing_drift"] = block_lag_metrics(
                    alignment_diagnostics.get("blocks") or []
                )
                aligned_duration_ms = probe_audio_stream(
                    aligned_path,
                    cancel_event=cancel_event,
                ).duration_ms
                output_plan = build_audio_assembly_plan(
                    [
                        AudioAssemblyPart(
                            path=aligned_path,
                            expected_duration_ms=aligned_duration_ms,
                        )
                    ],
                    output_format=output_format,
                    bitrate=bitrate,
                    sample_rate_hz=sample_rate_hz,
                    channels=channels,
                )
                reserve_output_space(
                    context,
                    assemblies_dir,
                    estimated_assembly_bytes(
                        output_plan.expected_duration_ms,
                        sample_rate_hz,
                        channels,
                        copies=3,
                    ),
                    label="assembly",
                )
                assembly_result = assemble_audio_plan(
                    output_plan,
                    destination,
                    work_dir=temporary_path,
                    cancel_event=cancel_event,
                    before_io=_prove_once,
                    progress=lambda fraction, detail: progress(
                        0.62 + 0.2 * fraction,
                        detail,
                    ),
                )
            progress(0.82, "Subtitle-timed audio synchronized")
            logger.info(
                "Assembly %s synchronization applied speed-up to %d/%d blocks (max effective %.3fx, final drift %dms)",
                assembly_id,
                int(alignment_diagnostics.get("speed_adjusted_block_count") or 0),
                int(alignment_diagnostics.get("block_count") or 0),
                float(alignment_diagnostics.get("max_effective_speed_factor") or 1.0),
                int(alignment_diagnostics.get("final_drift_ms") or 0),
            )
        else:
            from ..cast.assembly_silences import silence_manifest

            audiobook = session_record.workflow_kind == "audiobook"
            remove_breaths = (
                audiobook and audio_settings.get("trailing_breath_removal_enabled") is True
            )
            planned_parts: list[AudioAssemblyPart] = []
            planned_chapters: list[tuple[int, str]] = []
            for index, (
                segment,
                take,
                _artifact,
                source_path,
                duration_ms,
            ) in enumerate(loaded):
                silence_after_ms = (
                    assembly_pause(segment, resolved) if index < len(loaded) - 1 else 0
                )
                pauses, inspect_tail = _book_tail_settings(
                    audiobook,
                    segment,
                    _artifact.metadata_json or {},
                    audio_settings,
                    remove_breaths and sample_rate_hz >= 12000 and segment.id not in directed,
                )
                planned_parts.append(
                    AudioAssemblyPart(
                        path=source_path,
                        expected_duration_ms=duration_ms,
                        silence_after_ms=silence_after_ms,
                        fade_in_ms=fade_in_ms,
                        fade_out_ms=fade_out_ms,
                        label=f"{segment.id} (take {take.id})",
                        internal_silences=pauses,
                        remove_breath=inspect_tail,
                    )
                )
                if segment.node_kind == "chapter_marker":
                    planned_chapters.append((index, segment.text))
            output_plan = build_audio_assembly_plan(
                planned_parts,
                output_format=output_format,
                bitrate=bitrate,
                sample_rate_hz=sample_rate_hz,
                channels=channels,
                chapters=planned_chapters,
            )
            reserve_output_space(
                context,
                assemblies_dir,
                estimated_assembly_bytes(
                    output_plan.expected_duration_ms,
                    sample_rate_hz,
                    channels,
                    copies=3,
                ),
                label="assembly",
            )
            assembly_result = assemble_audio_plan(
                output_plan,
                destination,
                work_dir=assemblies_dir,
                cancel_event=cancel_event,
                before_io=_prove_once,
                progress=lambda fraction, detail: progress(
                    0.2 + 0.62 * fraction,
                    detail,
                ),
            )
            chapter_markers = [
                (start_ms / 1000, chapter.title)
                for chapter, start_ms in zip(
                    output_plan.chapters,
                    assembly_result.chapter_starts_ms,
                    strict=True,
                )
            ]
            timeline_metadata = {
                "audio_timeline": {
                    "version": 1,
                    "sample_rate_hz": assembly_result.sample_rate_hz,
                    "total_frames": assembly_result.total_frames,
                }
            }
            for index, (
                segment,
                take,
                artifact,
                _source_path,
                _duration_ms,
            ) in enumerate(loaded):
                manifest.append(
                    {
                        "segment_id": segment.id,
                        "segment_revision": segment.revision,
                        "node_kind": segment.node_kind,
                        "speaker": segment.speaker,
                        "take_id": take.id,
                        "take_revision": take.revision,
                        "artifact_id": artifact.id,
                        "kind": take.kind,
                        "duration_ms": assembly_result.part_duration_ms[index],
                        "start_frame": assembly_result.part_start_frames[index],
                        "end_frame": assembly_result.part_end_frames[index],
                        "silence_after_ms": planned_parts[index].silence_after_ms,
                        "silence_policy": "assembly-v1",
                        "internal_silences": silence_manifest(
                            planned_parts[index].internal_silences
                        ),
                    }
                )
            breath_diagnostics = _breath_diagnostics(
                remove_breaths, assembly_result, planned_parts, manifest
            )
            timeline_metadata.update(breath_diagnostics)

        progress(0.9, "Applying output metadata")
        metadata: dict[str, str] = {}
        cover_artifact_id = ""
        cover_path = None
        if session_record.workflow_kind == "audiobook":
            metadata = {
                # The name the run was queued under, which its record keeps.
                "title": str(
                    output_settings.get("title")
                    or output_settings.get("resolved_title")
                    or session_record.name
                ),
                "artist": str(output_settings.get("artist") or ""),
                "album": str(output_settings.get("album") or ""),
                "genre": str(output_settings.get("genre") or ""),
                "language": str(output_settings.get("language") or ""),
            }
            cover_artifact_id = str(output_settings.get("cover_artifact_id") or "").strip()
            if cover_artifact_id:
                with context.database.snapshot_session() as session:
                    prove(session)
                    cover_input = require_assembly_cover(session, cover_artifact_id)
                cover_artifact, candidate = context._resolve_input(cover_artifact_id)
                if (
                    cover_artifact.state != "current"
                    or not candidate.is_file()
                    or not is_picture(cover_artifact.mime_type, candidate.name)
                ):
                    raise ValueError("The selected cover artifact is not an available image.")
                cover_path = candidate
                parent_ids.append(cover_artifact.id)
            from pandrator.logic.audio_processor import (
                _add_chapters_to_m4b,
                _save_metadata_and_cover,
            )

            prove()
            reserve_output_space(
                context,
                assemblies_dir,
                2 * destination.stat().st_size + (cover_path.stat().st_size if cover_path else 0),
                label="audiobook metadata",
            )
            _save_metadata_and_cover(
                str(destination),
                output_format,
                metadata,
                str(cover_path) if cover_path else None,
                raise_on_error=True,
            )
            if output_format == "m4b" and chapter_markers:
                prove()
                _add_chapters_to_m4b(
                    str(destination),
                    chapter_markers,
                    total_duration_sec=assembly_result.duration_ms / 1000,
                    raise_on_error=True,
                )
                prove()
                _save_metadata_and_cover(
                    str(destination),
                    output_format,
                    metadata,
                    str(cover_path) if cover_path else None,
                    raise_on_error=True,
                )
        progress(0.96, "Registering assembled audio")
        output_settings_snapshot = build_output_settings_snapshot(
            {},
            {
                "audio": audio_settings,
                "output": output_settings,
            },
        )
        if cancel_event.is_set():
            raise MediaProcessCancelled("Output assembly was canceled.")
        artifact_settings = {
            "audio": audio_settings,
            "output": output_settings,
            # Frame coordinates describe the rendered output, not settings.
            # Keep the historical settings hash input unchanged.
            "takes": [
                {
                    key: value
                    for key, value in item.items()
                    if key not in {"start_frame", "end_frame", "trailing_breath_removal"}
                }
                for item in manifest
            ],
        }
        speech_languages = {segment.language or "" for segment, _take, _artifact in selected}
        artifact_metadata = {
            "output_assembly_id": assembly_id,
            # What an exported sound track is tagged with; empty for a mixed text.
            "speech_language": speech_languages.pop() if len(speech_languages) == 1 else "",
            **(
                {
                    key: frozen_selection[key]
                    for key in (
                        "audio_version_side",
                        "audio_version_take_ids",
                        "audio_version_selection_hash",
                    )
                }
                if is_recast
                else {}
            ),
            "duration_ms": assembly_result.duration_ms,
            "segment_count": len(selected),
            "format": output_format,
            "bitrate": bitrate,
            "assembly_backend": assembly_result.backend,
            "metadata": metadata,
            "cover_artifact_id": cover_artifact_id or None,
            "chapters": [
                {"start_ms": int(start * 1000), "title": title} for start, title in chapter_markers
            ],
            "takes": manifest,
            **timeline_metadata,
            "synchronization": alignment_diagnostics,
            "output_settings": output_settings_snapshot,
        }
        prove()
        prepared_artifact = context.artifacts.prepare_registration(
            destination,
            settings=artifact_settings,
        )

        def publication_state(session: Session, assembly: OutputAssembly):
            current_plan = (
                session.scalar(
                    select(GenerationPlan)
                    .where(GenerationPlan.session_id == session_id)
                    .execution_options(populate_existing=True)
                )
                if assembly.generation_run_id is None
                else None
            )
            invalidated = (
                cancel_event.is_set()
                or assembly.status in {"stale", "canceled", "cancel_requested"}
                or (
                    assembly.generation_run_id is None
                    and (
                        current_plan is None
                        or str(current_plan.active_revision_id or "") != plan_revision_id
                    )
                )
            )
            pin_error = None
            if is_recast:
                try:
                    current_selection = dict(assembly.settings_json or {})
                    for key, value in frozen_selection.items():
                        if current_selection.get(key) != value:
                            raise RevisionConflict(
                                "The queued recast assembly pin changed during rendering."
                            )
                    revalidate_audio_version_assembly(
                        session,
                        session_id,
                        session.get(GenerationRun, assembly.generation_run_id),
                        frozen_selection,
                    )
                except RevisionConflict as error:
                    pin_error = error
                    invalidated = True
            return invalidated, pin_error

        artifact = None
        outdated = False
        with context.database.immediate_session() as session:
            prove(session)
            assembly = session.get(OutputAssembly, assembly_id)
            if assembly is None:
                raise KeyError(assembly_id)
            _require_refresh_translation_pin(session, assembly)
            invalidated, pin_error = publication_state(session, assembly)
            if not invalidated:
                # Compare input headers in batches, without re-reading media in
                # the writer. A replaced/staled input cannot publish new output.
                expected_inputs = {
                    item.id: (
                        item.state,
                        item.content_hash,
                        item.relative_path,
                        item.session_id,
                        item.project_id,
                        item.workspace_id,
                    )
                    for _segment, _take, item in selected
                }
                input_ids = list(expected_inputs)
                actual_inputs = {}
                for offset in range(0, len(input_ids), 500):
                    for row in session.execute(
                        select(
                            Artifact.id,
                            Artifact.state,
                            Artifact.content_hash,
                            Artifact.relative_path,
                            Artifact.session_id,
                            Artifact.project_id,
                            Artifact.workspace_id,
                        ).where(Artifact.id.in_(input_ids[offset : offset + 500]))
                    ):
                        actual_inputs[row.id] = tuple(row[1:])
                if actual_inputs != expected_inputs:
                    raise RevisionConflict("A selected audio input changed during assembly.")
                assert requested_destination is not None
                published_path = context.artifacts.next_available_path(requested_destination)
                os.replace(destination, published_path)
                identity = published_path.lstat()
                published_identity = (identity.st_dev, identity.st_ino)
                published_hash = prepared_artifact.content_hash
                prepared_artifact = replace(
                    prepared_artifact,
                    relative_path=context.paths.relative_managed_path(published_path),
                )
                captured_translation = _captured_translation_lineage(settings_container)
                artifact = context.artifacts.register_in_session(
                    session,
                    published_path,
                    kind="audio",
                    role="assembled_audio",
                    session_id=session_id,
                    parent_ids=parent_ids,
                    settings=artifact_settings,
                    metadata={
                        **artifact_metadata,
                        **translation_lineage_metadata(
                            session,
                            parent_ids,
                            plan_revision_id=plan_revision_id,
                            captured_translation=captured_translation,
                        ),
                    },
                    _prepared=prepared_artifact,
                )
                invalidated, pin_error = publication_state(session, assembly)
                assembly.artifact_id = artifact.id
                if invalidated:
                    artifact.state = "stale"
                    ArtifactService._mark_descendants_stale(session, artifact.id)
            if invalidated:
                assembly.status = "failed" if pin_error else "canceled"
                assembly.error_message = str(pin_error) if pin_error else None
            else:
                # Another recording was chosen meanwhile: the finished file is kept,
                # and marked as it would be by a change made a moment later.
                outdated = bool((assembly.settings_json or {}).get(SELECTION_CHANGED))
                assembly.status = "stale" if outdated else "completed"
                if outdated and artifact is not None:
                    artifact.state = "stale"
                assembly.error_message = None
                assembly.settings_json = {
                    **dict(assembly.settings_json or {}),
                    "takes": manifest,
                    **timeline_metadata,
                    "duration_ms": assembly_result.duration_ms,
                    "assembly_backend": assembly_result.backend,
                    "synchronization": alignment_diagnostics,
                }
            assembly.updated_at = utcnow()
        output_registered = artifact is not None
        if pin_error:
            raise pin_error
        if invalidated:
            return {}
        assert artifact is not None
        progress(
            1.0,
            "Ready, but outdated: the recordings were changed meanwhile"
            if outdated
            else "Output assembly ready",
        )
        return {
            "output_assembly_id": assembly_id,
            **({"outdated": True} if outdated else {}),
            "artifact_id": artifact.id,
            "duration_ms": assembly_result.duration_ms,
            "segment_count": len(selected),
            "format": output_format,
            "assembly_backend": assembly_result.backend,
            **breath_diagnostics,
            "synchronization": {
                key: value for key, value in alignment_diagnostics.items() if key != "blocks"
            },
        }
    except StoragePressure as error:
        record_failure("queued", storage_wait_detail(error))
        raise
    except MediaProcessCancelled:
        record_failure("canceled")
        return {}
    except Exception as error:
        record_failure("failed", str(error))
        raise
    finally:
        if published_path is not None and not output_registered and published_identity is not None:
            # A commit with an uncertain outcome is a reason to preserve bytes.
            try:
                with context.database.snapshot_session() as session:
                    registered = session.scalar(
                        select(Artifact.id).where(
                            Artifact.relative_path
                            == context.paths.relative_managed_path(published_path),
                            Artifact.content_hash == published_hash,
                        )
                    )
                if registered is None:
                    current = published_path.lstat()
                    if (
                        stat.S_ISREG(current.st_mode)
                        and (current.st_dev, current.st_ino) == published_identity
                    ):
                        published_path.unlink()
            except FileNotFoundError:
                pass
            except Exception:
                logger.warning(
                    "Preserving uncertain assembly output %s", assembly_id, exc_info=True
                )
        if staging is not None:
            try:
                staging.cleanup()
            except OSError:
                logger.warning("Could not remove assembly staging %s", assembly_id, exc_info=True)
