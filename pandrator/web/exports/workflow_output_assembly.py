"""Generation output assembly worker workflow."""

from __future__ import annotations

import logging
import os
import stat
import tempfile
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from sqlalchemy import and_, func, select, update
from sqlalchemy.orm import Session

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
from .assembly_renderers import Rendered, RenderJob, render_by_subtitles, render_in_sequence

if TYPE_CHECKING:
    from ..db.database import Database

# Preserve the historical logger name for existing log filters and dashboards.
logger = logging.getLogger("pandrator.web.workflow.workflow_handlers")

# Repeated media IO may reuse a recent proof so SQL stays constant per assembly.
# Between explicit proofs, reads can continue against the frozen inputs and
# writes stay inside private staging, so a revoked membership or lease is seen
# at the next prove() boundary. Publication always proves again before bytes
# become visible.
_ASSEMBLY_PROOF_REUSE_SECONDS = 30.0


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


class _Authority:
    """Whether this worker may still make this file; asked again at each step."""

    def __init__(self, database: Database, payload: dict[str, Any]) -> None:
        self._database = database
        self._payload = payload
        self._proven_at: float | None = None
        self.cover: AssemblyCoverInput | None = None
        with database.snapshot_session() as session:
            self.captured = require_assembly_execution(session, payload)

    def prove(self, session: Session | None = None) -> None:
        """Prove current authorization and start a new IO phase."""
        if session is None:
            with self._database.snapshot_session() as current:
                self.prove(current)
            return
        require_assembly_execution(session, self._payload, expected=self.captured)
        if self.cover is not None:
            require_assembly_cover(session, self.cover.artifact_id, expected=self.cover)
        self._proven_at = time.monotonic()

    def prove_once(self) -> None:
        """Reuse a recent proof for repeated IO, as a cost reduction only.

        IO between explicit proofs may continue against the frozen inputs, and
        writes stay inside private staging. The reuse window only decides
        whether the next call re-proves; it does not interrupt reads. Durable
        boundaries and publication call prove() directly, so a revocation is
        observed before any observable effect and the SQL cost does not scale
        with segment count.
        """
        if (
            self._proven_at is None
            or time.monotonic() - self._proven_at >= _ASSEMBLY_PROOF_REUSE_SECONDS
        ):
            self.prove()


@dataclass(frozen=True, slots=True)
class _Order:
    """What the queued assembly asks for."""

    assembly_id: str
    session_id: str
    generation_run_id: str | None
    plan_revision_id: str
    source_revision_id: str | None
    selected_run: GenerationRun | None
    settings: dict[str, Any]
    resolved: dict[str, Any]
    audio_settings: dict[str, Any]
    output_settings: dict[str, Any]

    @property
    def is_recast(self) -> bool:
        return (
            self.selected_run is not None and audio_version_take_ids(self.selected_run) is not None
        )

    @property
    def frozen_selection(self) -> dict[str, Any]:
        return {
            key: self.settings.get(key)
            for key in (
                "generation_run_id",
                "plan_revision_id",
                "audio_version_side",
                "audio_version_take_ids",
                "audio_version_selection_hash",
            )
        }


class _PublishedFile:
    """The finished file beside the project's others; it goes again if it was not recorded."""

    def __init__(self, context: OutputWorkflowContext) -> None:
        self._context = context
        self._path: Path | None = None
        self._identity: tuple[int, int] | None = None
        self._content_hash: str | None = None
        self.recorded = False

    def place(self, source: Path, wanted: Path, content_hash: str | None) -> Path:
        path = self._context.artifacts.next_available_path(wanted)
        self._path = path
        os.replace(source, path)
        identity = path.lstat()
        self._identity = (identity.st_dev, identity.st_ino)
        self._content_hash = content_hash
        return path

    def settle(self, assembly_id: str) -> None:
        if self._path is None or self._identity is None or self.recorded:
            return
        # A commit with an uncertain outcome is a reason to preserve bytes.
        try:
            with self._context.database.snapshot_session() as session:
                registered = session.scalar(
                    select(Artifact.id).where(
                        Artifact.relative_path
                        == self._context.paths.relative_managed_path(self._path),
                        Artifact.content_hash == self._content_hash,
                    )
                )
            if registered is None:
                current = self._path.lstat()
                if (
                    stat.S_ISREG(current.st_mode)
                    and (current.st_dev, current.st_ino) == self._identity
                ):
                    self._path.unlink()
        except FileNotFoundError:
            pass
        except Exception:
            logger.warning("Preserving uncertain assembly output %s", assembly_id, exc_info=True)


def assemble_generation_output(
    context: OutputWorkflowContext,
    payload: dict[str, Any],
    progress: Callable[[float, str | None], None],
    cancel_event: threading.Event,
) -> dict[str, Any]:
    """Assemble the current selected takes in plan order into an immutable artifact."""

    from pandrator.logic.media.media_process import MediaProcessCancelled

    authority = _Authority(context.database, payload)
    order = _start(context, str(payload.get("output_assembly_id") or ""), authority, cancel_event)
    if order is None:
        return {}
    published = _PublishedFile(context)
    staging: list[tempfile.TemporaryDirectory[str]] = []
    try:
        return _make_and_publish(
            context, order, authority, published, staging, progress, cancel_event
        )
    except StoragePressure as error:
        _record_failure(context, authority.captured, "queued", storage_wait_detail(error))
        raise
    except MediaProcessCancelled:
        _record_failure(context, authority.captured, "canceled")
        return {}
    except Exception as error:
        _record_failure(context, authority.captured, "failed", str(error))
        raise
    finally:
        published.settle(order.assembly_id)
        for folder in staging:
            try:
                folder.cleanup()
            except OSError:
                logger.warning(
                    "Could not remove assembly staging %s", order.assembly_id, exc_info=True
                )


def _record_failure(
    context: OutputWorkflowContext,
    captured: AssemblyExecutionProof,
    status: str,
    error: str | None = None,
) -> None:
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
                .where(OutputAssembly.id == current, OutputAssembly.status != "completed")
                .values(status=status, error_message=error, updated_at=utcnow())
            )


def _is_superseded(
    assembly: OutputAssembly,
    plan: GenerationPlan | None,
    plan_revision_id: str,
    cancel_event: threading.Event,
) -> bool:
    """Whether nobody wants this file any more: stopped, or its plan was replaced."""

    return (
        cancel_event.is_set()
        or assembly.status in {"stale", "canceled", "cancel_requested"}
        or (
            assembly.generation_run_id is None
            and (plan is None or str(plan.active_revision_id or "") != plan_revision_id)
        )
    )


def _start(
    context: OutputWorkflowContext,
    assembly_id: str,
    authority: _Authority,
    cancel_event: threading.Event,
) -> _Order | None:
    """Mark the assembly as running and read what it asks for; None if it is not wanted."""

    with context.database.session() as session:
        authority.prove(session)
        row = session.execute(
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
        if row is None:
            raise KeyError(assembly_id)
        assembly, plan = row
        settings = dict(assembly.settings_json or {})
        plan_revision_id = str(settings.get("plan_revision_id") or "")
        assembly.error_message = None
        assembly.updated_at = utcnow()
        if _is_superseded(assembly, plan, plan_revision_id, cancel_event):
            assembly.status = "canceled"
            return None
        assembly.status = "running"
        if settings.pop(SELECTION_CHANGED, None):
            assembly.settings_json = dict(settings)
        resolved = settings.get("resolved")
        if not isinstance(resolved, dict):
            resolved = {}
        run_id = assembly.generation_run_id
        plan_revision = session.get(GenerationPlanRevision, plan_revision_id)
        return _Order(
            assembly_id=assembly_id,
            session_id=assembly.session_id,
            generation_run_id=run_id,
            plan_revision_id=plan_revision_id,
            source_revision_id=(
                plan_revision.source_revision_id if plan_revision is not None else None
            ),
            selected_run=session.get(GenerationRun, run_id) if run_id else None,
            settings=settings,
            resolved=resolved,
            audio_settings=dict(resolved.get("audio") or {}),
            output_settings=dict(resolved.get("output") or {}),
        )


def _read_selection(
    context: OutputWorkflowContext, order: _Order, authority: _Authority
) -> tuple[
    list[tuple[GenerationSegment, AudioTake, Artifact]],
    set[str],
    dict[str, tuple[int, int, int]],
]:
    """The recordings to join, those with authored vocal events, and the times of the cues."""

    with context.database.session() as session:
        authority.prove(session)
        cue_times: dict[str, tuple[int, int, int]] = {}
        if order.source_revision_id:
            for cue in session.scalars(
                select(Segment)
                .where(Segment.revision_id == order.source_revision_id)
                .order_by(Segment.ordinal)
            ):
                if cue.start_ms is None or cue.end_ms is None:
                    continue
                number = int(cue.ordinal) + 1
                timing = (int(cue.start_ms), int(cue.end_ms), number)
                cue_times[str(cue.id)] = timing
                cue_times[str(number)] = timing
        if order.is_recast or order.settings.get("audio_version_take_ids") is not None:
            selected = revalidate_audio_version_assembly(
                session,
                order.session_id,
                session.get(GenerationRun, order.generation_run_id),
                order.frozen_selection,
            )
        else:
            selected = _selected_segments(
                session, order.selected_run, order.plan_revision_id, authority.captured
            )
        directed = (
            _directed_segments(session, order.session_id, order.selected_run, selected)
            if order.audio_settings.get("trailing_breath_removal_enabled") is True
            else set()
        )
    if not selected:
        raise ValueError("No active generation segments are available for assembly.")
    return selected, directed, cue_times


def _make_and_publish(
    context: OutputWorkflowContext,
    order: _Order,
    authority: _Authority,
    published: _PublishedFile,
    staging: list[tempfile.TemporaryDirectory[str]],
    progress: Callable[[float, str | None], None],
    cancel_event: threading.Event,
) -> dict[str, Any]:
    from pandrator.logic.media.audio_assembly import cap_pcm_format, check_wav_output_limit
    from pandrator.logic.media.media_process import MediaProcessCancelled

    selected, directed, cue_times = _read_selection(context, order, authority)
    loaded, parent_ids, sample_rate_hz, channels = _validate_loaded_takes(
        context=context,
        selected=selected,
        captured=authority.captured,
        session_id=order.session_id,
        cancel_event=cancel_event,
        progress=progress,
        prove_once=authority.prove_once,
    )
    subtitle_timed = bool(cue_times) and any(
        segment.node_kind == "subtitle_cue" for segment, *_rest in loaded
    )
    authority.prove()
    session_record = context._session_record(order.session_id)
    is_audiobook = session_record.workflow_kind == "audiobook"
    output_format = str(order.output_settings.get("format") or "wav").lower()
    if not is_audiobook and output_format == "m4b":
        output_format = "wav"
    bitrate = str(order.output_settings.get("bitrate") or "192k")
    folder = context._session_dir(order.session_id) / "assemblies"
    authority.prove_once()
    folder.mkdir(parents=True, exist_ok=True)
    wanted = folder / f"assembly-{order.assembly_id}.{output_format}"
    staging.append(
        tempfile.TemporaryDirectory(prefix=f".assembly-{order.assembly_id}-", dir=folder)
    )
    destination = Path(staging[-1].name) / wanted.name
    sample_rate_hz, channels = cap_pcm_format(sample_rate_hz, channels)

    def reserve(size: int, label: str) -> None:
        reserve_output_space(context, folder, size, label=label)

    # Budget before creating normalized/aligned copies. Caption-timed work
    # can retain both segment WAVs and its complete aligned timeline.
    spoken_ms = sum(item[4] for item in loaded)
    sequential_ms = spoken_ms + sum(assembly_pause(item[0], order.resolved) for item in loaded[:-1])
    timeline_ms = (
        max((end for _start, end, _number in cue_times.values()), default=0)
        if subtitle_timed
        else 0
    )
    # A file timed by subtitles speaks inside their timeline, not after it.
    check_wav_output_limit(
        output_format,
        max(spoken_ms, timeline_ms) if subtitle_timed else sequential_ms,
        sample_rate_hz,
        channels,
    )
    # Room on the disk is reserved for the most the work could take.
    reserve(
        estimated_assembly_bytes(sequential_ms + timeline_ms, sample_rate_hz, channels), "assembly"
    )
    job = RenderJob(
        assembly_id=order.assembly_id,
        loaded=loaded,
        resolved=order.resolved,
        audio_settings=order.audio_settings,
        is_audiobook=is_audiobook,
        directed=directed,
        output_format=output_format,
        bitrate=bitrate,
        sample_rate_hz=sample_rate_hz,
        channels=channels,
        folder=folder,
        destination=destination,
        prove=authority.prove,
        prove_once=authority.prove_once,
        reserve=reserve,
        progress=progress,
        cancel_event=cancel_event,
    )
    rendered = render_by_subtitles(job, cue_times) if subtitle_timed else render_in_sequence(job)

    progress(0.9, "Applying output metadata")
    tags: dict[str, str] = {}
    cover_artifact_id = ""
    if is_audiobook:
        settings = order.output_settings
        tags = {
            # The name the run was queued under, which its record keeps.
            "title": str(
                settings.get("title") or settings.get("resolved_title") or session_record.name
            ),
            **{
                key: str(settings.get(key) or "")
                for key in ("artist", "album", "genre", "language")
            },
        }
        cover_artifact_id = str(settings.get("cover_artifact_id") or "").strip()
        cover_path = None
        if cover_artifact_id:
            cover_path = _cover(context, authority, cover_artifact_id)
            parent_ids.append(cover_artifact_id)
        _tag_audiobook(job, rendered, tags, cover_path)
    progress(0.96, "Registering assembled audio")
    if cancel_event.is_set():
        raise MediaProcessCancelled("Output assembly was canceled.")
    artifact_settings = {
        "audio": order.audio_settings,
        "output": order.output_settings,
        # Frame coordinates describe the rendered output, not settings.
        # Keep the historical settings hash input unchanged.
        "takes": [
            {
                key: value
                for key, value in item.items()
                if key not in {"start_frame", "end_frame", "trailing_breath_removal"}
            }
            for item in rendered.manifest
        ],
    }
    speech_languages = {segment.language or "" for segment, _take, _artifact in selected}
    recast_pins = ("audio_version_side", "audio_version_take_ids", "audio_version_selection_hash")
    artifact_metadata = {
        "output_assembly_id": order.assembly_id,
        # What an exported sound track is tagged with; empty for a mixed text.
        "speech_language": speech_languages.pop() if len(speech_languages) == 1 else "",
        **({key: order.frozen_selection[key] for key in recast_pins} if order.is_recast else {}),
        "duration_ms": rendered.result.duration_ms,
        "segment_count": len(selected),
        "format": output_format,
        "bitrate": bitrate,
        "assembly_backend": rendered.result.backend,
        "metadata": tags,
        "cover_artifact_id": cover_artifact_id or None,
        "chapters": [
            {"start_ms": int(start * 1000), "title": title} for start, title in rendered.chapters
        ],
        "takes": rendered.manifest,
        **rendered.timeline,
        "synchronization": rendered.synchronization,
        "output_settings": build_output_settings_snapshot(
            {}, {"audio": order.audio_settings, "output": order.output_settings}
        ),
    }
    authority.prove()
    artifact_id, outdated = _publish(
        context,
        order,
        authority,
        published,
        rendered,
        [artifact for _segment, _take, artifact in selected],
        source=destination,
        wanted=wanted,
        parent_ids=parent_ids,
        settings=artifact_settings,
        metadata=artifact_metadata,
        cancel_event=cancel_event,
    )
    if artifact_id is None:
        return {}
    progress(
        1.0,
        "Ready, but outdated: the recordings were changed meanwhile"
        if outdated
        else "Output assembly ready",
    )
    return {
        "output_assembly_id": order.assembly_id,
        **({"outdated": True} if outdated else {}),
        "artifact_id": artifact_id,
        "duration_ms": rendered.result.duration_ms,
        "segment_count": len(selected),
        "format": output_format,
        "assembly_backend": rendered.result.backend,
        **rendered.breaths,
        "synchronization": {
            key: value for key, value in rendered.synchronization.items() if key != "blocks"
        },
    }


def _cover(context: OutputWorkflowContext, authority: _Authority, artifact_id: str) -> Path:
    """The picture of the audiobook, which must stay what it is until the file is out."""

    with context.database.snapshot_session() as session:
        authority.prove(session)
        authority.cover = require_assembly_cover(session, artifact_id)
    artifact, path = context._resolve_input(artifact_id)
    if (
        artifact.state != "current"
        or not path.is_file()
        or not is_picture(artifact.mime_type, path.name)
    ):
        raise ValueError("The selected cover artifact is not an available image.")
    return path


def _tag_audiobook(
    job: RenderJob, rendered: Rendered, tags: dict[str, str], cover_path: Path | None
) -> None:
    """Write title, picture and chapters into the file."""

    from pandrator.logic.audio_processor import _add_chapters_to_m4b, _save_metadata_and_cover

    def save_tags() -> None:
        _save_metadata_and_cover(
            str(job.destination),
            job.output_format,
            tags,
            str(cover_path) if cover_path else None,
            raise_on_error=True,
        )

    job.prove()
    job.reserve(
        2 * job.destination.stat().st_size + (cover_path.stat().st_size if cover_path else 0),
        "audiobook metadata",
    )
    save_tags()
    if job.output_format == "m4b" and rendered.chapters:
        job.prove()
        _add_chapters_to_m4b(
            str(job.destination),
            rendered.chapters,
            total_duration_sec=rendered.result.duration_ms / 1000,
            raise_on_error=True,
        )
        job.prove()
        save_tags()


def _publication_state(
    session: Session, order: _Order, assembly: OutputAssembly, cancel_event: threading.Event
) -> tuple[bool, RevisionConflict | None]:
    """Whether the file is still wanted, and what changed under a recast version."""

    plan = (
        session.scalar(
            select(GenerationPlan)
            .where(GenerationPlan.session_id == order.session_id)
            .execution_options(populate_existing=True)
        )
        if assembly.generation_run_id is None
        else None
    )
    superseded = _is_superseded(assembly, plan, order.plan_revision_id, cancel_event)
    if not order.is_recast:
        return superseded, None
    try:
        current = dict(assembly.settings_json or {})
        if any(current.get(key) != value for key, value in order.frozen_selection.items()):
            raise RevisionConflict("The queued recast assembly pin changed during rendering.")
        revalidate_audio_version_assembly(
            session,
            order.session_id,
            session.get(GenerationRun, assembly.generation_run_id),
            order.frozen_selection,
        )
    except RevisionConflict as error:
        return True, error
    return superseded, None


def _require_unchanged_inputs(session: Session, inputs: list[Artifact]) -> None:
    """Compare input headers in batches, without re-reading media in the writer.

    A replaced or staled input cannot publish new output.
    """

    columns = (
        Artifact.id,
        Artifact.state,
        Artifact.content_hash,
        Artifact.relative_path,
        Artifact.session_id,
        Artifact.project_id,
        Artifact.workspace_id,
    )
    expected = {
        item.id: (
            item.state,
            item.content_hash,
            item.relative_path,
            item.session_id,
            item.project_id,
            item.workspace_id,
        )
        for item in inputs
    }
    ids = list(expected)
    actual = {
        row.id: tuple(row[1:])
        for offset in range(0, len(ids), 500)
        for row in session.execute(
            select(*columns).where(Artifact.id.in_(ids[offset : offset + 500]))
        )
    }
    if actual != expected:
        raise RevisionConflict("A selected audio input changed during assembly.")


def _publish(
    context: OutputWorkflowContext,
    order: _Order,
    authority: _Authority,
    published: _PublishedFile,
    rendered: Rendered,
    inputs: list[Artifact],
    *,
    source: Path,
    wanted: Path,
    parent_ids: list[str],
    settings: dict[str, Any],
    metadata: dict[str, Any],
    cancel_event: threading.Event,
) -> tuple[str | None, bool]:
    """Move the file to its place and record it, both or neither.

    Answers with its identifier, or None when nobody wants it any more, and whether
    another recording was chosen while it was made.
    """

    prepared = context.artifacts.prepare_registration(source, settings=settings)
    artifact = None
    outdated = False
    with context.database.immediate_session() as session:
        authority.prove(session)
        assembly = session.get(OutputAssembly, order.assembly_id)
        if assembly is None:
            raise KeyError(order.assembly_id)
        _require_refresh_translation_pin(session, assembly)
        superseded, pin_error = _publication_state(session, order, assembly, cancel_event)
        if not superseded:
            _require_unchanged_inputs(session, inputs)
            path = published.place(source, wanted, prepared.content_hash)
            artifact = context.artifacts.register_in_session(
                session,
                path,
                kind="audio",
                role="assembled_audio",
                session_id=order.session_id,
                parent_ids=parent_ids,
                settings=settings,
                metadata={
                    **metadata,
                    **translation_lineage_metadata(
                        session,
                        parent_ids,
                        plan_revision_id=order.plan_revision_id,
                        captured_translation=_captured_translation_lineage(order.settings),
                    ),
                },
                _prepared=replace(
                    prepared, relative_path=context.paths.relative_managed_path(path)
                ),
            )
            superseded, pin_error = _publication_state(session, order, assembly, cancel_event)
            assembly.artifact_id = artifact.id
            if superseded:
                artifact.state = "stale"
                ArtifactService._mark_descendants_stale(session, artifact.id)
        if superseded:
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
                "takes": rendered.manifest,
                **rendered.timeline,
                "duration_ms": rendered.result.duration_ms,
                "assembly_backend": rendered.result.backend,
                "synchronization": rendered.synchronization,
            }
        assembly.updated_at = utcnow()
    published.recorded = artifact is not None
    if pin_error:
        raise pin_error
    return (artifact.id if artifact is not None and not superseded else None), outdated
