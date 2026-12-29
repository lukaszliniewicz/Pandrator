"""Chapter titles stay as written in the plan; speech requests get a sentence end."""

from pandrator.web.speech_boundaries import boundary_pause
from pandrator.web.workflow_generation_execution import _spoken_text_for_request


def test_a_heading_gets_a_sentence_end_only_in_the_speech_request():
    assert _spoken_text_for_request("Chapter 12: 1984", "chapter_marker") == "Chapter 12: 1984."
    assert _spoken_text_for_request("Chapter 12: 1984.", "chapter_marker") == "Chapter 12: 1984."
    assert _spoken_text_for_request("第一章", "chapter_marker") == "第一章."
    assert _spoken_text_for_request("第一章", "paragraph") == "第一章"


def test_the_pause_after_a_heading_is_unchanged():
    audio = {"sentence_silence_ms": 250, "paragraph_silence_ms": 700}
    assert boundary_pause("chapter", 0, audio, "chapter_marker") == 700
    assert boundary_pause("paragraph", 0, audio, "chapter_marker") == 700
