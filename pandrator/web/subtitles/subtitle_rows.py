"""Save the rows of a subtitle as somebody wrote them.

The other ways of saving start from passages and lay rows out again. Here the
rows come first: what is saved is what is exported, line breaks and times
included, and the passages underneath are worked out from it
(``pandrator.logic.dubbing.row_passages``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import select

from pandrator.logic.dubbing.row_passages import Row, passages_for_rows
from pandrator.logic.dubbing.srt_utils import split_speaker_label

from ..db.models import Artifact, Segment
from .logical_passages import passage_review_metadata, source_passages
from .subtitle_review import PreparedSubtitleReview, SubtitleReviewService

REVIEW_FIELDS = ("review_state", "review_note", "evidence_ids", "uncertain_source_cue_ids")


def _saved_row(segment: Segment) -> Row:
    label, text = split_speaker_label(segment.text)
    metadata = segment.metadata_json or {}
    return Row(
        text,
        int(segment.start_ms or 0),
        int(segment.end_ms or 0),
        str(segment.speaker or label or "").strip(),
        id=segment.id,
        passage_ids=(
            tuple(map(str, metadata.get("source_passage_ids") or ()))
            if metadata.get("canonical_passage_review")
            else ()
        ),
    )


def _require_showable(rows: Sequence[Row]) -> None:
    """Refuse what no player can show; everything else is the writer's choice."""
    latest: dict[str, tuple[int, Row]] = {}
    for number, row in enumerate(rows, start=1):
        if not row.text:
            raise ValueError(f"Row {number} has no text. Delete it instead.")
        if row.end_ms <= row.start_ms:
            raise ValueError(f"Row {number} ends before it begins.")
        before = latest.get(row.speaker.casefold())
        if before is not None and row.start_ms < before[1].start_ms:
            raise ValueError(f"Row {number} begins before row {before[0]}.")
        latest[row.speaker.casefold()] = (number, row)


def _review_of(values: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        str(values.get("review_state") or "clear"),
        str(values.get("review_note") or ""),
        list(values.get("evidence_ids") or []),
        list(values.get("uncertain_source_cue_ids") or []),
    )


def prepare_rows(
    review: SubtitleReviewService,
    session_id: str,
    stage: str,
    expected_revision: int,
    values: Sequence[Mapping[str, Any]],
    *,
    source_artifact_id: str,
    expected_source_hash: str,
    dry_run: bool = False,
    attribution: dict[str, Any] | None = None,
) -> PreparedSubtitleReview | dict[str, Any]:
    """Prepare a revision that holds exactly these rows, for ``publish_prepared_review_in_session``."""
    with review.database.snapshot_session() as session:
        source = session.get(Artifact, source_artifact_id)
        if source is None or source.session_id != session_id:
            raise KeyError(source_artifact_id)
        segments = list(
            session.scalars(
                select(Segment)
                .where(
                    Segment.revision_id
                    == str((source.metadata_json or {}).get("revision_id") or "")
                )
                .order_by(Segment.ordinal)
            )
        )
        passages = source_passages(session, source, segments=segments)
        saved = {segment.id: segment.metadata_json or {} for segment in segments}
        rows = [
            Row(
                str(value["text"]).strip(),
                int(value["start_ms"]),
                int(value["end_ms"]),
                str(value.get("speaker") or "").strip(),
                origins=tuple(value.get("origin_ids") or ()),
            )
            for value in values
        ]
        _require_showable(rows)
        unknown = {origin for row in rows for origin in row.origins} - set(saved)
        if unknown:
            raise ValueError("A row names a row that is not in the version it was made from.")
        made = passages_for_rows(passages, [_saved_row(segment) for segment in segments], rows)
        ids = [f"p{number:06d}" for number in range(1, len(made.passages) + 1)]
        # What somebody noted on a row belongs to the passages it shows.
        noted: dict[int, list[Mapping[str, Any]]] = {}
        for value, row, owners in zip(values, rows, made.owners, strict=True):
            before = [saved[origin] for origin in row.origins]
            if _review_of(value) != _review_of(passage_review_metadata(before)):
                for owner in owners:
                    noted.setdefault(owner, []).append(value)
        logical = [
            {
                **passage,
                "id": ids[index],
                **(
                    passage_review_metadata([dict(item) for item in noted[index]])
                    if index in noted
                    else {}
                ),
            }
            for index, passage in enumerate(made.passages)
        ]
        return review.prepare_review(
            session_id,
            stage,
            expected_revision,
            [
                {
                    **{name: value[name] for name in REVIEW_FIELDS if name in value},
                    "text": row.text,
                    "start_ms": row.start_ms,
                    "end_ms": row.end_ms,
                    "speaker": row.speaker,
                    "_canonical_passage_ids": [ids[owner] for owner in owners],
                }
                for value, row, owners in zip(values, rows, made.owners, strict=True)
            ],
            dry_run=dry_run,
            source_artifact_id=source_artifact_id,
            expected_source_hash=expected_source_hash,
            db_session=session,
            attribution=attribution,
            _passages_of_rows=logical,
        )
