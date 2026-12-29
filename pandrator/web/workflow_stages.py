"""Stage definitions, input rules and the settings that stages read."""

from __future__ import annotations

from collections import deque
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select, text
from sqlalchemy.orm import Session

from .access.artifact_visibility import resource_visibility_clause
from .accounts.execution_actor import UserActor, current_execution_actor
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
from .settings_policy import adapt_runtime_settings
from .source_resolution import (
    PrimarySourceResolution,
    classify_source,
    resolve_primary_source,
)
from .workflow_stage_types import StageDefinition

WORKFLOW_HISTORY_PREVIEW_LIMIT = 10
MAX_CORRECTION_ANCESTRY_EDGES = 512
CLAUSE_PAUSE_RATIO = 1 / 3
GENERATION_SEGMENT_POLICY_VERSION = 5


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


def definitions(
    record: SessionRecord, artifacts: list[Artifact] | None = None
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


def matches_active_media_edit_revision(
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


def usable_input(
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
        metadata = artifact.metadata_json or {}
        return classify_source(
            name=str(metadata.get("original_filename") or artifact.relative_path),
            kind=str(getattr(artifact, "kind", "") or ""),
            mime_type=str(getattr(artifact, "mime_type", "") or ""),
        ) in {"video", "audio"}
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


def valid_translation_source(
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
        and usable_input(definition, artifact, workflow_kind)
    )


def resource_keys(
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


_STAGE_SECTIONS: dict[str, tuple[str, ...]] = {
    "clean_source": ("source_cleaning", "text"),
    "transcribe": ("stt", "subtitles"),
    "correct": ("correction", "subtitles"),
    "translate": ("translation", "subtitles"),
    "optimize_tts": ("text",),
    "prepare_text": ("text", "audio"),
    "generate_audio": ("text", "tts", "audio", "rvc", "output"),
    "export": ("output", "audio", "subtitles"),
}


def _stage_settings(stage_key: str, resolved: dict[str, Any]) -> dict[str, Any]:
    """A stage's settings, flat, from the resolved sections."""
    settings: dict[str, Any] = {}
    for section in _STAGE_SECTIONS.get(stage_key, ()):
        settings.update(adapt_runtime_settings(section, resolved.get(section, {})))
    return settings


def _speech_block_settings(settings: dict[str, Any]) -> tuple[int, int, int, int, int]:
    def integer_setting(key: str, default: int) -> int:
        value = settings.get(key)
        return int(default if value is None or value == "" else value)

    min_chars = max(1, int(settings.get("speech_block_min_chars") or 10))
    max_chars = max(
        min_chars,
        int(settings.get("speech_block_max_chars") or 220),
    )
    merge_setting = settings.get("speech_block_merge_threshold")
    merge_threshold = max(
        0,
        int(
            merge_setting
            if merge_setting is not None
            else settings.get("subtitle_merge_threshold", 1500)
        ),
    )
    # These are independent policies.  In particular, zero is meaningful and
    # must not be replaced through truthiness-based defaulting.
    continuation_threshold = max(
        0,
        integer_setting("speech_block_continuation_threshold_ms", 3000),
    )
    max_internal_gap = max(
        0,
        integer_setting("speech_block_max_internal_gap_ms", 4000),
    )
    return (
        min_chars,
        max_chars,
        merge_threshold,
        continuation_threshold,
        max_internal_gap,
    )


def _generation_segmentation_settings(settings: dict[str, Any]) -> dict[str, Any]:
    """Subset of generation settings that can change stored plan segments.

    Voice, service, and model choices must not invalidate a segment plan, so
    they are deliberately excluded from the plan revision content hash.
    """
    (
        min_chars,
        max_chars,
        merge_threshold,
        continuation_threshold,
        max_internal_gap,
    ) = _speech_block_settings(settings)
    return {
        "segment_policy_version": GENERATION_SEGMENT_POLICY_VERSION,
        "audiobook_chunking": settings.get("audiobook_chunking"),
        "max_sentence_length": settings.get("max_sentence_length"),
        "audiobook_chunk_budget": settings.get("_audiobook_chunk_budget"),
        "speech_block_min_chars": min_chars,
        "speech_block_max_chars": max_chars,
        "speech_block_merge_threshold": merge_threshold,
        "speech_block_continuation_threshold_ms": continuation_threshold,
        "speech_block_max_internal_gap_ms": max_internal_gap,
        "paragraph_silence_ms": settings.get(
            "paragraph_silence_ms", settings.get("silence_for_paragraphs", 700)
        ),
        "sentence_silence_ms": settings.get(
            "sentence_silence_ms", settings.get("silence_between_sentences", 250)
        ),
        "clause_pause_ratio": CLAUSE_PAUSE_RATIO,
    }

