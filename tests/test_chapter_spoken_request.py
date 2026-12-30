"""Chapter titles stay as written in the plan; speech requests get a sentence end."""

from pandrator.web.generation.workflow_generation_execution import _spoken_text_for_request
from pandrator.web.plans.speech_boundaries import boundary_pause


def test_a_heading_gets_a_sentence_end_only_in_the_speech_request():
    assert _spoken_text_for_request("Chapter 12: 1984", "chapter_marker", {}) == "Chapter 12: 1984."
    assert (
        _spoken_text_for_request("Chapter 12: 1984.", "chapter_marker", {}) == "Chapter 12: 1984."
    )
    assert _spoken_text_for_request("第一章", "chapter_marker", {}) == "第一章."
    assert _spoken_text_for_request("第一章", "paragraph", {}) == "第一章"


def test_a_greek_heading_that_asks_keeps_its_question_mark():
    for settings in ({"language": "el"}, {"language": "auto"}, {}):
        assert _spoken_text_for_request("Τι κάνεις;", "chapter_marker", settings) == "Τι κάνεις;"
    english = {"language": "en"}
    assert _spoken_text_for_request("Rest;", "chapter_marker", english) == "Rest;."


def test_a_heading_with_speech_markup_is_sent_as_its_markup_covers_it():
    settings = {"language": "en", "_performance_markup_scope": {"root_delivery": {}, "spans": []}}
    assert _spoken_text_for_request("Chapter 1", "chapter_marker", settings) == "Chapter 1"


def test_the_pause_after_a_heading_is_unchanged():
    audio = {"sentence_silence_ms": 250, "paragraph_silence_ms": 700}
    assert boundary_pause("chapter", 0, audio, "chapter_marker") == 700
    assert boundary_pause("paragraph", 0, audio, "chapter_marker") == 700
