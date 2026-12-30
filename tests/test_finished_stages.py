"""A continuation that is claimed again goes on; it does not begin at its first stage."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pydub import AudioSegment
from sqlalchemy import func, select

from pandrator.web.db.models import (
    Artifact,
    GenerationPlan,
    GenerationRun,
    GenerationSegment,
    Job,
    utcnow,
)
from pandrator.web.db.storage_admission import StoragePressure
from pandrator.web.jobs.jobs import Worker
from tests.test_workflow_plan_continuation import WORDS, _speech_settings, _start_voiceover
from tests.test_workflow_plan_continuation import case as case  # noqa: F401

SRT = "".join(
    f"{number + 1}\n00:00:{number * 9:02d},000 --> 00:00:{number * 9 + 2:02d},000\n{words}\n\n"
    for number, words in enumerate(WORDS)
)


def _no_room(*_args, **_options):
    raise StoragePressure(
        label="export", estimated_bytes=100, free_bytes=0, reserved_bytes=0, headroom_bytes=0
    )


class Work:
    """A film that is translated, voiced and exported, with stand-ins that count."""

    def __init__(self, case):
        self.case, self.id = case, _start_voiceover(case)
        self.database = case.extension["database"]
        self.handlers = case.extension["workflow_handlers"]
        self.jobs = case.extension["services"].jobs
        self.translated: list[int] = []
        self.spoken: list[str] = []
        self.progress: list[float] = []
        with self.database.session() as session:
            chosen = session.scalar(select(Artifact).where(Artifact.role == "translation"))
            self.source = chosen.metadata_json["source_artifact_id"]

    def translate(self, _payload, _progress, _cancel):
        self.translated.append(1)
        file = Path(self.case.temporary.name) / f"again-{len(self.translated)}.srt"
        file.write_text(SRT, encoding="utf-8")
        made = self.case.extension["artifacts"].register(
            file,
            kind="srt",
            role="translation",
            session_id=self.id,
            parent_ids=[self.source],
            metadata={"source_artifact_id": self.source},
        )
        return {"artifact_id": made.id}

    def speak(self, text, _settings, **_options):
        self.spoken.append(text)
        return AudioSegment.silent(duration=20)

    def start(self, **payload):
        return self.jobs.enqueue(
            "workflow.continue",
            {
                "session_id": self.id,
                "target_stage": "export",
                "rerun_stages": ["translate"],
                "settings": {"export_mode": "audio", "audio_mode": "dubbing_only"},
                **payload,
            },
            session_id=self.id,
        ).id

    @contextmanager
    def stand_ins(self, export):
        with (
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=self.speak),
            patch.object(self.handlers, "translate", side_effect=self.translate),
            patch.object(self.handlers.delivery, "export_variant", side_effect=export),
            patch.object(self.handlers, "export", side_effect=export),
            _speech_settings(self.case),
        ):
            yield

    def claim(self):
        """Let a worker take the job once, whether or not its time has come."""
        with self.database.session() as session:
            for job in session.scalars(select(Job).where(Job.kind == "workflow.continue")):
                if job.available_at is not None:
                    job.available_at = utcnow() - timedelta(seconds=1)
        Worker(self.jobs, "worker", self.handlers.handlers()).run_once()

    def job(self, job_id) -> Job:
        with self.database.session() as session:
            job = session.get_one(Job, job_id)
            session.expunge(job)
            return job

    def runs(self) -> int:
        with self.database.session() as session:
            return session.scalar(select(func.count()).select_from(GenerationRun)) or 0


def test_a_full_disk_does_not_buy_the_same_work_again(case):
    work = Work(case)
    exported = {"artifact_id": "exported"}
    with work.stand_ins(_no_room):
        job_id = work.start()
        for _ in range(3):
            work.claim()
            waiting = work.job(job_id)
            assert (waiting.status, waiting.error_code) == ("queued", "storage_pressure")
            assert (len(work.translated), work.spoken, work.runs()) == (1, WORDS, 1)
            assert [item["stage"] for item in waiting.result_json["artifacts"]] == [
                "translate",
                "generate_audio",
            ]
    with work.stand_ins(lambda *_args: exported):
        work.claim()
    done = work.job(job_id)
    assert (done.status, len(work.translated), len(work.spoken)) == ("succeeded", 1, 3)
    # What the job answers in the end is the same as without the wait.
    assert set(done.result_json) == {"artifacts", "target_stage"}
    assert [item["stage"] for item in done.result_json["artifacts"]] == [
        "translate",
        "generate_audio",
        "export",
    ]


def test_what_somebody_changed_meanwhile_is_made_again(case):
    work = Work(case)
    with work.stand_ins(_no_room):
        work.start()
        work.claim()
        with work.database.session() as session:
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == work.id)
            )
            passage = session.scalar(
                select(GenerationSegment).where(
                    GenerationSegment.plan_revision_id == plan.active_revision_id,
                    GenerationSegment.ordinal == 1,
                )
            )
            passage.text = "Something else is said here."
        work.spoken.clear()
        work.claim()
    assert "Something else is said here." in work.spoken
    assert len(work.translated) == 1


def test_another_translation_chosen_meanwhile_is_translated_again(case):
    work = Work(case)
    with work.stand_ins(_no_room):
        work.start()
        work.claim()
        first = len(work.translated)
        # Somebody makes another version of it, which counts now.
        work.translate(None, None, None)
        work.claim()
    assert first == 1 and len(work.translated) == 3


def test_another_job_begins_at_the_beginning(case):
    work = Work(case)
    with work.stand_ins(lambda *_args: {"artifact_id": "exported"}):
        for _ in range(2):
            work.start()
            work.claim()
    assert len(work.translated) == 2


def test_a_finished_stage_counts_in_the_progress(case):
    work = Work(case)
    seen = []
    with work.stand_ins(lambda *_args: {"artifact_id": "exported"}):
        work.handlers.continue_workflow(
            {
                "session_id": work.id,
                "target_stage": "export",
                "settings": {"export_mode": "subtitles"},
            },
            lambda value, *_detail: seen.append(round(value, 2)),
            type("Never", (), {"is_set": lambda self: False})(),
        )
    # The translation was there: its half of the bar is behind us before the export.
    assert work.translated == [] and seen[0] == 0.5 and seen[-1] == 1.0
    assert seen == sorted(seen)


def test_an_export_that_waits_for_space_has_published_nothing(case):
    """The captions come after the sound; before, each try left one more set of them."""
    work = Work(case)
    recording = Path(case.temporary.name) / "recording.wav"
    AudioSegment.silent(duration=300).export(recording, format="wav").close()
    upload = case.extension["artifacts"].register(
        recording, kind="wav", role="upload", session_id=work.id
    )
    payload = {"session_id": work.id, "settings": {"audio_mode": "source"}}

    def exports() -> list[str]:
        with work.database.session() as session:
            return sorted(
                session.scalars(select(Artifact.role).where(Artifact.role.like("export%")))
            )

    def room(_context, _folder, _bytes, *, label):
        if label == "source audio export":
            _no_room()

    exports_module = "pandrator.web.exports"
    attached = patch(
        f"{exports_module}.export_inputs.resolve_media_source",
        return_value=SimpleNamespace(artifact=upload),
    )
    full = patch(f"{exports_module}.workflow_export.reserve_output_space", side_effect=room)
    with attached, full:
        for _ in range(2):
            with pytest.raises(StoragePressure):
                work.handlers.export(payload, lambda *_: None, threading.Event())
            assert exports() == []
    with attached:
        result = work.handlers.export(payload, lambda *_: None, threading.Event())
    assert exports() == [
        "export_source_audio",
        "export_subtitle_source",
        "export_subtitle_translation",
    ]
    with work.database.session() as session:
        first = session.get_one(Artifact, result["artifact_ids"][0])
        assert first.relative_path.endswith(".srt")
