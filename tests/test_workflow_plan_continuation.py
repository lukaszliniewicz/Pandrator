"""Continuation plans speak only what is missing and carry their own settings."""

from __future__ import annotations

import threading
from pathlib import Path
from unittest.mock import patch

import pytest
from pydub import AudioSegment
from sqlalchemy import select

from pandrator.web.db.models import SessionRecord
from pandrator.web.jobs.jobs import Worker
from pandrator.web.providers.tts_providers import TtsCapabilities
from tests import test_web_workflow_plans as workflow_plans

# The base class is always named through its module: a name of its own here would
# make pytest collect its tests a second time.

WORDS = ["First sentence here.", "Second sentence here.", "Third sentence here."]


@pytest.fixture
def case():
    value = workflow_plans.WorkflowExecutionPlanTests()
    value.setUp()
    try:
        yield value
    finally:
        value.tearDown()


def _drain(case, name, limit=20):
    worker = Worker(
        case.extension["services"].jobs, name, case.extension["workflow_handlers"].handlers()
    )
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
        sid, _tid = workflow_plans.WorkflowExecutionPlanTests._voiceover_session_with_translation(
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
        record.included_stages_json = ["transcribe", "translate", "generate_audio", "export"]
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

    with (
        patch.object(
            case.extension["workflow_handlers"].tts_providers, "synthesize", side_effect=speak
        ),
        _speech_settings(case),
    ):
        for number in range(2):
            plan = workflow_plans.WorkflowExecutionPlanTests._plan(
                case,
                sid,
                target_stage="export",
                overrides={"output": {"export_mode": "subtitles"}},
            )
            stages = [step["stage"] for step in plan["ordered_steps"]]
            assert "generate_audio" not in stages
            assert "optimize_tts" not in stages
            assert (
                workflow_plans.WorkflowExecutionPlanTests._execute(
                    case, plan, key=f"no-voice-export-{number}"
                ).status_code
                == 202
            )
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

    with (
        patch.object(
            case.extension["workflow_handlers"].tts_providers, "synthesize", side_effect=speak
        ),
        _speech_settings(case),
    ):
        for number in range(2):
            broken[0] = number == 0
            calls.clear()
            plan = workflow_plans.WorkflowExecutionPlanTests._plan(
                case, sid, target_stage="generate_audio"
            )
            assert (
                workflow_plans.WorkflowExecutionPlanTests._execute(
                    case, plan, key=f"continue-missing-{number}"
                ).status_code
                == 202
            )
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

    with (
        patch.object(
            case.extension["workflow_handlers"].tts_providers, "synthesize", side_effect=speak
        ),
        _speech_settings(case),
    ):
        calls.clear()
        workflow_plans.WorkflowExecutionPlanTests._execute(
            case,
            workflow_plans.WorkflowExecutionPlanTests._plan(
                case, sid, target_stage="generate_audio"
            ),
            key="voice-first",
        )
        _drain(case, "voice-w1")
        assert [str(call) for call in calls] == WORDS
        plan = workflow_plans.WorkflowExecutionPlanTests._plan(
            case,
            sid,
            target_stage="generate_audio",
            overrides={"tts": {"voice": "different-voice"}},
        )
        assert not plan.get("completes_generation_run_id")
        calls.clear()
        workflow_plans.WorkflowExecutionPlanTests._execute(case, plan, key="voice-second")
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

    from pandrator.web.db.models import GenerationSegment

    sid = _start_voiceover(case)
    calls, broken = [], [True]

    def speak(text, _settings, **_o):
        if broken[0] and "Second" in text:
            raise ValueError("refused")
        calls.append(text)
        return AudioSegment.silent(duration=20)

    with (
        patch.object(
            case.extension["workflow_handlers"].tts_providers, "synthesize", side_effect=speak
        ),
        _speech_settings(case),
    ):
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
        revision = case.client.get(f"/api/v1/sessions/{sid}/generation-segments").get_json()[
            "plan_revision_id"
        ]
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
        plan = workflow_plans.WorkflowExecutionPlanTests._plan(
            case, sid, target_stage="generate_audio"
        )
        assert "only the missing passages" in " ".join(plan["warnings"])
        assert (
            workflow_plans.WorkflowExecutionPlanTests._execute(
                case, plan, key="own-take-continue"
            ).status_code
            == 202
        )
        calls.clear()
        _drain_real(case, "own-take-w3")
        assert [str(call) for call in calls] == [WORDS[2]]
    items = case.client.get(f"/api/v1/sessions/{sid}/generation-segments").get_json()["items"]
    assert [item["status"] for item in items] == ["completed"] * 3
    with case.extension["database"].session() as db:
        completed = [
            run
            for run in case.extension["services"].generation.list_runs(sid)
            if run["status"] == "completed"
        ]
    assert completed


def test_continue_finishes_a_voiceover_whose_passages_are_all_recorded(case):
    """The last missing passage was recorded on its own: nothing is spoken again."""

    from pandrator.web.db.models import GenerationRun, GenerationSegment, Job
    from pandrator.web.generation.generation_run_selection import resolve_generation_run_take_ids

    sid = _start_voiceover(case)
    calls, broken = [], [True]

    def speak(text, _settings, **_o):
        if broken[0] and "Third" in text:
            raise ValueError("refused")
        calls.append(str(text))
        return AudioSegment.silent(duration=20)

    with (
        patch.object(
            case.extension["workflow_handlers"].tts_providers, "synthesize", side_effect=speak
        ),
        _speech_settings(case),
    ):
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
        revision = case.client.get(f"/api/v1/sessions/{sid}/generation-segments").get_json()[
            "plan_revision_id"
        ]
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

        plan = workflow_plans.WorkflowExecutionPlanTests._plan(
            case, sid, target_stage="generate_audio"
        )
        assert plan["completes_generation_run_id"] == stopped_id
        warnings = " ".join(plan["warnings"])
        assert "without speaking anything" in warnings
        assert "synthesises them all again" not in warnings
        assert (
            workflow_plans.WorkflowExecutionPlanTests._execute(
                case, plan, key="all-there-continue"
            ).status_code
            == 202
        )
        calls.clear()
        _drain_real(case, "all-there-w3")
        assert calls == []
    with case.extension["database"].session() as db:
        stopped = db.get(GenerationRun, stopped_id)
        assert stopped.status == "completed"
        # The run it finished can be assembled: it has the passage recorded on its own.
        assert len(resolve_generation_run_take_ids(db, stopped)) == 3
        last = db.scalar(select(Job).where(Job.kind == "workflow.continue"))
        assert (last.status, last.error_message) == ("succeeded", None)
    # Finished now, so another plan for the whole voiceover offers no continuation.
    again = workflow_plans.WorkflowExecutionPlanTests._plan(
        case, sid, target_stage="generate_audio"
    )
    assert not again.get("completes_generation_run_id")


def test_continue_workflow_export_voices_nothing(case):
    """continue_workflow skips speech stages for a subtitle-only export."""

    sid, _tid = workflow_plans.WorkflowExecutionPlanTests._voiceover_session_with_translation(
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
        record.included_stages_json = ["transcribe", "translate", "generate_audio", "export"]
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


def _speaking(case, calls, broken, heard="voice"):
    """The stand-in speech service, which refuses one passage while broken.

    ``broken[0]`` names it by a word, or is ``True`` for the third.
    """

    def speak(text, settings, **_o):
        refused = broken[0] if isinstance(broken[0], str) else "Third"
        if broken[0] and refused in text:
            raise ValueError("refused")
        calls.append((str(text), str(settings.get(heard) or settings.get("speaker"))))
        return AudioSegment.silent(duration=20)

    return patch.object(
        case.extension["workflow_handlers"].tts_providers, "synthesize", side_effect=speak
    )


def _passages(case, sid):
    return case.client.get(f"/api/v1/sessions/{sid}/generation-segments").get_json()


def test_continue_with_another_voice_records_the_others_again(case):
    sid = _start_voiceover(case)
    calls, broken = [], [True]
    with _speaking(case, calls, broken), _speech_settings(case):
        _start_run(case, sid, {})
        _drain_real(case, "other-voice-w1")
        assert [text for text, _voice in calls] == WORDS[:2]

        broken[0] = False
        calls.clear()
        plan = workflow_plans.WorkflowExecutionPlanTests._plan(
            case,
            sid,
            target_stage="generate_audio",
            overrides={"tts": {"voice": "different-voice"}},
        )
        warnings = " ".join(plan["warnings"])
        assert "2 recorded passages will be spoken again" in warnings
        assert "voice or speech settings" in warnings
        assert (
            workflow_plans.WorkflowExecutionPlanTests._execute(
                case, plan, key="other-voice-continue"
            ).status_code
            == 202
        )
        _drain_real(case, "other-voice-w2")

        assert calls == [(word, "different-voice") for word in WORDS]
    assert [item["status"] for item in _passages(case, sid)["items"]] == ["completed"] * 3


def _split_third_passage(case, sid):
    page = _passages(case, sid)
    revision = page["plan_revision_id"]
    split = case.client.post(
        f"/api/v1/sessions/{sid}/generation-plan/topology",
        json={
            "expected_revision_id": revision,
            "action": "split",
            "segment_id": page["items"][2]["id"],
            "cursor": len("Third "),
            "text_layer": "display",
        },
        headers={
            **case.headers,
            "If-Match": f'"{revision}"',
            "Idempotency-Key": "split-third-passage",
        },
    )
    assert split.status_code == 201, split.get_json()


def test_continue_after_a_split_passage_gets_a_run_of_its_own(case):
    from pandrator.web.db.models import GenerationRun
    from pandrator.web.generation.generation_run_selection import resolve_generation_run_take_ids

    sid = _start_voiceover(case)
    calls, broken = [], [True]
    with _speaking(case, calls, broken), _speech_settings(case):
        _start_run(case, sid, {})
        _drain_real(case, "split-w1")
        _split_third_passage(case, sid)

        broken[0] = False
        calls.clear()
        plan = workflow_plans.WorkflowExecutionPlanTests._plan(
            case, sid, target_stage="generate_audio"
        )
        assert not plan.get("completes_generation_run_id")
        assert "only the missing passages" in " ".join(plan["warnings"])
        assert (
            workflow_plans.WorkflowExecutionPlanTests._execute(
                case, plan, key="split-continue"
            ).status_code
            == 202
        )
        _drain_real(case, "split-w2")

        assert [text for text, _voice in calls] == ["Third", "sentence here."]
    assert [item["status"] for item in _passages(case, sid)["items"]] == ["completed"] * 4
    with case.extension["database"].session() as db:
        newest = db.scalar(select(GenerationRun).order_by(GenerationRun.sequence_number.desc()))
        assert newest.status == "completed"
        assert len(resolve_generation_run_take_ids(db, newest)) == 4


def test_a_retried_stage_is_shown_rather_than_the_failed_continuation(case):
    sid, _tid = workflow_plans.WorkflowExecutionPlanTests._voiceover_session_with_translation(
        case,
        dispatch_kind="translation",
        fingerprint={
            "executor": "dispatch",
            "dispatch_kind": "translation",
            "target_language": "en",
        },
    )
    plan = workflow_plans.WorkflowExecutionPlanTests._plan(
        case, sid, target_stage="translate", overrides={"translation": {"target_language": "de"}}
    )
    executed = workflow_plans.WorkflowExecutionPlanTests._execute(case, plan, key="retry-first")
    assert executed.status_code == 202, executed.get_json()

    def fail(*_args, **_kwargs):
        raise RuntimeError("The translation service said no.")

    Worker(case.extension["services"].jobs, "retry-w1", {"workflow.continue": fail}).run_once()

    def translate_card():
        snapshot = case.extension["services"].workflows.snapshot(sid)
        return next(item for item in snapshot["stages"] if item["key"] == "translate")

    failed_job = translate_card()["job_id"]
    retried = case.client.post(
        f"/api/v1/sessions/{sid}/stages/translate/run",
        json={"target_language": "de"},
        headers=case.headers,
    )
    assert retried.status_code == 202, retried.get_json()

    card = translate_card()
    assert card["job_id"] != failed_job
    assert card["status"] != "failed"


def test_a_flat_export_setting_keeps_the_worker_from_speaking(case):
    sid = _start_voiceover(case)
    saved = case.client.patch(
        f"/api/v1/sessions/{sid}/settings/output",
        json={"value": {"export_mode": "media", "audio_mode": "dubbing_only"}},
        headers={**case.headers, "If-Match": '"0"'},
    )
    assert saved.status_code == 200, saved.get_json()
    calls = []
    with _speaking(case, calls, [False]), _speech_settings(case):
        plan = workflow_plans.WorkflowExecutionPlanTests._plan(
            case, sid, target_stage="export", overrides={"export_mode": "subtitles"}
        )
        assert "generate_audio" not in [step["stage"] for step in plan["ordered_steps"]]
        assert (
            workflow_plans.WorkflowExecutionPlanTests._execute(
                case, plan, key="flat-export"
            ).status_code
            == 202
        )
        _drain(case, "flat-export-w")

    assert calls == []


@pytest.mark.parametrize("edited", [False, True], ids=["same-plan", "split-since"])
@pytest.mark.parametrize("voice", ["", "different-voice"], ids=["unchanged", "other-voice"])
def test_continue_keeps_a_passage_recorded_on_purpose_at_another_speed(case, voice, edited):
    sid = _start_voiceover(case)
    calls, broken = [], [True]
    with _speaking(case, calls, broken, heard="speed"), _speech_settings(case):
        _start_run(case, sid, {})
        _drain_real(case, "alternate-w1")
        page = _passages(case, sid)
        first_id = page["items"][0]["id"]
        _start_run(
            case,
            sid,
            {
                "segment_ids": [first_id],
                "speech_plan_revision_id": page["plan_revision_id"],
                "selected_segment_override": {"tts": {"speed": 1.5}},
            },
        )
        calls.clear()
        broken[0] = False
        _drain_real(case, "alternate-w2")
        assert calls == [(WORDS[0], "1.5")]
        if edited:
            _split_third_passage(case, sid)

        calls.clear()
        plan = workflow_plans.WorkflowExecutionPlanTests._plan(
            case,
            sid,
            target_stage="generate_audio",
            overrides={"tts": {"voice": voice}} if voice else None,
        )
        warnings = " ".join(plan["warnings"])
        assert ("1 recorded passage will be spoken again" in warnings) is bool(voice)
        assert (
            workflow_plans.WorkflowExecutionPlanTests._execute(
                case, plan, key="alternate-continue"
            ).status_code
            == 202
        )
        _drain_real(case, "alternate-w3")

    spoken = [text for text, _voice in calls]
    missing = ["Third", "sentence here."] if edited else WORDS[2:]
    # The ordinary recording follows the new voice; the chosen one stays.
    assert spoken == ([WORDS[1]] if voice else []) + missing


def test_a_continuation_is_planned_again_when_another_recording_was_chosen(case):
    sid = _start_voiceover(case)
    calls, broken = [], [True]
    with _speaking(case, calls, broken, heard="speed"), _speech_settings(case):
        _start_run(case, sid, {})
        _drain_real(case, "chosen-w1")
        page = _passages(case, sid)
        first = page["items"][0]
        _start_run(
            case,
            sid,
            {
                "segment_ids": [first["id"]],
                "speech_plan_revision_id": page["plan_revision_id"],
                "selected_segment_override": {"tts": {"speed": 1.5}},
            },
        )
        _drain_real(case, "chosen-w2")
        plans = workflow_plans.WorkflowExecutionPlanTests
        plan = plans._plan(case, sid, target_stage="generate_audio")

        now = _passages(case, sid)["items"][0]
        older = next(take["id"] for take in first["takes"])
        assert older != next(take["id"] for take in now["takes"] if take["is_active"])
        chosen = case.client.post(
            f"/api/v1/generation-segments/{now['id']}/takes/{older}/select",
            headers={**case.headers, "If-Match": f'"{now["revision"]}"'},
        )
        assert chosen.status_code == 200, chosen.get_json()

        refused = plans._execute(case, plan, key="chosen-continue")
        assert refused.status_code == 409
        assert refused.get_json()["error"]["code"] == "plan_stale"
        again = plans._plan(case, sid, target_stage="generate_audio")
        assert plans._execute(case, again, key="chosen-again").status_code == 202


@pytest.mark.parametrize("alone", [False, True], ids=["all-of-them", "one-on-its-own"])
def test_continue_finishes_a_replace_all_that_stopped(case, alone):
    """The first voice is not left in the passages the run was still to replace."""

    sid = _start_voiceover(case)
    calls, broken = [], [False]
    with _speaking(case, calls, broken), _speech_settings(case):
        _start_run(case, sid, {"run_override": {"tts": {"voice": "voice-a"}}})
        _drain_real(case, "replace-w1")
        assert calls == [(word, "voice-a") for word in WORDS]

        broken[0] = True
        calls.clear()
        _start_run(case, sid, {"run_override": {"tts": {"voice": "voice-b"}}})
        _drain_real(case, "replace-w2")
        assert calls == [(word, "voice-b") for word in WORDS[:2]]
        broken[0] = False
        if alone:
            page = _passages(case, sid)
            calls.clear()
            _start_run(
                case,
                sid,
                {
                    "segment_ids": [page["items"][2]["id"]],
                    "speech_plan_revision_id": page["plan_revision_id"],
                    "run_override": {"tts": {"voice": "voice-a"}},
                },
            )
            _drain_real(case, "replace-w3")
            assert calls == [(WORDS[2], "voice-a")]

        calls.clear()
        plan = workflow_plans.WorkflowExecutionPlanTests._plan(
            case,
            sid,
            target_stage="generate_audio",
            overrides={"tts": {"voice": "voice-b"}},
        )
        warnings = " ".join(plan["warnings"])
        # The third passage has a take, in the first voice: it is still to be
        # recorded unless somebody recorded it after the run was started.
        assert ("1 recorded passage will be spoken again" in warnings) is not alone
        assert (
            workflow_plans.WorkflowExecutionPlanTests._execute(
                case, plan, key="replace-continue"
            ).status_code
            == 202
        )
        _drain_real(case, "replace-w4")

    assert calls == ([] if alone else [(WORDS[2], "voice-b")])


def test_a_continuation_of_an_edited_plan_that_stopped_has_one_voice(case):
    """The run of its own was asked for the passages it had still to replace."""

    sid = _start_voiceover(case)
    calls, broken = [], [True]
    other = {"tts": {"voice": "voice-b"}}
    with _speaking(case, calls, broken), _speech_settings(case):
        _start_run(case, sid, {"run_override": {"tts": {"voice": "voice-a"}}})
        _drain_real(case, "edited-twice-w1")
        _split_third_passage(case, sid)

        broken[0] = "Second"
        calls.clear()
        plan = workflow_plans.WorkflowExecutionPlanTests._plan(
            case, sid, target_stage="generate_audio", overrides=other
        )
        assert (
            workflow_plans.WorkflowExecutionPlanTests._execute(
                case, plan, key="edited-twice-first"
            ).status_code
            == 202
        )
        _drain_real(case, "edited-twice-w2")
        assert calls == [(WORDS[0], "voice-b")]

        broken[0] = False
        calls.clear()
        plan = workflow_plans.WorkflowExecutionPlanTests._plan(
            case, sid, target_stage="generate_audio", overrides=other
        )
        assert "1 recorded passage will be spoken again" in " ".join(plan["warnings"])
        assert (
            workflow_plans.WorkflowExecutionPlanTests._execute(
                case, plan, key="edited-twice-second"
            ).status_code
            == 202
        )
        _drain_real(case, "edited-twice-w3")

    assert calls == [(text, "voice-b") for text in [WORDS[1], "Third", "sentence here."]]
