"""Voice conversion converts the right recording, or says that it could not."""

from __future__ import annotations

import io
from contextlib import contextmanager
from unittest.mock import Mock, patch

import pytest
import requests
from pydub import AudioSegment
from sqlalchemy import select

from pandrator.logic import rvc_handler
from pandrator.web.access.contracts import AccessDenied
from pandrator.web.cast import plan_blocks
from pandrator.web.db.models import Artifact, AudioTake, GenerationRun, Job
from pandrator.web.generation import segment_renderer
from pandrator.web.generation import workflow_generation_execution as execution
from pandrator.web.generation.generation_summary import get_generation_summary
from pandrator.web.jobs.jobs import Worker
from pandrator.web.providers.tts_providers import TtsCapabilities
from tests import test_generation_edit_audio as edit_audio
from tests.test_generation_edit_audio import page

CONVERT = {"rvc": {"enabled": True, "model": "narrator", "rvc_model": "narrator"}}


@pytest.fixture
def case():
    yield from edit_audio.case.__wrapped__()


class Services:
    """Speech whose length grows with every sentence, and a conversion that adds 1 ms."""

    def __init__(self) -> None:
        self.spoken: list[str] = []
        self.converted: list[int] = []
        self.online = True
        self.lost_after: int | None = None
        self.on_convert = lambda: None

    def speak(self, text, _settings, **_options):
        self.spoken.append(str(text))
        return AudioSegment.silent(duration=100 * len(self.spoken))

    def get(self, _url, **_options):
        if not self.online:
            raise requests.ConnectionError("refused")
        return Mock(json=lambda: {"ready": True, "models": ["narrator", "other"]})

    def post(self, _url, *, files, **_options):
        if not self.online or len(self.converted) == self.lost_after:
            raise requests.ConnectionError("refused")
        audio = AudioSegment.from_file(files["audio"][1], format="wav")
        self.converted.append(len(audio))
        self.on_convert()
        answer = io.BytesIO()
        (audio + AudioSegment.silent(duration=1)).export(answer, format="wav")
        return Mock(ok=True, content=answer.getvalue())


@pytest.fixture
def services(case):
    value = Services()
    handlers = case.app.extensions["pandrator"]["workflow_handlers"]
    with (
        patch.object(handlers.tts_providers, "synthesize", side_effect=value.speak),
        patch.object(
            handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
        patch.object(rvc_handler.requests, "get", side_effect=value.get),
        patch.object(rvc_handler.requests, "post", side_effect=value.post),
    ):
        yield value


def work(case) -> None:
    extension = case.app.extensions["pandrator"]
    worker = Worker(
        extension["services"].jobs, "conversion", extension["workflow_handlers"].handlers()
    )
    for _ in range(5):
        if not worker.run_once():
            return


def run(case, **payload) -> str:
    payload.setdefault("speech_plan_revision_id", page(case)["plan_revision_id"])
    started = case._start(**payload)
    work(case)
    return started["id"]


def active(case) -> list[tuple[str, int]]:
    """The kind and length of the recording each passage plays."""
    return [
        next(
            ((take["kind"], take["duration_ms"]) for take in item["takes"] if take["is_active"]),
            ("none", 0),
        )
        for item in page(case)["items"]
    ]


@contextmanager
def stored(case, run_id):
    with case.database.session() as session:
        record = session.get(GenerationRun, run_id)
        yield record, session.scalar(select(Job).where(Job.id == record.job_id))


def test_a_stopped_service_ends_the_run_before_the_first_passage(case, services):
    run(case)
    before = active(case)
    services.online = False
    stopped = run(case, operation="rvc", run_override=CONVERT)
    with stored(case, stopped) as (record, job):
        assert record.status == "failed"
        assert "could not be reached" in job.error_message
    assert active(case) == before == [("tts", 100), ("tts", 200), ("tts", 300)]

    # Nor is anything spoken where the conversion is part of the recording.
    services.spoken.clear()
    run(
        case,
        operation="regenerate",
        segment_ids=case.segment_ids[:1],
        selected_segment_override={"tts": {"voice": "other"}, **CONVERT},
    )
    assert services.spoken == []
    assert active(case) == before


def test_a_service_lost_on_the_way_keeps_what_was_converted(case, services):
    run(case)
    services.lost_after = 1
    lost = run(case, operation="rvc", run_override=CONVERT)
    with stored(case, lost) as (record, job):
        assert record.status == "failed"
        assert "stopped answering" in job.error_message
    assert active(case) == [("rvc", 101), ("tts", 200), ("tts", 300)]


def test_a_conversion_needs_a_model(case, services):
    run(case)
    without = run(case, operation="rvc", run_override={"rvc": {"enabled": True, "model": ""}})
    with stored(case, without) as (_record, job):
        assert "Choose a voice conversion model" in job.error_message
    assert services.converted == []


def test_the_chosen_recording_is_converted_and_never_a_converted_one(case, services):
    run(case)
    run(case)
    assert active(case) == [("tts", 400), ("tts", 500), ("tts", 600)]
    first = page(case)["items"][0]
    older = next(take for take in first["takes"] if take["duration_ms"] == 100)
    chosen = case.client.post(
        f"/api/v1/generation-segments/{first['id']}/takes/{older['id']}/select",
        headers={**case.headers, "If-Match": f'"{first["revision"]}"'},
    )
    assert chosen.status_code == 200, chosen.get_json()

    run(case, operation="rvc", run_override=CONVERT)
    assert services.converted == [100, 500, 600]
    # Another voice is made from the same speech, not from the first conversion.
    services.converted.clear()
    run(case, operation="rvc", run_override=CONVERT)
    assert services.converted == [100, 500, 600]


def test_a_converted_recording_says_what_its_words_were_made_for(case, services):
    run(case)
    made_for = {
        "llm_model": "a-model",
        "pronunciation_context": {"backend": "xtts", "language": "pl"},
    }

    def artifact(session, kind):
        return session.scalar(
            select(Artifact)
            .join(AudioTake, AudioTake.artifact_id == Artifact.id)
            .where(AudioTake.kind == kind, AudioTake.generation_segment_id == case.segment_ids[0])
        )

    with case.database.session() as session:
        spoken = artifact(session, "tts")
        spoken.metadata_json = {**spoken.metadata_json, **made_for}
    run(case, operation="rvc", run_override=CONVERT)
    with case.database.session() as session:
        converted = artifact(session, "rvc").metadata_json
        assert {key: converted.get(key) for key in made_for} == made_for


def test_a_named_run_answers_with_the_recordings_it_kept(case, services):
    first = run(case)
    second = run(case, stale_only=False, missing_only=False)
    with case.database.session() as session:
        for take in session.scalars(select(AudioTake)):
            take.is_active = take.generation_run_id == second
    run(
        case,
        operation="rvc",
        run_override={"rvc": {**CONVERT["rvc"], "source_run_id": first}},
    )
    assert services.converted == [100, 200, 300]


def test_a_book_with_a_gap_is_converted_as_far_as_it_is_recorded(case, services):
    run(case, operation="generate", segment_ids=case.segment_ids[:2])
    converted = run(case, operation="rvc", run_override=CONVERT)
    with stored(case, converted) as (record, job):
        assert (record.status, job.status) == ("partial", "succeeded")
    assert active(case) == [("rvc", 101), ("rvc", 201), ("none", 0)]


def test_a_paused_conversion_goes_on_converting(case, services):
    run(case)
    services.spoken.clear()

    def pause():
        with case.database.immediate_session() as session:
            record = session.scalar(select(GenerationRun).where(GenerationRun.operation == "rvc"))
            record.pause_requested = len(services.converted) == 1

    services.on_convert = pause
    paused = run(case, operation="rvc", run_override=CONVERT)
    with stored(case, paused) as (record, _job):
        assert record.status == "paused"
    services.on_convert = lambda: None
    case._resume_run(paused)
    work(case)
    with stored(case, paused) as (record, _job):
        assert record.status == "completed"
    assert services.spoken == []
    assert services.converted == [100, 200, 300]
    assert active(case) == [("rvc", 101), ("rvc", 201), ("rvc", 301)]


def test_the_projects_switch_converts_every_new_recording(case, services):
    run(case)
    run(case, run_override=CONVERT)
    assert services.converted == [400, 500, 600]
    assert active(case) == [("tts_rvc", 401), ("tts_rvc", 501), ("tts_rvc", 601)]
    assert get_generation_summary(case.database, case.session_id)["changed_after_recording"] == 0
    # The passages of one run can still be spoken without it.
    services.converted.clear()
    run(
        case,
        operation="regenerate",
        segment_ids=case.segment_ids[:1],
        run_override=CONVERT,
        selected_segment_override={"tts": {"voice": "other"}, "rvc": {"enabled": False}},
    )
    assert services.converted == []


def test_a_busy_service_is_there_and_lists_the_models_it_had():
    answer = Mock(json=lambda: {"ready": True, "models": ["narrator"]})
    with patch.object(rvc_handler.requests, "get", return_value=answer):
        assert rvc_handler.is_rvc_available()
        assert rvc_handler.get_rvc_models() == ["narrator"]
    with patch.object(rvc_handler.requests, "get", side_effect=requests.ReadTimeout()):
        assert rvc_handler.is_rvc_available()
        assert rvc_handler.get_rvc_models() == ["narrator"]
    with patch.object(rvc_handler.requests, "get", side_effect=requests.ConnectTimeout()):
        assert not rvc_handler.is_rvc_available()
        assert rvc_handler.get_rvc_models() == []


@pytest.mark.parametrize(
    ("answer", "sentence"),
    [
        (
            Mock(ok=False, json=lambda: {"error": {"message": "RVC model 'x' was not found."}}),
            "was not found",
        ),
        (Mock(ok=True, content=b"no recording"), "no readable recording"),
    ],
)
def test_a_conversion_that_fails_never_returns_the_recording(answer, sentence):
    with (
        patch.object(rvc_handler.requests, "post", return_value=answer),
        pytest.raises(RuntimeError, match=sentence),
    ):
        rvc_handler.process_with_rvc(AudioSegment.silent(duration=50), {"rvc_model": "x"})


def test_a_model_the_service_no_longer_has_stops_the_run_before_anything_is_spoken(case, services):
    run(case)
    services.spoken.clear()
    gone = {"rvc": {"enabled": True, "model": "gone", "rvc_model": "gone"}}
    stopped = run(
        case,
        operation="regenerate",
        segment_ids=case.segment_ids[:1],
        selected_segment_override={"tts": {"voice": "other"}, **gone},
    )
    assert services.spoken == []
    with stored(case, stopped) as (record, job):
        assert record.status == "failed"
        assert "\u201cgone\u201d" in job.error_message


def test_a_recording_already_in_the_chosen_voice_is_not_converted_again(case, services):
    run(case)
    run(case, run_override=CONVERT)
    spoken_and_converted = active(case)
    services.converted.clear()

    again = run(case, operation="rvc", run_override=CONVERT)

    assert services.converted == []
    assert active(case) == spoken_and_converted
    with stored(case, again) as (record, job):
        assert (record.status, job.status) == ("completed", "succeeded")


def test_the_voice_a_recording_was_made_with_is_chosen_again_without_converting(case, services):
    run(case)
    run(case, run_override=CONVERT)
    other = {"rvc": {"enabled": True, "model": "other", "rvc_model": "other"}}
    services.converted.clear()
    run(case, operation="rvc", run_override=other)
    assert len(services.converted) == 3
    assert [kind for kind, _length in active(case)] == ["rvc", "rvc", "rvc"]

    services.converted.clear()
    run(case, operation="rvc", run_override=CONVERT)

    assert services.converted == []
    assert [kind for kind, _length in active(case)] == ["tts_rvc", "tts_rvc", "tts_rvc"]


def test_a_choice_made_while_a_conversion_waits_stays(case, services):
    run(case)
    run(case, run_override=CONVERT)
    other = {"rvc": {"enabled": True, "model": "other", "rvc_model": "other"}}
    run(case, operation="rvc", run_override=other)
    first = page(case)["items"][0]
    spoken = next(take for take in first["takes"] if take["kind"] == "tts")
    started = case._start(
        operation="rvc",
        run_override=CONVERT,
        speech_plan_revision_id=page(case)["plan_revision_id"],
    )
    case.app.extensions["pandrator"]["services"].generation.select_take(
        first["id"], spoken["id"], page(case)["items"][0]["revision"]
    )
    work(case)

    assert [kind for kind, _length in active(case)] == ["tts", "tts_rvc", "tts_rvc"]
    with stored(case, started["id"]) as (record, job):
        assert (record.status, job.status) == ("completed", "succeeded")


def test_a_recording_that_plays_again_completes_its_passage(case, services):
    run(case)
    run(case, run_override=CONVERT)
    with case.database.session() as session:
        for item in page(case)["items"]:
            plan_blocks.block_by_id(session, item["id"]).status = "ready"

    again = run(case, operation="rvc", run_override=CONVERT)

    assert {item["status"] for item in page(case)["items"]} == {"completed"}
    with stored(case, again) as (record, _job):
        assert record.status == "completed"


def test_a_conversion_whose_rights_ended_chooses_nothing_more(case, services):
    run(case)
    run(case, run_override=CONVERT)
    other = {"rvc": {"enabled": True, "model": "other", "rvc_model": "other"}}
    run(case, operation="rvc", run_override=other)
    keep, allow, kept = (
        segment_renderer._keep_converted_take,
        execution.require_generation_execution,
        [],
    )

    def keep_one(*arguments):
        kept.append(arguments[2].id)
        keep(*arguments)

    def allowed(*arguments, **options):
        if kept:
            raise AccessDenied()
        return allow(*arguments, **options)

    with (
        patch.object(segment_renderer, "_keep_converted_take", side_effect=keep_one),
        patch.object(execution, "require_generation_execution", side_effect=allowed),
    ):
        run(case, operation="rvc", run_override=CONVERT)

    assert len(kept) == 1
    assert "tts_rvc" not in [kind for kind, _length in active(case)][1:]
