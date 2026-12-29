"""Continuation plans speak only what is missing and carry their own settings."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from pydub import AudioSegment
from sqlalchemy import select

from pandrator.web.jobs import Worker
from pandrator.web.models import SessionRecord
from pandrator.web.tts_providers import TtsCapabilities
from tests import test_web_workflow_plans as workflow_plans

# Reached through its module, so that pytest does not collect its tests here too.
_BaseFixture = workflow_plans.WorkflowExecutionPlanTests

WORDS = ["First sentence here.", "Second sentence here.", "Third sentence here."]


@pytest.fixture
def case():
    value = _BaseFixture()
    value.setUp()
    try:
        yield value
    finally:
        value.tearDown()


def _drain(case, name, limit=20):
    worker = Worker(case.extension["services"].jobs, name, case.extension["workflow_handlers"].handlers())
    for _ in range(limit):
        if not worker.run_once():
            return


def _start_voiceover(case):
    real_write = Path.write_text

    def three(path, text, *a, **k):
        if path.name.startswith("plan-translation"):
            text = "\n".join(
                f"{i + 1}\n00:00:{i * 9:02d},000 --> 00:00:{i * 9 + 2:02d},000\n{w}\n"
                for i, w in enumerate(WORDS)
            )
        return real_write(path, text, *a, **k)

    with patch.object(Path, "write_text", three):
        sid, _tid = _BaseFixture._voiceover_session_with_translation(
            case,
            dispatch_kind="translation",
            fingerprint={
                "executor": "dispatch",
                "dispatch_kind": "translation",
                "target_language": "en",
            },
        )
    with case.extension["database"].session() as db:
        record = db.get(SessionRecord, sid)
        record.included_stages_json = [
            "transcribe", "translate", "generate_audio", "export"
        ]
    return sid


def _speech_settings(case):
    return patch.object(
        case.extension["workflow_handlers"].tts_providers,
        "synthesis_capabilities",
        return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
    )


def test_export_of_subtitles_alone_voices_nothing(case):
    sid = _start_voiceover(case)
    calls = []

    def speak(text, _settings, **_o):
        calls.append(text)
        return AudioSegment.silent(duration=20)

    with patch.object(case.extension["workflow_handlers"].tts_providers, "synthesize", side_effect=speak), \
         _speech_settings(case):
        for number in range(2):
            plan = _BaseFixture._plan(
                case,
                sid,
                target_stage="export",
                overrides={"output": {"export_mode": "subtitles"}},
            )
            stages = [step["stage"] for step in plan["ordered_steps"]]
            assert "generate_audio" not in stages
            assert "optimize_tts" not in stages
            assert _BaseFixture._execute(case, plan, key=f"no-voice-export-{number}").status_code == 202
            _drain(case, f"export-w{number}")
    assert calls == []


def test_continue_after_failure_speaks_only_missing_passages(case):
    sid = _start_voiceover(case)
    calls, broken = [], [True]

    def speak(text, _settings, **_o):
        if broken[0] and "Third" in text:
            raise ValueError("refused")
        calls.append(text)
        return AudioSegment.silent(duration=20)

    with patch.object(case.extension["workflow_handlers"].tts_providers, "synthesize", side_effect=speak), \
         _speech_settings(case):
        for number in range(2):
            broken[0] = number == 0
            calls.clear()
            plan = _BaseFixture._plan(case, sid, target_stage="generate_audio")
            assert _BaseFixture._execute(case, plan, key=f"continue-missing-{number}").status_code == 202
            _drain(case, f"continue-w{number}")
            if number == 0:
                assert [str(call) for call in calls] == WORDS[:2]
            else:
                assert "only the missing passages" in " ".join(plan["warnings"])
                assert [str(call) for call in calls] == ["Third sentence here."]


def test_changed_voice_voices_everything_again(case):
    sid = _start_voiceover(case)
    calls = []

    def speak(text, _settings, **_o):
        calls.append(text)
        return AudioSegment.silent(duration=20)

    with patch.object(case.extension["workflow_handlers"].tts_providers, "synthesize", side_effect=speak), \
         _speech_settings(case):
        calls.clear()
        _BaseFixture._execute(
            case, _BaseFixture._plan(case, sid, target_stage="generate_audio"), key="voice-first"
        )
        _drain(case, "voice-w1")
        assert [str(call) for call in calls] == WORDS
        plan = _BaseFixture._plan(
            case,
            sid,
            target_stage="generate_audio",
            overrides={"tts": {"voice": "different-voice"}},
        )
        assert not plan.get("completes_generation_run_id")
        calls.clear()
        _BaseFixture._execute(case, plan, key="voice-second")
        _drain(case, "voice-w2")
        assert [str(call) for call in calls] == WORDS


def _start_run(case, sid, payload):
    response = case.client.post(
        f"/api/v1/sessions/{sid}/generation-runs",
        json=payload,
        headers=case.headers,
    )
    assert response.status_code == 202, response.get_json()
    return response.get_json()


def _drain_real(case, name, limit=20):
    worker = Worker(
        case.extension["services"].jobs,
        name,
        case.extension["workflow_handlers"].handlers(),
    )
    for _ in range(limit):
        if not worker.run_once():
            return


def test_continue_does_not_revoice_a_passage_recorded_by_another_run(case):
    """A take made on its own is kept by the missing-only continuation."""

    from pandrator.web.models import GenerationSegment

    sid = _start_voiceover(case)
    calls, broken = [], [True]

    def speak(text, _settings, **_o):
        if broken[0] and "Second" in text:
            raise ValueError("refused")
        calls.append(text)
        return AudioSegment.silent(duration=20)

    with patch.object(case.extension["workflow_handlers"].tts_providers, "synthesize", side_effect=speak), \
         _speech_settings(case):
        # A voiceover of three passages stops after the first.
        _start_run(case, sid, {})
        _drain_real(case, "own-take-w1")
        assert [str(call) for call in calls] == WORDS[:1]

        # Passage 2 is recorded again on its own by a single-passage run.
        with case.extension["database"].session() as db:
            second_id = db.scalar(
                select(GenerationSegment.id)
                .where(GenerationSegment.ordinal == 1)
                .order_by(GenerationSegment.created_at.desc())
            )
        revision = case.client.get(
            f"/api/v1/sessions/{sid}/generation-segments"
        ).get_json()["plan_revision_id"]
        _start_run(
            case,
            sid,
            {
                "operation": "generate",
                "segment_ids": [second_id],
                "speech_plan_revision_id": revision,
            },
        )
        calls.clear()
        broken[0] = False
        _drain_real(case, "own-take-w2")
        assert [str(call) for call in calls] == [WORDS[1]]

        # Continue the interrupted whole voiceover: only passage 3 is spoken.
        plan = _BaseFixture._plan(case, sid, target_stage="generate_audio")
        assert "only the missing passages" in " ".join(plan["warnings"])
        assert _BaseFixture._execute(case, plan, key="own-take-continue").status_code == 202
        calls.clear()
        _drain_real(case, "own-take-w3")
        assert [str(call) for call in calls] == [WORDS[2]]
    items = case.client.get(
        f"/api/v1/sessions/{sid}/generation-segments"
    ).get_json()["items"]
    assert [item["status"] for item in items] == ["completed"] * 3
    with case.extension["database"].session() as db:
        completed = [
            run for run in case.extension["services"].generation.list_runs(sid)
            if run["status"] == "completed"
        ]
    assert completed


def test_continue_finishes_a_voiceover_whose_passages_are_all_recorded(case):
    """The last missing passage was recorded on its own: nothing is spoken again."""

    from pandrator.web.models import GenerationRun, GenerationSegment, Job

    sid = _start_voiceover(case)
    calls, broken = [], [True]

    def speak(text, _settings, **_o):
        if broken[0] and "Third" in text:
            raise ValueError("refused")
        calls.append(str(text))
        return AudioSegment.silent(duration=20)

    with patch.object(case.extension["workflow_handlers"].tts_providers, "synthesize", side_effect=speak), \
         _speech_settings(case):
        _start_run(case, sid, {})
        _drain_real(case, "all-there-w1")
        assert calls == WORDS[:2]
        with case.extension["database"].session() as db:
            third_id = db.scalar(
                select(GenerationSegment.id)
                .where(GenerationSegment.ordinal == 2)
                .order_by(GenerationSegment.created_at.desc())
            )
            stopped_id = db.scalar(select(GenerationRun.id))
        revision = case.client.get(
            f"/api/v1/sessions/{sid}/generation-segments"
        ).get_json()["plan_revision_id"]
        calls.clear()
        broken[0] = False
        _start_run(
            case,
            sid,
            {
                "operation": "generate",
                "segment_ids": [third_id],
                "speech_plan_revision_id": revision,
            },
        )
        _drain_real(case, "all-there-w2")
        assert calls == [WORDS[2]]

        plan = _BaseFixture._plan(case, sid, target_stage="generate_audio")
        assert plan["completes_generation_run_id"] == stopped_id
        warnings = " ".join(plan["warnings"])
        assert "without speaking anything" in warnings
        assert "synthesises them all again" not in warnings
        assert _BaseFixture._execute(case, plan, key="all-there-continue").status_code == 202
        calls.clear()
        _drain_real(case, "all-there-w3")
        assert calls == []
    with case.extension["database"].session() as db:
        assert db.get(GenerationRun, stopped_id).status == "completed"
        last = db.scalar(select(Job).where(Job.kind == "workflow.continue"))
        assert (last.status, last.error_message) == ("succeeded", None)
    # Finished now, so another plan for the whole voiceover offers no continuation.
    again = _BaseFixture._plan(case, sid, target_stage="generate_audio")
    assert not again.get("completes_generation_run_id")


def test_continue_workflow_export_voices_nothing(case):
    """continue_workflow skips speech stages for a subtitle-only export."""

    sid, _tid = _BaseFixture._voiceover_session_with_translation(
        case,
        dispatch_kind="translation",
        fingerprint={
            "executor": "dispatch",
            "dispatch_kind": "translation",
            "target_language": "en",
        },
    )
    with case.extension["database"].session() as db:
        record = db.get(SessionRecord, sid)
        record.included_stages_json = [
            "transcribe", "translate", "generate_audio", "export"
        ]
    calls = []
    with patch.object(
        case.extension["workflow_handlers"].tts_providers,
        "synthesize",
        side_effect=lambda *_a, **_k: calls.append(1) or AudioSegment.silent(duration=20),
    ):
        payload = {
            "session_id": sid,
            "target_stage": "export",
            "settings": {"export_mode": "subtitles"},
            "resolved_settings_snapshot": {"output": {"export_mode": "subtitles"}},
        }
        try:
            case.extension["workflow_handlers"].handlers()["workflow.continue"](
                payload, lambda *_a, **_k: None, threading.Event()
            )
        except Exception:
            pass
    assert calls == []
