"""The dictionary's respellings are spoken by several voices as by one."""

import threading
from unittest.mock import patch

from pydub import AudioSegment
from sqlalchemy import select

from pandrator.web.db import models as m
from pandrator.web.generation.generation_recast_workspace import start_recast_in_session
from pandrator.web.plans.pronunciation_marks import respell
from pandrator.web.voices.pronunciations import PronunciationLibrary
from tests.test_generation_cast_runtime import overrides, seed_cast
from tests.test_generation_recast import prepare
from tests.test_generation_recast import recast_case as recast_case
from tests.test_performance_plans import case as case


def _pronounce(case, **entries):
    library = PronunciationLibrary(case["services"]["database"])
    for source_form, phonetic in entries.items():
        library.create(
            {
                "source_form": source_form.replace("_", " "),
                "phonetic": phonetic,
                "language": "en",
                "status": "reviewed",
            }
        )


def _speak(case, started):
    """Run the job with a service that notes who was asked to say what."""
    handlers = case["services"]["workflow_handlers"]
    said = []

    def synthesize(text, settings, **_kwargs):
        said.append((settings["voice"], text.strip()))
        return AudioSegment.silent(duration=20 * len(said))

    with patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize):
        handlers.run_generation(
            {"generation_run_id": started["id"]}, lambda *_: None, threading.Event()
        )
    with case["services"]["database"].session() as session:
        assert session.get(m.GenerationRun, started["id"]).status == "completed"
        session.get(m.Job, started["job_id"]).status = "succeeded"
    return said


def _recording(case, segment_id):
    with case["services"]["database"].session() as session:
        return session.scalar(
            select(m.Artifact.metadata_json)
            .join(m.AudioTake, m.AudioTake.artifact_id == m.Artifact.id)
            .where(m.AudioTake.generation_segment_id == segment_id)
            .order_by(m.AudioTake.created_at.desc())
        )


def _start(case, **options):
    return case["services"]["generation"].start(
        case["session_id"], speech_plan_revision_id=case["revision_id"], **options
    )


def test_a_narration_of_several_voices_speaks_the_respellings(recast_case):
    case = recast_case
    _pronounce(case, said="sed", hello="hallow", Membership="memberschip")
    said = _speak(case, _start(case))
    assert said == [
        ("Kore", "He sed"),
        ("Puck", "hallow."),
        ("Kore", "Yet this defeat would be temporary."),
        ("Kore", "memberschip doubled soon afterwards."),
    ]
    first = _recording(case, case["segment_ids"][0])
    assert first["synthesized_text"] == "He sed hallow."
    # An export takes each voice's words out of the text by these places.
    assert [
        first["synthesized_text"][slice(*part["range"])].strip() for part in first["render_parts"]
    ] == ["He sed", "hallow."]


def test_a_name_that_two_voices_share_stays_as_written(recast_case):
    case = recast_case
    _pronounce(case, said_hello="sed hallow", He="hee")
    said = _speak(case, _start(case))
    assert said[:2] == [("Kore", "hee said"), ("Puck", "hello.")]
    assert _recording(case, case["segment_ids"][0])["synthesized_text"] == "hee said hello."


def test_another_voice_after_a_new_pronunciation(recast_case):
    case = recast_case
    _speak(case, _start(case))
    _pronounce(case, hello="hallow", Membership="memberschip")
    prepared = prepare(case, selector_keys=["narrator"], force=True)
    assert prepared["preview"]["blocked_reason"] is None
    services = case["services"]
    with services["database"].immediate_session() as session:
        started = start_recast_in_session(
            services["generation"],
            session,
            case["session_id"],
            prepared,
            prepared["preview"]["selection_hash"],
        )
    said = _speak(case, started)
    assert ("Puck", "hallow.") in said
    assert ("Kore", "memberschip doubled soon afterwards.") in said


def test_an_adopted_direction_keeps_its_words(case):
    """Its markup points at exact words, so the dictionary has no say in them."""
    _adopted, _xml = seed_cast(case)
    _pronounce(case, said="sed", Membership="memberschip")
    said = _speak(case, _start(case, run_override=overrides()))
    assert "Membership doubled soon afterwards." in [text for _voice, text in said]
    assert (
        _recording(case, case["segment_ids"][0])["synthesized_text"] == "He said, “Bah!” Then left."
    )


def test_the_edge_of_a_share_is_not_the_edge_of_a_word():
    # "the", begun by one voice and ended by another, is not the word "he".
    assert respell(["t", "he he", " he."], [["he", "hee"]]) == ["t", "he hee", " hee."]
    # The longest name counts, and two voices share it.
    assert respell(["He ", "said"], [["He said", "x"], ["He", "hee"]]) == ["He ", "said"]
    assert respell([], [["he", "hee"]]) == []
