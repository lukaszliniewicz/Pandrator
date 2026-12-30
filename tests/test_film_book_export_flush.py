"""Book export keeps finished timing files while a long export is still running."""

from __future__ import annotations

import tempfile
import threading
import wave
from types import SimpleNamespace
from unittest import mock

import pytest
from sqlalchemy import select

from pandrator.logic.book_timing import AlignedBookText, BookWord
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db.database import Database
from pandrator.web.db.models import Artifact, AudioTake, GenerationSegment
from pandrator.web.exports import workflow_book_export
from pandrator.web.exports.workflow_book_export import export_book
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.jobs.workflow_output_context import OutputWorkflowContext
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from tests.web_test_support import prepare_web_test_data_root

COUNT = 200
BATCH = 100


@pytest.fixture
def book():
    with tempfile.TemporaryDirectory() as folder:
        paths = prepare_web_test_data_root(folder)
        database = Database(paths.database)
        artifacts = ArtifactService(database, paths)
        record = SessionService(database).create("Long frozen book", workflow_kind="audiobook")
        session_dir = paths.sessions / record.storage_key
        session_dir.mkdir(parents=True)
        context = OutputWorkflowContext(
            database,
            paths,
            artifacts,
            artifacts.resolve,
            lambda _id: session_dir,
            lambda _id: record,
            lambda _id, operation: session_dir / "operations" / operation,
        )
        generation = GenerationService(
            database, JobQueue(database), WorkspaceSettingsService(database)
        )
        plan = generation.create_plan(
            record.id,
            source_revision_id=None,
            segments=[{"text": f"Passage number {index}."} for index in range(COUNT)],
        )
        with database.session() as session:
            segments = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
        rate, frames = 44100, 4410
        manifest = []
        offset = 0
        for index, segment in enumerate(segments):
            path = session_dir / f"take-{index}.wav"
            with wave.open(str(path), "wb") as writer:
                writer.setframerate(rate)
                writer.setnchannels(1)
                writer.setsampwidth(2)
                writer.writeframes(b"\x01\x00" * frames)
            artifact = artifacts.register(
                path,
                kind="audio",
                role="generation_take",
                session_id=record.id,
                metadata={"source_text": segment.text, "synthesized_text": segment.text},
            )
            with database.session() as session:
                take = AudioTake(
                    generation_segment_id=segment.id,
                    artifact_id=artifact.id,
                    status="completed",
                    kind="tts",
                    revision=1,
                    is_active=False,
                    duration_ms=round(frames * 1000 / rate),
                )
                session.add(take)
                session.flush()
                manifest.append(
                    {
                        "take_id": take.id,
                        "segment_id": segment.id,
                        "take_revision": 1,
                        "segment_revision": segment.revision,
                        "artifact_id": artifact.id,
                        "kind": "tts",
                        "start_frame": offset,
                        "end_frame": offset + frames,
                        "node_kind": "paragraph",
                        "speaker": None,
                        "duration_ms": take.duration_ms,
                    }
                )
            offset += frames
        audio_path = session_dir / "assembly.wav"
        with wave.open(str(audio_path), "wb") as writer:
            writer.setframerate(rate)
            writer.setnchannels(1)
            writer.setsampwidth(2)
            writer.writeframes(b"\x01\x00" * offset)
        audio = artifacts.register(
            audio_path,
            kind="audio",
            role="assembled_audio",
            session_id=record.id,
            metadata={
                "takes": manifest,
                "audio_timeline": {"version": 1, "sample_rate_hz": rate, "total_frames": offset},
                "chapters": [],
            },
        )
        settings = {
            "export_mode": "subtitles",
            "book_style": "reading",
            "book_cue_mode": "passages",
            "book_text_mode": "auto",
            "book_use_native_timings": True,
            "subtitle_format": "srt",
        }
        inputs = SimpleNamespace(
            session_id=record.id,
            settings=settings,
            record=record,
            output_settings_snapshot={"version": 1, "sections": {"output": settings}},
            generation_run_ids=None,
            generation_run_id=None,
            voice_ids=[],
            extra={},
            audio=audio,
            assembled_audio_candidates=(audio,),
        )
        try:
            yield SimpleNamespace(
                database=database,
                artifacts=artifacts,
                paths=paths,
                context=context,
                inputs=inputs,
                audio=audio,
                rate=rate,
                frames=frames,
            )
        finally:
            database.dispose()


def _alignment(path, text, settings, work_dir, cancel_event):
    del path, settings, work_dir, cancel_event
    return AlignedBookText(
        text,
        (BookWord(text, 0, 100, 0, len(text)),),
        "fixture",
        {"duration_ms": 100},
    )


def _timing_count(book) -> int:
    with book.database.session() as session:
        return len(
            session.scalars(
                select(Artifact.id).where(
                    Artifact.session_id == book.inputs.session_id,
                    Artifact.role == "speech_timing",
                )
            ).all()
        )


def test_cancellation_after_150_passages_keeps_first_100_cached_timings(book):
    cancel = threading.Event()
    aligned = 0

    def cancelling_alignment(*args):
        nonlocal aligned
        aligned += 1
        if aligned == 150:
            cancel.set()
        return _alignment(*args)

    with (
        mock.patch(
            "pandrator.web.exports.workflow_book_export.align_book_text",
            side_effect=cancelling_alignment,
        ),
        # It also saves after some seconds, and a slow computer needs those for 100 passages.
        mock.patch.object(workflow_book_export._TimingFiles, "SECONDS", float("inf")),
    ):
        with pytest.raises(InterruptedError):
            export_book(book.context, book.inputs, book.audio, {}, lambda *_args: None, cancel)
        assert aligned == 150
        assert _timing_count(book) == BATCH

        cancel.clear()
        result = export_book(book.context, book.inputs, book.audio, {}, lambda *_args: None, cancel)
    assert result["book_timing_diagnostics"]["cache_hits"] == BATCH


def test_slow_clock_flushes_pending_timings_before_100(book):
    now = [0.0]
    aligned = 0

    def advancing_alignment(*args):
        nonlocal aligned
        aligned += 1
        now[0] += 11
        return _alignment(*args)

    original_publish = workflow_book_export.publish_outputs
    seen: list[int] = []

    def counted_publish(context, files):
        seen.append(len(files))
        return original_publish(context, files)

    with (
        mock.patch(
            "pandrator.web.exports.workflow_book_export.align_book_text",
            side_effect=advancing_alignment,
        ),
        mock.patch(
            "pandrator.web.exports.workflow_book_export.time.monotonic",
            side_effect=lambda: now[0],
        ),
        mock.patch(
            "pandrator.web.exports.workflow_book_export.publish_outputs",
            side_effect=counted_publish,
        ),
    ):
        result = export_book(
            book.context, book.inputs, book.audio, {}, lambda *_args: None, threading.Event()
        )
    assert result["book_timing_diagnostics"]["cache_hits"] == 0
    assert seen
    assert min(seen) < BATCH


def test_a_failed_batch_removes_only_the_files_that_are_not_registered(tmp_path):
    """Without a transaction of its own a context registers file by file."""
    paths = [tmp_path / f"{index}.json" for index in range(4)]
    for path in paths:
        path.write_text("{}", encoding="utf-8")

    def register(path, **_options):
        if path == paths[2]:
            raise OSError("The disk is full.")
        return SimpleNamespace(id=path.stem)

    context = SimpleNamespace(_publish_outputs=None, artifacts=SimpleNamespace(register=register))
    files = workflow_book_export._TimingFiles(context)
    files.waiting = [(index, path, {}) for index, path in enumerate(paths)]
    with pytest.raises(OSError, match="disk is full"):
        files.publish()
    files.discard()
    assert files.ids == {0: "0", 1: "1"}
    assert [path.exists() for path in paths] == [True, True, False, False]
