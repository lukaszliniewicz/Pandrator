"""Bring in an approved translation exactly as the file has it.

The captions are not finalised, reflowed or trimmed. They are stored with the
links a translation made here has, so speech plans and exports treat them alike.
"""

from __future__ import annotations

import mimetypes
import re
from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from sqlalchemy import func, select

from pandrator.logic.dubbing.models import SubtitleSegment
from pandrator.logic.dubbing.srt_utils import (
    close_empty_lines,
    compose_exact_srt,
    cut_speaker_label,
)

from .access.contracts import ProjectAction
from .access.current_session_policy import require_current_session_access
from .artifacts import PreparedArtifactRegistration, sha256_file
from .derived_subtitles import passage_packet, publish_derived_revision, source_links
from .export_subtitles import subtitle_export_diagnostics
from .logical_passages import passage_srt, source_passages
from .models import Artifact, Document, DocumentRevision, Segment, SessionRecord
from .settings_policy import adapt_runtime_settings
from .subtitle_attribution import reviewed_for, validate_attribution
from .subtitle_review import (
    SubtitleReviewService,
    _segments_hash,
    cleanup_review_publications,
    publish_staged_subtitle,
    stage_subtitle_file,
)
from .temporal_overlap import overlap_indexes
from .workspace_settings import WorkspaceSettingsService

SOURCE_ROLES = ("correction", "transcription", "media_edit_subtitles")
NUMBERS_LISTED = 10
_BLANK_EDGES = re.compile(r"\A(?:[ \t]*\n)+|(?:\n[ \t]*)+\Z")


@dataclass
class PreparedTranslationImport:
    session_id: str
    source_id: str
    source_hash: str
    previous_revision_id: str | None
    document_id: str | None
    language: str
    values: list[dict[str, Any]]
    source_segment_ids: list[str]
    parent_indexes: list[list[int]]
    revision_number: int
    seen: tuple[str | None, str | None, int]
    content_hash: str
    metadata: dict[str, Any]
    attribution: dict[str, Any] | None
    staged: Path
    destination: Path
    registration: PreparedArtifactRegistration
    mismatches: dict[str, Any]
    published: bool = False

    def cleanup(self) -> None:
        cleanup_review_publications(
            [self.staged] if self.published else [self.staged, self.destination]
        )


def _latest_translation(session, session_id: str) -> tuple[Document | None, int]:
    """The newest translation document and its highest revision number."""
    document = session.scalar(
        select(Document)
        .where(Document.session_id == session_id, Document.stage == "translation")
        .order_by(Document.created_at.desc())
        .limit(1)
    )
    highest = 0
    if document is not None:
        highest = int(
            session.scalar(
                select(func.max(DocumentRevision.revision_number)).where(
                    DocumentRevision.document_id == document.id
                )
            )
            or 0
        )
    return document, highest


def _listed(numbers: list[int]) -> dict[str, Any]:
    return {"count": len(numbers), "first_numbers": numbers[:NUMBERS_LISTED]}


def _exact_captions(values: list[dict[str, Any]]) -> list[dict[str, Any]]:
    captions: list[dict[str, Any]] = []
    for number, item in enumerate(values, start=1):
        start_ms, end_ms = int(item["start_ms"]), int(item["end_ms"])
        if end_ms <= start_ms:
            raise ValueError(
                f"Caption {number} does not end after it starts. "
                "Correct its times in the file and import it again."
            )
        label, text = cut_speaker_label(
            str(item.get("text") or "").replace("\r\n", "\n").replace("\r", "\n")
        )
        # Empty lines around a caption would break the file; spaces stay.
        # An empty line inside one is closed up, since it would end the block
        # and silently drop everything after it.
        text = close_empty_lines(_BLANK_EDGES.sub("", text))
        if not text.strip():
            raise ValueError(
                f"Caption {number} has no text. Add its text or remove it from the file."
            )
        captions.append(
            {
                "start_ms": start_ms,
                "end_ms": end_ms,
                "text": text,
                "speaker": str(item.get("speaker") or label or "").strip(),
            }
        )
    if not captions:
        raise ValueError("The file holds no captions.")
    return captions


def prepare_translation_import(
    review: SubtitleReviewService,
    session_id: str,
    values: list[dict[str, Any]],
    *,
    expected_revision: int,
    source_artifact_id: str,
    dry_run: bool = False,
    attribution: dict[str, Any] | None = None,
) -> PreparedTranslationImport | dict[str, Any]:
    stored_attribution = (
        validate_attribution(attribution) if attribution is not None else None
    )
    captions = _exact_captions(values)
    with review.database.snapshot_session() as session:
        require_current_session_access(session, session_id, ProjectAction.EDIT)
        record = session.get(SessionRecord, session_id)
        source = session.get(Artifact, source_artifact_id)
        if (
            record is None
            or source is None
            or source.session_id != session_id
            or source.state == "deleted"
        ):
            raise KeyError(source_artifact_id)
        if source.role not in SOURCE_ROLES:
            raise ValueError(
                "translation_of_artifact_id must name the source-language captions "
                "(a transcription or a correction)."
            )
        language = str(record.target_language or "").strip()
        if not language or language == "auto":
            raise ValueError(
                "Set the project's target language first, then import the translation."
            )
        source_revision_id = str((source.metadata_json or {}).get("revision_id") or "")
        if not source.content_hash or not review._source_hash_matches(source):
            raise RuntimeError("Subtitle source content hash changed.")
        source_segments = list(
            session.scalars(
                select(Segment)
                .where(Segment.revision_id == source_revision_id)
                .order_by(Segment.ordinal)
            )
        )
        passages = source_passages(session, source, segments=source_segments)
        if not source_segments or not passages:
            raise ValueError("The source captions cannot be read. Open them and save them again.")

        parent_indexes = source_links(source_segments, captions)
        if not any(parent_indexes):
            raise ValueError(
                "No caption in the file is on screen at the same time as a source "
                "caption. Check that this is the right file for this video."
            )
        covered = {index for indexes in parent_indexes for index in indexes}
        mismatches = {
            "captions_without_source": _listed(
                [n for n, indexes in enumerate(parent_indexes, start=1) if not indexes]
            ),
            "source_captions_without_translation": _listed(
                [n + 1 for n in range(len(source_segments)) if n not in covered]
            ),
        }
        rows: list[dict[str, Any]] = []
        passage_indexes = overlap_indexes(
            [(row["start_ms"], row["end_ms"]) for row in passages],
            [(item["start_ms"], item["end_ms"]) for item in captions],
        )
        for number, (item, indexes) in enumerate(
            zip(captions, passage_indexes, strict=True), start=1
        ):
            linked = [passages[index] for index in indexes]
            speakers = {str(row.get("speaker") or "").strip() for row in linked} - {""}
            if not item["speaker"] and len(speakers) == 1:
                item["speaker"] = next(iter(speakers))
            turn_id = str(linked[0].get("turn_id") or "") if linked else ""
            rows.append(
                {
                    "id": f"p{number:06d}",
                    **item,
                    **({"turn_id": turn_id} if turn_id else {}),
                    "source_passage_ids": [str(row["id"]) for row in linked],
                    "source_cue_ids": list(
                        dict.fromkeys(
                            cue_id
                            for row in linked
                            for cue_id in row.get("source_cue_ids") or []
                        )
                    ),
                }
            )

        document, highest = _latest_translation(session, session_id)
        seen = (
            document.id if document is not None else None,
            document.active_revision_id if document is not None else None,
            highest,
        )
        previous = (
            session.get(DocumentRevision, document.active_revision_id)
            if document is not None and document.active_revision_id
            else None
        )
        current = previous.revision_number if previous is not None else 0
        if current != expected_revision:
            raise RuntimeError(
                f"Subtitle revision changed from {expected_revision} to {current}."
            )
        # A translation into another language keeps its own document.
        if document is None or document.language != language:
            document, previous = None, None
        revision_number = 1 if document is None else highest + 1
        if dry_run:
            return {
                "dry_run": True,
                "validated": True,
                "session_id": session_id,
                "stage": "translation",
                "revision": expected_revision,
                "source_artifact_id": source.id,
                "cue_count": len(captions),
                "mismatches": mismatches,
            }
        resolved, _hash = WorkspaceSettingsService(review.database).resolve_in_session(
            session, session_id, sections=["subtitles"]
        )
        source_hash = str(source.content_hash)
        source_id = source.id
        previous_id = previous.id if previous is not None else None
        document_id = document.id if document is not None else None
        source_segment_ids = [row.id for row in source_segments]
        session.expunge(source)

    content = compose_exact_srt(
        [
            SubtitleSegment(
                index=index,
                start_ms=item["start_ms"],
                end_ms=item["end_ms"],
                text=item["text"],
                speaker=item["speaker"],
            )
            for index, item in enumerate(captions, start=1)
        ]
    )
    directory = review.session_dir_resolver(session_id)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"imported_translation_{uuid4().hex}.srt"
    staged = stage_subtitle_file(destination, content)
    try:
        registration = replace(
            review.artifacts.prepare_registration(staged),
            relative_path=review.artifacts.paths.relative_managed_path(destination),
            mime_type=mimetypes.guess_type(destination.name)[0],
        )
        speakers = {item["speaker"].casefold() for item in captions if item["speaker"]}
        metadata = {
            "source_artifact_id": source_id,
            "source_revision_id": source_revision_id,
            "stage": "translation",
            "language": language,
            "logical_passages": passage_packet(rows, source, registration.content_hash),
            "subtitle_diagnostics": subtitle_export_diagnostics(
                passage_srt(rows),
                content,
                adapt_runtime_settings("subtitles", resolved.get("subtitles") or {}),
                None,
                language=language,
                language_origin="reviewed_document",
            ),
            "reviewed": reviewed_for(stored_attribution),
            # Deliberate work: continuing the workflow must not translate over it.
            "saved_review": True,
            # Exports write these captions as they are, without laying them out again.
            "captions_exact": True,
            "has_speaker_metadata": bool(speakers),
            "speaker_count": len(speakers),
            "uncertain_segment_count": 0,
        }
    except BaseException:
        cleanup_review_publications([staged])
        raise
    return PreparedTranslationImport(
        session_id=session_id,
        source_id=source_id,
        source_hash=source_hash,
        previous_revision_id=previous_id,
        document_id=document_id,
        language=language,
        values=captions,
        source_segment_ids=source_segment_ids,
        parent_indexes=parent_indexes,
        revision_number=revision_number,
        seen=seen,
        content_hash=_segments_hash(captions),
        metadata=metadata,
        attribution=stored_attribution,
        staged=staged,
        destination=destination,
        registration=registration,
        mismatches=mismatches,
    )


def publish_translation_import(
    review: SubtitleReviewService,
    session,
    prepared: PreparedTranslationImport,
    published_paths: list[Path],
) -> dict[str, Any]:
    """Check nothing moved, then publish in the caller's short writer."""
    require_current_session_access(session, prepared.session_id, ProjectAction.EDIT)
    source = session.get(Artifact, prepared.source_id, populate_existing=True)
    record = session.get(SessionRecord, prepared.session_id, populate_existing=True)
    if (
        source is None
        or source.state == "deleted"
        or source.content_hash != prepared.source_hash
        or sha256_file(review.artifacts.paths.managed_path(source.relative_path))
        != prepared.source_hash
        or record is None
        or str(record.target_language or "").strip() != prepared.language
    ):
        raise RuntimeError("The source captions or project changed; import the file again.")
    latest, highest = _latest_translation(session, prepared.session_id)
    if prepared.seen != (
        latest.id if latest is not None else None,
        latest.active_revision_id if latest is not None else None,
        highest,
    ):
        raise RuntimeError("Subtitle revision changed; import the file again.")
    if prepared.document_id is not None and latest is not None:
        document = latest
    else:
        document = Document(
            session_id=prepared.session_id,
            stage="translation",
            language=prepared.language,
        )
        session.add(document)
        session.flush()
    by_id = {
        row.id: row
        for row in session.scalars(
            select(Segment).where(Segment.id.in_(prepared.source_segment_ids))
        )
    }
    publish_staged_subtitle(prepared.staged, prepared.destination)
    published_paths.append(prepared.destination)
    artifact, revision = publish_derived_revision(
        session,
        review.artifacts,
        session_id=prepared.session_id,
        role="translation",
        document=document,
        revision_number=prepared.revision_number,
        parent_revision_id=prepared.previous_revision_id,
        content_hash=prepared.content_hash,
        values=prepared.values,
        source=source,
        source_segments=[by_id[item] for item in prepared.source_segment_ids],
        parent_indexes=prepared.parent_indexes,
        destination=prepared.destination,
        registration=prepared.registration,
        metadata=lambda revision: {
            **deepcopy(prepared.metadata),
            "document_id": document.id,
            "revision_id": revision.id,
        },
        revision_fields={
            "reviewed": prepared.metadata["reviewed"],
            "attribution_json": deepcopy(prepared.attribution),
        },
    )
    prepared.published = True
    return {
        "artifact_id": artifact.id,
        "document_id": document.id,
        "revision_id": revision.id,
        "revision": revision.revision_number,
        "reviewed": revision.reviewed,
        "attribution": deepcopy(revision.attribution_json),
        "translation_of_artifact_id": source.id,
        "cue_count": len(prepared.values),
        "mismatches": prepared.mismatches,
    }
