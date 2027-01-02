"""Save the rows of a subtitle as somebody wrote them.

The other ways of saving start from passages and lay rows out again. Here the
rows come first: what is saved is what is exported, line breaks and times
included, and the passages underneath are worked out from it
(``pandrator.logic.dubbing.row_passages``).
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any

from sqlalchemy import select

from pandrator.logic.dubbing.row_passages import Row, passages_for_rows
from pandrator.logic.dubbing.srt_utils import close_empty_lines, split_speaker_label
from pandrator.logic.dubbing.subtitle_finalization import (
    SubtitleFinalizationConfig,
    wrap_subtitle_text,
)

from ..access.contracts import ProjectAction
from ..access.current_session_policy import require_current_session_access
from ..db.models import Artifact, Segment
from .export_subtitles import captions_exact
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


def _written_row(value: Mapping[str, Any]) -> Row:
    # "[SPEAKER_01] Hello." names the speaker, here as in every other way of saving.
    label, text = split_speaker_label(close_empty_lines(str(value["text"])).strip())
    return Row(
        text,
        int(value["start_ms"]),
        int(value["end_ms"]),
        str(value.get("speaker") or label or "").strip(),
        origins=tuple(value.get("origin_ids") or ()),
        opens=bool(value.get("starts_new_turn")),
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


def _with_line_breaks(
    rows: Sequence[Row], kept: Mapping[str, str], config: SubtitleFinalizationConfig
) -> list[Row]:
    """Divide what is too long for one line and was written without a break.

    A text field wraps what somebody types, so a missing line break is seldom
    a decision. One that is there is.
    """
    return [
        row
        if "\n" in row.text or [kept.get(origin) for origin in row.origins] == [row.text]
        else replace(row, text=wrap_subtitle_text(row.text, config))
        for row in rows
    ]


def _review_of(values: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        str(values.get("review_state") or "clear"),
        str(values.get("review_note") or ""),
        list(values.get("evidence_ids") or []),
        list(values.get("uncertain_source_cue_ids") or []),
    )


def _with_new_utterances(
    passages: list[dict[str, Any]],
    rows: Sequence[Row],
    owners: Sequence[tuple[int, ...]],
    seed: str,
) -> None:
    """A passage that opens an utterance, and those after it, get a turn of their own."""
    first_row: dict[int, int] = {}
    for number, shown in enumerate(owners):
        for index in shown:
            first_row.setdefault(index, number)
    turn: str | None = None
    followed: str | None = None
    for index, passage in enumerate(passages):
        known = str(passage.get("turn_id") or "")
        if known != followed:
            turn, followed = None, known
        number = first_row.get(index)
        if number is not None and rows[number].opens and owners[number][0] == index:
            digest = hashlib.sha256(f"rows:{seed}:{passage['id']}".encode()).hexdigest()
            turn = f"turn-{digest[:24]}"
        if turn is not None:
            passage["turn_id"] = turn


def prepare_rows(
    review: SubtitleReviewService,
    session_id: str,
    stage: str,
    expected_revision: int,
    values: Sequence[Mapping[str, Any]],
    *,
    source_artifact_id: str,
    expected_source_hash: str,
    break_long_lines: bool = False,
    dry_run: bool = False,
    attribution: dict[str, Any] | None = None,
) -> PreparedSubtitleReview | dict[str, Any]:
    """Prepare a revision that holds exactly these rows, for ``publish_prepared_review_in_session``."""
    with review.database.snapshot_session() as session:
        require_current_session_access(session, session_id, ProjectAction.EDIT)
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
        rows = [_written_row(value) for value in values]
        _require_showable(rows)
        unknown = {origin for row in rows for origin in row.origins} - set(saved)
        if unknown:
            raise ValueError("A row names a row that is not in the version it was made from.")
        before_rows = [_saved_row(segment) for segment in segments]
        if break_long_lines:
            rows = _with_line_breaks(
                rows,
                # A file that is already exported as it stands keeps what nobody touched.
                {row.id: row.text for row in before_rows} if captions_exact(source) else {},
                review.line_limits_in_session(session, source, segments),
            )
        made = passages_for_rows(passages, before_rows, rows)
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
        _with_new_utterances(logical, rows, made.owners, f"{source.id}:{source.content_hash}")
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


def prepare_layout(
    review: SubtitleReviewService,
    session_id: str,
    stage: str,
    expected_revision: int,
    *,
    source_artifact_id: str,
    expected_source_hash: str,
    expected_composition_hash: str,
    dry_run: bool = False,
    attribution: dict[str, Any] | None = None,
) -> PreparedSubtitleReview | dict[str, Any]:
    """Lay all rows out anew by the present limits; what somebody set by hand goes."""
    with review.database.snapshot_session() as session:
        require_current_session_access(session, session_id, ProjectAction.EDIT)
        source = session.get(Artifact, source_artifact_id)
        if source is None or source.session_id != session_id:
            raise KeyError(source_artifact_id)
        values = [dict(passage) for passage in source_passages(session, source)]
    return review.prepare_passage_review(
        session_id,
        stage,
        expected_revision,
        values,
        source_artifact_id=source_artifact_id,
        expected_source_hash=expected_source_hash,
        expected_composition_hash=expected_composition_hash,
        dry_run=dry_run,
        attribution=attribution,
        lay_out_again=True,
    )
