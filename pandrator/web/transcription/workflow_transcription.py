"""Transcribe a recording, or align the captions that a person attached to it."""

from __future__ import annotations

import re
import unicodedata
from contextlib import ExitStack
from functools import partial
from pathlib import Path
from typing import Any

from sqlalchemy import select

from pandrator.logic.dubbing.srt_utils import parse_srt
from pandrator.logic.dubbing.transcript_normalization import (
    TranscriptFormatError,
    load_transcript,
)
from pandrator.runtime import DataPaths

from ..artifacts.artifacts import ArtifactService
from ..artifacts.stage_files import StageFiles
from ..credentials.credentials import hydrate_stt_settings, redact_inline_secrets
from ..db.database import Database
from ..db.models import (
    Artifact,
    Segment,
    SessionRecord,
    SessionSource,
    SourceAsset,
    UsageEvent,
)
from ..jobs.job_lease_fence import require_job_lease
from ..jobs.stage_progress import scaled_progress_callback
from ..jobs.usage_records import record_transcription
from ..subtitles.subtitle_records import SubtitleRecords, store_timed_words_in_session
from ..subtitles.workflow_srt_documents import store_srt_document_in_session
from .workflow_caption_alignment import (
    CaptionAlignmentContext,
    transcribe_media_edit_with_caption,
    transcribe_media_edit_with_ctc,
)
from .working_sound import without_working_sound


class WorkflowTranscription:
    """The transcription stage of a project."""

    def __init__(
        self,
        database: Database,
        paths: DataPaths,
        artifacts: ArtifactService,
        files: StageFiles,
        subtitles: SubtitleRecords,
    ):
        self.database = database
        self.paths = paths
        self.artifacts = artifacts
        self.files = files
        self.subtitles = subtitles

    def run(self, payload, progress, cancel_event):
        with ExitStack() as afterwards:

            def operation_dir(session_id: str, stage_key: str) -> Path:
                folder = self.files.operation_dir(session_id, stage_key)
                afterwards.enter_context(without_working_sound(folder))
                return folder

            return self._transcribe(payload, progress, cancel_event, operation_dir)

    def _transcribe(self, payload, progress, cancel_event, operation_dir):
        from pandrator.logic.cancellable_process import ProcessCancelled
        from pandrator.logic.dubbing.transcription import (
            transcribe_source_file_with_metadata,
        )

        session_id = str(payload.get("session_id") or "")
        source_artifact, source_path = self.files.resolve_input(
            str(payload.get("source_artifact_id") or "")
        )
        record_cost = partial(self._record_cost, session_id, str(payload.get("_job_id") or ""))
        alignment = CaptionAlignmentContext(
            artifacts=self.artifacts,
            _operation_dir=operation_dir,
            _store_srt_document=self.subtitles.store_srt_document,
            _store_timed_words=self.subtitles.store_timed_words,
            _media_edit_token_count=media_edit_token_count,
            _record_cost=record_cost,
        )
        progress(0.05, "Preparing transcription")
        if cancel_event.is_set():
            return {}
        submitted_settings = dict(payload.get("settings") or {})
        runtime_settings = hydrate_stt_settings(
            self.database,
            self.paths,
            submitted_settings,
            session_id=session_id,
        )
        from pandrator.logic.dubbing.caption_alignment import (
            normalize_alignment_settings,
        )

        runtime_settings = normalize_alignment_settings(runtime_settings)
        caption_artifact = self._attached_captions(session_id)
        if payload.get("caption_artifact_id"):
            from ..artifacts.source_resolution import resolve_media_source

            with self.database.session() as session:
                current_media = resolve_media_source(session, session_id)
                if (
                    current_media.artifact is None
                    or current_media.artifact.id != source_artifact.id
                ):
                    raise ValueError("The attached recording changed after alignment was queued.")
            caption_artifact, _caption_path = self.files.resolve_input(
                str(payload["caption_artifact_id"])
            )
            if caption_artifact.session_id != session_id or caption_artifact.state == "deleted":
                raise ValueError("The selected subtitle revision is not available in this session.")
            if source_artifact.content_hash != payload.get(
                "source_content_hash"
            ) or caption_artifact.content_hash != payload.get("caption_content_hash"):
                raise ValueError(
                    "The recording or subtitle source changed after alignment was queued."
                )
        alignment_method = (
            str(runtime_settings.get("caption_alignment_method") or "ctc").strip().lower()
        )
        if caption_artifact is not None and alignment_method in {
            "ctc",
            "ctc_asr_fallback",
        }:
            return transcribe_media_edit_with_ctc(
                alignment,
                session_id=session_id,
                source_artifact=source_artifact,
                source_path=source_path,
                caption_artifact=caption_artifact,
                submitted_settings=submitted_settings,
                runtime_settings=runtime_settings,
                ffmpeg_executable=str(payload.get("ffmpeg_executable") or "ffmpeg"),
                crispasr_executable=str(payload.get("crispasr_executable") or ""),
                progress=progress,
                cancel_event=cancel_event,
            )
        transcription_result = transcribe_source_file_with_metadata(
            operation_dir(session_id, "transcribe"),
            source_path,
            runtime_settings,
            ffmpeg_executable=str(payload.get("ffmpeg_executable") or "ffmpeg"),
            crispasr_executable=str(payload.get("crispasr_executable") or ""),
            progress_callback=scaled_progress_callback(progress, 0.05, 0.85),
            cancel_event=cancel_event,
        )
        usage_id = record_cost(transcription_result)
        if caption_artifact is not None:
            return transcribe_media_edit_with_caption(
                alignment,
                session_id=session_id,
                source_artifact=source_artifact,
                caption_artifact=caption_artifact,
                transcription_result=transcription_result,
                submitted_settings=submitted_settings,
                progress=progress,
                cancel_event=cancel_event,
            )
        output_path = Path(transcription_result.srt_path)
        progress(0.9, "Registering transcription")
        if cancel_event.is_set():
            raise ProcessCancelled("Transcription cancelled before publication.")
        requested_language = str(
            submitted_settings.get("original_language")
            or submitted_settings.get("stt_language")
            or "auto"
        )
        resolved_language = str(getattr(transcription_result, "resolved_language", "") or "")
        output_language = (
            resolved_language
            if resolved_language.lower() not in {"", "auto", "und", "unknown"}
            else requested_language
        )
        routing = dict(getattr(transcription_result, "routing", {}) or {})
        raw_check = routing.get("language_check")
        language_check = (
            {key: raw_check.get(key) for key in ("used", "heard", "share", "message")}
            if isinstance(raw_check, dict)
            else None
        )
        words_path = Path(transcription_result.word_timestamps_path)
        transcript = load_transcript(words_path)
        shared = {
            "language": output_language,
            "requested_language": requested_language,
            "stt_routing": routing,
            "requested_settings": redact_inline_secrets(submitted_settings),
        }
        # Everything that takes time comes before the database is locked.
        captions = parse_srt(output_path.read_text(encoding="utf-8-sig"), infer_speakers=False)
        prepared = self.artifacts.prepare_registration(output_path, settings=submitted_settings)
        prepared_words = self.artifacts.prepare_registration(
            words_path,
            settings={
                **submitted_settings,
                "stt_engine": transcription_result.engine,
                "stt_compute_backend": transcription_result.compute_backend,
            },
        )
        with self.database.immediate_session() as session:
            # A worker that lost its job must not replace what the next one has made.
            require_job_lease(session)
            artifact = self.artifacts.register_in_session(
                session,
                output_path,
                kind="srt",
                role="transcription",
                session_id=session_id,
                parent_ids=[source_artifact.id],
                metadata={
                    "engine": transcription_result.engine,
                    "model": transcription_result.engine,
                    "model_quantization": str(
                        submitted_settings.get("stt_model_quantization") or "f16"
                    ),
                    "compute_backend": transcription_result.compute_backend,
                    **shared,
                },
                _prepared=prepared,
            )
            timing_artifact = self.artifacts.register_in_session(
                session,
                words_path,
                kind="json",
                role="word_timestamps",
                session_id=session_id,
                parent_ids=[source_artifact.id, artifact.id],
                metadata=shared,
                _prepared=prepared_words,
            )
            _document_id, revision_id = store_srt_document_in_session(
                session,
                session_id,
                artifact,
                artifact,
                "transcription",
                captions,
                [],
                [],
                language=output_language or None,
            )
            word_count = store_timed_words_in_session(session, revision_id, transcript)
            session.flush()
            speakers = {
                name.casefold()
                for name in session.scalars(
                    select(Segment.speaker)
                    .where(Segment.revision_id == revision_id, Segment.speaker.is_not(None))
                    .distinct()
                )
                if name
            }
            artifact.metadata_json = {
                **artifact.metadata_json,
                "has_speaker_metadata": bool(speakers),
                "speaker_count": len(speakers),
            }
            if usage_id:
                session.get_one(UsageEvent, usage_id).artifact_id = artifact.id
            if cancel_event.is_set():
                raise ProcessCancelled("Transcription cancelled before publication.")
        progress(1.0, "Transcription ready")
        return {
            "artifact_id": artifact.id,
            "path": artifact.relative_path,
            "word_timestamps_artifact_id": timing_artifact.id,
            "word_timestamps_path": timing_artifact.relative_path,
            "word_count": word_count,
            "speaker_count": len(speakers),
            "revision_id": revision_id,
            "overlaps_clamped": int(getattr(transcription_result, "overlaps_clamped", 0) or 0),
            "overlaps_unresolved": int(
                getattr(transcription_result, "overlaps_unresolved", 0) or 0
            ),
            "language_check": language_check,
        }

    def _attached_captions(self, session_id: str) -> Artifact | None:
        """Return the current caption attachment for a media-edit session."""

        with self.database.session() as session:
            record = session.get(SessionRecord, session_id)
            if record is None or record.workflow_kind != "media_edit":
                return None
            artifact = session.scalar(
                select(Artifact)
                .join(SourceAsset, SourceAsset.artifact_id == Artifact.id)
                .join(SessionSource, SessionSource.source_asset_id == SourceAsset.id)
                .where(
                    SessionSource.session_id == session_id,
                    SessionSource.role == "transcript",
                    SessionSource.is_current.is_(True),
                    SourceAsset.state == "current",
                    Artifact.state == "current",
                )
                .order_by(SessionSource.updated_at.desc(), SessionSource.id.desc())
            )
            if artifact is not None:
                session.expunge(artifact)
            return artifact

    def _record_cost(self, session_id: str, job_id: str, result: Any) -> str | None:
        try:
            usage = load_transcript(result.word_timestamps_path).metadata.get("usage")
        except TranscriptFormatError:
            # Whoever needs the words says so, with what was heard kept as evidence.
            return None
        return record_transcription(self.database, session_id, job_id, result, usage)


def media_edit_token_count(text: str) -> int:
    """Count authoritative lexical tokens using media-edit normalization."""

    return sum(
        bool(
            "".join(
                character
                for character in unicodedata.normalize("NFKC", token).casefold()
                if character.isalnum()
            )
        )
        for token in re.findall(r"\S+", text)
    )
