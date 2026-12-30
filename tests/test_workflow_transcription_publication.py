"""Disposable regression witnesses for transcription publication boundaries."""

import json
import os
import threading
import time
import wave
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import func, inspect, select

from pandrator.logic.cancellable_process import ProcessCancelled
from pandrator.logic.dubbing.transcript_normalization import normalize_transcript
from pandrator.web.artifacts.artifact_selection import selected_artifacts
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.db.job_execution import current_job_lease
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    Document,
    DocumentRevision,
    Job,
    Segment,
    SessionSource,
    SessionStageSelection,
    SourceAsset,
    TimedWord,
    UsageEvent,
    utcnow,
)
from pandrator.web.jobs.job_lease_fence import JobLeaseLost
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.subtitles.subtitle_records import store_timed_words_in_session
from pandrator.web.transcription.working_sound import remove_old_working_sound
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.web_test_support import prepare_web_test_data_root


def _row_payload(row):
    return {
        attribute.key: deepcopy(getattr(row, attribute.key))
        for attribute in inspect(row).mapper.column_attrs
    }


def _artifact(case, name, text, role, *, parents=()):
    path = case.paths.root / name
    path.write_text(text, encoding="utf-8")
    artifact = case.artifacts.register(
        path,
        kind="video" if name.endswith(".mp4") else "srt",
        role=role,
        session_id=case.session.id,
        parent_ids=list(parents),
    )
    return artifact, path


def _attach(case, artifact, role, kind):
    with case.database.session() as session:
        asset = SourceAsset(
            workspace_id=session.get_one(Artifact, artifact.id).workspace_id,
            artifact_id=artifact.id,
            display_name=artifact.relative_path,
            kind=kind,
            state="current",
        )
        session.add(asset)
        session.flush()
        session.add(
            SessionSource(
                session_id=case.session.id, source_asset_id=asset.id, role=role, is_current=True
            )
        )


def _snapshot(case):
    with case.database.session() as session:
        rows = [
            (model.__tablename__, identity, _row_payload(session.get(model, identity)))
            for model, identity in case.prior_rows
        ]
        selections = [
            _row_payload(row)
            for row in session.scalars(
                select(SessionStageSelection)
                .where(SessionStageSelection.session_id == case.session.id)
                .order_by(SessionStageSelection.stage_key)
            )
        ]
        selected = {
            key: artifact.id
            for key, artifact in selected_artifacts(session, case.session.id).items()
        }
    return {
        "rows": rows,
        "selections": selections,
        "selected": selected,
        "files": {str(path): path.read_bytes() for path in case.protected_files},
    }


def _assert_previous_preserved(case):
    assert _snapshot(case) == case.before


@pytest.fixture
def case(tmp_path, request):
    mode = getattr(request, "param", "caption-asr")
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    record = SessionService(database).create(
        "Transcription publication witness",
        workflow_kind="voiceover" if mode == "plain-asr" else "media_edit",
    )
    value = SimpleNamespace(
        paths=paths,
        database=database,
        session=record,
        mode=mode,
        artifacts=ArtifactService(database, paths),
        handlers=WorkflowHandlers(database, paths),
    )
    try:
        value.source, value.source_path = _artifact(
            value, "source.mp4", "original recording bytes", "upload"
        )
        _attach(value, value.source, "primary", "video")
        value.caption, value.caption_path = _artifact(
            value,
            "captions.srt",
            "1\n00:00:01,000 --> 00:00:02,000\nAlice: Hello, world!\n",
            "captions",
        )
        _attach(value, value.caption, "transcript", "srt")
        value.previous, previous_path = _artifact(
            value,
            "previous.srt",
            "1\n00:00:00,000 --> 00:00:01,000\nPrevious\n",
            "transcription",
            parents=[value.source.id],
        )
        document_id, revision_id = value.handlers.subtitles.store_srt_document(
            record.id, value.previous, "transcription", language="en"
        )
        previous_words_path = paths.root / "previous-words.json"
        previous_words_path.write_text(
            json.dumps(
                {
                    "schema": "pandrator.transcript.v1",
                    "segments": [
                        {
                            "text": "Previous",
                            "start_ms": 0,
                            "end_ms": 1000,
                            "words": [{"text": "Previous", "start_ms": 0, "end_ms": 1000}],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        value.handlers.subtitles.store_timed_words(revision_id, previous_words_path)
        value.child, child_path = _artifact(
            value,
            "corrected.srt",
            "1\n00:00:00,000 --> 00:00:01,000\nReviewed previous\n",
            "correction",
            parents=[value.previous.id],
        )
        child_document_id, child_revision_id = value.handlers.subtitles.store_srt_document(
            record.id, value.child, "correction", language="en", parent_artifact=value.previous
        )
        value.prior_rows = [
            (Artifact, value.previous.id),
            (Artifact, value.child.id),
            (Document, document_id),
            (DocumentRevision, revision_id),
            (Document, child_document_id),
            (DocumentRevision, child_revision_id),
            (ArtifactEdge, (value.source.id, value.previous.id)),
            (ArtifactEdge, (value.previous.id, value.child.id)),
        ]
        with database.session() as session:
            value.prior_rows.extend(
                (Segment, row.id)
                for row in session.scalars(
                    select(Segment).where(Segment.revision_id.in_([revision_id, child_revision_id]))
                )
            )
            value.prior_rows.extend(
                (TimedWord, row.id)
                for row in session.scalars(
                    select(TimedWord).where(TimedWord.revision_id == revision_id)
                )
            )
        value.protected_files = [
            previous_path,
            child_path,
            previous_words_path,
            value.source_path,
            value.caption_path,
        ]
        value.raw_srt_path = paths.root / "raw-asr.srt"
        value.raw_srt_path.write_text(
            "1\n00:00:01,100 --> 00:00:01,900\nHELLO WORLD\n", encoding="utf-8"
        )
        value.raw_words_path = paths.root / "raw-asr.json"
        value.raw_words_path.write_text(
            json.dumps(
                {
                    "schema": "pandrator.transcript.v1",
                    "segments": [
                        {
                            "id": "raw",
                            "text": "HELLO WORLD",
                            "start_ms": 1100,
                            "end_ms": 1900,
                            "words": [
                                {"text": "HELLO", "start_ms": 1100, "end_ms": 1400},
                                {"text": "WORLD", "start_ms": 1500, "end_ms": 1900},
                            ],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        value.result = SimpleNamespace(
            srt_path=str(value.raw_srt_path),
            word_timestamps_path=str(value.raw_words_path),
            engine="fixture-asr",
            compute_backend="cpu",
            resolved_language="en",
            routing={},
        )
        value.before = _snapshot(value)
        assert value.before["selected"]["transcribe"] == value.previous.id
        assert value.before["selected"]["correct"] == value.child.id
        yield value
    finally:
        database.dispose()


def _run(case, *, event=None, progress=None, transcriber=None):
    event = event if event is not None else threading.Event()
    progress = progress if progress is not None else lambda *_: None
    settings = {
        "caption_alignment_method": "ctc" if case.mode == "ctc" else "asr",
        "crispasr_vad_enabled": False,
    }
    arguments = {
        "session_id": case.session.id,
        "source_artifact_id": case.source.id,
        "settings": settings,
    }
    if case.mode != "ctc":
        with patch(
            "pandrator.logic.dubbing.transcription.transcribe_source_file_with_metadata",
            side_effect=transcriber if transcriber is not None else lambda *_a, **_k: case.result,
        ):
            return case.handlers.transcribe(arguments, progress, event)

    def extract(_source, directory, _name, **_kwargs):
        path = directory / "normalized.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\0\0" * 16000 * 3)
        return str(path)

    with (
        patch("pandrator.logic.dubbing.transcription.extract_audio", side_effect=extract),
        patch(
            "pandrator.logic.dubbing.crispasr.run_ctc_alignment",
            return_value=[
                {"word": "Hello,", "start": 1.1, "end": 1.4},
                {"word": "world!", "start": 1.5, "end": 1.9},
            ],
        ),
    ):
        return case.handlers.transcribe(arguments, progress, event)


def _assert_receipt(case, result, *, speaker_count, surfaces):
    with case.database.session() as session:
        artifact = session.get(Artifact, result["artifact_id"])
        metadata = artifact.metadata_json
        assert metadata.get("revision_id") == result["revision_id"]
        revision = session.get(DocumentRevision, result["revision_id"])
        document = session.get(Document, revision.document_id)
        assert metadata["document_id"] == document.id
        assert metadata["stage"] == document.stage == "transcription"
        assert metadata["has_speaker_metadata"] is bool(speaker_count)
        assert metadata["speaker_count"] == speaker_count
        segments = list(
            session.scalars(
                select(Segment)
                .where(Segment.revision_id == result["revision_id"])
                .order_by(Segment.ordinal)
            )
        )
        words = list(
            session.scalars(
                select(TimedWord)
                .where(TimedWord.revision_id == result["revision_id"])
                .order_by(TimedWord.ordinal)
            )
        )
        assert [word.text for word in words] == surfaces
        assert [(word.start_ms, word.end_ms) for word in words] == [(1100, 1400), (1500, 1900)]
        assert len(segments) == 1
        assert all(word.segment_id == segments[0].id for word in words)
        assert [word.speaker for word in words] == (
            ["Alice", "Alice"] if speaker_count else [None, None]
        )
        assert segments[0].speaker == ("Alice" if speaker_count else None)
        assert result["word_count"] == len(words) == 2


def test_caption_asr_success_retains_native_revision_receipt(case):
    result = _run(case)
    _assert_receipt(case, result, speaker_count=1, surfaces=["Hello,", "world!"])


@pytest.mark.parametrize("case", ["caption-asr", "plain-asr"], indirect=True)
def test_cancel_when_asr_returns_preserves_previous_output(case):
    event = threading.Event()

    def transcriber(*_args, cancel_event, **_kwargs):
        cancel_event.set()
        return case.result

    with pytest.raises(ProcessCancelled):
        _run(case, event=event, transcriber=transcriber)
    _assert_previous_preserved(case)


@pytest.mark.parametrize("case", ["caption-asr", "plain-asr"], indirect=True)
def test_cancel_at_publication_preparation_preserves_previous_output(case):
    event = threading.Event()
    reached = []
    threshold = 0.86 if case.mode == "caption-asr" else 0.9

    def progress(value, _detail=None):
        if value == threshold:
            reached.append(value)
            event.set()

    with pytest.raises(ProcessCancelled):
        _run(case, event=event, progress=progress)
    assert reached == [threshold]
    _assert_previous_preserved(case)


def _word_storage(case, side_effect):
    """Stand in for the storing of the words, which a plain transcription does in one step."""
    if case.mode == "plain-asr":
        return patch(
            "pandrator.web.transcription.workflow_transcription.store_timed_words_in_session",
            side_effect=side_effect,
        )
    return patch.object(case.handlers.subtitles, "store_timed_words", side_effect=side_effect)


def _everything(case):
    """How many rows there are, for a plain transcription that must leave nothing."""
    with case.database.session() as session:
        return {
            model.__tablename__: session.scalar(select(func.count()).select_from(model))
            for model in (Artifact, ArtifactEdge, Document, DocumentRevision, Segment, TimedWord)
        }


@pytest.mark.parametrize("case", ["caption-asr", "plain-asr", "ctc"], indirect=True)
def test_cancel_after_native_word_storage_preserves_previous_output(case):
    event = threading.Event()
    native = (
        store_timed_words_in_session
        if case.mode == "plain-asr"
        else case.handlers.subtitles.store_timed_words
    )
    before = _everything(case)
    stored = []

    def store_then_cancel(*args, **kwargs):
        count = native(*args, **kwargs)
        stored.append(count)
        event.set()
        return count

    with _word_storage(case, store_then_cancel):
        with pytest.raises(ProcessCancelled):
            _run(case, event=event)
    assert stored == [2]
    assert (_everything(case) == before) is (case.mode == "plain-asr")
    _assert_previous_preserved(case)


@pytest.mark.parametrize("case", ["caption-asr", "plain-asr"], indirect=True)
def test_native_word_storage_failure_preserves_previous_output(case):
    error = RuntimeError("sentinel word storage failure")
    before = _everything(case)
    with _word_storage(case, error):
        with pytest.raises(RuntimeError) as caught:
            _run(case)
    assert caught.value is error
    assert (_everything(case) == before) is (case.mode == "plain-asr")
    _assert_previous_preserved(case)


@contextmanager
def _worker_that_lost_its_job(case):
    with case.database.session() as session:
        job = Job(
            kind="workflow.transcribe",
            workspace_id=session.get_one(Artifact, case.source.id).workspace_id,
            payload_json={},
            status="running",
            lease_owner="the next worker",
            lease_generation=2,
            lease_expires_at=utcnow() + timedelta(minutes=5),
        )
        session.add(job)
        session.flush()
        job_id = job.id
    lease = current_job_lease.set({"job_id": job_id, "owner_id": "late", "lease_generation": 1})
    try:
        yield
    finally:
        current_job_lease.reset(lease)


@pytest.mark.parametrize("case", ["caption-asr", "plain-asr", "ctc"], indirect=True)
def test_a_worker_that_lost_its_job_replaces_nothing(case):
    before = _everything(case)
    with _worker_that_lost_its_job(case), pytest.raises(JobLeaseLost):
        _run(case)
    assert _everything(case) == before
    _assert_previous_preserved(case)


@pytest.mark.parametrize("case", ["caption-asr", "plain-asr", "ctc"], indirect=True)
@pytest.mark.parametrize("outcome", ["finished", "failed"])
def test_no_sound_is_left_behind(case, outcome):
    """An hour of recording leaves 115 MB, and nothing ever showed or removed it."""

    def transcriber(folder, *_args, **_kwargs):
        (folder / "recording.wav").write_bytes(b"sound")
        (folder / "recording_vocals.wav").write_bytes(b"sound")
        (folder / "recording.json").write_text("{}", encoding="utf-8")
        return case.result

    if outcome == "failed":
        with _word_storage(case, RuntimeError("full")), pytest.raises(RuntimeError):
            _run(case, transcriber=transcriber)
    else:
        _run(case, transcriber=transcriber)
    folders = list(case.paths.sessions.glob("*/stage-runs/transcribe-*"))
    assert folders
    assert not [sound for folder in folders for sound in folder.rglob("*.wav")]


def test_sound_of_earlier_versions_goes_after_a_week(case):
    folder = case.paths.sessions / "a-project" / "stage-runs" / "transcribe-1"
    folder.mkdir(parents=True)
    old, young, named = (folder / f"{name}.wav" for name in ("old", "young", "named"))
    for sound in (old, young, named):
        sound.write_bytes(b"sound")
    case.artifacts.register(named, kind="wav", role="upload", session_id=case.session.id)
    ago = time.time() - 8 * 24 * 3600
    for sound in (old, named):
        os.utime(sound, (ago, ago))
    assert remove_old_working_sound(case.database, case.paths) == len(b"sound")
    assert [sound.exists() for sound in (old, young, named)] == [False, True, True]


@pytest.mark.parametrize("case", ["caption-asr", "plain-asr"], indirect=True)
@pytest.mark.parametrize("outcome", ["finished", "failed"])
def test_what_a_cloud_service_was_paid_is_kept(case, outcome):
    words = json.loads(case.raw_words_path.read_text(encoding="utf-8"))
    words["metadata"] = {
        "usage": {
            "billable_audio_seconds": 3600,
            "estimated_cost_usd": 0.36,
            "cost_source": "published_list_price_estimate",
        }
    }
    case.raw_words_path.write_text(json.dumps(words), encoding="utf-8")
    result = None
    if outcome == "failed":
        with _word_storage(case, RuntimeError("full")), pytest.raises(RuntimeError):
            _run(case)
    else:
        result = _run(case)
    with case.database.session() as session:
        (event,) = session.scalars(select(UsageEvent))
        assert (event.stage, event.cost_usd) == ("transcription", 0.36)
        assert event.raw_usage_json["estimated"] and event.raw_usage_json["commercial"]
        if case.mode == "plain-asr":
            assert event.artifact_id == (result["artifact_id"] if result else None)


@pytest.mark.parametrize("case", ["plain-asr"], indirect=True)
def test_a_model_on_this_computer_costs_nothing(case):
    _run(case)
    with case.database.session() as session:
        assert session.scalar(select(func.count()).select_from(UsageEvent)) == 0


@pytest.mark.parametrize("case", ["plain-asr"], indirect=True)
def test_plain_asr_success_preserves_receipt_and_replaces_selection(case):
    result = _run(case)
    _assert_receipt(case, result, speaker_count=0, surfaces=["HELLO", "WORLD"])
    assert result["overlaps_clamped"] == 0
    assert result["overlaps_unresolved"] == 0
    with case.database.session() as session:
        assert (
            selected_artifacts(session, case.session.id)["transcribe"].id == result["artifact_id"]
        )
        assert session.get(Artifact, case.previous.id).state == "stale"
        assert session.get(Artifact, case.child.id).state == "stale"
        assert (
            session.get(
                ArtifactEdge, (result["artifact_id"], result["word_timestamps_artifact_id"])
            )
            is not None
        )
    for path in case.protected_files:
        assert path.read_bytes() == case.before["files"][str(path)]


@pytest.mark.parametrize("case", ["plain-asr"], indirect=True)
def test_plain_asr_reports_the_composition_overlap_counts(case):
    case.result = SimpleNamespace(
        srt_path=case.result.srt_path,
        word_timestamps_path=case.result.word_timestamps_path,
        engine="fixture-asr",
        compute_backend="cpu",
        resolved_language="en",
        routing={},
        overlaps_clamped=15,
        overlaps_unresolved=2,
    )

    result = _run(case)

    assert result["overlaps_clamped"] == 15
    assert result["overlaps_unresolved"] == 2


@pytest.mark.parametrize("case", ["plain-asr"], indirect=True)
def test_plain_asr_reports_the_language_check_in_its_result(case):
    case.result = SimpleNamespace(
        srt_path=case.result.srt_path,
        word_timestamps_path=case.result.word_timestamps_path,
        engine="fixture-asr",
        compute_backend="cpu",
        resolved_language="en",
        routing={
            "language_check": {
                "used": "en",
                "heard": "fr",
                "share": 0.8889,
                "message": "Most of this recording seems to be in French, but it was transcribed as English.",
            }
        },
        overlaps_clamped=0,
        overlaps_unresolved=0,
    )

    result = _run(case)

    assert result["language_check"] == {
        "used": "en",
        "heard": "fr",
        "share": 0.8889,
        "message": "Most of this recording seems to be in French, but it was transcribed as English.",
    }


def test_caption_native_moss_list_boundary_preserves_raw_bytes(case):
    """Exercise an injected/native result boundary, without a live-provider claim."""
    raw = json.dumps(
        [
            {"text": "HELLO", "start_ms": 1100, "end_ms": 1400, "moss_segment_id": "raw"},
            {"text": "WORLD", "start_ms": 1500, "end_ms": 1900, "moss_segment_id": "raw"},
        ]
    ).encode("utf-8")
    case.raw_words_path.write_bytes(raw)
    result = _run(case)
    assert case.raw_words_path.read_bytes() == raw
    _assert_receipt(case, result, speaker_count=1, surfaces=["Hello,", "world!"])


def test_caption_truthy_scalar_is_controlled_failure_with_evidence(case):
    case.raw_words_path.write_text(json.dumps("not a transcript"), encoding="utf-8")
    with pytest.raises(ValueError, match="could not be parsed and aligned"):
        _run(case)
    _assert_previous_preserved(case)
    with case.database.session() as session:
        evidence = list(
            session.scalars(
                select(Artifact).where(
                    Artifact.session_id == case.session.id,
                    Artifact.role.in_(["transcription_evidence", "recognition_word_timestamps"]),
                )
            )
        )
        assert {artifact.role for artifact in evidence} == {
            "transcription_evidence",
            "recognition_word_timestamps",
        }


@pytest.mark.parametrize("invalid", ["Infinity", "-Infinity"])
def test_normalizer_skips_nonfinite_word_and_retains_valid_span(invalid):
    transcript = normalize_transcript(
        {
            "schema": "pandrator.transcript.v1",
            "segments": [
                {
                    "id": "raw",
                    "text": "HELLO WORLD",
                    "start_ms": 1100,
                    "end_ms": 1900,
                    "words": [
                        {"text": "HELLO", "start_ms": invalid, "end_ms": 1400},
                        {"text": "WORLD", "start_ms": 1500, "end_ms": 1900},
                    ],
                }
            ],
        }
    )
    assert [(word.text, word.start_ms, word.end_ms) for word in transcript.words] == [
        ("WORLD", 1500, 1900),
    ]
    assert [(segment.start_ms, segment.end_ms) for segment in transcript.segments] == [(1100, 1900)]
