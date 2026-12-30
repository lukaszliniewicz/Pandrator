"""Transcribe a recording, or align the captions that a person attached to it."""

from __future__ import annotations

import re
import unicodedata
from pathlib import Path

from sqlalchemy import select

from pandrator.runtime import DataPaths

from ..artifacts.artifacts import ArtifactService
from ..artifacts.stage_files import StageFiles
from ..credentials.credentials import hydrate_stt_settings, redact_inline_secrets
from ..db.database import Database
from ..db.models import Artifact, SessionRecord, SessionSource, SourceAsset
from ..jobs.stage_progress import scaled_progress_callback
from ..subtitles.subtitle_records import SubtitleRecords
from .workflow_caption_alignment import (
    CaptionAlignmentContext,
    transcribe_media_edit_with_caption,
    transcribe_media_edit_with_ctc,
)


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
        from pandrator.logic.cancellable_process import ProcessCancelled
        from pandrator.logic.dubbing.transcription import (
            transcribe_source_file_with_metadata,
        )

        session_id = str(payload.get("session_id") or "")
        source_artifact, source_path = self.files.resolve_input(
            str(payload.get("source_artifact_id") or "")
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
                self._alignment(),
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
        session_dir = self.files.operation_dir(session_id, "transcribe")
        transcription_result = transcribe_source_file_with_metadata(
            session_dir,
            source_path,
            runtime_settings,
            ffmpeg_executable=str(payload.get("ffmpeg_executable") or "ffmpeg"),
            crispasr_executable=str(payload.get("crispasr_executable") or ""),
            progress_callback=scaled_progress_callback(progress, 0.05, 0.85),
            cancel_event=cancel_event,
        )
        if caption_artifact is not None:
            return transcribe_media_edit_with_caption(
                self._alignment(),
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
        artifact = self.artifacts.register(
            output_path,
            kind="srt",
            role="transcription_candidate",
            session_id=session_id,
            parent_ids=[source_artifact.id],
            settings=dict(payload.get("settings") or {}),
            metadata={
                "engine": transcription_result.engine,
                "model": transcription_result.engine,
                "model_quantization": str(
                    (payload.get("settings") or {}).get("stt_model_quantization") or "f16"
                ),
                "compute_backend": transcription_result.compute_backend,
                "language": output_language,
                "requested_language": requested_language,
                "stt_routing": routing,
                "requested_settings": redact_inline_secrets(submitted_settings),
            },
        )
        timing_artifact = self.artifacts.register(
            Path(transcription_result.word_timestamps_path),
            kind="json",
            role="word_timestamps",
            session_id=session_id,
            parent_ids=[source_artifact.id, artifact.id],
            settings={
                **dict(payload.get("settings") or {}),
                "stt_engine": transcription_result.engine,
                "stt_compute_backend": transcription_result.compute_backend,
            },
            metadata={
                "language": output_language,
                "requested_language": requested_language,
                "stt_routing": routing,
                "requested_settings": redact_inline_secrets(submitted_settings),
            },
        )
        _document_id, revision_id = self.subtitles.store_srt_document(
            session_id,
            artifact,
            "transcription",
            language=output_language or None,
        )
        word_count = self.subtitles.store_timed_words(
            revision_id, Path(transcription_result.word_timestamps_path)
        )
        speaker_by_subtitle = self.subtitles.speaker_map(artifact, output_path)
        with self.database.session() as session:
            managed = session.get(Artifact, artifact.id)
            if managed is not None:
                speakers = {speaker.casefold() for speaker in speaker_by_subtitle.values()}
                managed.metadata_json = {
                    **(managed.metadata_json or {}),
                    "has_speaker_metadata": bool(speakers),
                    "speaker_count": len(speakers),
                }
        if cancel_event.is_set():
            raise ProcessCancelled("Transcription cancelled before publication.")
        stored_artifact, _ = self.artifacts.resolve(artifact.id)
        artifact = self.artifacts.register(
            output_path,
            kind="srt",
            role="transcription",
            session_id=session_id,
            parent_ids=[source_artifact.id],
            settings=submitted_settings,
            metadata=stored_artifact.metadata_json,
        )
        progress(1.0, "Transcription ready")
        return {
            "artifact_id": artifact.id,
            "path": artifact.relative_path,
            "word_timestamps_artifact_id": timing_artifact.id,
            "word_timestamps_path": timing_artifact.relative_path,
            "word_count": word_count,
            "speaker_count": len({speaker.casefold() for speaker in speaker_by_subtitle.values()}),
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

    def _alignment(self) -> CaptionAlignmentContext:
        return CaptionAlignmentContext(
            artifacts=self.artifacts,
            _operation_dir=self.files.operation_dir,
            _store_srt_document=self.subtitles.store_srt_document,
            _store_timed_words=self.subtitles.store_timed_words,
            _media_edit_token_count=media_edit_token_count,
        )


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
