"""A resumed web research keeps its costs and respects what people changed."""

from pandrator.web.sources.web_research import WebResearchResult
from pandrator.web.sources.workflow_web_research import (
    _research_attempts,
    _without_removed_notes,
)


def test_a_repeated_attempt_has_a_checkpoint_of_its_own():
    first = "research:deep:0"
    new = _research_attempts({}, first)
    assert next(new) == first
    repeated = _research_attempts({first: {}, f"{first}:2": {}}, first)
    assert next(repeated) == f"{first}:2"
    assert next(repeated) == f"{first}:3"


def test_notes_removed_or_changed_meanwhile_do_not_return():
    def note(term):
        return {"source_url": "https://example.org/a", "term": term, "recommendation": term}

    known = WebResearchResult(
        evidence=[note("Harbour"), note("Guild")],
        glossary=[
            {"source": "Harbour", "target": "Hafen"},
            {"source": "Guild", "target": "Gilde"},
            {"source": "Mayor", "target": "Bürgermeister"},
        ],
    )
    result = WebResearchResult(
        evidence=[*known.evidence, note("Quay")],
        glossary=[*known.glossary, {"source": "Quay", "target": "Kai"}],
        summary="Names checked.",
    )
    kept = _without_removed_notes(
        result,
        known,
        [note("Harbour")],
        [
            {"source": "Harbour", "target": "Hafen", "status": "active"},
            {"source": "Guild", "target": "Zunft", "status": "active"},
            {"source": "Mayor", "target": "Bürgermeister", "status": "disabled"},
        ],
    )
    assert [item["term"] for item in kept.evidence] == ["Harbour", "Quay"]
    assert kept.glossary == [
        {"source": "Harbour", "target": "Hafen"},
        {"source": "Quay", "target": "Kai"},
    ]
    assert kept.summary == "Names checked."
