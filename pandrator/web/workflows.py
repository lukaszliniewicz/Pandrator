"""Source-aware workflow snapshots and prerequisite-safe stage queuing."""

from __future__ import annotations

from collections import deque
from copy import deepcopy
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from .access.artifact_visibility import resource_visibility_clause
from .access.contracts import AccessContext, ProjectAction
from .access.job_policy import JobAction, JobNotFound, require_job_access
from .access.session_policy import require_session_access
from .accounts.execution_actor import UserActor, current_execution_actor, execution_actor_scope
from .artifact_selection import (
    STAGE_OUTPUT_ROLES,
    selected_artifacts,
    stage_histories,
)
from .database import Database
from .export_contract import (
    build_export_contract,
    export_requires_generation_assembly,
    normalize_export_mode,
)
from .generation_subtitles import capture_display_subtitle_snapshot
from .installed_speech_model import ManagerInventory, keep_installed_model
from .job_identity import job_ownership
from .jobs import JobQueue
from .models import (
    Artifact,
    Job,
    MediaEditPlanRevision,
    SessionRecord,
    SessionSource,
    SourceAsset,
    utcnow,
)
from .resource_keys import tts_resource_keys
from .source_resolution import (
    PrimarySourceResolution,
    classify_source,
    resolve_media_source,
    resolve_primary_source,
)
from .subtitle_sources import subtitle_source_status_in_session
from .workflow_generation_preflight import GenerationPreflightContext
from .workflow_generation_preflight import (
    validate_generation_language_payload as _validate_generation_language_payload,
)
from .workflow_inputs import workflow_transformations
from .workflow_resolution import (
    WorkflowResolutionContext,
    resolve_workflow_stage_in_session,
    stage_speech_choice,
)
from .workflow_resolution_types import ResolvedWorkflowStage as ResolvedWorkflowStage
from .workflow_snapshot import (
    WorkflowSnapshotContext,
    build_workflow_snapshot,
    resolve_generation_input,
)
from .workflow_stage_types import StageDefinition as StageDefinition
from .workflow_stage_types import stage_key_from_input

WORKFLOW_HISTORY_PREVIEW_LIMIT = 10
MAX_CORRECTION_ANCESTRY_EDGES = 512


def _workflow_primary_source(session: Session, session_id: str) -> PrimarySourceResolution:
    actor = current_execution_actor.get()
    if type(actor) is UserActor:
        return resolve_primary_source(
            session, session_id,
            metadata_visibility=resource_visibility_clause(Artifact, actor),
        )
    return resolve_primary_source(session, session_id)


def _as_utc(value: datetime) -> datetime:
    """Interpret SQLite's naive timestamps as the UTC values we persisted."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _correction_output_descends_from(
    session: Session,
    *,
    ancestor: Artifact,
    output: Artifact,
    session_id: str,
) -> bool:
    """Check bounded, same-session ArtifactEdge ancestry for a correction."""
    if (
        ancestor.session_id != session_id
        or output.session_id != session_id
    ):
        return False
    if ancestor.id == output.id:
        return True

    pending = deque([output.id])
    visited = {output.id}
    examined_edges = 0
    while pending and examined_edges < MAX_CORRECTION_ANCESTRY_EDGES:
        child_id = pending.popleft()
        remaining_edges = MAX_CORRECTION_ANCESTRY_EDGES - examined_edges
        # Raw SQL for SQLite's CROSS JOIN, which keeps the edge table outer so
        # the child is found through idx_artifact_edges_child_parent. Without
        # planner statistics SQLite otherwise starts from every artifact of the
        # project (0.45 s against 0.03 s per walk on a 7.7 GB database). The
        # ORDER BY keeps the old plan's order (the project's artifact index:
        # role, then creation time), which decides which parents are walked
        # when the edge limit cuts the walk short.
        parent_ids = list(
            session.scalars(
                text(
                    "SELECT artifact_edges.parent_artifact_id "
                    "FROM artifact_edges CROSS JOIN artifacts "
                    "ON artifacts.id = artifact_edges.parent_artifact_id "
                    "WHERE artifact_edges.child_artifact_id = :child_id "
                    "AND artifacts.session_id = :session_id "
                    "ORDER BY artifacts.role, artifacts.created_at, artifacts.id "
                    "LIMIT :limit"
                ),
                {
                    "child_id": child_id,
                    "session_id": session_id,
                    "limit": remaining_edges + 1,
                },
            ).all()
        )
        if len(parent_ids) > remaining_edges:
            return False
        examined_edges += len(parent_ids)
        for parent_id in parent_ids:
            if parent_id == ancestor.id:
                return True
            if parent_id not in visited:
                visited.add(parent_id)
                pending.append(parent_id)
    return False


def _job_run_metrics(job: Job) -> dict[str, Any]:
    """Return timezone-safe timing data for a workflow-stage job."""
    started_at = _as_utc(job.started_at) if job.started_at else None
    finished_at = _as_utc(job.finished_at) if job.finished_at else None
    duration_seconds = None
    if started_at is not None:
        end = finished_at or _as_utc(utcnow())
        duration_seconds = max(0.0, (end - started_at).total_seconds())
    return {
        "started_at": started_at.isoformat() if started_at else None,
        "finished_at": finished_at.isoformat() if finished_at else None,
        "duration_seconds": duration_seconds,
    }


def _attached_source_artifacts(
    db_session, session_id: str, *, current_only: bool = True
) -> list[Artifact]:
    if not current_only:
        return list(
            db_session.scalars(
                select(Artifact)
                .join(SourceAsset, SourceAsset.artifact_id == Artifact.id)
                .join(SessionSource, SessionSource.source_asset_id == SourceAsset.id)
                .where(SessionSource.session_id == session_id)
                .order_by(
                    SessionSource.is_current.desc(),
                    SessionSource.updated_at.desc(),
                    Artifact.created_at.desc(),
                )
            ).all()
        )
    source = resolve_primary_source(db_session, session_id)
    return [source.artifact] if source.artifact else []


def _attached_source_artifact_ids(db_session, session_id: str) -> set[str]:
    """All library artifacts attached to a session, including non-current ones."""

    return set(
        db_session.scalars(
            select(Artifact.id)
            .join(SourceAsset, SourceAsset.artifact_id == Artifact.id)
            .join(SessionSource, SessionSource.source_asset_id == SourceAsset.id)
            .where(SessionSource.session_id == session_id)
        ).all()
    )


def _latest_current_artifacts_by_role(
    db_session,
    session_id: str,
    roles: set[str],
) -> list[Artifact]:
    if not roles:
        return []
    ranked = (
        select(
            Artifact.id.label("artifact_id"),
            func.row_number()
            .over(
                partition_by=Artifact.role,
                order_by=(Artifact.created_at.desc(), Artifact.id.desc()),
            )
            .label("role_rank"),
        )
        .where(
            Artifact.session_id == session_id,
            Artifact.state == "current",
            Artifact.role.in_(tuple(roles)),
        )
        .subquery()
    )
    return list(
        db_session.scalars(
            select(Artifact)
            .join(ranked, ranked.c.artifact_id == Artifact.id)
            .where(ranked.c.role_rank == 1)
        ).all()
    )


def _latest_jobs_by_kind(
    db_session,
    session_id: str,
    kinds: set[str],
    *,
    include_ids: set[str] | None = None,
) -> list[Job]:
    include_ids = include_ids or set()
    if not kinds and not include_ids:
        return []
    ranked = None
    if kinds:
        ranked = (
            select(
                Job.id.label("job_id"),
                func.row_number()
                .over(
                    partition_by=Job.kind,
                    order_by=(Job.created_at.desc(), Job.id.desc()),
                )
                .label("kind_rank"),
            )
            .where(
                Job.session_id == session_id,
                Job.kind.in_(tuple(kinds)),
            )
            .subquery()
        )
    statement = select(Job).where(Job.session_id == session_id)
    if ranked is not None:
        statement = statement.outerjoin(ranked, ranked.c.job_id == Job.id)
        latest_filter = ranked.c.kind_rank == 1
        statement = statement.where(
            or_(latest_filter, Job.id.in_(include_ids))
            if include_ids
            else latest_filter
        )
    else:
        statement = statement.where(Job.id.in_(include_ids))
    return list(db_session.scalars(statement).all())


DUBBING_STAGES = (
    StageDefinition(
        "transcribe",
        "Transcribe",
        "Create timed source-language subtitles from media.",
        prerequisite_roles=("upload",),
        output_role="transcription",
        job_kind="dubbing.transcribe",
    ),
    StageDefinition(
        "correct",
        "Correct",
        "Review punctuation, wording, merges, and splits without translating.",
        prerequisite_roles=("transcription", "upload"),
        output_role="correction",
        job_kind="dubbing.correct",
    ),
    StageDefinition(
        "translate",
        "Translate",
        "Create a separate target-language subtitle artifact.",
        prerequisite_roles=("correction", "transcription", "upload"),
        output_role="translation",
        job_kind="dubbing.translate",
    ),
    StageDefinition(
        "optimize_tts",
        "Optimize text for speech",
        "Choose document-level speech optimization or optimize final speech units while preparing a reviewable speech plan.",
        prerequisite_roles=("translation", "correction", "transcription", "upload"),
        output_role="tts_optimized",
        job_kind="text.optimize_tts",
    ),
    StageDefinition(
        "preview",
        "Preview",
        "Compare source, correction, and translation with recorded lineage.",
        executable=False,
        prerequisite_roles=("translation", "correction", "transcription", "upload"),
    ),
    StageDefinition(
        "generate_audio",
        "Generate audio",
        "Record the selected speech plan with the current voices and delivery settings. Review the takes before assembly.",
        prerequisite_roles=("translation", "correction", "transcription", "upload"),
        job_kind="workflow.continue",
    ),
    StageDefinition(
        "export",
        "Export",
        "Package selected takes, assembled audio, subtitle tracks, or a rendered video.",
        prerequisite_roles=(
            "assembled_audio",
            "dubbing_audio",
            "translation",
            "correction",
            "transcription",
            "upload",
        ),
        output_role="export",
        job_kind="export.create",
    ),
)

SUBTITLE_STAGES = (
    StageDefinition(
        "transcribe",
        "Transcribe",
        "Create timed source-language subtitles from media.",
        prerequisite_roles=("upload",),
        output_role="transcription",
        job_kind="dubbing.transcribe",
    ),
    StageDefinition(
        "correct",
        "Correct",
        "Review punctuation, wording, merges, and splits without translating.",
        prerequisite_roles=("transcription", "upload"),
        output_role="correction",
        job_kind="dubbing.correct",
    ),
    StageDefinition(
        "translate",
        "Translate",
        "Create a separate target-language subtitle artifact.",
        prerequisite_roles=("correction", "transcription", "upload"),
        output_role="translation",
        job_kind="dubbing.translate",
    ),
    StageDefinition(
        "preview",
        "Preview",
        "Compare source, correction, and translation with recorded lineage.",
        executable=False,
        prerequisite_roles=("translation", "correction", "transcription", "upload"),
    ),
    StageDefinition(
        "export",
        "Export subtitles",
        "Save the selected cues as SRT or VTT, or concatenate them into a plain-text transcript.",
        prerequisite_roles=("translation", "correction", "transcription", "upload"),
        output_role="export",
        job_kind="export.create",
    ),
)

MEDIA_EDIT_STAGES = (
    StageDefinition(
        "transcribe",
        "Transcript or caption alignment",
        "Generate a word-timed transcript when captions are absent, or align attached captions directly while preserving their wording and speakers.",
        prerequisite_roles=("upload",),
        output_role="transcription",
        job_kind="dubbing.transcribe",
    ),
    StageDefinition(
        "edit_media",
        "Review and render edit",
        "Use the transcript-guided editor to propose removals, audit exact boundaries, and render a reversible edit revision.",
        executable=False,
        output_role="media_edit_subtitles",
    ),
    StageDefinition(
        "correct",
        "Correct edited subtitles",
        "Review punctuation, wording, merges, and splits after the timeline has been retimed.",
        prerequisite_roles=("media_edit_subtitles",),
        output_role="correction",
        job_kind="dubbing.correct",
    ),
    StageDefinition(
        "translate",
        "Translate",
        "Translate the retimed edited subtitles into a separate target-language artifact.",
        prerequisite_roles=("correction", "media_edit_subtitles"),
        output_role="translation",
        job_kind="dubbing.translate",
    ),
    StageDefinition(
        "optimize_tts",
        "Optimize text for speech",
        "Choose whether speech optimization happens before or during optional voice generation.",
        prerequisite_roles=(
            "translation",
            "correction",
            "media_edit_subtitles",
        ),
        output_role="tts_optimized",
        job_kind="text.optimize_tts",
    ),
    StageDefinition(
        "preview",
        "Preview",
        "Compare the edited source subtitles, correction, and translation with recorded lineage.",
        executable=False,
        prerequisite_roles=(
            "translation",
            "correction",
            "media_edit_subtitles",
        ),
    ),
    StageDefinition(
        "generate_audio",
        "Generate voiceover",
        "Create reviewable per-segment takes from the retimed edited subtitles or a later text revision.",
        prerequisite_roles=(
            "translation",
            "correction",
            "media_edit_subtitles",
        ),
        job_kind="workflow.continue",
    ),
    StageDefinition(
        "export",
        "Export",
        "Package the rendered edit with optional corrected, translated, or generated tracks.",
        prerequisite_roles=(
            "media_edit_media",
            "assembled_audio",
            "dubbing_audio",
            "translation",
            "correction",
            "media_edit_subtitles",
        ),
        output_role="export",
        job_kind="export.create",
    ),
)

AUDIOBOOK_STAGES = (
    StageDefinition(
        "clean_source",
        "Clean source",
        "Review deterministic extraction and optional agentic cleanup.",
        prerequisite_roles=("upload",),
        output_role="clean_text",
        job_kind="source.clean",
    ),
    StageDefinition(
        "prepare_text",
        "Segment narration",
        "Group cleaned text into editable narration blocks using the selected model’s length policy.",
        prerequisite_roles=("clean_text",),
        output_role="prepared_text",
        job_kind="text.prepare",
    ),
    StageDefinition(
        "optimize_tts",
        "Optimize text for speech",
        "Choose document-level speech optimization or optimize final speech units while preparing a reviewable speech plan.",
        prerequisite_roles=("prepared_text",),
        output_role="tts_optimized",
        job_kind="text.optimize_tts",
    ),
    StageDefinition(
        "generate_audio",
        "Generate audio",
        "Run missing document preparation, then create reviewable narration takes from editable segments. Assembly remains manual.",
        prerequisite_roles=("prepared_text", "clean_text", "upload"),
        job_kind="workflow.continue",
    ),
    StageDefinition(
        "export",
        "Export",
        "Package the assembled audio with the selected format, metadata, and cover.",
        prerequisite_roles=("assembled_audio", "audiobook_audio"),
        output_role="export",
        job_kind="export.create",
    ),
)


class GenerationPreflightError(ValueError):
    """A generation request needs language or speech-plan preparation first."""


# A job in one of these states still holds or awaits its run.
_ACTIVE_JOB_STATUSES = ("queued", "running", "cancel_requested")
# Generate audio is also running while audio is generated or repaired without
# its continuation, for example from the review page or after a resume.
_GENERATION_JOB_KINDS = ("generation.admit", "generation.run", "generation.repair-existing")


class StageAlreadyRunning(ValueError):
    """A run of the stage is queued or running; a second one would repeat it."""

    code = "stage_already_running"

    def __init__(self, stage_key: str, title: str, job_id: str) -> None:
        self.stage_key = stage_key
        self.job_id = job_id
        super().__init__(
            f"{title} is already queued or running. Wait for it to finish, or "
            "cancel it in Activity & logs, then run it again."
        )


def _require_idle_stage(
    session: Session, session_id: str, stage_key: str, resolved: ResolvedWorkflowStage
) -> None:
    """Refuse a run of a stage that has a queued or running job in the session.

    Call it in the writer that enqueues, so two requests cannot both find the
    stage idle. A workflow continuation counts as a run of its target stage
    only: a stage that it may prepare on the way can still be queued behind it.
    """
    stage_key = stage_key_from_input(stage_key)
    if stage_key == "export":
        # Exports of other formats or versions are queued side by side.
        return
    stages = {
        "audiobook": AUDIOBOOK_STAGES,
        "subtitles": SUBTITLE_STAGES,
        "media_edit": MEDIA_EDIT_STAGES,
    }.get(resolved.workflow_kind, DUBBING_STAGES)
    definition = next(item for item in stages if item.key == stage_key)
    kinds = {"workflow.continue", definition.job_kind}
    if stage_key == "generate_audio":
        kinds.update(_GENERATION_JOB_KINDS)
    for job_id, kind, payload in session.execute(
        select(Job.id, Job.kind, Job.payload_json)
        .where(
            Job.session_id == session_id,
            Job.kind.in_(kinds),
            Job.status.in_(_ACTIVE_JOB_STATUSES),
        )
        .order_by(Job.created_at, Job.id)
    ):
        if kind == "workflow.continue":
            target = str((payload or {}).get("target_stage") or "generate_audio")
            if stage_key_from_input(target) != stage_key:
                continue
        raise StageAlreadyRunning(stage_key, definition.title, str(job_id))


class WorkflowService:
    def __init__(
        self,
        database: Database,
        jobs: JobQueue,
        manager_bridge: ManagerInventory | None = None,
    ):
        self.database = database
        self.jobs = jobs
        self.manager_bridge = manager_bridge

    def keep_installed_model(
        self, session_id: str, stage_key: str, settings: dict[str, Any] | None = None
    ) -> None:
        """Settle the speech model of a stage before its settings are captured.

        The text is cut to the length the model speaks well, so its
        preparation asks too; only the narration itself refuses without one.
        """
        if self.manager_bridge is None or stage_key not in {"prepare_text", "generate_audio"}:
            return
        from .workspace_settings import WorkspaceSettingsService

        keep_installed_model(
            WorkspaceSettingsService(self.database),
            self.manager_bridge,
            session_id,
            run_override=stage_speech_choice(settings),
            required=stage_key == "generate_audio",
        )

    def definitions(
        self, record: SessionRecord, artifacts: list[Artifact] | None = None
    ) -> tuple[StageDefinition, ...]:
        if record.workflow_kind == "audiobook":
            return AUDIOBOOK_STAGES
        definitions: tuple[StageDefinition, ...]
        if record.workflow_kind == "subtitles":
            definitions = SUBTITLE_STAGES
        elif record.workflow_kind == "media_edit":
            definitions = MEDIA_EDIT_STAGES
        else:
            definitions = DUBBING_STAGES
        upload = next(
            (
                item
                for item in (artifacts or [])
                if item.role == "upload" and item.state == "current"
            ),
            None,
        )
        filename = (
            str(
                (upload.metadata_json or {}).get("original_filename")
                or upload.relative_path
            ).lower()
            if upload
            else ""
        )
        return tuple(
            item
            for item in definitions
            if not (filename.endswith((".srt", ".vtt")) and item.key == "transcribe")
        )

    @staticmethod
    def _matches_active_media_edit_revision(
        artifact: Artifact,
        active_revision: MediaEditPlanRevision | None,
    ) -> bool:
        if artifact.role not in {"media_edit_media", "media_edit_subtitles"}:
            return True
        if active_revision is None:
            return False
        metadata = (
            artifact.metadata_json if isinstance(artifact.metadata_json, dict) else {}
        )
        content_matches = bool(
            str(metadata.get("content_hash") or "") == active_revision.content_hash
        )
        explicit_revision_id = str(
            metadata.get("media_edit_revision_id") or ""
        )
        if explicit_revision_id:
            return bool(explicit_revision_id == active_revision.id and content_matches)
        if str(metadata.get("revision_id") or "") == active_revision.id:
            # Compatibility with render artifacts created before the dedicated
            # media-edit identity field existed.
            return content_matches
        # Subtitle materialization assigns the generic revision_id to its
        # DocumentRevision. Older in-flight artifacts still carry enough
        # immutable plan identity to recognize the exact edit revision.
        try:
            revision_value = metadata.get("revision")
            if revision_value is None:
                return False
            revision_number = int(revision_value)
        except (TypeError, ValueError):
            return False
        return bool(
            str(metadata.get("plan_id") or "") == active_revision.plan_id
            and revision_number == active_revision.revision_number
            and content_matches
        )

    @staticmethod
    def _usable_input(
        definition: StageDefinition, artifact: Artifact, workflow_kind: str
    ) -> bool:
        if artifact.role != "upload":
            # The caller has already selected this artifact through the exact
            # outcome-resolved role list (which may be narrower or newer than
            # the definition's broad compatibility roles).
            return True
        filename = str(
            (artifact.metadata_json or {}).get("original_filename")
            or artifact.relative_path
        ).lower()
        extension = "." + filename.rsplit(".", 1)[-1] if "." in filename else ""
        if definition.key == "transcribe":
            return extension in {
                ".mp3",
                ".wav",
                ".flac",
                ".m4a",
                ".aac",
                ".ogg",
                ".opus",
                ".mp4",
                ".mkv",
                ".mov",
                ".avi",
                ".webm",
                ".m4v",
            }
        if definition.key in {
            "correct",
            "translate",
            "optimize_tts",
            "preview",
        }:
            return extension == ".srt"
        if definition.key == "clean_source":
            return extension in {".txt", ".pdf", ".epub", ".docx", ".mobi"}
        if definition.key == "generate_audio":
            if workflow_kind == "audiobook":
                return extension in {
                    ".json",
                    ".txt",
                    ".md",
                    ".pdf",
                    ".epub",
                    ".docx",
                    ".mobi",
                }
            return extension == ".srt"
        return True

    def _valid_translation_source(
        self,
        definition: StageDefinition,
        artifact: Artifact | None,
        workflow_kind: str,
        session_id: str,
        attached_source_ids: set[str],
    ) -> bool:
        return bool(
            artifact is not None
            and artifact.state != "deleted"
            and artifact.role
            in {"media_edit_subtitles", "transcription", "correction", "upload"}
            and (
                artifact.session_id == session_id or artifact.id in attached_source_ids
            )
            and self._usable_input(definition, artifact, workflow_kind)
        )

    def _snapshot_context(self) -> WorkflowSnapshotContext:
        return WorkflowSnapshotContext(
            database=self.database,
            definitions=lambda record, artifacts: self.definitions(record, artifacts),
            matches_active_media_edit_revision=lambda artifact, active_revision: (
                self._matches_active_media_edit_revision(artifact, active_revision)
            ),
            usable_input=lambda definition, artifact, workflow_kind: self._usable_input(
                definition, artifact, workflow_kind
            ),
            valid_translation_source=lambda definition, artifact, workflow_kind, session_id, attached_source_ids: (
                self._valid_translation_source(
                    definition, artifact, workflow_kind, session_id, attached_source_ids
                )
            ),
            resolve_primary_source=lambda session, session_id: _workflow_primary_source(
                session, session_id
            ),
            current_artifacts_by_role=lambda session, session_id, roles: (
                _latest_current_artifacts_by_role(session, session_id, roles)
            ),
            stage_output_roles=lambda: STAGE_OUTPUT_ROLES,
            stage_histories=lambda session, session_id, stage_keys, *, limit: stage_histories(
                session, session_id, stage_keys, limit=limit
            ),
            history_preview_limit=lambda: WORKFLOW_HISTORY_PREVIEW_LIMIT,
            latest_jobs_by_kind=lambda session, session_id, kinds, *, include_ids: (
                _latest_jobs_by_kind(session, session_id, kinds, include_ids=include_ids)
            ),
            workflow_transformations=lambda session, session_id, outcome, database: (
                workflow_transformations(session, session_id, outcome, database)
            ),
            attached_source_artifact_ids=lambda session, session_id: _attached_source_artifact_ids(
                session, session_id
            ),
            correction_output_descends_from=lambda session, *, ancestor, output, session_id: (
                _correction_output_descends_from(
                    session, ancestor=ancestor, output=output, session_id=session_id
                )
            ),
            job_run_metrics=lambda job: _job_run_metrics(job),
            subtitle_source_status_in_session=lambda session, session_id, *, primary: (
                subtitle_source_status_in_session(session, session_id, primary=primary)
            ),
        )

    def generation_input(self, session_id: str) -> dict[str, Any] | None:
        return resolve_generation_input(self._snapshot_context(), session_id)

    def snapshot(self, session_id: str, *, access_context: AccessContext | None = None) -> dict[str, Any]:
        context = self._snapshot_context()
        if access_context is not None:
            with execution_actor_scope(access_context.actor):
                return build_workflow_snapshot(context, session_id, access_context=access_context)
        return build_workflow_snapshot(context, session_id, access_context=access_context)

    def resolve_stage(
        self,
        session_id: str,
        stage_key: str,
        settings: dict[str, Any] | None = None,
        *,
        continuation: bool = False,
        access_context: AccessContext | None = None,
        resolved_snapshot: dict[str, Any] | None = None,
        subtitle_settings_snapshot: dict[str, Any] | None = None,
    ) -> ResolvedWorkflowStage:
        """Capture coherent queue input; later edits affect only future runs."""
        with self.database.snapshot_session() as session:
            if access_context is not None:
                require_session_access(session, access_context, session_id, ProjectAction.RUN)
                with execution_actor_scope(access_context.actor):
                    return self._resolve_stage_in_session(
                        session, session_id, stage_key, settings, continuation=continuation,
                        resolved_snapshot=resolved_snapshot,
                        subtitle_settings_snapshot=subtitle_settings_snapshot,
                    )
            return self._resolve_stage_in_session(
                session, session_id, stage_key, settings, continuation=continuation,
                resolved_snapshot=resolved_snapshot,
                subtitle_settings_snapshot=subtitle_settings_snapshot,
            )

    def _resolve_stage_in_session(
        self,
        session: Session,
        session_id: str,
        stage_key: str,
        settings: dict[str, Any] | None,
        *,
        continuation: bool,
        resolved_snapshot: dict[str, Any] | None = None,
        subtitle_settings_snapshot: dict[str, Any] | None = None,
    ) -> ResolvedWorkflowStage:
        context = WorkflowResolutionContext(
            database=lambda: self.database,
            definitions=lambda record, artifacts: self.definitions(record, artifacts),
            matches_active_media_edit_revision=lambda artifact, active_revision: (
                self._matches_active_media_edit_revision(artifact, active_revision)
            ),
            usable_input=lambda definition, artifact, workflow_kind: self._usable_input(
                definition, artifact, workflow_kind
            ),
            resource_keys=lambda session_id, stage_key, settings: self._resource_keys(
                session_id, stage_key, settings
            ),
            validate_generation_language_payload=lambda session, payload: (
                self.validate_generation_language_payload(session, payload)
            ),
            selected_artifacts=lambda session, session_id, artifacts: selected_artifacts(
                session, session_id, artifacts
            ),
            resolve_primary_source=lambda session, session_id: _workflow_primary_source(
                session, session_id
            ),
            attached_source_artifact_ids=lambda session, session_id: _attached_source_artifact_ids(
                session, session_id
            ),
            workflow_transformations=lambda session, session_id, outcome, database: (
                workflow_transformations(session, session_id, outcome, database)
            ),
            export_requires_generation_assembly=lambda *, workflow_kind, settings: (
                export_requires_generation_assembly(
                    workflow_kind=workflow_kind, settings=settings
                )
            ),
            capture_display_subtitle_snapshot=lambda session, session_id, settings: (
                capture_display_subtitle_snapshot(session, session_id, settings)
            ),
            resolve_media_source=lambda session, session_id: resolve_media_source(
                session, session_id
            ),
            normalize_export_mode=lambda value, *, workflow_kind: normalize_export_mode(
                value, workflow_kind=workflow_kind
            ),
            classify_source=lambda *, name, kind, mime_type: classify_source(
                name=name, kind=kind, mime_type=mime_type
            ),
            build_export_contract=lambda *, workflow_kind, settings, source: (
                build_export_contract(
                    workflow_kind=workflow_kind, settings=settings, source=source
                )
            ),
            primary_source_type=lambda: PrimarySourceResolution,
            resolved_stage_type=lambda: ResolvedWorkflowStage,
        )
        return resolve_workflow_stage_in_session(
            context, session, session_id, stage_key, settings, continuation=continuation,
            resolved_snapshot=resolved_snapshot,
            subtitle_settings_snapshot=subtitle_settings_snapshot,
        )

    @staticmethod
    def _generation_language_for_source(
        session: Session,
        session_id: str,
        source: Artifact,
        settings: dict[str, Any],
    ) -> str:
        """Mirror the worker's source-aware language choice without loading media."""

        def usable(value: Any) -> str:
            language = str(value or "").strip()
            return "" if language.casefold() in {"", "auto", "und", "unknown"} else language

        metadata = source.metadata_json if isinstance(source.metadata_json, dict) else {}
        language = usable(metadata.get("language"))
        role = str(source.role or "")
        if not language and role == "tts_optimized":
            parent_id = str(metadata.get("source_artifact_id") or "")
            parent = session.get(Artifact, parent_id) if parent_id else None
            if parent is not None:
                parent_metadata = (
                    parent.metadata_json
                    if isinstance(parent.metadata_json, dict)
                    else {}
                )
                language = usable(parent_metadata.get("language"))
                role = str(parent.role or role)

        record = session.get(SessionRecord, session_id)
        if not language and role == "translation":
            language = usable(record.target_language if record else None)
        if not language and role in {
            "transcription",
            "correction",
            "upload",
            "prepared_text",
            "source",
        }:
            language = usable(record.source_language if record else None)
        if not language:
            language = usable(settings.get("language") or settings.get("target_language"))
        return language or "en"

    def validate_generation_language_payload(
        self, session: Session, payload: dict[str, Any]
    ) -> None:
        """Preflight the exact selected language/model before a workflow enqueue.

        A pinned speech revision is checked through the same freezer used by the
        synthesis worker, but all settings are copied and the caller only reads
        database state. Unpinned multi-voice requests must first be prepared and
        reviewed because an assignment can select a different provider/model.
        """

        context = GenerationPreflightContext(
            generation_language_for_source=lambda session, session_id, source, settings: (
                self._generation_language_for_source(session, session_id, source, settings)
            ),
            preflight_error_type=lambda: GenerationPreflightError,
        )
        return _validate_generation_language_payload(context, session, payload)

    def run_stage(
        self,
        session_id: str,
        stage_key: str,
        settings: dict[str, Any] | None = None,
    ) -> Job:
        """Preserve the WebUI contract while sharing pure resolution."""

        self.keep_installed_model(session_id, stage_key, settings)
        resolved = self.resolve_stage(
            session_id,
            stage_key,
            settings,
        )
        with self.database.immediate_session() as session:
            _require_idle_stage(session, session_id, stage_key, resolved)
            return self.jobs.enqueue_in_session(
                session, resolved.job_kind, resolved.payload, session_id=session_id,
                resource_keys=list(resolved.resource_keys),
            )

    def run_stage_for_user(
        self, context: AccessContext, session_id: str, stage_key: str,
        settings: dict[str, Any] | None = None,
    ) -> Job:
        """Resolve before the writer, then recheck current RUN at enqueue."""
        if type(context) is not AccessContext:
            raise TypeError("An access context is required.")
        with execution_actor_scope(context.actor):
            self.keep_installed_model(session_id, stage_key, settings)
        resolved = self.resolve_stage(
            session_id, stage_key, settings, access_context=context,
        )
        with self.database.immediate_session() as session:
            require_session_access(session, context, session_id, ProjectAction.RUN)
            with execution_actor_scope(context.actor):
                if resolved.job_kind == "text.optimize_tts":
                    from .access.source_preparation_policy import require_speech_optimization_access

                    require_speech_optimization_access(
                        session,
                        session_id,
                        str(resolved.payload.get("source_artifact_id") or ""),
                        payload=resolved.payload,
                    )
                _require_idle_stage(session, session_id, stage_key, resolved)
                return self.jobs.enqueue_in_session(
                    session, resolved.job_kind, resolved.payload, session_id=session_id,
                    resource_keys=list(resolved.resource_keys),
                )

    def decide_video_tail(self, job_id: str, action: str) -> Job:
        """Trusted internal decision; HTTP callers use the required-context entry."""
        with self.database.immediate_session() as session:
            previous = session.get(Job, job_id)
            if previous is None:
                raise KeyError(job_id)
            return self._decide_video_tail_in_session(session, previous, action)

    def decide_video_tail_for_user(self, context: AccessContext, job_id: str, action: str) -> Job:
        """Recheck RUN in the actual writer before state or continuation replay."""
        if type(context) is not AccessContext:
            raise TypeError("An access context is required.")
        with self.database.immediate_session() as session, execution_actor_scope(context.actor):
            previous = require_job_access(session, context, job_id, JobAction.RUN)
            if previous.project_id is None or previous.session_id is None:
                raise JobNotFound()
            return self._decide_video_tail_in_session(session, previous, action, context=context)

    def _decide_video_tail_in_session(
        self, session: Session, previous: Job, action: str, *, context: AccessContext | None = None,
    ) -> Job:
        if action not in ("stop", "extend"):
            raise ValueError("Choose stop or extend for the video duration warning.")
        if (
            previous.kind not in {"export.create", "export.variant"}
            or previous.status != "failed"
            or previous.error_code != "VideoTailExtensionRequired"
        ):
            raise ValueError("This export is not waiting for a video duration decision.")
        owner = job_ownership(session, previous)
        result = dict(previous.result_json or {})
        decision = result.get("video_tail_decision")
        if decision and decision != action:
            raise ValueError("This video duration warning has already been handled.")
        continued_id = result.get("continuation_job_id")
        if continued_id:
            continued = (
                require_job_access(session, context, continued_id, JobAction.RUN)
                if context is not None else session.get(Job, continued_id)
            )
            if continued is None:
                raise ValueError("The continued export is no longer available.")
            if (
                job_ownership(session, continued) != owner
                or continued.kind != previous.kind
                or continued.session_id != previous.session_id
            ):
                raise ValueError("The continued export belongs to another project or session.")
            session.expunge(continued)
            return continued
        result["video_tail_decision"] = action
        if action == "stop":
            previous.result_json = result
            session.flush()
            session.expunge(previous)
            return previous
        payload = deepcopy(previous.payload_json or {})
        payload.setdefault("settings", {})["video_tail_extension_policy"] = "extend"
        snapshot = payload.get("resolved_settings_snapshot")
        if isinstance(snapshot, dict):
            snapshot.setdefault("output", {})["video_tail_extension_policy"] = "extend"
        continued = self.jobs.enqueue_in_session(
            session,
            previous.kind,
            payload,
            session_id=previous.session_id,
            workspace_id=owner.workspace_id,
            project_id=owner.project_id,
            resource_keys=list(previous.resource_keys_json or []),
        )
        result["continuation_job_id"] = continued.id
        previous.result_json = result
        session.flush()
        session.expunge(continued)
        return continued

    @staticmethod
    def _resource_keys(
        session_id: str, stage_key: str, settings: dict[str, Any]
    ) -> list[str]:
        keys = [f"session:{session_id}"]
        if stage_key in {
            "correct",
            "translate",
            "optimize_tts",
        } or (stage_key == "clean_source" and bool(settings.get("agentic", False))):
            keys.append("service:llm")
        if stage_key == "generate_audio":
            return list(dict.fromkeys([*keys, *tts_resource_keys(settings)]))
        if stage_key == "transcribe":
            from .stt_resources import stt_resource_keys

            return list(dict.fromkeys([*keys, *stt_resource_keys(settings)]))
        compute = str(
            settings.get("compute_backend") or settings.get("device") or "auto"
        ).strip().lower()
        if stage_key != "export" and compute in {
            "cuda",
            "vulkan",
            "metal",
            "gpu",
            "mps",
            "rocm",
            "hip",
            "dml",
        }:
            keys.append("gpu:default")
        if stage_key == "export":
            export_mode = str(settings.get("export_mode") or "media").strip().lower()
            hardware_encoder = str(
                settings.get("burn_video_encoder") or "libx264"
            ).strip().lower()
            if export_mode in {"media", "video_book"} and hardware_encoder.endswith(
                ("_nvenc", "_qsv", "_vaapi", "_amf", "_videotoolbox")
            ):
                keys.append("gpu:default")
        return list(dict.fromkeys(keys))
