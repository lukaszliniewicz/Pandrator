"""A refused new recording keeps the old audio and says so on the run."""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest
from pydub import AudioSegment

from pandrator.logic import tts_handler
from pandrator.web import plan_blocks
from pandrator.web.jobs import Worker
from pandrator.web.models import Job
from pandrator.web.tts_providers import TtsCapabilities
from tests import test_generation_missing_only as missing_only


@pytest.fixture
def case():
    value = missing_only.GenerationMissingOnlyTests()
    value.setUp()
    try:
        yield value
    finally:
        value.doCleanups()


def _full_run(case, session_id):
    started = case.generation.start(
        session_id, run_override=case._override(max_attempts=1)
    )
    payload = case._job_payload(started["job_id"])
    details = []
    with (
        patch.object(
            case.handlers.tts_providers,
            "synthesize",
            side_effect=lambda *_a, **_k: AudioSegment.silent(duration=20),
        ),
        patch.object(
            case.handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
    ):
        finished = case.handlers.run_generation(
            {
                "generation_run_id": started["id"],
                "segment_ids": payload["segment_ids"],
                "operation": payload["operation"],
            },
            lambda _value, detail=None: details.append(detail),
            threading.Event(),
        )
    with case.database.immediate_session() as session:
        job = session.get(Job, started["job_id"])
        job.status = "succeeded"
        job.result_json = finished
    return started, finished


def _worker_run(case, started, synthesize):
    worker = Worker(
        case.services["jobs"],
        "notice-worker",
        {"generation.run": case.handlers.handlers()["generation.run"]},
    )
    with (
        patch.object(case.handlers.tts_providers, "synthesize", side_effect=synthesize),
        patch.object(
            case.handlers.tts_providers,
            "synthesis_capabilities",
            return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
        ),
    ):
        assert worker.run_once()
    return case.services["jobs"].get(started["job_id"])


@pytest.mark.parametrize("count", [1, 2, 3])
@pytest.mark.parametrize("mode", ["refusal", "down"])
def test_notice_stands_until_a_later_successful_recording(case, count, mode):
    texts = ["One", "Two", "Three", "Four", "Five"]
    session_id, _revision, segment_ids = case._create_case(texts=texts)
    parent, _finished = _full_run(case, session_id)
    chosen = list(range(1, 1 + count))
    chosen_ids = [segment_ids[index] for index in chosen]

    def fail(_text, _settings, **_kwargs):
        if mode == "refusal":
            raise tts_handler.TtsGenerationError(
                "Provider declined this sentence.",
                retryable=False,
                reason="content_refused",
            )
        raise tts_handler.TtsGenerationError(
            "The speech service is down after its retries.",
            retryable=False,
            reason="no_audio",
        )

    regenerated = case.generation.start(
        session_id,
        run_override=case._override(max_attempts=1),
        segment_ids=chosen_ids,
        generation_run_id=parent["id"],
        operation="regenerate",
    )
    job = _worker_run(case, regenerated, fail)
    assert job.result_json["status"] == "partial"
    assert len(job.result_json["failed_segments"]) == count
    assert all(
        item["kept_previous_take"] for item in job.result_json["failed_segments"]
    )
    with case.database.session() as session:
        assert session.get(Job, parent["job_id"]).status == "succeeded"
        assert [
            plan_blocks.block_by_id(session, segment_id).status
            for segment_id in segment_ids
        ] == ["completed"] * len(segment_ids)

    passages = case.client.get(
        f"/api/v1/sessions/{session_id}/generation-segments"
    ).get_json()["items"]
    assert [item["failure"] for item in passages] == (
        [None]
        + [
            {
                "message": (
                    "Provider declined this sentence."
                    if mode == "refusal"
                    else "The speech service is down after its retries."
                ),
                "kind": "content_refused" if mode == "refusal" else "no_audio",
                "run_id": regenerated["id"],
                "kept_previous": True,
            }
        ]
        * count
        + [None] * (len(segment_ids) - 1 - count)
    )
    assert [item["status"] for item in passages] == ["completed"] * len(segment_ids)

    run = case.client.get(f"/api/v1/generation-runs/{regenerated['id']}").get_json()
    assert run["status"] == "partial"
    assert run["failed_count"] == 0
    assert run["failed_segment_ids"] == []
    assert run["failed_ordinals"] == []
    assert run["kept_previous_count"] == count
    assert run["kept_previous_segment_ids"] == chosen_ids
    assert run["kept_previous_ordinals"] == chosen
    expected = (
        "The new recording of 1 passage failed (2). Its earlier recording is kept."
        if count == 1
        else "The new recordings of "
        + f"{count} passages failed ({', '.join(str(index + 1) for index in chosen)}). "
        + "Their earlier recordings are kept."
    )
    assert run["error_message"] == expected

    # A later successful recording of one of those passages clears its notice.
    later = case.generation.start(
        session_id,
        run_override=case._override(max_attempts=1),
        segment_ids=chosen_ids[:1],
        generation_run_id=parent["id"],
        operation="regenerate",
    )
    _worker_run(case, later, lambda *_a, **_k: AudioSegment.silent(duration=20))
    passages = case.client.get(
        f"/api/v1/sessions/{session_id}/generation-segments"
    ).get_json()["items"]
    assert passages[chosen[0]]["failure"] is None
    run = case.client.get(f"/api/v1/generation-runs/{regenerated['id']}").get_json()
    assert run["kept_previous_count"] == count - 1
    assert run["kept_previous_segment_ids"] == chosen_ids[1:]
    assert run["kept_previous_ordinals"] == chosen[1:]
    if count == 1:
        assert run["error_message"] is None
