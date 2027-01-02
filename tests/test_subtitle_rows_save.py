"""Rows are saved as they were written, and exported as they were saved."""

from __future__ import annotations

import tempfile
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from pandrator.logic.dubbing.subtitle_finalization import finalize_srt_file
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db.models import Artifact, Segment
from pandrator.web.subtitles.export_subtitles import captions_exact
from pandrator.web.subtitles.logical_passages import attach_passages, stored_passages
from tests.web_test_support import prepare_web_test_data_root

# The second row holds the end of one sentence and the beginning of the next.
SOURCE = """1
00:00:00,000 --> 00:00:03,000
Good evening
and welcome.

2
00:00:03,000 --> 00:00:06,000
Tonight we talk about bees.
My guest keeps

3
00:00:06,000 --> 00:00:08,000
forty hives.
"""
PASSAGES = [
    ("Good evening and welcome.", 0, 3000, [0]),
    ("Tonight we talk about bees.", 3000, 5000, [1]),
    ("My guest keeps forty hives.", 5000, 8000, [1, 2]),
]


@pytest.fixture
def film():
    folder = tempfile.TemporaryDirectory()
    prepare_web_test_data_root(folder.name)
    bootstrap = BootstrapTokenStore()
    token = bootstrap.issue()
    app = create_app(
        data_root=folder.name,
        testing=True,
        bootstrap_tokens=bootstrap,
        background_maintenance=False,
    )
    client = app.test_client()
    csrf = client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()["csrf_token"]
    services = app.extensions["pandrator"]["services"]
    project = services.sessions.create("An evening about bees", workflow_kind="subtitles")
    path = services.paths.sessions / project.storage_key / "source.srt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SOURCE, encoding="utf-8")
    artifact = services.artifacts.register(
        path, kind="srt", role="correction", session_id=project.id
    )
    services.workflow_handlers.subtitles.store_srt_document(project.id, artifact, "correction")
    with services.database.session() as session:
        managed = session.get(Artifact, artifact.id)
        segments = _segments(session, managed)
        attach_passages(
            managed,
            [
                {
                    "id": f"p{number:06d}",
                    "text": text,
                    "start_ms": start,
                    "end_ms": end,
                    "speaker": "",
                    "source_cue_ids": [segments[index].id for index in cues],
                }
                for number, (text, start, end, cues) in enumerate(PASSAGES, start=1)
            ],
            source=managed,
        )
    try:
        yield SimpleNamespace(
            client=client,
            headers={"X-CSRF-Token": csrf},
            services=services,
            project=project,
            first=artifact.id,
        )
    finally:
        services.database.dispose()
        folder.cleanup()


def _segments(session, artifact):
    return list(
        session.scalars(
            select(Segment)
            .where(Segment.revision_id == artifact.metadata_json["revision_id"])
            .order_by(Segment.ordinal)
        )
    )


def _read(film, artifact_id):
    with film.services.database.session() as session:
        artifact = session.get(Artifact, artifact_id)
        rows = [
            {
                "origin_ids": [segment.id],
                "start_ms": segment.start_ms,
                "end_ms": segment.end_ms,
                "text": segment.text,
                "speaker": segment.speaker,
            }
            for segment in _segments(session, artifact)
        ]
        return SimpleNamespace(
            id=artifact_id,
            hash=artifact.content_hash,
            rows=rows,
            passages=[item["text"] for item in stored_passages(artifact)],
            exact=captions_exact(artifact),
            path=film.services.paths.managed_path(artifact.relative_path),
        )


def _save(film, before, revision, rows, **more):
    return film.client.post(
        f"/api/v1/sessions/{film.project.id}/subtitles/correction/rows",
        json={
            "source_artifact_id": before.id,
            "expected_source_hash": before.hash,
            "expected_revision": revision,
            "rows": rows,
            **more,
        },
        headers=film.headers,
    )


def _plain(rows):
    return [(row["start_ms"], row["end_ms"], row["text"]) for row in rows]


def test_a_row_of_two_sentences_is_split_joined_and_moved_and_exported_like_that(film, tmp_path):
    before = _read(film, film.first)
    first, second, third = before.rows
    rows = [
        {**first, "text": "Good\nevening and welcome.", "end_ms": 2900},
        {**second, "text": "Tonight we talk about bees.", "end_ms": 4800},
        {
            **third,
            "origin_ids": [*second["origin_ids"], *third["origin_ids"]],
            "text": "My guest keeps forty hives.",
            "start_ms": 4800,
        },
    ]
    answer = _save(film, before, 1, rows)
    assert answer.status_code == 201, answer.get_json()
    after = _read(film, answer.get_json()["artifact_id"])

    assert _plain(after.rows) == _plain(rows)
    assert after.passages == [text for text, *_rest in PASSAGES]
    assert after.exact
    # Limits that would lay out every row anew have no effect on it.
    exported = tmp_path / "exported.srt"
    finalize_srt_file(
        after.path,
        exported,
        {"max_chars_per_line": 12, "max_lines": 1, "subtitle_language": "en"},
        keep_captions=after.exact,
    )
    assert exported.read_text(encoding="utf-8") == after.path.read_text(encoding="utf-8")
    assert "Good\nevening and welcome." in exported.read_text(encoding="utf-8")


def test_the_next_save_starts_from_the_rows_of_the_last_one(film):
    before = _read(film, film.first)
    _first, second, third = before.rows
    joined = {
        **second,
        "origin_ids": [*second["origin_ids"], *third["origin_ids"]],
        "text": "Tonight we talk about bees.\nMy guest keeps forty hives.",
        "end_ms": third["end_ms"],
    }
    saved = _save(film, before, 1, [before.rows[0], joined]).get_json()
    between = _read(film, saved["artifact_id"])
    assert between.passages == [text for text, *_rest in PASSAGES]

    rows = [
        between.rows[0],
        {**between.rows[1], "text": "Tonight we talk about wasps.\nMy guest keeps forty hives."},
    ]
    again = _save(film, between, 2, rows)
    assert again.status_code == 201, again.get_json()
    after = _read(film, again.get_json()["artifact_id"])
    assert after.passages == [
        "Good evening and welcome.",
        "Tonight we talk about wasps.",
        "My guest keeps forty hives.",
    ]


def test_a_note_on_a_row_stays_with_it(film):
    before = _read(film, film.first)
    rows = [*before.rows[:2], {**before.rows[2], "review_state": "uncertain", "review_note": "14?"}]
    saved = _save(film, before, 1, rows).get_json()
    with film.services.database.session() as session:
        segments = _segments(session, session.get(Artifact, saved["artifact_id"]))
        assert segments[2].metadata_json["review_state"] == "uncertain"
        assert segments[2].metadata_json["review_note"] == "14?"
        assert segments[0].metadata_json["review_state"] == "clear"


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"end_ms": 2000, "start_ms": 2500}, "ends before it begins"),
        ({"text": "   "}, "has no text"),
        ({"origin_ids": ["somewhere-else"]}, "not in the version"),
    ],
)
def test_what_cannot_be_shown_is_refused_with_the_reason_and_changes_nothing(film, change, says):
    before = _read(film, film.first)
    answer = _save(film, before, 1, [{**before.rows[0], **change}, *before.rows[1:]])
    assert answer.status_code == 422
    assert says in answer.get_json()["error"]["message"]
    head = film.services.subtitle_review.documents(film.project.id)["stages"]["correction"]
    assert head["revision"] == 1


def test_a_save_on_an_older_version_is_refused_and_a_repeated_request_is_answered_once(film):
    before = _read(film, film.first)
    rows = [{**before.rows[0], "text": "Good evening, and welcome."}, *before.rows[1:]]
    film.headers["Idempotency-Key"] = "the-same-save"
    first = _save(film, before, 1, rows)
    second = _save(film, before, 1, rows)
    assert (first.status_code, second.status_code) == (201, 201)
    assert first.get_json() == second.get_json()
    film.headers["Idempotency-Key"] = "another-save"
    assert _save(film, before, 1, before.rows).status_code == 409


def _correct_third(film, between, text):
    column = film.services.subtitle_review.review(film.project.id, [between.id])["columns"][0]
    passages = [
        {name: item[name] for name in ("id", "text", "speaker", "start_ms", "end_ms")}
        for item in column["logical_passages"]
    ]
    passages[2]["text"] = text
    return film.client.post(
        f"/api/v1/sessions/{film.project.id}/subtitles/correction/passage-review",
        json={
            "source_artifact_id": between.id,
            "expected_source_hash": between.hash,
            "expected_composition_hash": column["composition_hash"],
            "expected_revision": 2,
            "passages": passages,
        },
        headers=film.headers,
    )


def test_a_corrected_sentence_leaves_the_rows_of_others_alone(film):
    """What somebody hands in speaks of sentences; the rows were laid out by hand."""
    before = _read(film, film.first)
    first, second, third = before.rows
    saved = _save(film, before, 1, [{**first, "text": "Good\nevening and welcome."}, second, third])
    between = _read(film, saved.get_json()["artifact_id"])
    answer = _correct_third(film, between, "My guest keeps 40 hives.")
    assert answer.status_code == 201, answer.get_json()
    after = _read(film, answer.get_json()["artifact_id"])
    assert after.passages[2] == "My guest keeps 40 hives."
    assert _plain(after.rows) == [
        (0, 3000, "Good\nevening and welcome."),
        (3000, 6000, "Tonight we talk about bees.\nMy guest keeps"),
        (6000, 8000, "40 hives."),
    ]


def test_a_row_goes_when_a_correction_leaves_no_word_of_it(film):
    """The narrow space of a number once stayed behind and stopped the whole correction."""
    before = _read(film, film.first)
    first, second, third = before.rows
    number = {**third, "text": "1\u202f000", "end_ms": 7000}
    saved = _save(
        film, before, 1, [first, second, number, {**third, "text": "hives.", "start_ms": 7000}]
    )
    between = _read(film, saved.get_json()["artifact_id"])
    assert between.passages[2] == "My guest keeps 1\u202f000 hives."
    answer = _correct_third(film, between, "My guest keeps hives.")
    assert answer.status_code == 201, answer.get_json()
    after = _read(film, answer.get_json()["artifact_id"])
    assert [row["text"] for row in after.rows[2:]] == ["hives."]
    assert after.rows[2]["start_ms"] == 7000


def test_a_row_can_open_a_new_utterance_in_the_middle_of_a_sentence(film):
    before = _read(film, film.first)
    rows = [*before.rows[:2], {**before.rows[2], "starts_new_turn": True}]
    after = _read(film, _save(film, before, 1, rows).get_json()["artifact_id"])
    assert after.passages[2:] == ["My guest keeps", "forty hives."]
    with film.services.database.session() as session:
        passages = stored_passages(session.get(Artifact, after.id))
    turns = [passage.get("turn_id") or "" for passage in passages]
    assert turns[0] == turns[1] == turns[2] != turns[3]


def test_laid_out_again_the_rows_follow_the_limits(film):
    """The way back from rows that somebody has saved."""
    before = _read(film, film.first)
    rows = [{**before.rows[0], "text": "Good\nevening\nand welcome."}, *before.rows[1:]]
    saved = _read(film, _save(film, before, 1, rows).get_json()["artifact_id"])
    column = film.services.subtitle_review.review(film.project.id, [saved.id])["columns"][0]
    answer = film.client.post(
        f"/api/v1/sessions/{film.project.id}/subtitles/correction/layout",
        json={
            "source_artifact_id": saved.id,
            "expected_source_hash": saved.hash,
            "expected_revision": 2,
            "expected_composition_hash": column["composition_hash"],
        },
        headers=film.headers,
    )
    assert answer.status_code == 201, answer.get_json()
    after = _read(film, answer.get_json()["artifact_id"])
    assert after.passages == [text for text, *_rest in PASSAGES]
    assert [row["text"] for row in after.rows] == [text for text, *_rest in PASSAGES]
    assert not after.exact


def test_a_long_row_without_a_line_break_gets_one_if_the_caller_asks(film):
    """A text field wraps what somebody types, so nobody sees that the break is missing."""
    before = _read(film, film.first)
    long = (
        "Good evening and a very warm welcome to everybody who has come out tonight "
        "in spite of all this rain."
    )
    rows = [{**before.rows[0], "text": long}, *before.rows[1:]]
    exact = _read(film, _save(film, before, 1, rows).get_json()["artifact_id"])
    assert exact.rows[0]["text"] == long

    # Nobody touched the first one now, so it stays; the last one is new.
    rows = [*exact.rows[:-1], {**exact.rows[-1], "text": long}]
    after = _read(
        film, _save(film, exact, 2, rows, break_long_lines=True).get_json()["artifact_id"]
    )
    assert after.rows[0]["text"] == long
    assert after.rows[-1]["text"].count("\n") == 1
    assert after.rows[-1]["text"].replace("\n", " ") == long
    own = [{**after.rows[0], "text": "Good\nevening."}, *after.rows[1:]]
    kept = _read(film, _save(film, after, 3, own, break_long_lines=True).get_json()["artifact_id"])
    assert kept.rows[0]["text"] == "Good\nevening."


def test_a_label_before_the_text_is_the_speaker_of_the_row_and_of_its_sentence(film):
    before = _read(film, film.first)
    rows = [dict(row) for row in before.rows]
    rows[0]["text"] = "[SPEAKER_01] Good evening and welcome."
    answer = _save(film, before, 1, rows)
    assert answer.status_code == 201, answer.get_json()
    after = _read(film, answer.get_json()["artifact_id"])
    assert (after.rows[0]["speaker"], after.rows[0]["text"]) == (
        "SPEAKER_01",
        "Good evening and welcome.",
    )
    with film.services.database.session() as session:
        sentence = stored_passages(session.get(Artifact, after.id))[0]
    assert (sentence["speaker"], sentence["text"]) == ("SPEAKER_01", "Good evening and welcome.")

    rows[0]["text"] = "[SPEAKER_01]"
    refused = _save(film, before, 1, rows)
    assert refused.status_code == 422
    assert "Row 1 has no text" in str(refused.get_json())
