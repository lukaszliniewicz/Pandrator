"""Canonical passage review persists source-owned edits and bounded display cues."""

from __future__ import annotations

import hashlib
import tempfile
import unittest
from copy import deepcopy
from itertools import pairwise
from unittest.mock import patch
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import event, select

from pandrator.web.accounts.auth import BootstrapTokenStore, Principal
from pandrator.web.api import create_app
from pandrator.web.artifacts.artifact_selection import choose_artifact
from pandrator.web.db.models import (
    Artifact,
    Base,
    Document,
    DocumentRevision,
    Segment,
    SubtitleEvidence,
    TimedWord,
)
from pandrator.web.http.schemas import (
    SubtitlePassageReviewRequest,
    SubtitleReviewRequest,
)
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from pandrator.web.subtitles.logical_passages import (
    attach_passages,
    materialize_speech_source,
    stored_passages,
)
from pandrator.web.subtitles.subtitle_review import ReviewedSubtitleSegment
from tests import test_web_subtitle_review as legacy_review_tests
from tests.web_test_support import prepare_web_test_data_root


@pytest.fixture
def review_case():
    case = legacy_review_tests.SubtitleReviewTests(methodName="runTest")
    case.setUp()
    try:
        yield case
    finally:
        case.tearDown()


def _source(case, srt: str, rows: list[dict], *, language: str = "en"):
    artifact = case._artifact(f"canonical-passage-{uuid4().hex}.srt", "correction", srt)
    with case.database.session() as session:
        managed = session.get(Artifact, artifact.id)
        document = session.get(Document, managed.metadata_json["document_id"])
        document.language = language
        segments = list(
            session.scalars(
                select(Segment)
                .where(Segment.revision_id == managed.metadata_json["revision_id"])
                .order_by(Segment.ordinal)
            )
        )
        prepared = []
        for raw in rows:
            row = deepcopy(raw)
            cue_indices = row.pop("cue_indices", [0])
            row["source_cue_ids"] = [segments[index].id for index in cue_indices]
            prepared.append(row)
        attach_passages(managed, prepared, source=managed)
        return managed.id, managed.content_hash, managed.metadata_json["revision_id"]


def _edits(rows: list[dict], **overrides) -> list[dict]:
    output = []
    for row in rows:
        edit = {
            "id": row["id"],
            "text": row["text"],
            "speaker": row.get("speaker", ""),
            "start_ms": row["start_ms"],
            "end_ms": row["end_ms"],
            "starts_new_turn": False,
            "review_state": row.get("review_state", "clear"),
            "review_note": row.get("review_note", ""),
            "deleted": False,
        }
        edit.update(overrides.get(row["id"], {}))
        output.append(edit)
    return output


def _save(
    case,
    source_id,
    source_hash,
    revision,
    values,
    *,
    composition_hash=None,
    dry_run=False,
):
    column = case.service.review(case.session.id, [source_id])["columns"][0]
    return case.service.save_passage_review(
        case.session.id,
        "correction",
        revision,
        values,
        dry_run=dry_run,
        source_artifact_id=source_id,
        expected_source_hash=source_hash,
        expected_composition_hash=composition_hash or column["composition_hash"],
    )


def _saved_rows(case, result):
    with case.database.session() as session:
        artifact = session.get(Artifact, result["artifact_id"])
        rows = stored_passages(artifact)
        segments = list(
            session.scalars(
                select(Segment)
                .where(Segment.revision_id == result["revision_id"])
                .order_by(Segment.ordinal)
            )
        )
        return deepcopy(rows), segments, artifact


def _database_snapshot(database):
    with database.engine.connect() as connection:
        return {
            table.name: tuple(
                tuple(row)
                for row in connection.execute(table.select().order_by(*table.primary_key.columns))
            )
            for table in sorted(Base.metadata.tables.values(), key=lambda item: item.name)
        }


def _file_inventory(root):
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file()
    }


def _test_principal():
    return Principal(
        subject="subtitle-review-test",
        kind="service",
        scopes=frozenset({"app.write"}),
        token_id=None,
        network_zone="loopback",
        target_instance_id="test-instance",
    )


def test_combined_display_can_edit_each_canonical_passage_independently(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:04,000\nFirst. Second.\n",
        [
            {
                "id": "spoken-a",
                "text": "First.",
                "start_ms": 0,
                "end_ms": 2000,
                "speaker": "ALICE",
                "turn_id": "turn-a",
                "source_passage_ids": ["ancestor-a"],
            },
            {
                "id": "spoken-b",
                "text": "Second.",
                "start_ms": 2000,
                "end_ms": 4000,
                "speaker": "BOB",
                "turn_id": "turn-b",
                "source_passage_ids": ["ancestor-b"],
            },
        ],
    )
    column = review_case.service.review(review_case.session.id, [source_id])["columns"][0]
    assert column["segments"][0]["edit_capabilities"]["ownership"] == "combined"
    source_rows = column["logical_passages"]
    values = _edits(
        source_rows,
        **{
            "spoken-a": {"text": "First edited."},
            "spoken-b": {"text": "Second edited."},
        },
    )

    result = _save(review_case, source_id, source_hash, 1, values)
    rows, segments, artifact = _saved_rows(review_case, result)

    assert [(row["id"], row["text"]) for row in rows] == [
        ("spoken-a", "First edited."),
        ("spoken-b", "Second edited."),
    ]
    assert [row["source_passage_ids"] for row in rows] == [
        ["ancestor-a"],
        ["ancestor-b"],
    ]
    assert [item.metadata_json["source_passage_ids"] for item in segments] == [
        ["spoken-a"],
        ["spoken-b"],
    ]
    assert all(item.metadata_json["canonical_passage_review"] for item in segments)
    reopened = review_case.service.review(review_case.session.id, [artifact.id])["columns"][0]
    assert [item["edit_capabilities"]["ownership"] for item in reopened["segments"]] == [
        "exact",
        "exact",
    ]


def test_passage_save_based_on_superseded_revision_is_refused(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:04,000\nFirst. Second.\n",
        [
            {
                "id": "p-one",
                "text": "First.",
                "start_ms": 0,
                "end_ms": 2000,
                "speaker": "",
                "turn_id": "same",
            },
            {
                "id": "p-two",
                "text": "Second.",
                "start_ms": 2000,
                "end_ms": 4000,
                "speaker": "",
                "turn_id": "same",
            },
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    first_values = _edits(rows, **{"p-one": {"text": "First saved."}})
    first = _save(review_case, source_id, source_hash, 1, first_values)
    assert first["revision"] == 2

    stale_values = _edits(rows, **{"p-two": {"text": "Second from an old base."}})
    with pytest.raises(RuntimeError, match="Subtitle revision changed from 1 to 2."):
        _save(review_case, source_id, source_hash, 1, stale_values)
    with pytest.raises(RuntimeError, match="Subtitle revision changed from 1 to 2."):
        _save(review_case, source_id, source_hash, 1, stale_values, dry_run=True)

    head = review_case.service.documents(review_case.session.id)["stages"]["correction"]
    assert head["revision"] == 2
    assert head["revision_id"] == first["revision_id"]

    head_column = review_case.service.review(review_case.session.id, [first["artifact_id"]])[
        "columns"
    ][0]
    head_values = _edits(
        head_column["logical_passages"],
        **{"p-two": {"text": "Second saved on the head."}},
    )
    saved_on_head = _save(
        review_case,
        first["artifact_id"],
        head_column["source_content_hash"],
        2,
        head_values,
    )
    assert saved_on_head["revision"] == 3


def test_whole_document_save_based_on_superseded_revision_is_refused(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:02,000\nFirst.\n\n2\n00:00:02,000 --> 00:00:04,000\nSecond.\n",
        [
            {
                "id": "p-one",
                "text": "First.",
                "start_ms": 0,
                "end_ms": 2000,
                "speaker": "",
                "turn_id": "same",
                "cue_indices": [0],
            },
            {
                "id": "p-two",
                "text": "Second.",
                "start_ms": 2000,
                "end_ms": 4000,
                "speaker": "",
                "turn_id": "same",
                "cue_indices": [1],
            },
        ],
    )
    column = review_case.service.review(review_case.session.id, [source_id])["columns"][0]
    segments = deepcopy(column["segments"])
    segments[0]["text"] = "Whole document first save."
    first = review_case.service.save_review(
        review_case.session.id,
        "correction",
        1,
        segments,
        source_artifact_id=source_id,
        expected_source_hash=source_hash,
    )
    assert first["revision"] == 2

    with pytest.raises(RuntimeError, match="Subtitle revision changed from 1 to 2."):
        review_case.service.save_review(
            review_case.session.id,
            "correction",
            1,
            deepcopy(segments),
            source_artifact_id=source_id,
            expected_source_hash=source_hash,
        )

    head = review_case.service.documents(review_case.session.id)["stages"]["correction"]
    assert head["revision"] == 2
    assert head["revision_id"] == first["revision_id"]


def test_review_column_names_the_document_head_revision(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:04,000\nFirst. Second.\n",
        [
            {
                "id": "p-one",
                "text": "First.",
                "start_ms": 0,
                "end_ms": 2000,
                "speaker": "",
                "turn_id": "same",
            },
            {
                "id": "p-two",
                "text": "Second.",
                "start_ms": 2000,
                "end_ms": 4000,
                "speaker": "",
                "turn_id": "same",
            },
        ],
    )
    column = review_case.service.review(review_case.session.id, [source_id])["columns"][0]
    assert column["active_revision_id"] == column["revision_id"]

    rows = column["logical_passages"]
    values = _edits(rows, **{"p-one": {"text": "First saved."}})
    saved = _save(review_case, source_id, source_hash, 1, values)

    older = review_case.service.review(review_case.session.id, [source_id])["columns"][0]
    assert older["active_revision_id"] == saved["revision_id"]
    assert older["active_revision_id"] != older["revision_id"]
    head = review_case.service.review(review_case.session.id, [saved["artifact_id"]])["columns"][0]
    assert head["active_revision_id"] == head["revision_id"]


def test_save_on_deliberately_selected_older_revision_publishes_once(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:04,000\nFirst. Second.\n",
        [
            {
                "id": "p-one",
                "text": "First.",
                "start_ms": 0,
                "end_ms": 2000,
                "speaker": "",
                "turn_id": "same",
            },
            {
                "id": "p-two",
                "text": "Second.",
                "start_ms": 2000,
                "end_ms": 4000,
                "speaker": "",
                "turn_id": "same",
            },
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    first_values = _edits(rows, **{"p-one": {"text": "First saved."}})
    first = _save(review_case, source_id, source_hash, 1, first_values)
    assert first["revision"] == 2

    with review_case.database.session() as session:
        choose_artifact(session, review_case.session.id, "correct", source_id)
    selected_values = _edits(rows, **{"p-one": {"text": "Saved on the selected older revision."}})
    selected_save = _save(review_case, source_id, source_hash, 1, selected_values)
    assert selected_save["revision"] == 3

    stale_values = _edits(rows, **{"p-two": {"text": "Second from an old base."}})
    with pytest.raises(RuntimeError, match="Subtitle revision changed from 1 to 3."):
        _save(review_case, source_id, source_hash, 1, stale_values)

    head = review_case.service.documents(review_case.session.id)["stages"]["correction"]
    assert head["revision"] == 3
    assert head["revision_id"] == selected_save["revision_id"]


def test_text_fix_in_combined_cue_keeps_its_timing(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:10,000 --> 00:00:12,000\nYes. Traditonal Christianity? Yes.\n",
        [
            {"id": "yes-a", "text": "Yes.", "start_ms": 10000, "end_ms": 10300, "speaker": "A"},
            {
                "id": "question",
                "text": "Traditonal Christianity?",
                "start_ms": 10300,
                "end_ms": 11500,
                "speaker": "A",
            },
            {"id": "yes-b", "text": "Yes.", "start_ms": 11500, "end_ms": 11800, "speaker": "A"},
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    values = _edits(rows, question={"text": "Traditional Christianity?"})

    preview = _save(review_case, source_id, source_hash, 1, values, dry_run=True)
    assert (preview["cue_count"], preview["previous_cue_count"], preview["retimed_cue_count"]) == (
        1,
        1,
        0,
    )
    result = _save(review_case, source_id, source_hash, 1, values)
    saved, segments, _artifact = _saved_rows(review_case, result)

    assert [row["text"] for row in saved] == ["Yes.", "Traditional Christianity?", "Yes."]
    assert [(item.start_ms, item.end_ms, item.text) for item in segments] == [
        (10000, 12000, "Yes. Traditional Christianity? Yes.")
    ]
    assert segments[0].metadata_json["source_passage_ids"] == ["yes-a", "question", "yes-b"]
    assert segments[0].metadata_json["canonical_passage_review"] is True


def test_combined_canonical_cue_saves_again_without_spreading_review_state(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:02,000\nYes. Rigth?\n\n"
        # Longer than its passage, so a resave checks its display fragment.
        "2\n00:00:01,500 --> 00:00:02,600\nMm.\n",
        [
            {
                "id": "yes",
                "text": "Yes.",
                "start_ms": 0,
                "end_ms": 1000,
                "speaker": "A",
                "review_state": "uncertain",
                "uncertain_source_cue_ids": [1],
                # With the sibling's note, the cue's joined note hits the cap.
                "review_note": "a" * 3999,
            },
            {
                "id": "right",
                "text": "Rigth?",
                "start_ms": 1000,
                "end_ms": 2000,
                "speaker": "A",
                "review_note": "b",
            },
            {
                "id": "mm",
                "text": "Mm.",
                "start_ms": 1500,
                "end_ms": 2500,
                "speaker": "B",
                "cue_indices": [1],
            },
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    published = _save(
        review_case, source_id, source_hash, 1, _edits(rows, right={"text": "Right?"})
    )
    _saved, segments, artifact = _saved_rows(review_case, published)
    assert segments[0].metadata_json["source_passage_ids"] == ["yes", "right"]

    column = review_case.service.review(review_case.session.id, [artifact.id])["columns"][0]
    keys = ReviewedSubtitleSegment.__annotations__
    values = [
        {key: value for key, value in item.items() if key in keys and not key.startswith("_")}
        for item in column["segments"]
    ]
    resaved = review_case.service.save_review(
        review_case.session.id,
        "correction",
        published["revision"],
        values,
        source_artifact_id=artifact.id,
        expected_source_hash=artifact.content_hash,
    )
    rows, _segments, _artifact = _saved_rows(review_case, resaved)

    by_id = {row["source_passage_ids"][0]: row for row in rows}
    assert by_id["yes"]["review_state"] == "uncertain"
    assert by_id["yes"]["uncertain_source_cue_ids"] == [1]
    assert by_id["right"]["review_state"] == "clear"
    assert by_id["right"]["uncertain_source_cue_ids"] == []
    assert by_id["yes"]["review_note"] == "a" * 3999
    assert by_id["right"]["review_note"] == "b"
    assert by_id["mm"]["text"] == "Mm."


def test_untouched_cues_keep_their_timing_when_another_passage_changes(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:01,500\nFirst line.\n\n"
        "2\n00:00:02,000 --> 00:00:03,000\nHi.\n\n"
        "3\n00:00:04,000 --> 00:00:06,000\nThird.\n",
        [
            {
                "id": "keep-a",
                "text": "First line.",
                "start_ms": 0,
                "end_ms": 1500,
                "speaker": "A",
                "cue_indices": [0],
            },
            {
                "id": "keep-b",
                "text": "Hi.",
                "start_ms": 2000,
                "end_ms": 2600,
                "speaker": "A",
                "cue_indices": [1],
            },
            {
                "id": "keep-c",
                "text": "Third.",
                "start_ms": 4000,
                "end_ms": 6000,
                "speaker": "B",
                "cue_indices": [2],
            },
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    values = _edits(rows, **{"keep-c": {"text": "Third, edited."}})

    preview = _save(review_case, source_id, source_hash, 1, values, dry_run=True)
    assert (preview["previous_cue_count"], preview["retimed_cue_count"]) == (3, 0)
    result = _save(review_case, source_id, source_hash, 1, values)
    _saved, segments, _artifact = _saved_rows(review_case, result)

    assert [(item.start_ms, item.end_ms, item.text) for item in segments] == [
        (0, 1500, "First line."),
        (2000, 3000, "Hi."),
        (4000, 6000, "Third, edited."),
    ]
    assert [item.metadata_json["source_passage_ids"] for item in segments] == [
        ["keep-a"],
        ["keep-b"],
        ["keep-c"],
    ]


def test_retimed_passage_borrows_free_time_for_minimum_duration(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:01,000\nOne.\n\n"
        "2\n00:00:02,000 --> 00:00:02,600\nTwo.\n\n"
        "3\n00:00:05,000 --> 00:00:06,000\nThree.\n",
        [
            {
                "id": "short-a",
                "text": "One.",
                "start_ms": 0,
                "end_ms": 1000,
                "speaker": "A",
                "cue_indices": [0],
            },
            {
                "id": "short-b",
                "text": "Two.",
                "start_ms": 2000,
                "end_ms": 2600,
                "speaker": "A",
                "cue_indices": [1],
            },
            {
                "id": "short-c",
                "text": "Three.",
                "start_ms": 5000,
                "end_ms": 6000,
                "speaker": "A",
                "cue_indices": [2],
            },
        ],
    )
    column = review_case.service.review(review_case.session.id, [source_id])["columns"][0]
    values = _edits(
        column["logical_passages"],
        **{
            "short-a": {"start_ms": 600, "end_ms": 900},
            "short-b": {"start_ms": 2100, "end_ms": 2400},
        },
    )

    result = _save(review_case, source_id, source_hash, 1, values)
    saved, segments, _artifact = _saved_rows(review_case, result)

    assert [(row["start_ms"], row["end_ms"]) for row in saved[:2]] == [(600, 900), (2100, 2400)]
    timings = [(item.start_ms, item.end_ms) for item in segments]
    assert timings[2] == (5000, 6000)
    minimum = 833
    gap = 80
    # The first cue extends forward into the free gap; the second, too.
    assert timings[0] == (600, 600 + minimum)
    assert timings[1] == (2100, 2100 + minimum)
    assert all(later[0] - earlier[1] >= gap for earlier, later in pairwise(timings))


def test_borrowed_time_stops_at_the_next_cue(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:01,000 --> 00:00:02,000\nOne.\n\n2\n00:00:02,000 --> 00:00:03,000\nTwo.\n",
        [
            {
                "id": "tight-a",
                "text": "One.",
                "start_ms": 1000,
                "end_ms": 2000,
                "speaker": "A",
                "cue_indices": [0],
            },
            {
                "id": "tight-b",
                "text": "Two.",
                "start_ms": 2000,
                "end_ms": 3000,
                "speaker": "A",
                "cue_indices": [1],
            },
        ],
    )
    column = review_case.service.review(review_case.session.id, [source_id])["columns"][0]
    values = _edits(column["logical_passages"], **{"tight-a": {"start_ms": 1500, "end_ms": 1800}})

    result = _save(review_case, source_id, source_hash, 1, values)
    _saved, segments, _artifact = _saved_rows(review_case, result)

    # Forward room ends 80 ms before the next cue, so the rest comes from before.
    assert [(item.start_ms, item.end_ms) for item in segments] == [
        (1920 - 833, 1920),
        (2000, 3000),
    ]


def test_longer_wording_gets_reading_time_instead_of_keeping_a_fast_cue(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:01,000\nHi.\n\n2\n00:00:05,000 --> 00:00:06,000\nBye.\n",
        [
            {
                "id": "fast-a",
                "text": "Hi.",
                "start_ms": 0,
                "end_ms": 1000,
                "speaker": "A",
                "cue_indices": [0],
            },
            {
                "id": "fast-b",
                "text": "Bye.",
                "start_ms": 5000,
                "end_ms": 6000,
                "speaker": "A",
                "cue_indices": [1],
            },
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    values = _edits(rows, **{"fast-a": {"text": "I would rather stay here and wait."}})

    result = _save(review_case, source_id, source_hash, 1, values)
    _saved, segments, _artifact = _saved_rows(review_case, result)

    assert segments[0].start_ms == 0
    assert 1000 < segments[0].end_ms <= 5000 - 80
    assert (segments[1].start_ms, segments[1].end_ms) == (5000, 6000)


def test_borrowed_time_never_widens_crosstalk(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:01,000 --> 00:00:03,000\nA long line from the first speaker.\n\n"
        "2\n00:00:01,500 --> 00:00:01,800\nYes.\n",
        [
            {
                "id": "talk-a",
                "text": "A long line from the first speaker.",
                "start_ms": 1000,
                "end_ms": 3000,
                "speaker": "A",
                "cue_indices": [0],
            },
            {
                "id": "talk-b",
                "text": "Yes.",
                "start_ms": 1500,
                "end_ms": 1800,
                "speaker": "B",
                "cue_indices": [1],
            },
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    values = _edits(rows, **{"talk-b": {"end_ms": 1750}})

    result = _save(review_case, source_id, source_hash, 1, values)
    _saved, segments, _artifact = _saved_rows(review_case, result)

    assert [(item.start_ms, item.end_ms, item.speaker) for item in segments] == [
        (1000, 3000, "A"),
        (1500, 1750, "B"),
    ]


def test_retimed_passage_cannot_overlap_a_kept_cue_of_another_speaker(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:01,000 --> 00:00:03,000\nFirst.\n\n2\n00:00:04,000 --> 00:00:05,000\nSecond.\n",
        [
            {
                "id": "kept-a",
                "text": "First.",
                "start_ms": 1000,
                "end_ms": 2000,
                "speaker": "A",
                "cue_indices": [0],
            },
            {
                "id": "moved-b",
                "text": "Second.",
                "start_ms": 4000,
                "end_ms": 5000,
                "speaker": "B",
                "cue_indices": [1],
            },
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    values = _edits(rows, **{"moved-b": {"start_ms": 2500, "end_ms": 3500}})

    with pytest.raises(ValueError, match="cross-speaker overlap"):
        _save(review_case, source_id, source_hash, 1, values)


def test_retimed_count_follows_the_cue_not_another_cues_old_timing(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:01,000\nFirst.\n\n2\n00:00:02,000 --> 00:00:03,000\nSecond.\n",
        [
            {
                "id": "count-a",
                "text": "First.",
                "start_ms": 0,
                "end_ms": 1000,
                "speaker": "A",
                "cue_indices": [0],
            },
            {
                "id": "count-b",
                "text": "Second.",
                "start_ms": 2000,
                "end_ms": 3000,
                "speaker": "A",
                "cue_indices": [1],
            },
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    values = _edits(
        rows,
        **{"count-a": {"start_ms": 2000, "end_ms": 3000}, "count-b": {"deleted": True}},
    )

    preview = _save(review_case, source_id, source_hash, 1, values, dry_run=True)

    assert (preview["cue_count"], preview["retimed_cue_count"]) == (1, 1)


def test_fragmented_passage_edits_preserve_anchors_evidence_and_materialized_speaker(
    review_case,
):
    source_id, source_hash, revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:02,000\nFirst fragment.\n\n"
        "2\n00:00:02,000 --> 00:00:04,000\nSecond fragment.\n",
        [
            {
                "id": "whole-utterance",
                "text": "First fragment. Second fragment.",
                "start_ms": 0,
                "end_ms": 4000,
                "speaker": "OLD VOICE",
                "turn_id": "turn-source",
                "source_passage_ids": ["upstream-passage"],
                "review_state": "uncertain",
                "review_note": "Keep this evidence.",
                "evidence_ids": ["source-evidence"],
                "uncertain_source_cue_ids": [1],
                "cue_indices": [0, 1],
            }
        ],
    )
    with review_case.database.session() as session:
        managed = session.get(Artifact, source_id)
        segments = list(
            session.scalars(
                select(Segment).where(Segment.revision_id == revision_id).order_by(Segment.ordinal)
            )
        )
        word_ids = []
        for ordinal, (word, start, end) in enumerate(
            [
                ("First", 0, 700),
                ("fragment", 700, 1900),
                ("Second", 2100, 2800),
                ("fragment", 2800, 3900),
            ]
        ):
            word = TimedWord(
                revision_id=revision_id,
                segment_id=segments[0 if ordinal < 2 else 1].id,
                ordinal=ordinal,
                text=word,
                start_ms=start,
                end_ms=end,
            )
            session.add(word)
            session.flush()
            word_ids.append(word.id)
        row = stored_passages(managed)[0]
        row["source_word_ids"] = word_ids
        source_cue_ids = list(row["source_cue_ids"])
        attach_passages(managed, [row], source=managed)
        session.add(
            SubtitleEvidence(
                id="source-evidence",
                session_id=review_case.session.id,
                source_artifact_id=source_id,
                source_revision_id=revision_id,
                source_segment_id=segments[0].id,
                cue_id=1,
                start_ms=0,
                end_ms=4000,
                clip_start_ms=0,
                clip_end_ms=4000,
                reason="Keep this evidence.",
                routes_json=["whisper"],
                audio_model_ids_json=[],
                status="completed",
                candidates_json=[],
                resolution_json={},
            )
        )
    column = review_case.service.review(review_case.session.id, [source_id])["columns"][0]
    assert [row["edit_capabilities"]["ownership"] for row in column["segments"]] == [
        "fragment",
        "fragment",
    ]
    edited = _edits(
        column["logical_passages"],
        **{
            "whole-utterance": {
                "text": "Reassembled canonical sentence.",
                "speaker": "NARRATOR",
                "review_note": "Retain the source evidence.",
            }
        },
    )
    result = _save(review_case, source_id, source_hash, 1, edited)
    rows, segments, artifact = _saved_rows(review_case, result)

    assert rows[0]["text"] == "Reassembled canonical sentence."
    assert rows[0]["speaker"] == "NARRATOR"
    assert rows[0]["source_word_ids"] == word_ids
    assert rows[0]["source_cue_ids"] == source_cue_ids
    assert rows[0]["source_passage_ids"] == ["upstream-passage"]
    assert rows[0]["evidence_ids"] == ["source-evidence"]
    assert rows[0]["uncertain_source_cue_ids"] == [1]
    assert rows[0]["turn_id"] == "turn-source"
    assert all(item.speaker == "NARRATOR" for item in segments)
    with review_case.database.session() as session:
        materialized = materialize_speech_source(session, session.get(Artifact, artifact.id))
        assert materialized is not None
        materialized_rows, materialized_revision_id = materialized
        passage_segment = session.scalar(
            select(Segment).where(Segment.revision_id == materialized_revision_id)
        )
        assert passage_segment.speaker == "NARRATOR"
        assert passage_segment.metadata_json["logical_passage"]["source_word_ids"] == word_ids
        assert passage_segment.metadata_json["logical_passage"]["evidence_ids"] == [
            "source-evidence"
        ]
        assert materialized_rows[0]["turn_id"] == "turn-source"


def test_cjk_reflow_stays_inside_the_canonical_passage_window(review_case):
    long_japanese = "これは字幕の再構成と表示幅を確認するための日本語テキストです。" * 4
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:20,000\n元の字幕です。\n",
        [
            {
                "id": "japanese-passage",
                "text": "元の字幕です。",
                "start_ms": 0,
                "end_ms": 20000,
                "speaker": "NARRATOR",
            }
        ],
        language="ja",
    )
    values = _edits(
        review_case.service.review(review_case.session.id, [source_id])["columns"][0][
            "logical_passages"
        ],
        **{"japanese-passage": {"text": long_japanese}},
    )

    result = _save(review_case, source_id, source_hash, 1, values)
    rows, segments, _artifact = _saved_rows(review_case, result)

    assert rows[0]["text"] == long_japanese
    assert len(segments) > 1
    assert all(0 <= item.start_ms < item.end_ms <= 20000 for item in segments)
    assert all(item.speaker == "NARRATOR" for item in segments)
    assert all(
        item.metadata_json["source_passage_ids"] == ["japanese-passage"] for item in segments
    )


def test_new_utterance_turn_carries_until_existing_source_turn_boundary(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:01,000\nFirst.\n\n"
        "2\n00:00:01,000 --> 00:00:02,000\nSecond.\n\n"
        "3\n00:00:02,000 --> 00:00:03,000\nThird.\n",
        [
            {
                "id": "turn-row-a",
                "text": "First.",
                "start_ms": 0,
                "end_ms": 1000,
                "speaker": "A",
                "turn_id": "turn-source-a",
            },
            {
                "id": "turn-row-b",
                "text": "Second.",
                "start_ms": 1000,
                "end_ms": 2000,
                "speaker": "A",
                "turn_id": "turn-source-a",
            },
            {
                "id": "turn-row-c",
                "text": "Third.",
                "start_ms": 2000,
                "end_ms": 3000,
                "speaker": "B",
                "turn_id": "turn-source-b",
            },
        ],
    )
    column = review_case.service.review(review_case.session.id, [source_id])["columns"][0]
    values = _edits(
        column["logical_passages"],
        **{"turn-row-a": {"starts_new_turn": True}},
    )
    result = _save(review_case, source_id, source_hash, 1, values)
    rows, _segments, _artifact = _saved_rows(review_case, result)

    assert rows[0]["turn_id"].startswith("turn-")
    assert rows[0]["turn_id"] == rows[1]["turn_id"]
    assert rows[0]["turn_id"] != "turn-source-a"
    assert rows[2]["turn_id"] == "turn-source-b"


def test_new_cross_speaker_overlap_is_rejected_but_inherited_crosstalk_is_kept(
    review_case,
):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:02,000\nFirst.\n\n2\n00:00:02,000 --> 00:00:04,000\nSecond.\n",
        [
            {"id": "cross-a", "text": "First.", "start_ms": 0, "end_ms": 2000, "speaker": "A"},
            {"id": "cross-b", "text": "Second.", "start_ms": 2000, "end_ms": 4000, "speaker": "B"},
        ],
    )
    source_rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    crossing = _edits(
        source_rows,
        **{"cross-a": {"end_ms": 2500}},
    )
    with pytest.raises(ValueError, match="cross-speaker overlap"):
        _save(review_case, source_id, source_hash, 1, crossing)

    overlap_id, overlap_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:03,000\nFirst.\n\n2\n00:00:02,000 --> 00:00:04,000\nSecond.\n",
        [
            {"id": "inherited-a", "text": "First.", "start_ms": 0, "end_ms": 3000, "speaker": "A"},
            {
                "id": "inherited-b",
                "text": "Second.",
                "start_ms": 2000,
                "end_ms": 4000,
                "speaker": "B",
            },
        ],
    )
    overlap_rows = review_case.service.review(review_case.session.id, [overlap_id])["columns"][0][
        "logical_passages"
    ]
    result = _save(review_case, overlap_id, overlap_hash, 1, _edits(overlap_rows))
    saved, _segments, _artifact = _saved_rows(review_case, result)
    assert [(row["start_ms"], row["end_ms"]) for row in saved] == [
        (0, 3000),
        (2000, 4000),
    ]


@pytest.mark.parametrize(
    ("kind", "message"),
    [
        ("missing", "every selected source passage"),
        ("duplicate", "Duplicate source passage id"),
        ("foreign", "every selected source passage"),
        ("all_deleted", "cannot be empty"),
    ],
)
def test_passage_set_must_be_exact_and_retain_speech(review_case, kind, message):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:01,000\nFirst.\n\n2\n00:00:01,000 --> 00:00:02,000\nSecond.\n",
        [
            {"id": "set-a", "text": "First.", "start_ms": 0, "end_ms": 1000, "speaker": "A"},
            {"id": "set-b", "text": "Second.", "start_ms": 1000, "end_ms": 2000, "speaker": "B"},
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    values = _edits(rows)
    if kind == "missing":
        values = values[:1]
    elif kind == "duplicate":
        values = [values[0], values[0], values[1]]
    elif kind == "foreign":
        values[1]["id"] = "foreign-row"
    else:
        for value in values:
            value["deleted"] = True
    with pytest.raises(ValueError, match=message) as saved_error:
        _save(review_case, source_id, source_hash, 1, values)
    with pytest.raises(ValueError, match=message) as preview_error:
        _save(review_case, source_id, source_hash, 1, values, dry_run=True)
    assert str(preview_error.value) == str(saved_error.value)


def test_explicit_passage_deletion_keeps_other_canonical_identity(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:01,000\nFirst.\n\n2\n00:00:01,000 --> 00:00:02,000\nSecond.\n",
        [
            {"id": "delete-a", "text": "First.", "start_ms": 0, "end_ms": 1000, "speaker": "A"},
            {"id": "delete-b", "text": "Second.", "start_ms": 1000, "end_ms": 2000, "speaker": "B"},
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    values = _edits(rows, **{"delete-a": {"deleted": True}})
    result = _save(review_case, source_id, source_hash, 1, values)
    saved, segments, _artifact = _saved_rows(review_case, result)
    assert [row["id"] for row in saved] == ["delete-b"]
    assert all(item.metadata_json["source_passage_ids"] == ["delete-b"] for item in segments)


def test_source_revision_hash_and_composition_hash_are_optimistic_guards(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:02,000\nOriginal.\n",
        [{"id": "guarded", "text": "Original.", "start_ms": 0, "end_ms": 2000, "speaker": "A"}],
    )
    values = _edits(
        review_case.service.review(review_case.session.id, [source_id])["columns"][0][
            "logical_passages"
        ]
    )
    with pytest.raises(RuntimeError, match="revision"):
        _save(review_case, source_id, source_hash, 2, values)
    with pytest.raises(RuntimeError, match="hash"):
        _save(review_case, source_id, "wrong-source-hash", 1, values)

    column = review_case.service.review(review_case.session.id, [source_id])["columns"][0]
    with review_case.database.immediate_session() as session:
        WorkspaceSettingsService(review_case.database).update_in_session(
            session,
            review_case.session.id,
            "subtitles",
            0,
            {"max_chars_per_line": 41},
        )
    with pytest.raises(RuntimeError, match="composition settings changed") as saved_error:
        _save(
            review_case,
            source_id,
            source_hash,
            1,
            values,
            composition_hash=column["composition_hash"],
        )
    with pytest.raises(RuntimeError, match="composition settings changed") as preview_error:
        _save(
            review_case,
            source_id,
            source_hash,
            1,
            values,
            composition_hash=column["composition_hash"],
            dry_run=True,
        )
    assert str(preview_error.value) == str(saved_error.value)


def test_legacy_dry_run_rejects_foreign_evidence_like_a_save(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:02,000\nTarget source.\n",
        [{"id": "target", "text": "Target source.", "start_ms": 0, "end_ms": 2000}],
    )
    foreign_session = review_case.sessions.create(
        "Foreign evidence source", workflow_kind="subtitles"
    )
    foreign_dir = review_case.paths.sessions / foreign_session.storage_key
    foreign_dir.mkdir(parents=True)
    foreign_path = foreign_dir / "foreign-evidence-source.srt"
    foreign_path.write_text(
        "1\n00:00:00,000 --> 00:00:02,000\nForeign source.\n",
        encoding="utf-8",
    )
    foreign_artifact = review_case.artifacts.register(
        foreign_path,
        kind="srt",
        role="correction",
        session_id=foreign_session.id,
    )
    review_case.handlers.subtitles.store_srt_document(
        foreign_session.id, foreign_artifact, "correction"
    )
    with review_case.database.session() as session:
        managed = session.get(Artifact, foreign_artifact.id)
        revision_id = managed.metadata_json["revision_id"]
        source_segment = session.scalar(select(Segment).where(Segment.revision_id == revision_id))
        session.add(
            SubtitleEvidence(
                id="foreign-session-evidence",
                session_id=foreign_session.id,
                source_artifact_id=managed.id,
                source_revision_id=revision_id,
                source_segment_id=source_segment.id,
                cue_id=1,
                start_ms=0,
                end_ms=2000,
                clip_start_ms=0,
                clip_end_ms=2000,
                reason="Evidence from a different session.",
                routes_json=["whisper"],
                audio_model_ids_json=[],
                status="completed",
                candidates_json=[],
                resolution_json={},
            )
        )

    values = [
        {
            "start_ms": 0,
            "end_ms": 2000,
            "text": "Reviewed with foreign evidence.",
            "evidence_ids": ["foreign-session-evidence"],
        }
    ]
    with pytest.raises(ValueError, match="must belong to this session") as saved_error:
        review_case.service.save_review(
            review_case.session.id,
            "correction",
            1,
            values,
            source_artifact_id=source_id,
            expected_source_hash=source_hash,
        )
    with pytest.raises(ValueError, match="must belong to this session") as preview_error:
        review_case.service.save_review(
            review_case.session.id,
            "correction",
            1,
            values,
            dry_run=True,
            source_artifact_id=source_id,
            expected_source_hash=source_hash,
        )
    assert str(preview_error.value) == str(saved_error.value)


def test_registration_failure_rolls_back_passage_revision_and_published_file(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:02,000\nOriginal.\n",
        [{"id": "rollback", "text": "Original.", "start_ms": 0, "end_ms": 2000, "speaker": "A"}],
    )
    values = _edits(
        review_case.service.review(review_case.session.id, [source_id])["columns"][0][
            "logical_passages"
        ],
        **{"rollback": {"text": "Changed."}},
    )
    destination = review_case.session_dir / "reviewed_correction_r2.srt"
    with patch.object(
        review_case.artifacts,
        "register_in_session",
        side_effect=RuntimeError("register failed"),
    ):
        with pytest.raises(RuntimeError, match="register failed"):
            _save(review_case, source_id, source_hash, 1, values)
    assert not destination.exists()
    with review_case.database.session() as session:
        artifact = session.get(Artifact, source_id)
        revisions = list(
            session.scalars(
                select(DocumentRevision).where(
                    DocumentRevision.document_id == artifact.metadata_json["document_id"]
                )
            )
        )
        assert [row.revision_number for row in revisions] == [1]


def test_passage_request_rejects_client_owned_ancestry_and_word_ids():
    request = {
        "source_artifact_id": "source",
        "expected_source_hash": "hash",
        "expected_revision": 1,
        "expected_composition_hash": "settings-hash",
        "passages": [
            {
                "id": "p000001",
                "text": "Text.",
                "speaker": "A",
                "start_ms": 0,
                "end_ms": 1000,
                "source_word_ids": ["forged-word"],
            }
        ],
    }
    with pytest.raises(ValidationError):
        SubtitlePassageReviewRequest.model_validate(request)


@pytest.mark.parametrize(
    ("model", "payload_data"),
    [
        (
            SubtitleReviewRequest,
            {
                "expected_revision": 0,
                "segments": [{"start_ms": 0, "end_ms": 1000, "text": "Text."}],
            },
        ),
        (
            SubtitlePassageReviewRequest,
            {
                "source_artifact_id": "source",
                "expected_source_hash": "hash",
                "expected_revision": 1,
                "expected_composition_hash": "settings-hash",
                "passages": [
                    {
                        "id": "p000001",
                        "text": "Text.",
                        "start_ms": 0,
                        "end_ms": 1000,
                    }
                ],
            },
        ),
    ],
)
def test_dry_run_fields_are_strict_booleans(model, payload_data):
    payload_data["dry_run"] = 1
    with pytest.raises(ValidationError):
        model.model_validate(payload_data)


def test_four_selected_columns_share_a_bounded_composition_snapshot(review_case):
    artifacts = [
        review_case._artifact(
            f"bounded-passage-{index}.srt",
            "correction",
            f"1\n00:00:00,000 --> 00:00:02,000\nColumn {index}.\n",
        )
        for index in range(4)
    ]
    select_count = 0

    def count_selects(_connection, _cursor, statement, _parameters, _context, _executemany):
        nonlocal select_count
        if statement.lstrip().upper().startswith("SELECT"):
            select_count += 1

    event.listen(review_case.database.engine, "before_cursor_execute", count_selects)
    try:
        payload = review_case.service.review(
            review_case.session.id, [artifact.id for artifact in artifacts]
        )
    finally:
        event.remove(review_case.database.engine, "before_cursor_execute", count_selects)

    assert len(payload["columns"]) == 4
    assert len({column["composition_hash"] for column in payload["columns"]}) == 1
    assert len({str(column["composition_settings"]) for column in payload["columns"]}) == 1
    # The settings snapshot is resolved once for the whole request, so adding
    # the remaining selected columns stays under this measured four-column cap.
    assert select_count <= 39


class PassageReviewRouteTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
            background_maintenance=False,
        )
        self.client = self.app.test_client()
        csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()[
            "csrf_token"
        ]
        self.headers = {"X-CSRF-Token": csrf}
        self.services = self.app.extensions["pandrator"]["services"]
        self.session = self.services.sessions.create(
            "Canonical passage route", workflow_kind="subtitles"
        )
        self.session_dir = self.services.paths.sessions / self.session.storage_key
        self.session_dir.mkdir(parents=True, exist_ok=True)
        path = self.session_dir / "route-source.srt"
        path.write_text(
            "1\n00:00:00,000 --> 00:00:02,000\nOriginal.\n",
            encoding="utf-8",
        )
        artifact = self.services.artifacts.register(
            path,
            kind="srt",
            role="correction",
            session_id=self.session.id,
        )
        self.services.workflow_handlers.subtitles.store_srt_document(
            self.session.id, artifact, "correction"
        )
        with self.services.database.session() as session:
            managed = session.get(Artifact, artifact.id)
            segment = session.scalar(
                select(Segment).where(Segment.revision_id == managed.metadata_json["revision_id"])
            )
            attach_passages(
                managed,
                [
                    {
                        "id": "route-passage",
                        "text": "Original.",
                        "start_ms": 0,
                        "end_ms": 2000,
                        "speaker": "NARRATOR",
                        "source_cue_ids": [segment.id],
                    }
                ],
                source=managed,
            )
            self.source_id = managed.id
            self.source_hash = managed.content_hash
            self.source_revision = session.get(
                DocumentRevision, managed.metadata_json["revision_id"]
            ).revision_number
        self.column = self.services.subtitle_review.review(self.session.id, [self.source_id])[
            "columns"
        ][0]

    def tearDown(self):
        self.app.extensions["pandrator"]["database"].dispose()
        self.temporary.cleanup()

    def test_legacy_mutation_dry_run_preserves_state_and_same_key_can_commit(self):
        request = SubtitleReviewRequest.model_validate(
            {
                "source_artifact_id": self.source_id,
                "expected_source_hash": self.source_hash,
                "expected_revision": self.source_revision,
                "segments": [
                    {
                        "start_ms": 0,
                        "end_ms": 2000,
                        "text": "Legacy dry run review.",
                    }
                ],
                "dry_run": True,
            }
        )
        database = self.services.database
        with database.session() as session:
            document_id = session.get(Artifact, self.source_id).metadata_json["document_id"]
        before_rows = _database_snapshot(database)
        before_files = _file_inventory(self.session_dir)
        result = self.services.subtitle_mutations.save_review(
            self.session.id,
            "correction",
            request,
            principal=_test_principal(),
            idempotency_key="legacy-dry-run-key",
        )

        self.assertEqual(200, result.status_code)
        self.assertFalse(result.replayed)
        self.assertEqual(
            {
                "dry_run": True,
                "validated": True,
                "session_id": self.session.id,
                "stage": "correction",
                "document_id": document_id,
                "revision": self.source_revision,
                "source_artifact_id": self.source_id,
                "source_content_hash": self.source_hash,
                "cue_count": 1,
                "logical_passage_count": 1,
            },
            result.payload,
        )
        self.assertEqual(before_rows, _database_snapshot(database))
        self.assertEqual(before_files, _file_inventory(self.session_dir))

        committed = self.services.subtitle_mutations.save_review(
            self.session.id,
            "correction",
            request.model_copy(update={"dry_run": False}),
            principal=_test_principal(),
            idempotency_key="legacy-dry-run-key",
        )
        self.assertEqual(201, committed.status_code)
        self.assertFalse(committed.replayed)
        self.assertEqual(self.source_revision + 1, committed.payload["revision"])

    def test_canonical_mutation_dry_run_preserves_state_and_same_key_can_commit(self):
        request = SubtitlePassageReviewRequest.model_validate(
            {
                "source_artifact_id": self.source_id,
                "expected_source_hash": self.source_hash,
                "expected_revision": self.source_revision,
                "expected_composition_hash": self.column["composition_hash"],
                "passages": [
                    {
                        "id": "route-passage",
                        "text": "Canonical dry run review.",
                        "speaker": "NARRATOR",
                        "start_ms": 0,
                        "end_ms": 2000,
                    }
                ],
                "dry_run": True,
            }
        )
        database = self.services.database
        with database.session() as session:
            document_id = session.get(Artifact, self.source_id).metadata_json["document_id"]
        before_rows = _database_snapshot(database)
        before_files = _file_inventory(self.session_dir)
        result = self.services.subtitle_mutations.save_passage_review(
            self.session.id,
            "correction",
            request,
            principal=_test_principal(),
            idempotency_key="canonical-dry-run-key",
        )

        self.assertEqual(200, result.status_code)
        self.assertFalse(result.replayed)
        self.assertEqual(True, result.payload["dry_run"])
        self.assertEqual(True, result.payload["validated"])
        self.assertEqual(self.session.id, result.payload["session_id"])
        self.assertEqual("correction", result.payload["stage"])
        self.assertEqual(document_id, result.payload["document_id"])
        self.assertEqual(self.source_revision, result.payload["revision"])
        self.assertEqual(self.source_id, result.payload["source_artifact_id"])
        self.assertEqual(self.source_hash, result.payload["source_content_hash"])
        self.assertEqual(self.column["composition_hash"], result.payload["composition_hash"])
        self.assertEqual(1, result.payload["logical_passage_count"])
        self.assertGreaterEqual(result.payload["cue_count"], 1)
        self.assertEqual(before_rows, _database_snapshot(database))
        self.assertEqual(before_files, _file_inventory(self.session_dir))

        committed = self.services.subtitle_mutations.save_passage_review(
            self.session.id,
            "correction",
            request.model_copy(update={"dry_run": False}),
            principal=_test_principal(),
            idempotency_key="canonical-dry-run-key",
        )
        self.assertEqual(201, committed.status_code)
        self.assertFalse(committed.replayed)
        self.assertEqual(self.source_revision + 1, committed.payload["revision"])

    def test_same_key_retry_after_prepare_conflict_replays_committed_result(self):
        request = SubtitlePassageReviewRequest.model_validate(
            {
                "source_artifact_id": self.source_id,
                "expected_source_hash": self.source_hash,
                "expected_revision": self.source_revision,
                "expected_composition_hash": self.column["composition_hash"],
                "passages": [
                    {
                        "id": "route-passage",
                        "text": "Committed before the race.",
                        "speaker": "NARRATOR",
                        "start_ms": 0,
                        "end_ms": 2000,
                    }
                ],
            }
        )
        committed = self.services.subtitle_mutations.save_passage_review(
            self.session.id,
            "correction",
            request,
            principal=_test_principal(),
            idempotency_key="race-replay-key",
        )
        self.assertEqual(201, committed.status_code)

        original_lookup = self.services.idempotency.replay_if_present
        lookups = {"count": 0}

        def racing_lookup(session, **kwargs):
            lookups["count"] += 1
            if lookups["count"] == 1:
                return None
            return original_lookup(session, **kwargs)

        conflict = RuntimeError("Subtitle revision changed from 1 to 2.")
        with (
            patch.object(
                self.services.idempotency,
                "replay_if_present",
                side_effect=racing_lookup,
            ),
            patch.object(
                self.services.subtitle_mutations.review,
                "prepare_passage_review",
                side_effect=conflict,
            ),
        ):
            replayed = self.services.subtitle_mutations.save_passage_review(
                self.session.id,
                "correction",
                request,
                principal=_test_principal(),
                idempotency_key="race-replay-key",
            )
        self.assertTrue(replayed.replayed)
        self.assertEqual(committed.payload, replayed.payload)
        self.assertGreaterEqual(lookups["count"], 2)

        with patch.object(
            self.services.subtitle_mutations.review,
            "prepare_passage_review",
            side_effect=conflict,
        ):
            with self.assertRaisesRegex(RuntimeError, "Subtitle revision changed from 1 to 2."):
                self.services.subtitle_mutations.save_passage_review(
                    self.session.id,
                    "correction",
                    request,
                    principal=_test_principal(),
                    idempotency_key="race-replay-other-key",
                )

    def test_canonical_route_replays_idempotent_response(self):
        response_body = {
            "source_artifact_id": self.source_id,
            "expected_source_hash": self.source_hash,
            "expected_revision": self.source_revision,
            "expected_composition_hash": self.column["composition_hash"],
            "passages": [
                {
                    "id": "route-passage",
                    "text": "Reviewed through the canonical route.",
                    "speaker": "NARRATOR",
                    "start_ms": 0,
                    "end_ms": 2000,
                    "starts_new_turn": False,
                    "review_state": "clear",
                    "review_note": "",
                    "deleted": False,
                }
            ],
        }
        headers = {**self.headers, "Idempotency-Key": "canonical-passage-review-1"}
        path = f"/api/v1/sessions/{self.session.id}/subtitles/correction/passage-review"
        first = self.client.post(path, json=response_body, headers=headers)
        replay = self.client.post(path, json=response_body, headers=headers)

        self.assertEqual(201, first.status_code, first.get_json())
        self.assertEqual(201, replay.status_code, replay.get_json())
        self.assertEqual("true", replay.headers.get("Idempotency-Replayed"))
        self.assertEqual(first.get_json(), replay.get_json())
        with self.services.database.session() as session:
            document = session.scalar(
                select(Document).where(
                    Document.session_id == self.session.id,
                    Document.stage == "correction",
                )
            )
            revisions = list(
                session.scalars(
                    select(DocumentRevision).where(DocumentRevision.document_id == document.id)
                )
            )
            self.assertEqual([1, 2], [row.revision_number for row in revisions])

    def test_passage_save_based_on_superseded_revision_is_refused_over_http(self):
        path = f"/api/v1/sessions/{self.session.id}/subtitles/correction/passage-review"
        body = {
            "source_artifact_id": self.source_id,
            "expected_source_hash": self.source_hash,
            "expected_revision": self.source_revision,
            "expected_composition_hash": self.column["composition_hash"],
            "passages": [
                {
                    "id": "route-passage",
                    "text": "Saved first over HTTP.",
                    "speaker": "NARRATOR",
                    "start_ms": 0,
                    "end_ms": 2000,
                }
            ],
        }
        first = self.client.post(
            path,
            json=body,
            headers={**self.headers, "Idempotency-Key": "canonical-head-save-1"},
        )
        self.assertEqual(201, first.status_code, first.get_json())

        stale_body = deepcopy(body)
        stale_body["passages"][0]["text"] = "Built on the old revision."
        second = self.client.post(
            path,
            json=stale_body,
            headers={**self.headers, "Idempotency-Key": "canonical-head-save-2"},
        )
        self.assertEqual(409, second.status_code, second.get_json())
        error = second.get_json()["error"]
        self.assertEqual("revision_conflict", error["code"])
        self.assertEqual(
            f"Subtitle revision changed from {self.source_revision} to {self.source_revision + 1}.",
            error["message"],
        )
        with self.services.database.session() as session:
            document = session.scalar(
                select(Document).where(
                    Document.session_id == self.session.id,
                    Document.stage == "correction",
                )
            )
            revisions = list(
                session.scalars(
                    select(DocumentRevision).where(DocumentRevision.document_id == document.id)
                )
            )
            self.assertEqual(
                [self.source_revision, self.source_revision + 1],
                sorted(row.revision_number for row in revisions),
            )


def test_shared_passage_resaves_when_one_cue_also_owns_another(review_case):
    # C1 owns A and B; C2 owns only B. An unchanged resave must not expect a
    # display fragment of B from C1, which validates as a two-passage cue.
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:02,000\nAlpha. Bravo one\n\n"
        "2\n00:00:02,000 --> 00:00:03,000\nbravo two.\n",
        [
            {"id": "a", "text": "Alpha.", "start_ms": 0, "end_ms": 1000, "speaker": "A"},
            {
                "id": "b",
                "text": "Bravo one bravo two.",
                "start_ms": 1000,
                "end_ms": 3000,
                "speaker": "A",
                "cue_indices": [0, 1],
            },
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    published = _save(review_case, source_id, source_hash, 1, _edits(rows))
    _saved, segments, artifact = _saved_rows(review_case, published)
    assert [item.metadata_json["source_passage_ids"] for item in segments] == [["a", "b"], ["b"]]
    shown = review_case.service.review(review_case.session.id, [artifact.id])["columns"][0]
    assert [
        (row["edit_capabilities"]["ownership"], row["edit_capabilities"]["text"])
        for row in shown["segments"]
    ] == [("combined", False), ("fragment", False)]

    column = review_case.service.review(review_case.session.id, [artifact.id])["columns"][0]
    keys = ReviewedSubtitleSegment.__annotations__
    values = [
        {key: value for key, value in item.items() if key in keys and not key.startswith("_")}
        for item in column["segments"]
    ]
    resaved = review_case.service.save_review(
        review_case.session.id,
        "correction",
        published["revision"],
        values,
        source_artifact_id=artifact.id,
        expected_source_hash=artifact.content_hash,
    )
    rows, _segments, _artifact = _saved_rows(review_case, resaved)
    assert [(row["source_passage_ids"], row["text"]) for row in rows] == [
        (["a"], "Alpha."),
        (["b"], "Bravo one bravo two."),
    ]


def _shared_passage_layout(review_case):
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:00,000 --> 00:00:02,000\nAlpha. Bravo one\n\n"
        "2\n00:00:02,000 --> 00:00:03,000\nbravo two.\n",
        [
            {"id": "a", "text": "Alpha.", "start_ms": 0, "end_ms": 1000, "speaker": "A"},
            {
                "id": "b",
                "text": "Bravo one bravo two.",
                "start_ms": 1000,
                "end_ms": 3000,
                "speaker": "A",
                "cue_indices": [0, 1],
            },
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    published = _save(review_case, source_id, source_hash, 1, _edits(rows))
    _saved, _segments, artifact = _saved_rows(review_case, published)
    column = review_case.service.review(review_case.session.id, [artifact.id])["columns"][0]
    keys = ReviewedSubtitleSegment.__annotations__
    values = [
        {key: value for key, value in item.items() if key in keys and not key.startswith("_")}
        for item in column["segments"]
    ]
    return published, artifact, values


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("omit_combined", "combines this passage with another must be kept"),
        ("edit_shared_fragment", "edit their source passages separately"),
        ("omit_own_cue", "every inherited source segment exactly once"),
        ("change_fragment_speaker", "edit their source passages separately"),
    ],
)
def test_shared_passage_save_cannot_drop_the_combined_cue_text(review_case, change, message):
    published, artifact, values = _shared_passage_layout(review_case)
    if change == "omit_combined":
        values = values[1:]
    elif change == "omit_own_cue":
        values = values[:1]
    elif change == "change_fragment_speaker":
        values[1]["speaker"] = "B"
    else:
        values[1]["text"] = "bravo 2."
    with pytest.raises(ValueError, match=message):
        review_case.service.save_review(
            review_case.session.id,
            "correction",
            published["revision"],
            values,
            source_artifact_id=artifact.id,
            expected_source_hash=artifact.content_hash,
        )


def test_legacy_resave_keeps_explicit_cue_ownership(review_case):
    # The first cue keeps a display window longer than its passage and
    # overlapping the next passage; ownership, not timing, links them.
    source_id, source_hash, _revision_id = _source(
        review_case,
        "1\n00:00:01,000 --> 00:00:03,000\nAlpha.\n\n2\n00:00:02,500 --> 00:00:03,500\nBravo.\n",
        [
            {"id": "a", "text": "Alpha.", "start_ms": 1000, "end_ms": 2000, "speaker": "A"},
            {
                "id": "b",
                "text": "Bravo.",
                "start_ms": 2500,
                "end_ms": 3500,
                "speaker": "B",
                "cue_indices": [1],
            },
        ],
    )
    rows = review_case.service.review(review_case.session.id, [source_id])["columns"][0][
        "logical_passages"
    ]
    saved = _save(review_case, source_id, source_hash, 1, _edits(rows))
    keys = ReviewedSubtitleSegment.__annotations__
    for _round in range(2):
        _rows, segments, artifact = _saved_rows(review_case, saved)
        column = review_case.service.review(review_case.session.id, [artifact.id])["columns"][0]
        values = [
            {key: value for key, value in item.items() if key in keys and not key.startswith("_")}
            for item in column["segments"]
        ]
        saved = review_case.service.save_review(
            review_case.session.id,
            "correction",
            saved["revision"],
            values,
            source_artifact_id=artifact.id,
            expected_source_hash=artifact.content_hash,
        )
        rows, segments, _artifact = _saved_rows(review_case, saved)
        assert [(item.start_ms, item.end_ms) for item in segments] == [(1000, 3000), (2500, 3500)]
        assert [item.metadata_json.get("canonical_passage_review") for item in segments] == [
            True,
            True,
        ]
        assert [item.metadata_json["source_passage_ids"] for item in segments] == [
            [rows[0]["id"]],
            [rows[1]["id"]],
        ]


def _add_evidence(review_case, artifact, segment, evidence_id, start_ms, end_ms):
    with review_case.database.session() as session:
        session.add(
            SubtitleEvidence(
                id=evidence_id,
                session_id=review_case.session.id,
                source_artifact_id=artifact.id,
                source_revision_id=segment.revision_id,
                source_segment_id=segment.id,
                cue_id=1,
                start_ms=start_ms,
                end_ms=end_ms,
                clip_start_ms=start_ms,
                clip_end_ms=end_ms,
                reason="Listen here.",
                routes_json=["whisper"],
                audio_model_ids_json=[],
                status="completed",
                candidates_json=[],
                resolution_json={},
            )
        )


def test_shared_passage_evidence_follows_the_passage_it_overlaps(review_case):
    # C1 owns A (0-1000) and B (1000-3000) and shows 0-2000; C2 owns B and
    # shows 2000-3000. Evidence at 2500-2600 lies in B but outside C1.
    published, artifact, values = _shared_passage_layout(review_case)
    with review_case.database.session() as session:
        segments = list(
            session.scalars(
                select(Segment)
                .where(Segment.revision_id == published["revision_id"])
                .order_by(Segment.ordinal)
            )
        )
    _add_evidence(review_case, artifact, segments[1], "b-evidence", 2500, 2600)
    # The review shows a passage's evidence on every cue that holds it.
    for value in values:
        value["evidence_ids"] = ["b-evidence"]
    resaved = review_case.service.save_review(
        review_case.session.id,
        "correction",
        published["revision"],
        values,
        source_artifact_id=artifact.id,
        expected_source_hash=artifact.content_hash,
    )
    rows, _segments, _artifact = _saved_rows(review_case, resaved)
    assert [(row["text"], row["evidence_ids"]) for row in rows] == [
        ("Alpha.", []),
        ("Bravo one bravo two.", ["b-evidence"]),
    ]
