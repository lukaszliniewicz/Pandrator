"""Passive external whole-document speech-text optimisation dispatch."""

from __future__ import annotations

import hashlib
import json
import secrets
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import case, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from pandrator.logic.dubbing.srt_utils import compose_srt, parse_srt
from pandrator.logic.speaker_labels import strip_matching_speaker_label
from pandrator.logic.speech_annotation_spans import (
    dialogue_spans_to_xml,
    source_text_sha256,
)
from pandrator.logic.speech_markup import (
    assert_authored_markup_preserved,
    parse_speech_markup,
)
from pandrator.logic.text_pieces import TextPiece, cut_text, join_pieces, pieces_from_spans

from ..artifacts.artifact_selection import ROLE_TO_STAGE
from ..artifacts.artifacts import ArtifactService, sha256_file
from ..cast.generation_cast_runtime import remap_markup
from ..cast.generation_controls import (
    RevisionConflict,
    get_generation_controls,
    merge_character_proposals,
)
from ..cast.speech_structure_policy import assert_structural_annotation
from ..db.database import Database
from ..db.models import (
    FINAL_DISPATCH_RUN_STATUSES,
    Artifact,
    Document,
    DocumentRevision,
    Segment,
    SegmentLineage,
    SessionRecord,
    SessionSource,
    SessionStageSelection,
    SourceAsset,
    SpeechOptimizationDispatchBatch,
    SpeechOptimizationDispatchRun,
    utcnow,
)
from ..db.temporal_overlap import overlap_indexes
from ..jobs.dispatch_termination import require_active_editing_run, require_run_not_withdrawn
from ..jobs.review_holds import require_no_live_review_holds
from ..settings.guest_choices import require_guest_markup
from ..subtitles.subtitle_sources import labels_left_in_text
from .dispatch import DispatchError
from .dispatch_conflicts import end_changed_run, fail_run, why_it_ended
from .dispatch_context import (
    context_capsule_for_wave,
    execution_policy,
    normalize_context_capsule,
    normalize_context_delta,
    store_context_delta,
    wave_bounds,
)

_SOURCE_ROLES_BY_WORKFLOW = {
    "audiobook": ("prepared_text", "clean_text", "upload"),
    "voiceover": ("translation", "correction", "transcription", "upload"),
    "media_edit": (
        "translation",
        "correction",
        "media_edit_subtitles",
    ),
}
_SUPPORTED_SUFFIXES = frozenset({".srt", ".json", ".txt"})


def _canonical_hash(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _response_hash(value: Any) -> str:
    if isinstance(value, str):
        return hashlib.sha256(value.encode("utf-8")).hexdigest()
    return _canonical_hash(value)


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _active_lease(value: datetime | None, now: datetime) -> bool:
    expires_at = _aware(value)
    return expires_at is not None and expires_at > now


def _expired_lease(value: datetime | None, now: datetime) -> bool:
    expires_at = _aware(value)
    return expires_at is not None and expires_at <= now


def _clean_text(value: object) -> str:
    return str(value or "").strip()


def _read_exact(path: Path) -> str:
    """The file's text with its line ends as they are."""
    return path.read_bytes().decode("utf-8-sig")


def _text_settings(source: Artifact, char_limit: int) -> dict[str, Any]:
    """By which rule a plain-text source is cut into units.

    Markup saved by an earlier run is numbered by that run's units: the whole
    text before paragraphs, afterwards the places it recorded.
    """
    metadata = source.metadata_json or {}
    rule: dict[str, Any] = {"text_units": "paragraphs", "text_unit_limit": char_limit}
    if metadata.get("speech_markup"):
        if metadata.get("text_units") != "paragraphs":
            return {}
        if metadata.get("text_unit_spans"):
            rule["text_unit_spans"] = metadata["text_unit_spans"]
    return rule


def _text_pieces(path: Path, settings: dict[str, Any]) -> list[TextPiece]:
    """The units of a plain-text source cut by paragraphs, in their order."""
    text = _read_exact(path)
    spans = settings.get("text_unit_spans")
    if spans:
        return pieces_from_spans(text, spans)
    return cut_text(text, int(settings["text_unit_limit"]))


def _time_bounds(items: Iterable[Any]) -> list[tuple[int, int]]:
    """Times for ``overlap_indexes``; an item without them overlaps nothing."""
    return [
        (0, 0)
        if item.start_ms is None or item.end_ms is None
        else (int(item.start_ms), int(item.end_ms))
        for item in items
    ]


def _speakers_by_time(items: list[Any], segments: list[Any]) -> list[str]:
    """Each item's speaker: its own, or that of the segment it overlaps most.

    A stored SRT carries no speaker labels, so diarisation would be lost
    unless the revision's own segments supply it.
    """
    item_bounds, segment_bounds = _time_bounds(items), _time_bounds(segments)
    if item_bounds == segment_bounds:
        # The same cues. Two that are shown at once are told apart by position.
        return [
            _clean_text(item.speaker) or _clean_text(segment.speaker)
            for item, segment in zip(items, segments, strict=True)
        ]
    speakers = []
    for item, (start, end), indexes in zip(
        items, item_bounds, overlap_indexes(segment_bounds, item_bounds), strict=True
    ):
        speaker = _clean_text(item.speaker)
        if not speaker and indexes:
            closest = max(
                indexes,
                key=lambda index: (
                    min(end, segment_bounds[index][1]) - max(start, segment_bounds[index][0])
                ),
            )
            speaker = _clean_text(segments[closest].speaker)
        speakers.append(speaker)
    return speakers


def _json_source_text(row: object) -> str:
    if not isinstance(row, dict):
        return str(row)
    return str(
        row.get("source_text")
        or row.get("text")
        or row.get("processed_sentence")
        or row.get("original_sentence")
        or ""
    )


def _json_speech_xml(row: object) -> str | None:
    """Read supplied markup without discarding unrelated source JSON fields."""

    if not isinstance(row, dict):
        return None
    direct = row.get("speech_xml")
    if isinstance(direct, str) and direct:
        return direct
    plan = row.get("speech_plan")
    if isinstance(plan, dict):
        nested = plan.get("speech_xml")
        if isinstance(nested, str) and nested:
            return nested
    return None


def _partition_units(
    units: list[dict[str, Any]],
    *,
    char_limit: int,
    max_units: int,
) -> list[list[dict[str, Any]]]:
    batches: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_chars = 0
    for unit in units:
        unit_chars = len(str(unit.get("text") or ""))
        if current and (len(current) >= max_units or current_chars + unit_chars > char_limit):
            batches.append(current)
            current = []
            current_chars = 0
        current.append(unit)
        current_chars += unit_chars
    if current:
        batches.append(current)
    return batches


class SpeechOptimizationDispatchRunService:
    """Persistence and validation for provider-free speech-text optimisation."""

    def __init__(
        self,
        database: Database,
        artifacts: ArtifactService,
        session_dir_resolver,
    ) -> None:
        self.database = database
        self.artifacts = artifacts
        self.session_dir_resolver = session_dir_resolver

    @staticmethod
    def _run_payload(run: SpeechOptimizationDispatchRun) -> dict[str, Any]:
        settings = dict(run.settings_json or {})
        execution_mode, max_parallel_batches = execution_policy(settings)
        return {
            "id": run.id,
            "session_id": run.session_id,
            "kind": "speech_optimization",
            "output_role": "tts_optimized",
            "source_artifact_id": run.source_artifact_id,
            "source_state": run.source_state,
            "source_content_hash": run.source_content_hash,
            "source_format": run.source_format,
            "language": run.language,
            "voice_language": run.voice_language,
            "tts_service": run.tts_service,
            "instructions": str(settings.get("instructions") or ""),
            "char_limit": int(settings.get("char_limit") or 20_000),
            "max_units_per_batch": int(settings.get("max_units_per_batch") or 100),
            "context_before": int(
                4 if settings.get("context_before") is None else settings["context_before"]
            ),
            "context_after": int(
                2 if settings.get("context_after") is None else settings["context_after"]
            ),
            "include_timing": bool(settings.get("include_timing", True)),
            "annotation_mode": str(settings.get("annotation_mode") or "off"),
            "annotation_only": bool(settings.get("annotation_only", False)),
            "execution_mode": execution_mode,
            "max_parallel_batches": max_parallel_batches,
            "status": run.status,
            "batch_count": run.batch_count,
            "total_batches": run.batch_count,
            "completed_batch_count": run.completed_batch_count,
            "accepted_batch_count": run.completed_batch_count,
            "remaining_batch_count": max(0, run.batch_count - run.completed_batch_count),
            "result_artifact_id": run.result_artifact_id,
            "final_artifact_id": run.result_artifact_id,
            "result_revision_id": run.result_revision_id,
            "error_code": run.error_code,
            "error_message": run.error_message,
            "created_at": run.created_at.isoformat(),
            "updated_at": run.updated_at.isoformat(),
        }

    @classmethod
    def _run_detail_payload(
        cls,
        run: SpeechOptimizationDispatchRun,
        batches: list[SpeechOptimizationDispatchBatch],
    ) -> dict[str, Any]:
        payload = cls._run_payload(run)
        payload["batches"] = [
            {
                "id": batch.id,
                "batch_ordinal": batch.ordinal + 1,
                "status": batch.status,
                "lease_expires_at": _iso(batch.lease_expires_at),
                "accepted_at": _iso(batch.accepted_at),
            }
            for batch in batches
        ]
        return payload

    def list_runs(
        self,
        session_id: str,
        *,
        limit: int = 50,
        db_session: Session | None = None,
    ) -> list[dict[str, Any]]:
        if db_session is not None:
            runs = list(
                db_session.scalars(
                    select(SpeechOptimizationDispatchRun)
                    .where(SpeechOptimizationDispatchRun.session_id == session_id)
                    .order_by(
                        SpeechOptimizationDispatchRun.created_at.desc(),
                        SpeechOptimizationDispatchRun.id.desc(),
                    )
                    .limit(max(1, min(int(limit), 100)))
                ).all()
            )
            return [self._run_payload(run) for run in runs]
        with self.database.session() as session:
            return self.list_runs(session_id, limit=limit, db_session=session)

    def get(self, run_id: str, *, db_session: Session | None = None) -> dict[str, Any]:
        if db_session is not None:
            run = db_session.get(SpeechOptimizationDispatchRun, run_id)
            if run is None:
                raise DispatchError("not_found", "Speech-optimisation dispatch run not found.", 404)
            batches = list(
                db_session.scalars(
                    select(SpeechOptimizationDispatchBatch)
                    .where(SpeechOptimizationDispatchBatch.dispatch_run_id == run.id)
                    .order_by(SpeechOptimizationDispatchBatch.ordinal)
                ).all()
            )
            return self._run_detail_payload(run, batches)
        with self.database.session() as session:
            return self.get(run_id, db_session=session)

    def _load_source(
        self,
        session: Session,
        *,
        session_id: str,
        workflow_kind: str,
        source_artifact_id: str | None,
    ) -> tuple[Artifact, Path, str]:
        eligible_roles = _SOURCE_ROLES_BY_WORKFLOW[workflow_kind]
        if source_artifact_id:
            artifact = session.get(Artifact, source_artifact_id)
            if artifact is None or (
                artifact.session_id != session_id
                and not self._is_attached_source(
                    session,
                    session_id=session_id,
                    artifact_id=artifact.id,
                )
            ):
                raise DispatchError("not_found", "Source artifact not found.", 404)
            if artifact.role not in eligible_roles:
                raise DispatchError(
                    "ineligible_source",
                    "The selected file is not an eligible speech-text source "
                    f"for a {workflow_kind} project.",
                    422,
                )
        else:
            candidates = list(
                session.scalars(
                    select(Artifact)
                    .where(
                        Artifact.session_id == session_id,
                        Artifact.role.in_(eligible_roles),
                        Artifact.state == "current",
                    )
                    .order_by(
                        case(
                            {role: index for index, role in enumerate(eligible_roles)},
                            value=Artifact.role,
                            else_=99,
                        ),
                        Artifact.created_at.desc(),
                        Artifact.id.desc(),
                    )
                ).all()
            )
            attached = list(
                session.scalars(
                    select(Artifact)
                    .join(SourceAsset, SourceAsset.artifact_id == Artifact.id)
                    .join(
                        SessionSource,
                        SessionSource.source_asset_id == SourceAsset.id,
                    )
                    .where(
                        SessionSource.session_id == session_id,
                        SessionSource.is_current.is_(True),
                        SourceAsset.state == "current",
                        Artifact.role.in_(eligible_roles),
                        Artifact.state == "current",
                    )
                    .order_by(Artifact.created_at.desc(), Artifact.id.desc())
                ).all()
            )
            known_ids = {candidate.id for candidate in candidates}
            candidates.extend(candidate for candidate in attached if candidate.id not in known_ids)
            role_priority = {role: index for index, role in enumerate(eligible_roles)}
            candidates.sort(
                key=lambda candidate: (
                    role_priority.get(candidate.role, 99),
                    -candidate.created_at.timestamp(),
                    candidate.id,
                )
            )
            artifact = next(
                (
                    candidate
                    for candidate in candidates
                    if Path(candidate.relative_path).suffix.lower() in _SUPPORTED_SUFFIXES
                ),
                None,
            )
            if artifact is None:
                raise DispatchError(
                    "source_not_found",
                    "No current SRT, JSON, or TXT speech-text source was found. "
                    "Prepare or transcribe the source first, or select an eligible "
                    "artifact explicitly.",
                    422,
                )
        if artifact.state == "deleted":
            raise DispatchError("source_deleted", "The source artifact was deleted.", 409)
        if not artifact.content_hash:
            raise DispatchError(
                "source_hash_missing", "The source artifact has no content hash.", 409
            )
        try:
            path = self.artifacts.paths.managed_path(artifact.relative_path)
            actual_hash = sha256_file(path)
        except (OSError, ValueError) as error:
            raise DispatchError(
                "source_unavailable",
                "The source artifact content is unavailable.",
                409,
                retryable=True,
            ) from error
        if actual_hash != artifact.content_hash:
            raise DispatchError(
                "source_changed",
                "The source artifact content no longer matches its stored hash.",
                409,
            )
        suffix = path.suffix.lower()
        if suffix not in _SUPPORTED_SUFFIXES:
            raise DispatchError(
                "unsupported_source_format",
                "Passive speech optimisation supports SRT, JSON, and TXT sources.",
                422,
            )
        return artifact, path, suffix.removeprefix(".")

    @staticmethod
    def _is_attached_source(
        session: Session,
        *,
        session_id: str,
        artifact_id: str,
    ) -> bool:
        return (
            session.scalar(
                select(SessionSource.id)
                .join(
                    SourceAsset,
                    SourceAsset.id == SessionSource.source_asset_id,
                )
                .where(
                    SessionSource.session_id == session_id,
                    SessionSource.is_current.is_(True),
                    SourceAsset.state == "current",
                    SourceAsset.artifact_id == artifact_id,
                )
                .limit(1)
            )
            is not None
        )

    @staticmethod
    def _revision_segments(session: Session, source: Artifact) -> list[Segment]:
        """The stored revision behind an SRT artifact, whose speakers it keeps."""

        revision_id = _clean_text((source.metadata_json or {}).get("revision_id"))
        if not revision_id:
            return []
        return list(
            session.scalars(
                select(Segment).where(Segment.revision_id == revision_id).order_by(Segment.ordinal)
            ).all()
        )

    @staticmethod
    def _source_units(
        path: Path,
        source_format: str,
        *,
        language: str,
        include_timing: bool,
        speaker_segments: list[Any] | None = None,
        labels_in_text: bool = False,
        text_settings: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        try:
            if source_format == "srt":
                segments = parse_srt(
                    path.read_text(encoding="utf-8-sig"), infer_speakers=labels_in_text
                )
                units = []
                speakers = _speakers_by_time(segments, speaker_segments or [])
                for ordinal, (segment, speaker) in enumerate(
                    zip(segments, speakers, strict=True), start=1
                ):
                    text = _clean_text(strip_matching_speaker_label(segment.text, speaker))
                    if not text:
                        continue
                    unit: dict[str, Any] = {
                        "unit_id": ordinal,
                        "text": text,
                        "language": language,
                        "speaker": speaker or None,
                    }
                    if include_timing:
                        unit["timing"] = {
                            "start_ms": int(segment.start_ms),
                            "end_ms": int(segment.end_ms),
                            "duration_ms": int(segment.end_ms - segment.start_ms),
                        }
                    units.append(unit)
                return units
            if source_format == "json":
                rows = json.loads(path.read_text(encoding="utf-8-sig"))
                if not isinstance(rows, list):
                    raise DispatchError(
                        "source_invalid",
                        "Speech-optimisation JSON must contain a list of units.",
                        422,
                    )
                units = []
                for ordinal, row in enumerate(rows, start=1):
                    text = _clean_text(_json_source_text(row))
                    if not text:
                        continue
                    row_language = _clean_text(row.get("language")) if isinstance(row, dict) else ""
                    json_unit: dict[str, Any] = {
                        "unit_id": ordinal,
                        "text": text,
                        "language": row_language or language,
                        "speaker": (
                            _clean_text(row.get("speaker")) or None
                            if isinstance(row, dict)
                            else None
                        ),
                    }
                    speech_xml = _json_speech_xml(row)
                    if speech_xml is not None:
                        json_unit["speech_xml"] = speech_xml
                    units.append(json_unit)
                return units
            if text_settings:
                texts = [p.text for p in _text_pieces(path, text_settings) if p.text]
                return [
                    {"unit_id": ordinal, "text": text, "language": language}
                    for ordinal, text in enumerate(texts, start=1)
                ]
            text = path.read_text(encoding="utf-8-sig")
            return (
                [{"unit_id": 1, "text": text.strip(), "language": language}] if text.strip() else []
            )
        except DispatchError:
            raise
        except (json.JSONDecodeError, OSError, TypeError, ValueError) as error:
            raise DispatchError(
                "source_invalid",
                f"The speech-optimisation source cannot be read: {error}",
                422,
            ) from error

    @staticmethod
    def _selection_snapshot(
        session: Session,
        session_id: str,
        stage_keys: set[str],
    ) -> dict[str, dict[str, Any]]:
        snapshot: dict[str, dict[str, Any]] = {}
        for stage_key in sorted(stage_keys):
            row = session.get(SessionStageSelection, (session_id, stage_key))
            snapshot[stage_key] = {
                "exists": row is not None,
                "artifact_id": row.artifact_id if row is not None else None,
                "revision": int(row.revision) if row is not None else 0,
            }
        return snapshot

    def create_in_session(
        self,
        session: Session,
        *,
        session_id: str,
        source_artifact_id: str | None,
        language: str | None,
        voice_language: str | None,
        tts_service: str | None,
        instructions: str,
        char_limit: int,
        max_units_per_batch: int,
        context_before: int,
        context_after: int,
        include_timing: bool,
        annotation_mode: str = "off",
        annotation_only: bool = False,
        execution_mode: str = "serial",
        max_parallel_batches: int = 1,
        context_capsule: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        annotation_mode = str(annotation_mode or "off").strip().lower()
        if annotation_mode not in {"off", "dialogue", "speakers"}:
            raise DispatchError(
                "invalid_annotation_mode",
                "annotation_mode must be off, dialogue, or speakers.",
                422,
            )
        record = session.get(SessionRecord, session_id)
        if record is None or record.trashed_at is not None:
            raise DispatchError("not_found", "Project not found.", 404)
        require_no_live_review_holds(session, session_id)
        if record.workflow_kind not in {"audiobook", "voiceover", "media_edit"}:
            raise DispatchError(
                "ineligible_session",
                "Speech optimisation requires an audiobook, voiceover, or media-edit project.",
                422,
            )
        source, source_path, source_format = self._load_source(
            session,
            session_id=session_id,
            workflow_kind=record.workflow_kind,
            source_artifact_id=source_artifact_id,
        )
        if (
            record.workflow_kind == "audiobook"
            and annotation_mode in {"speakers", "dialogue"}
            and (source.role != "prepared_text" or source_format != "json")
        ):
            raise DispatchError(
                "structured_speech_source_required",
                "Audiobook speaker or dialogue annotations require a prepared_text "
                "JSON artifact. Run prepare_text first, then select its prepared_text "
                "JSON artifact.",
                422,
            )
        selected_language = (
            _clean_text(language)
            or _clean_text((source.metadata_json or {}).get("language"))
            or (
                _clean_text(record.target_language)
                if source.role == "translation"
                else _clean_text(record.source_language)
            )
            or "auto"
        )
        selected_voice_language = _clean_text(voice_language) or selected_language
        selected_service = _clean_text(tts_service) or None
        text_settings = _text_settings(source, int(char_limit)) if source_format == "txt" else {}
        units = self._source_units(
            source_path,
            source_format,
            language=selected_language,
            include_timing=bool(include_timing),
            speaker_segments=self._revision_segments(session, source),
            labels_in_text=labels_left_in_text(source),
            text_settings=text_settings,
        )
        saved_markup = (source.metadata_json or {}).get("speech_markup") or {}
        if not isinstance(saved_markup, dict):
            saved_markup = {}
        character_dictionary: list[dict[str, Any]] | None = None
        if any(unit.get("speech_xml") or saved_markup.get(str(unit["unit_id"])) for unit in units):
            character_dictionary = list(
                get_generation_controls(session, session_id).get("characters") or []
            )
        for unit in units:
            xml = saved_markup.get(str(unit["unit_id"]))
            if xml and not unit.get("speech_xml"):
                unit["speech_xml"] = xml
            if isinstance(unit.get("speech_xml"), str):
                try:
                    unit["speech_xml"] = remap_markup(
                        unit["speech_xml"],
                        str(unit["unit_id"]),
                        str(unit.get("text") or ""),
                        character_dictionary or [],
                    )
                except (TypeError, ValueError) as error:
                    raise DispatchError(
                        "invalid_speech_markup",
                        f"Source unit {unit['unit_id']} speech_xml does not match its clean text "
                        f"or current character dictionary; revise the clean text before annotation "
                        f"or use annotation_only: {error}",
                        422,
                    ) from error
        if not units:
            raise DispatchError(
                "source_empty",
                "The source contains no non-empty speech-text units.",
                422,
            )
        batches = _partition_units(
            units,
            char_limit=int(char_limit),
            max_units=int(max_units_per_batch),
        )
        execution_settings = {
            "execution_mode": str(execution_mode or "serial").strip().lower(),
            "max_parallel_batches": int(max_parallel_batches),
        }
        execution_mode, max_parallel_batches = execution_policy(execution_settings)
        normalized_capsule = normalize_context_capsule(context_capsule)
        settings = {
            "instructions": str(instructions or ""),
            "char_limit": int(char_limit),
            "max_units_per_batch": int(max_units_per_batch),
            "context_before": int(context_before),
            "context_after": int(context_after),
            "include_timing": bool(include_timing),
            "annotation_mode": str(annotation_mode or "off").strip().lower(),
            "annotation_only": bool(annotation_only),
            "execution_mode": execution_mode,
            "max_parallel_batches": max_parallel_batches,
            "context_capsule": normalized_capsule,
            "context_deltas": {},
            **text_settings,
        }
        stage_keys = {"optimize_tts"}
        source_stage = ROLE_TO_STAGE.get(source.role)
        if source_stage:
            stage_keys.add(source_stage)
        selection_snapshot = self._selection_snapshot(session, session_id, stage_keys)
        output_head = session.scalar(
            select(Artifact)
            .where(
                Artifact.session_id == session_id,
                Artifact.role == "tts_optimized",
                Artifact.state == "current",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        )
        semantic_input = {
            "kind": "speech_optimization",
            "session_id": session_id,
            "source_artifact_id": source.id,
            "source_content_hash": source.content_hash,
            "source_format": source_format,
            "language": selected_language,
            "voice_language": selected_voice_language,
            "tts_service": selected_service,
            "settings": settings,
            "selection_snapshot": selection_snapshot,
            "batches": batches,
        }
        run = SpeechOptimizationDispatchRun(
            session_id=session_id,
            source_artifact_id=source.id,
            source_state=source.state,
            source_content_hash=str(source.content_hash),
            source_format=source_format,
            language=selected_language,
            voice_language=selected_voice_language,
            tts_service=selected_service,
            settings_json=settings,
            selection_snapshot_json=selection_snapshot,
            input_hash=_canonical_hash(semantic_input),
            output_head_artifact_id=output_head.id if output_head else None,
            status="ready",
            batch_count=len(batches),
            completed_batch_count=0,
        )
        session.add(run)
        session.flush()
        for ordinal, batch_units in enumerate(batches):
            packet = {"units": batch_units}
            session.add(
                SpeechOptimizationDispatchBatch(
                    dispatch_run_id=run.id,
                    ordinal=ordinal,
                    input_json=packet,
                    input_hash=_canonical_hash(packet),
                    status="ready",
                )
            )
        session.flush()
        return self._run_payload(run)

    @staticmethod
    def _boundary_unit(unit: dict[str, Any]) -> dict[str, Any]:
        result = {
            "text": str(unit.get("text") or ""),
            "language": str(unit.get("language") or "auto"),
            "speaker": unit.get("speaker") or None,
        }
        if unit.get("speech_xml") is not None:
            result["speech_xml"] = str(unit["speech_xml"])
        return result

    def _claim_response(
        self,
        run: SpeechOptimizationDispatchRun,
        batch: SpeechOptimizationDispatchBatch,
        batches: list[SpeechOptimizationDispatchBatch],
        generation_controls: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        settings = dict(run.settings_json or {})
        annotation_mode = str(settings.get("annotation_mode") or "off")
        annotation_only = bool(settings.get("annotation_only", False))
        execution_mode, max_parallel_batches = execution_policy(settings)
        wave_index, wave_start, wave_end = wave_bounds(batch.ordinal, settings)
        wave_batch_count = max(
            0,
            min(
                max_parallel_batches,
                sum(1 for item in batches if wave_start <= item.ordinal < wave_end),
            ),
        )
        units = [dict(item) for item in (batch.input_json or {}).get("units") or []]
        span_unit_ids = [
            int(item["unit_id"])
            for item in units
            if annotation_only and annotation_mode != "off" and item.get("speech_xml") is None
        ]
        raw_before = settings.get("context_before")
        raw_after = settings.get("context_after")
        context_before = max(0, min(20, int(4 if raw_before is None else raw_before)))
        context_after = max(0, min(20, int(2 if raw_after is None else raw_after)))
        previous_output: list[dict[str, Any]] = []
        previous_source: list[dict[str, Any]] = []
        if context_before and batch.ordinal > 0:
            previous = batches[batch.ordinal - 1]
            _previous_wave, previous_wave_start, previous_wave_end = wave_bounds(
                previous.ordinal,
                settings,
            )
            same_parallel_wave = (
                execution_mode == "parallel"
                and wave_start == previous_wave_start
                and previous.ordinal < previous_wave_end
            )
            if same_parallel_wave:
                previous_units = (previous.input_json or {}).get("units") or []
                previous_source = [
                    self._boundary_unit(dict(item))
                    for item in list(previous_units)[-context_before:]
                ]
            elif previous.status == "completed":
                previous_output = [
                    {
                        "text": str(item.get("text") or ""),
                        "language": str(item.get("language") or run.language),
                        "speaker": item.get("speaker") or None,
                        **(
                            {"speech_xml": str(item["speech_xml"])}
                            if item.get("speech_xml") is not None
                            else {}
                        ),
                    }
                    for item in list(previous.normalized_output_json or [])[-context_before:]
                ]
        following_source: list[dict[str, Any]] = []
        if context_after and batch.ordinal + 1 < len(batches):
            following = (batches[batch.ordinal + 1].input_json or {}).get("units") or []
            following_source = [
                self._boundary_unit(dict(item)) for item in list(following)[:context_after]
            ]
        custom_instructions = str(settings.get("instructions") or "").strip()
        instructions = (
            "Optimise each actionable text unit for natural, intelligible speech "
            "synthesis while preserving its meaning, language, tone, and factual "
            "content. Expand or verbalise abbreviations, numerals, symbols, and "
            "difficult written forms only when that improves spoken delivery; fix "
            "clear speech-affecting punctuation, spelling, or OCR defects. Do not "
            "translate, summarize, censor, merge, split, omit, reorder, or invent "
            "content. Return every supplied unit_id exactly once, with unchanged text "
            "when no improvement is warranted. Context entries are read-only and must "
            "not appear in the result. Use delegation.context_capsule as read-only "
            "shared context. Return newly learned supported metadata only in the "
            "outer context_delta object, never inside result items."
        )
        instructions += (
            "\nPreserve supplied speech_xml markup when present; never put markup "
            "into the spoken text field. "
            f"annotation_mode={annotation_mode!r}; annotation_only={annotation_only!r}."
        )
        instructions += (
            ' XML uses <segment id="UNIT_ID" boundary_after="dialogue_turn">'
            '<dialogue><speaker ref="CHARACTER_ID">spoken words</speaker></dialogue></segment>.'
            " Optional boundaries: continuation, dialogue_turn, paragraph, scene, chapter."
            " Narration remains outside dialogue or in <narrator>. Unnamed voices may use"
            ' <speaker g="male|female|androgynous|unspecified">. Names and aliases resolve'
            " through the supplied character_dictionary. Do not assign locked/status."
            " <ins>, <em>, <pace>, <cadence>, <emphasis> are nonspoken scope metadata;"
            " <span> scopes a phrase. Preserve existing authored controls. Do not indent mixed text,"
            " change quotation marks, or add formatting whitespace. Omit the duplicate text field"
            " when speech_xml already contains the complete transcript."
        )
        if annotation_mode in {"dialogue", "speakers"}:
            instructions += (
                " This structural annotation pass must not add delivery directions, "
                "vocal events, or explicit voice bindings."
            )
        if annotation_mode == "dialogue":
            instructions += (
                " Detect dialogue structure and optional category-only marks. Never "
                "infer or introduce speaker identities or character proposals, "
                "regardless of evidence; return an empty character_proposals list."
            )
        elif annotation_mode == "speakers":
            instructions += (
                " Detect dialogue and identify speakers only when evidence supports "
                "the reference. Never infer identity solely from sex or voice "
                "category, and never merge namesakes. Propose a supported new identity "
                "only through outer character_proposals with id, display_name, aliases, "
                "voice_category and notes."
            )
        else:
            instructions += " Do not add new annotations."
        if annotation_only:
            instructions += " Annotation-only output text must equal source text exactly."
        if span_unit_ids:
            instructions += (
                " For eligible units without source speech_xml, you may instead return "
                "annotations (an empty list means all narration), source_sha256 copied "
                "from the unit, and optional boundary_after. Include only dialogue spans "
                "with start/end as Unicode codepoint offsets (zero-based, end-exclusive; "
                "never UTF-16 offsets), sorted and nonoverlapping. Gaps are narration. "
                "Do not include text or speech_xml in this variant. Units with existing "
                "speech_xml must use the XML variant to preserve all authored metadata."
            )
            if annotation_mode == "dialogue":
                instructions += (
                    " Set every speaker_ref to null; do not infer or introduce speaker "
                    "identities or character proposals, regardless of evidence."
                )
            elif annotation_mode == "speakers":
                instructions += (
                    " speaker_ref is a known character ID or null for explicitly unknown "
                    "identity; do not invent identity."
                )
        if run.tts_service:
            instructions += f"\n\nTarget TTS service: {run.tts_service}."
        instructions += (
            f"\nText language: {run.language}. Voice language: "
            f"{run.voice_language or run.language}."
        )
        if custom_instructions:
            instructions += f"\n\nUser instructions:\n{custom_instructions}"
        return {
            "schema_version": "1",
            "run_id": run.id,
            "batch_id": batch.id,
            "batch_ordinal": batch.ordinal + 1,
            "status": batch.status,
            "run_status": run.status,
            "batch_status": batch.status,
            "task": {
                "kind": "speech_optimization",
                "output_role": "tts_optimized",
                "language": run.language,
                "voice_language": run.voice_language,
                "tts_service": run.tts_service,
                "instructions": instructions,
                "result_contract": {
                    "kind": "speech_optimization",
                    "items": {
                        "identity_field": "unit_id",
                        "text_field": "text (omit when speech_xml supplies the transcript)",
                        "required_count": len(units),
                        "required_order": [int(item["unit_id"]) for item in units],
                    },
                    "context_delta": {
                        "placement": "outer",
                        "description": (
                            "Optional newly learned supported metadata; do not put "
                            "context fields in result items."
                        ),
                    },
                    "speech_xml": {
                        "required": annotation_mode != "off",
                        **(
                            {"alternative": "annotations for eligible_unit_ids"}
                            if span_unit_ids
                            else {}
                        ),
                        "preserve_supplied": True,
                        "annotation_only": annotation_only,
                    },
                    **(
                        {
                            "annotations": {
                                "eligible_unit_ids": span_unit_ids,
                                "source_sha256": "required exact UTF-8 source hash supplied per unit",
                                "offsets": "Unicode codepoints, zero-based, end-exclusive; never UTF-16",
                                "spans": "dialogue only; sorted nonoverlapping; gaps are narrator; maximum 500",
                                "speaker_ref": "known character ID or null for explicitly unknown identity",
                                "boundary_after": "optional continuation|dialogue_turn|paragraph|scene|chapter",
                                "exclusive_with": ["text", "speech_xml"],
                            }
                        }
                        if span_unit_ids
                        else {}
                    ),
                },
                "annotation_mode": annotation_mode,
                "annotation_only": annotation_only,
            },
            "batch": {
                "id_namespace": "speech_optimization_unit",
                "unit_count": len(units),
                "valid_unit_ids": [int(item["unit_id"]) for item in units],
                "units": [
                    {
                        "unit_id": int(item["unit_id"]),
                        "text": str(item.get("text") or ""),
                        "language": str(item.get("language") or run.language),
                        "speaker": item.get("speaker") or None,
                        **(
                            {"source_sha256": source_text_sha256(str(item.get("text") or ""))}
                            if int(item["unit_id"]) in span_unit_ids
                            else {}
                        ),
                        **(
                            {"speech_xml": str(item["speech_xml"])}
                            if item.get("speech_xml") is not None
                            else {}
                        ),
                        **(
                            {"timing": dict(item["timing"])}
                            if isinstance(item.get("timing"), dict)
                            else {}
                        ),
                    }
                    for item in units
                ],
                "context": {
                    "previous_output": previous_output,
                    "previous_source": previous_source,
                    "following_source": following_source,
                },
            },
            "character_dictionary": {
                "revision": int((generation_controls or {}).get("revision") or 0),
                "entries": list((generation_controls or {}).get("characters") or []),
            },
            "delegation": {
                "execution_mode": execution_mode,
                "max_parallel_batches": max_parallel_batches,
                "wave_number": wave_index + 1,
                "wave_batch_count": wave_batch_count,
                "context_capsule": context_capsule_for_wave(
                    settings,
                    wave_start=wave_start,
                ),
            },
            "lease_token": batch.lease_token,
            "lease_expires_at": _iso(batch.lease_expires_at),
        }

    def claim_in_session(
        self,
        session: Session,
        *,
        run_id: str,
        claim_key: str,
        lease_seconds: int,
    ) -> dict[str, Any]:
        run = session.get(SpeechOptimizationDispatchRun, run_id)
        if run is None:
            raise DispatchError("not_found", "Speech-optimisation dispatch run not found.", 404)
        now = utcnow()
        batches = list(
            session.scalars(
                select(SpeechOptimizationDispatchBatch)
                .where(SpeechOptimizationDispatchBatch.dispatch_run_id == run.id)
                .order_by(SpeechOptimizationDispatchBatch.ordinal)
            ).all()
        )
        try:
            generation_controls = get_generation_controls(session, run.session_id)
        except KeyError as error:
            raise DispatchError("not_found", "Project not found.", 404) from error
        replayed = next((item for item in batches if item.claim_key == claim_key), None)
        if replayed is not None and (
            replayed.status == "completed"
            or (
                replayed.status == "leased"
                and run.status not in FINAL_DISPATCH_RUN_STATUSES
                and _active_lease(replayed.lease_expires_at, now)
            )
        ):
            return self._claim_response(run, replayed, batches, generation_controls)
        if run.status == "finalizing":
            # Every batch is accepted, only the result was not written.
            require_no_live_review_holds(session, run.session_id)
            self._retry_finalize(session, run)
            return self._submit_payload(run, batches[-1])
        if run.status == "completed":
            raise DispatchError("run_completed", why_it_ended(run), 409)
        if run.status == "failed":
            raise DispatchError(
                run.error_code or "run_failed",
                run.error_message or "The dispatch run failed.",
                409,
            )
        require_active_editing_run(run, "speech-optimisation")
        end_changed_run(session, run, lambda: self._check_unchanged(session, run))
        for candidate in batches:
            if candidate.status == "leased" and _expired_lease(candidate.lease_expires_at, now):
                candidate.status = "ready"
                candidate.lease_token = None
                candidate.claim_key = None
                candidate.lease_expires_at = None
                candidate.updated_at = now
        first_incomplete = next((item for item in batches if item.status != "completed"), None)
        if first_incomplete is None:
            raise DispatchError(
                "run_finalizing",
                "All batches are accepted and the artifact is finalizing.",
                409,
                retryable=True,
            )
        _wave_index, wave_start, wave_end = wave_bounds(
            first_incomplete.ordinal,
            dict(run.settings_json or {}),
        )
        current_wave = batches[wave_start:wave_end]
        active = [
            item
            for item in current_wave
            if item.status == "leased" and _active_lease(item.lease_expires_at, now)
        ]
        ready = [item for item in current_wave if item.status == "ready"]
        if not ready and active:
            nearest = min(
                active,
                key=lambda item: (
                    _aware(item.lease_expires_at) or now,
                    item.ordinal,
                ),
            )
            expires_at = _aware(nearest.lease_expires_at) or now
            raise DispatchError(
                "run_busy",
                "Another worker holds the active speech-optimisation batch.",
                409,
                retryable=True,
                details={
                    "batch_id": nearest.id,
                    "retry_after_seconds": max(1, int((expires_at - now).total_seconds())),
                },
            )
        batch = ready[0] if ready else None
        if batch is None:
            raise DispatchError(
                "batch_not_ready",
                "The current speech-optimisation wave is not ready.",
                409,
                retryable=True,
            )
        batch.status = "leased"
        batch.lease_token = secrets.token_urlsafe(32)
        batch.claim_key = claim_key
        batch.lease_expires_at = now + timedelta(seconds=int(lease_seconds))
        batch.updated_at = now
        run.status = "running"
        run.updated_at = now
        session.flush()
        return self._claim_response(run, batch, batches, generation_controls)

    def renew_in_session(
        self,
        session: Session,
        *,
        batch_id: str,
        lease_token: str,
        lease_seconds: int,
    ) -> dict[str, Any]:
        batch = session.get(SpeechOptimizationDispatchBatch, batch_id)
        if batch is None:
            raise DispatchError("not_found", "Dispatch batch not found.", 404)
        require_active_editing_run(
            session.get(SpeechOptimizationDispatchRun, batch.dispatch_run_id),
            "speech-optimisation",
        )
        now = utcnow()
        if batch.status != "leased" or batch.lease_token != lease_token:
            raise DispatchError("lease_conflict", "The lease token is not current.", 409)
        if not _active_lease(batch.lease_expires_at, now):
            raise DispatchError(
                "lease_expired",
                "The dispatch lease has expired.",
                409,
                retryable=True,
            )
        batch.lease_expires_at = now + timedelta(seconds=int(lease_seconds))
        batch.updated_at = now
        session.flush()
        return {
            "batch_id": batch.id,
            "status": batch.status,
            "lease_expires_at": _iso(batch.lease_expires_at),
        }

    def release_in_session(
        self,
        session: Session,
        *,
        batch_id: str,
        lease_token: str,
    ) -> dict[str, Any]:
        batch = session.get(SpeechOptimizationDispatchBatch, batch_id)
        if batch is None:
            raise DispatchError("not_found", "Dispatch batch not found.", 404)
        require_active_editing_run(
            session.get(SpeechOptimizationDispatchRun, batch.dispatch_run_id),
            "speech-optimisation",
        )
        now = utcnow()
        if batch.lease_token != lease_token:
            raise DispatchError("lease_conflict", "The lease token is not current.", 409)
        if batch.status == "completed":
            raise DispatchError("batch_completed", "The dispatch batch is already completed.", 409)
        if batch.status != "leased":
            raise DispatchError("lease_conflict", "The lease token is not current.", 409)
        if not _active_lease(batch.lease_expires_at, now):
            raise DispatchError(
                "lease_expired",
                "The dispatch lease has expired.",
                409,
                retryable=True,
            )
        batch.status = "ready"
        batch.lease_token = None
        batch.claim_key = None
        batch.lease_expires_at = None
        batch.updated_at = now
        session.flush()
        return {"batch_id": batch.id, "status": "ready", "lease_expires_at": None}

    @staticmethod
    def _normalize_result(
        batch: SpeechOptimizationDispatchBatch,
        result: dict[str, Any],
        *,
        annotation_mode: str = "off",
        annotation_only: bool = False,
        characters: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        if str(result.get("kind") or "") != "speech_optimization":
            raise DispatchError(
                "result_kind_mismatch",
                "This batch requires a speech_optimization result.",
                422,
            )
        source_units = [dict(item) for item in (batch.input_json or {}).get("units") or []]
        expected_ids = [int(item["unit_id"]) for item in source_units]
        rows = result.get("items")
        if not isinstance(rows, list):
            raise DispatchError(
                "invalid_model_response",
                "Speech optimisation must return an items list.",
                422,
            )
        normalized: list[dict[str, Any]] = []
        returned_ids: list[int] = []
        for row in rows:
            if not isinstance(row, dict):
                raise DispatchError(
                    "invalid_model_response",
                    "Every optimized item must be an object.",
                    422,
                )
            try:
                unit_id = int(str(row.get("unit_id")))
            except (TypeError, ValueError) as error:
                raise DispatchError(
                    "invalid_model_response",
                    "Every optimized item must retain its unit_id.",
                    422,
                ) from error
            source = next(
                (item for item in source_units if int(item["unit_id"]) == unit_id),
                None,
            )
            if source is None:
                raise DispatchError(
                    "invalid_model_response",
                    f"Unknown speech-optimisation unit_id {unit_id}.",
                    422,
                    details={"valid_unit_ids": expected_ids},
                )
            source_text = str(source.get("text") or "")
            source_xml = source.get("speech_xml")
            has_annotations = row.get("annotations") is not None
            if has_annotations:
                if not annotation_only or annotation_mode == "off":
                    raise DispatchError(
                        "invalid_annotation_spans",
                        "annotations require annotation_only=true and annotation_mode=dialogue or speakers.",
                        422,
                    )
                if row.get("text") is not None or row.get("speech_xml") is not None:
                    raise DispatchError(
                        "invalid_annotation_spans",
                        "annotations cannot be combined with text or speech_xml.",
                        422,
                    )
                if source_xml is not None:
                    raise DispatchError(
                        "invalid_annotation_spans",
                        f"Unit {unit_id} has existing speech_xml; return the XML variant to preserve authored metadata.",
                        422,
                    )
                try:
                    span_xml = dialogue_spans_to_xml(
                        unit_id=unit_id,
                        source_text=source_text,
                        source_sha256=row.get("source_sha256"),
                        annotations=row["annotations"],
                        boundary_after=row.get("boundary_after"),
                        characters=characters,
                    )
                except (TypeError, ValueError) as error:
                    raise DispatchError("invalid_annotation_spans", str(error), 422) from error
                row = {"unit_id": unit_id, "text": source_text, "speech_xml": span_xml}
            elif row.get("source_sha256") is not None or row.get("boundary_after") is not None:
                raise DispatchError(
                    "invalid_annotation_spans",
                    "source_sha256 and boundary_after require annotations.",
                    422,
                )
            source_parsed = None
            if isinstance(source_xml, str) and source_xml:
                try:
                    source_xml = remap_markup(
                        source_xml,
                        str(unit_id),
                        source_text,
                        characters or [],
                    )
                    source_parsed = parse_speech_markup(
                        source_xml,
                        expected_segment_id=str(unit_id),
                        expected_text=source_text,
                        characters=characters or [],
                    )
                except (TypeError, ValueError) as error:
                    raise DispatchError(
                        "invalid_speech_markup",
                        f"Source unit {unit_id} speech_xml does not match its clean text "
                        f"or current character dictionary; revise the clean text before annotation "
                        f"or use annotation_only: {error}",
                        422,
                    ) from error
            raw_text = row.get("text")
            if raw_text is None and isinstance(row.get("speech_xml"), str):
                try:
                    raw_text = parse_speech_markup(
                        row["speech_xml"],
                        expected_segment_id=str(unit_id),
                        characters=characters or [],
                    ).transcript
                except (TypeError, ValueError) as error:
                    raise DispatchError("invalid_speech_markup", str(error), 422) from error
            if annotation_only and not isinstance(raw_text, str):
                raise DispatchError(
                    "invalid_model_response",
                    f"Speech-optimisation unit {unit_id} must return text as a string.",
                    422,
                )
            text = (
                raw_text
                if annotation_only and isinstance(raw_text, str)
                else str(raw_text or "").strip()
            )
            if not text:
                raise DispatchError(
                    "invalid_model_response",
                    f"Speech-optimisation unit {unit_id} is empty.",
                    422,
                )
            if annotation_only and text != source_text:
                raise DispatchError(
                    "invalid_model_response",
                    f"Annotation-only unit {unit_id} must preserve the source text exactly.",
                    422,
                )
            supplied_xml = row.get("speech_xml")
            if supplied_xml is not None and not isinstance(supplied_xml, str):
                raise DispatchError(
                    "invalid_model_response",
                    f"Speech-optimisation unit {unit_id} speech_xml must be a string.",
                    422,
                )
            xml = supplied_xml if supplied_xml else None
            if xml is None and isinstance(source_xml, str) and text == source_text:
                xml = source_xml
            if xml is None and isinstance(source_xml, str):
                raise DispatchError(
                    "markup_dropped",
                    f"Unit {unit_id} changed text without returning speech_xml; supplied markup would be lost. "
                    "Revise the clean text before annotation or use annotation_only and return matching markup.",
                    422,
                )
            if xml is None and annotation_mode != "off":
                raise DispatchError(
                    "speech_xml_required",
                    f"annotation_mode={annotation_mode!r} requires speech_xml for unit {unit_id}.",
                    422,
                )
            canonical_xml: str | None = None
            if xml is not None:
                try:
                    parsed = parse_speech_markup(
                        xml,
                        expected_segment_id=str(unit_id),
                        expected_text=text,
                        characters=characters or [],
                    )
                    if source_parsed is not None:
                        try:
                            assert_authored_markup_preserved(source_parsed, parsed)
                        except (TypeError, ValueError) as error:
                            raise DispatchError(
                                "markup_changed",
                                f"Unit {unit_id} changed supplied authored speech markup; "
                                "revise the clean text before annotation or use annotation_only: "
                                f"{error}",
                                422,
                            ) from error
                    if annotation_mode in {"dialogue", "speakers"}:
                        try:
                            assert_structural_annotation(
                                source_parsed,
                                parsed,
                                mode=annotation_mode,
                            )
                        except (TypeError, ValueError) as error:
                            raise DispatchError(
                                "invalid_speech_markup",
                                f"Unit {unit_id} speech_xml violates structural "
                                f"annotation rules: {error}",
                                422,
                            ) from error
                    canonical_xml = parsed.xml
                except DispatchError:
                    raise
                except (TypeError, ValueError) as error:
                    raise DispatchError(
                        "invalid_speech_markup",
                        f"Unit {unit_id} speech_xml is invalid: {error}",
                        422,
                    ) from error
            returned_ids.append(unit_id)
            item: dict[str, Any] = {
                "unit_id": unit_id,
                "text": text,
                "language": str(source.get("language") or "auto"),
                "speaker": source.get("speaker") or None,
            }
            if canonical_xml is not None:
                item["speech_xml"] = canonical_xml
            normalized.append(item)
        if returned_ids != expected_ids:
            raise DispatchError(
                "invalid_model_response",
                "Return every unit_id exactly once and in the supplied order.",
                422,
                details={
                    "expected_unit_ids": expected_ids,
                    "returned_unit_ids": returned_ids,
                },
            )
        return normalized

    @staticmethod
    def _submit_payload(
        run: SpeechOptimizationDispatchRun,
        batch: SpeechOptimizationDispatchBatch,
    ) -> dict[str, Any]:
        return {
            "run_id": run.id,
            "batch_id": batch.id,
            "output_role": "tts_optimized",
            "status": run.status,
            "run_status": run.status,
            "batch_status": batch.status,
            "accepted": batch.status == "completed",
            "completed_batch_count": run.completed_batch_count,
            "completed_batches": run.completed_batch_count,
            "batch_count": run.batch_count,
            "total_batches": run.batch_count,
            "remaining_batches": max(0, run.batch_count - run.completed_batch_count),
            "result_artifact_id": run.result_artifact_id,
            "final_artifact_id": run.result_artifact_id,
            "finalized": run.status == "completed",
            "result_revision_id": run.result_revision_id,
            "error_code": run.error_code,
            "error_message": run.error_message,
        }

    def submit_in_session(
        self,
        session: Session,
        *,
        batch_id: str,
        lease_token: str,
        submission_key: str,
        result: dict[str, Any],
        context_delta: dict[str, Any] | None = None,
        character_proposals: list[dict[str, Any]] | None = None,
    ) -> tuple[dict[str, Any], int]:
        batch = session.get(SpeechOptimizationDispatchBatch, batch_id)
        if batch is None:
            raise DispatchError("not_found", "Dispatch batch not found.", 404)
        run = session.get(SpeechOptimizationDispatchRun, batch.dispatch_run_id)
        if run is None:
            raise DispatchError("not_found", "Dispatch run not found.", 404)
        require_no_live_review_holds(session, run.session_id)
        require_run_not_withdrawn(run, "speech-optimisation")
        try:
            normalized_delta = normalize_context_delta(context_delta)
        except (TypeError, ValueError) as error:
            raise DispatchError(
                "invalid_context_delta",
                str(error),
                422,
            ) from error
        raw_hash = _response_hash(
            {
                "result": result,
                "context_delta": normalized_delta,
                "character_proposals": character_proposals or [],
            }
        )
        if batch.status == "completed":
            if batch.submission_key == submission_key and batch.output_hash == raw_hash:
                if run.status == "finalizing":
                    self._retry_finalize(session, run)
                return self._submit_payload(run, batch), (200 if run.status == "completed" else 202)
            raise DispatchError(
                "batch_completed",
                "The dispatch batch already has a different accepted submission.",
                409,
            )
        require_active_editing_run(run, "speech-optimisation")
        now = utcnow()
        if batch.status != "leased" or batch.lease_token != lease_token:
            raise DispatchError("lease_conflict", "The lease token is not current.", 409)
        if not _active_lease(batch.lease_expires_at, now):
            raise DispatchError(
                "lease_expired",
                "The dispatch lease has expired.",
                409,
                retryable=True,
            )
        if run.completed_batch_count + 1 < run.batch_count:
            # The last batch is accepted first: its check is the one that ends the run.
            end_changed_run(session, run, lambda: self._check_unchanged(session, run))
        encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > 4 * 1024 * 1024:
            raise DispatchError(
                "response_too_large",
                "Speech-optimisation response exceeds the 4 MiB limit.",
                413,
            )
        proposals = character_proposals or []
        if not isinstance(proposals, list) or len(proposals) > 100:
            raise DispatchError(
                "invalid_character_proposals",
                "character_proposals must be a list of at most 100 objects.",
                422,
            )
        annotation_mode = (
            str((run.settings_json or {}).get("annotation_mode") or "off").strip().lower()
        )
        if annotation_mode == "dialogue" and proposals:
            raise DispatchError(
                "invalid_character_proposals",
                "Dialogue annotation mode cannot accept speaker identity proposals.",
                422,
            )
        try:
            with session.begin_nested():
                controls = merge_character_proposals(
                    session,
                    run.session_id,
                    proposals,
                    origin=f"speech-optimization:{run.id}",
                )
                normalized = self._normalize_result(
                    batch,
                    result,
                    annotation_mode=str((run.settings_json or {}).get("annotation_mode") or "off"),
                    annotation_only=bool((run.settings_json or {}).get("annotation_only", False)),
                    characters=list(controls.get("characters") or []),
                )
        except RevisionConflict as error:
            raise DispatchError(
                "character_ledger_conflict",
                str(error),
                409,
            ) from error
        except (TypeError, ValueError, KeyError) as error:
            raise DispatchError(
                "invalid_character_proposals",
                str(error),
                422,
            ) from error
        try:
            settings = store_context_delta(
                dict(run.settings_json or {}),
                ordinal=batch.ordinal,
                delta=normalized_delta,
            )
            context_capsule_for_wave(settings, wave_start=run.batch_count)
        except ValueError as error:
            raise DispatchError(
                "invalid_context_delta",
                str(error),
                422,
            ) from error
        sources = {
            int(item["unit_id"]): item.get("speech_xml")
            for item in (batch.input_json or {}).get("units") or []
        }
        require_guest_markup(
            self.database,
            session,
            run.session_id,
            *((item.get("speech_xml"), sources.get(item["unit_id"])) for item in normalized),
        )
        batch.status = "completed"
        batch.normalized_output_json = normalized
        batch.output_hash = raw_hash
        batch.submission_key = submission_key
        batch.accepted_at = now
        batch.lease_expires_at = None
        batch.updated_at = now
        run.settings_json = settings
        run.completed_batch_count = int(
            session.scalar(
                select(func.count(SpeechOptimizationDispatchBatch.id)).where(
                    SpeechOptimizationDispatchBatch.dispatch_run_id == run.id,
                    SpeechOptimizationDispatchBatch.status == "completed",
                )
            )
            or 0
        )
        if run.completed_batch_count >= run.batch_count:
            run.status = "finalizing"
            run.error_code = None
            run.error_message = None
            self._retry_finalize(session, run)
            status = 200 if run.status == "completed" else 202
        else:
            run.status = "running"
            run.updated_at = now
            status = 200
        session.flush()
        return self._submit_payload(run, batch), status

    def _retry_finalize(
        self,
        session: Session,
        run: SpeechOptimizationDispatchRun,
    ) -> None:
        if run.status == "completed":
            return
        try:
            with session.begin_nested():
                self._materialize(session, run)
        except DispatchError as error:
            details = dict(error.details) if isinstance(error.details, dict) else {}
            details.update({"batch_accepted": True, "run_id": run.id})
            error.details = details
            fail_run(session, run, error)
            raise
        except (OSError, RuntimeError, SQLAlchemyError, TypeError, ValueError) as error:
            run.status = "finalizing"
            run.error_code = "materialization_failed"
            run.error_message = str(error)[:2000]
            run.updated_at = utcnow()
            session.flush()

    def _check_unchanged(self, session: Session, run: SpeechOptimizationDispatchRun) -> Artifact:
        """That the text, and what is chosen in the project, are those the run began with."""
        current_selections = self._selection_snapshot(
            session,
            run.session_id,
            set(run.selection_snapshot_json or {}),
        )
        if current_selections != dict(run.selection_snapshot_json or {}):
            changed = sorted(
                key
                for key in current_selections
                if current_selections.get(key) != (run.selection_snapshot_json or {}).get(key)
            )
            raise DispatchError(
                "finalization_conflict",
                "A relevant stage selection changed while this run was active.",
                409,
                details={"changed_stage_keys": changed},
            )
        source = session.get(Artifact, run.source_artifact_id)
        if source is None or source.state == "deleted":
            raise DispatchError("source_changed", "The pinned source is no longer available.", 409)
        if source.session_id != run.session_id and not self._is_attached_source(
            session,
            session_id=run.session_id,
            artifact_id=source.id,
        ):
            raise DispatchError(
                "source_changed",
                "The pinned source is no longer attached to this project.",
                409,
            )
        if source.state != run.source_state or source.content_hash != run.source_content_hash:
            raise DispatchError("source_changed", "The pinned source state or hash changed.", 409)
        current_head = session.scalar(
            select(Artifact)
            .where(
                Artifact.session_id == run.session_id,
                Artifact.role == "tts_optimized",
                Artifact.state == "current",
            )
            .order_by(Artifact.created_at.desc(), Artifact.id.desc())
        )
        if (current_head.id if current_head else None) != run.output_head_artifact_id:
            raise DispatchError(
                "finalization_conflict",
                "A newer speech-optimisation result already exists for this project.",
                409,
                details={
                    "current_output_head_artifact_id": (current_head.id if current_head else None)
                },
            )
        return source

    def _verify_finalization_source(
        self,
        session: Session,
        run: SpeechOptimizationDispatchRun,
    ) -> tuple[Artifact, Path]:
        source = self._check_unchanged(session, run)
        try:
            path = self.artifacts.paths.managed_path(source.relative_path)
            if sha256_file(path) != run.source_content_hash:
                raise DispatchError("source_changed", "The pinned source content changed.", 409)
        except (OSError, ValueError) as error:
            raise DispatchError(
                "source_changed",
                "The pinned source content is no longer available.",
                409,
            ) from error
        return source, path

    def _store_srt_revision(
        self,
        session: Session,
        *,
        run: SpeechOptimizationDispatchRun,
        source: Artifact,
        segments,
        speech_markup: dict[int, str] | None = None,
    ) -> tuple[Document, DocumentRevision]:
        parent_revision_id = _clean_text((source.metadata_json or {}).get("revision_id"))
        parents = (
            list(
                session.scalars(
                    select(Segment)
                    .where(Segment.revision_id == parent_revision_id)
                    .order_by(Segment.ordinal)
                ).all()
            )
            if parent_revision_id
            else []
        )
        if parents:
            # The stored file has no speaker labels; the revision they came
            # from does, so the optimised result keeps them by time.
            segments = [
                replace(item, speaker=speaker)
                for item, speaker in zip(
                    segments, _speakers_by_time(segments, parents), strict=True
                )
            ]
        document = Document(
            session_id=run.session_id,
            stage="tts_optimization",
            language=run.language if run.language != "auto" else None,
        )
        session.add(document)
        session.flush()
        revision = DocumentRevision(
            document_id=document.id,
            revision_number=1,
            content_hash=_canonical_hash(
                [
                    {
                        "start_ms": int(item.start_ms),
                        "end_ms": int(item.end_ms),
                        "text": str(item.text),
                        "speaker": _clean_text(item.speaker) or None,
                    }
                    for item in segments
                ]
            ),
        )
        session.add(revision)
        session.flush()
        children: list[Segment] = []
        for ordinal, item in enumerate(segments):
            child = Segment(
                revision_id=revision.id,
                ordinal=ordinal,
                start_ms=int(item.start_ms),
                end_ms=int(item.end_ms),
                text=str(item.text),
                speaker=_clean_text(item.speaker) or None,
                metadata_json={
                    "speaker_source": "timing_inherited",
                    **(
                        {"speech_xml": speech_markup[ordinal + 1]}
                        if speech_markup and ordinal + 1 in speech_markup
                        else {}
                    ),
                },
            )
            session.add(child)
            children.append(child)
        session.flush()
        document.active_revision_id = revision.id
        for child, indexes in zip(
            children,
            overlap_indexes(_time_bounds(parents), _time_bounds(children)),
            strict=True,
        ):
            for sequence, index in enumerate(indexes):
                session.add(
                    SegmentLineage(
                        parent_segment_id=parents[index].id,
                        child_segment_id=child.id,
                        relation="temporal_overlap",
                        sequence=sequence,
                    )
                )
        return document, revision

    def _materialize(
        self,
        session: Session,
        run: SpeechOptimizationDispatchRun,
    ) -> None:
        require_no_live_review_holds(session, run.session_id)
        source, source_path = self._verify_finalization_source(session, run)
        batches = list(
            session.scalars(
                select(SpeechOptimizationDispatchBatch)
                .where(SpeechOptimizationDispatchBatch.dispatch_run_id == run.id)
                .order_by(SpeechOptimizationDispatchBatch.ordinal)
            ).all()
        )
        if any(batch.status != "completed" for batch in batches):
            raise DispatchError(
                "finalization_incomplete",
                "Not all speech-optimisation batches are accepted.",
                409,
                retryable=True,
            )
        outputs = [
            dict(item) for batch in batches for item in list(batch.normalized_output_json or [])
        ]
        output_by_id = {int(item["unit_id"]): item for item in outputs}
        if len(output_by_id) != len(outputs):
            raise DispatchError(
                "invalid_model_response",
                "Optimized unit identities are duplicated.",
                422,
            )
        destination = (
            self.session_dir_resolver(run.session_id)
            / f"speech-optimization-dispatch-{run.id}.{run.source_format}"
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        document: Document | None = None
        revision: DocumentRevision | None = None
        text_metadata: dict[str, Any] = {}
        if run.source_format == "srt":
            source_segments = parse_srt(
                source_path.read_text(encoding="utf-8-sig"),
                infer_speakers=labels_left_in_text(source),
            )
            expected_ids = [
                index
                for index, item in enumerate(source_segments, start=1)
                if _clean_text(item.text)
            ]
            if sorted(output_by_id) != expected_ids:
                raise DispatchError(
                    "finalization_incomplete",
                    "Accepted output no longer covers every non-empty source cue.",
                    409,
                )
            revised_segments = [
                replace(
                    item,
                    text=str(output_by_id.get(index, {}).get("text") or item.text),
                )
                for index, item in enumerate(source_segments, start=1)
            ]
            destination.write_text(compose_srt(revised_segments), encoding="utf-8")
            document, revision = self._store_srt_revision(
                session,
                run=run,
                source=source,
                segments=revised_segments,
                speech_markup={
                    unit_id: str(item["speech_xml"])
                    for unit_id, item in output_by_id.items()
                    if item.get("speech_xml") is not None
                },
            )
            kind = "srt"
        elif run.source_format == "json":
            rows = json.loads(source_path.read_text(encoding="utf-8-sig"))
            if not isinstance(rows, list):
                raise DispatchError(
                    "source_changed", "The pinned JSON source is no longer a list.", 409
                )
            expected_ids = [
                index
                for index, row in enumerate(rows, start=1)
                if _clean_text(_json_source_text(row))
            ]
            if sorted(output_by_id) != expected_ids:
                raise DispatchError(
                    "finalization_incomplete",
                    "Accepted output no longer covers every non-empty source unit.",
                    409,
                )
            for index, row in enumerate(rows, start=1):
                if index not in output_by_id:
                    continue
                if not isinstance(row, dict):
                    row: dict[str, Any] = {"text": str(row)}
                    rows[index - 1] = row
                row["source_text"] = _json_source_text(row)
                row["tts_optimized_sentence"] = str(output_by_id[index]["text"])
                speech_xml = output_by_id[index].get("speech_xml")
                if speech_xml is not None:
                    row["speech_xml"] = str(speech_xml)
                    speech_plan = row.get("speech_plan")
                    if not isinstance(speech_plan, dict):
                        speech_plan = {}
                        row["speech_plan"] = speech_plan
                    speech_plan["speech_xml"] = str(speech_xml)
            destination.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
            kind = "json"
        elif (run.settings_json or {}).get("text_units") == "paragraphs":
            pieces = _text_pieces(source_path, dict(run.settings_json))
            expected_ids = list(range(1, sum(1 for piece in pieces if piece.text) + 1))
            if sorted(output_by_id) != expected_ids:
                raise DispatchError(
                    "finalization_incomplete",
                    "Accepted output no longer covers every non-empty part of the text.",
                    409,
                )
            unit_ids = iter(expected_ids)
            revised_pieces = [
                replace(piece, text=str(output_by_id[next(unit_ids)]["text"]))
                if piece.text
                else piece
                for piece in pieces
            ]
            destination.write_bytes(join_pieces(revised_pieces).encode("utf-8"))
            # A later run over this file finds the same units for the markup.
            text_metadata["text_units"] = "paragraphs"
            text_metadata["text_unit_limit"] = run.settings_json["text_unit_limit"]
            if any(item.get("speech_xml") is not None for item in outputs):
                spans, position = [], 0
                for piece in revised_pieces:
                    position += len(piece.before)
                    if piece.text:
                        spans.append([position, position + len(piece.text)])
                    position += len(piece.text) + len(piece.after)
                text_metadata["text_unit_spans"] = spans
            kind = "text"
        else:
            # A run begun before texts were cut into paragraphs.
            if set(output_by_id) != {1}:
                raise DispatchError(
                    "finalization_incomplete",
                    "Plain-text optimisation requires exactly one output unit.",
                    409,
                )
            destination.write_bytes(str(output_by_id[1]["text"]).encode("utf-8"))
            text_metadata["text_units"] = "whole"
            kind = "text"
        metadata = {
            **text_metadata,
            "speech_optimization_dispatch_run_id": run.id,
            "source_artifact_id": source.id,
            "mode": "whole_document",
            "speech_optimization_mode": "passive",
            "language": run.language,
            "voice_language": run.voice_language,
            "tts_service": run.tts_service,
            "batch_count": run.batch_count,
            "unit_count": len(outputs),
            "provider": None,
            "model": None,
            "document_id": document.id if document is not None else None,
            "revision_id": revision.id if revision is not None else None,
            "stage": "tts_optimization" if revision is not None else None,
            "speech_markup": {
                str(unit_id): str(item["speech_xml"])
                for unit_id, item in output_by_id.items()
                if item.get("speech_xml") is not None
            },
        }
        artifact = self.artifacts.register_in_session(
            session,
            destination,
            kind=kind,
            role="tts_optimized",
            session_id=run.session_id,
            parent_ids=[source.id],
            settings={
                **dict(run.settings_json or {}),
                "passive_dispatch": True,
                "language": run.language,
                "voice_language": run.voice_language,
                "tts_service": run.tts_service,
            },
            metadata=metadata,
        )
        run.result_artifact_id = artifact.id
        run.result_revision_id = revision.id if revision is not None else None
        run.status = "completed"
        run.error_code = None
        run.error_message = None
        run.updated_at = utcnow()
