"""Long subtitle documents stay linear in queries and repeated layouts."""

from __future__ import annotations

import random
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import event

from pandrator.logic.dubbing import subtitle_projection, subtitle_rebalancing
from pandrator.logic.dubbing.subtitle_finalization import diagnose_srt_content
from pandrator.logic.dubbing.subtitle_projection import project_subtitle_display
from pandrator.logic.dubbing.subtitle_rebalancing import (
    SourceWordIndex,
)
from pandrator.web.db.models import Artifact
from pandrator.web.subtitles.subtitle_media import resolve_subtitle_media
from pandrator.web.subtitles.workflow_srt_documents import (
    SpeakerTimes,
    _structured_speaker,
)
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.web_test_support import SubtitleReviewService


def _review_service(case) -> SubtitleReviewService:
    services = case.app.extensions["pandrator"]
    return SubtitleReviewService(
        services["database"],
        services["artifacts"],
        lambda sid: services["paths"].sessions / services["sessions"].get(sid).storage_key,
    )


def test_catalog_selects_projection_columns_not_full_metadata(case) -> None:
    services = case.app.extensions["pandrator"]
    review = _review_service(case)
    record = services["sessions"].create("Film catalog", workflow_kind="subtitles")
    cues = [
        {
            "start_ms": index * 3000,
            "end_ms": index * 3000 + 2500,
            "text": f"Caption {index} of the film.",
            "speaker": "Speaker A",
        }
        for index in range(40)
    ]
    saved = review.save_review(record.id, "transcription", 0, cues)
    for number in range(1, 5):
        rows = [
            dict(row)
            for row in review.review(record.id, [saved["artifact_id"]])["columns"][0]["segments"]
        ]
        rows[0]["text"] = f"Revision {number}."
        saved = review.save_review(
            record.id,
            "transcription",
            saved["revision"],
            rows,
            source_artifact_id=saved["artifact_id"],
            expected_source_hash=review.review(record.id, [saved["artifact_id"]])["columns"][0][
                "source_content_hash"
            ],
        )
    statements: list[str] = []

    def record_sql(*args):
        statements.append(args[2])

    engine = services["database"].engine
    event.listen(engine, "before_cursor_execute", record_sql)
    try:
        catalog = review.catalog(record.id)
    finally:
        event.remove(engine, "before_cursor_execute", record_sql)
    assert len(catalog["items"]) == 5
    artifact_queries = [
        sql
        for sql in statements
        if "FROM artifacts" in sql and "ORDER BY artifacts.created_at" in sql
    ]
    assert artifact_queries
    assert all("artifacts.content_hash" not in sql for sql in artifact_queries)
    assert all("JSON_EXTRACT(artifacts.metadata_json" in sql for sql in artifact_queries)


def test_lineage_uses_a_bounded_number_of_queries(case) -> None:
    services = case.app.extensions["pandrator"]
    review = _review_service(case)
    record = services["sessions"].create("Film lineage", workflow_kind="subtitles")
    cues = [
        {
            "start_ms": index * 3000,
            "end_ms": index * 3000 + 2500,
            "text": f"Caption {index} of the film.",
            "speaker": None,
        }
        for index in range(20)
    ]
    saved = review.save_review(record.id, "transcription", 0, cues)
    for number in range(1, 9):
        column = review.review(record.id, [saved["artifact_id"]])["columns"][0]
        rows = [dict(row) for row in column["segments"]]
        rows[0]["text"] = f"Revision {number}."
        saved = review.save_review(
            record.id,
            "transcription",
            saved["revision"],
            rows,
            source_artifact_id=saved["artifact_id"],
            expected_source_hash=column["source_content_hash"],
        )
    statements: list[str] = []

    def record_sql(*args):
        statements.append(args[2])

    engine = services["database"].engine
    event.listen(engine, "before_cursor_execute", record_sql)
    try:
        with services["database"].session() as session:
            artifact = session.get_one(Artifact, saved["artifact_id"])
            with pytest.raises(ValueError, match="Attach a managed audio"):
                resolve_subtitle_media(session, record.id, artifact)
    finally:
        event.remove(engine, "before_cursor_execute", record_sql)
    assert len(statements) <= 6


def test_diarised_projection_reuses_layouts():
    rows = [
        {
            "start_ms": index * 2500,
            "end_ms": index * 2500 + 2200,
            "text": f"Caption number {index} about the tide coming in.",
            "speaker": f"Speaker {index % 4}",
            "turn_id": f"turn-{index}-{_copy}",
        }
        for index in range(60)
        for _copy in range(2)
    ]
    calls = 0
    original = subtitle_projection.finalize_segments

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return original(*args, **kwargs)

    with patch.object(subtitle_projection, "finalize_segments", counted):
        projected = project_subtitle_display(rows, {})
    assert len(projected) >= 60
    assert calls < 120


def test_source_word_window_excludes_words_ending_before_window_start():
    words = [
        {"text": "long", "start_ms": 0, "end_ms": 1000, "speaker": "A"},
        {"text": "inside", "start_ms": 100, "end_ms": 200, "speaker": "A"},
    ]
    assert [word.text for word in SourceWordIndex(words).for_window(500, 900, "A")] == ["long"]


def test_source_word_window_matches_brute_force_on_enclosed_words():
    rng = random.Random(23001231)
    speakers = ["A", "B", None]
    for _ in range(3000):
        words = []
        for _index in range(rng.randint(0, 12)):
            start = rng.randrange(0, 6) * 100 + rng.choice([0, 25, 50])
            end = start + rng.choice([-50, 0, 30, 100, 400, 900])
            words.append(
                {
                    "text": rng.choice(["", "long", "inside", "tide", "the"]),
                    "start_ms": start,
                    "end_ms": end,
                    "speaker": rng.choice(speakers),
                }
            )
        window_start = rng.randrange(0, 6) * 100 + rng.choice([0, 25, 50])
        window_end = window_start + rng.choice([50, 200, 500, 1200])
        speaker = rng.choice(["A", "B", "None"])
        expected = sorted(
            (word["start_ms"], word["end_ms"], word["text"])
            for word in words
            if word["speaker"] == speaker
            and word["text"]
            and word["start_ms"] < word["end_ms"]
            and word["start_ms"] < window_end
            and word["end_ms"] > window_start
        )
        actual = SourceWordIndex(words).for_window(window_start, window_end, speaker)
        assert [(word.start_ms, word.end_ms, word.text) for word in actual] == expected


def test_speaker_window_matches_brute_force_on_enclosed_candidates():
    rng = random.Random(23001232)
    speakers = ["A", "B", "", None]
    for _ in range(3000):
        candidates = []
        for _index in range(rng.randint(0, 12)):
            start = rng.randrange(0, 6) * 100 + rng.choice([0, 25, 50])
            end = start + rng.choice([-50, 0, 30, 100, 400, 900])
            candidates.append(
                SimpleNamespace(
                    start_ms=start,
                    end_ms=end,
                    speaker=rng.choice(speakers),
                    text=rng.choice(["", "Speaker A: hello", "A: tide", "plain"]),
                )
            )
        start = rng.randrange(0, 6) * 100 + rng.choice([0, 25, 50])
        end = start + rng.choice([50, 200, 500, 1200])
        spoken: dict[str, int] = {}
        for candidate in candidates:
            overlap = min(end, candidate.end_ms) - max(start, candidate.start_ms)
            speaker = _structured_speaker(candidate)
            if speaker and overlap > 0:
                spoken[speaker] = spoken.get(speaker, 0) + overlap
        # The first of two who speak equally long: dictionaries keep the order.
        expected = max(spoken, key=lambda name: spoken[name]) if spoken else ""
        assert SpeakerTimes(candidates).dominant(start, end) == expected


def test_a_line_of_one_wide_space_does_not_blame_another_caption():
    """The check of a file and its reading agree on where a caption ends."""
    content = (
        "1\n00:00:01,000 --> 00:00:02,000\n\u3000\nThe tide comes in.\n\n"
        "2\n00:00:05,000 --> 00:00:05,000\nIt goes out.\n"
    )
    report = diagnose_srt_content(content, {"min_duration_ms": 100})
    assert report["cue_count"] == 2
    assert [
        issue["ordinal"] for issue in report["issues"] if "invalid_duration" in issue["reasons"]
    ] == [2]


def test_earlier_versions_are_not_loaded_to_find_the_recording(case) -> None:
    services = case.app.extensions["pandrator"]
    review = _review_service(case)
    record = services["sessions"].create("Film versions", workflow_kind="subtitles")
    cues = [{"start_ms": 0, "end_ms": 2500, "text": "The tide.", "speaker": None}]
    saved = review.save_review(record.id, "transcription", 0, cues)
    for number in range(4):
        column = review.review(record.id, [saved["artifact_id"]])["columns"][0]
        rows = [dict(row) for row in column["segments"]]
        rows[0]["text"] = f"The tide, version {number}."
        saved = review.save_review(
            record.id,
            "transcription",
            saved["revision"],
            rows,
            source_artifact_id=saved["artifact_id"],
            expected_source_hash=column["source_content_hash"],
        )
    versions: list[Artifact] = []

    def loaded(artifact, _context):
        versions.append(artifact)

    event.listen(Artifact, "load", loaded)
    try:
        with services["database"].session() as session:
            artifact = session.get_one(Artifact, saved["artifact_id"])
            with pytest.raises(ValueError, match="Attach a managed audio"):
                resolve_subtitle_media(session, record.id, artifact)
            with_text = [item.id for item in versions if "metadata_json" in vars(item)]
    finally:
        event.remove(Artifact, "load", loaded)
    assert len(versions) == 5
    assert with_text == [saved["artifact_id"]]


def test_the_words_of_a_film_are_sorted_once_and_not_for_every_turn(monkeypatch):
    built = []
    original = subtitle_projection.SourceWordIndex

    def counted(words):
        built.append(len(words))
        return original(words)

    monkeypatch.setattr(subtitle_projection, "SourceWordIndex", counted)
    monkeypatch.setattr(subtitle_rebalancing, "SourceWordIndex", counted)
    turns = [
        {
            "start_ms": index * 4000,
            "end_ms": index * 4000 + 1900,
            "text": text,
            "speaker": f"Speaker {number % 3}",
            "source_turn_id": f"turn-{number}",
        }
        for number in range(40)
        for index, text in ((number * 2, "The tide comes in"), (number * 2 + 1, "and goes out."))
    ]
    words = [
        {"start_ms": turn["start_ms"], "end_ms": turn["end_ms"], "text": "tide"} for turn in turns
    ]
    assert project_subtitle_display(turns, {}, timing_words=words)
    assert built == [len(words)]
