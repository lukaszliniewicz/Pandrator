"""The blocks a context window reads, and the sizes it reads on each side.

``semantic_context_units(around=...)`` fetches only what a window can use, so
the window over its result must be the window over the whole revision: every
test here compares the two, or pins the neighbours of a target.
"""

from __future__ import annotations

import pytest

from pandrator.web import models as m
from pandrator.web.database import Database, upgrade_database
from pandrator.web.projects.identity import create_session_project
from pandrator.web.speech_plan_context import (
    context_sizes,
    semantic_context_units,
    semantic_context_window,
)

# The ordinal of the block the revision removed, so its neighbours skip it.
REMOVED = 3


@pytest.fixture
def revision(tmp_path):
    """A revision of six blocks, one of them removed, and its ID."""

    database_path = tmp_path / "context.db"
    upgrade_database(database_path)
    database = Database(database_path)
    try:
        with database.session() as session:
            record = m.SessionRecord(id="session", name="Context fixture")
            create_session_project(session, record)
            session.flush()
            plan = m.GenerationPlan(session_id="session")
            session.add(plan)
            session.flush()
            revision = m.GenerationPlanRevision(
                plan_id=plan.id, revision_number=1, content_hash="fixture"
            )
            session.add(revision)
            session.flush()
            for ordinal in range(6):
                session.add(
                    m.GenerationSegment(
                        id=f"b{ordinal}",
                        plan_id=plan.id,
                        plan_revision_id=revision.id,
                        ordinal=ordinal,
                        text=f"Block {ordinal}.",
                        speaker="A",
                        language="en",
                        removed=ordinal == REMOVED,
                    )
                )
            session.flush()
            yield session, revision.id
    finally:
        database.dispose()


def settings(before: int = 2, after: int = 1, **overrides) -> dict[str, object]:
    return {
        "performance_context_before": before,
        "performance_context_after": after,
        "performance_context_max_chars": 4000,
        "tts_context_mode": "both",
        **overrides,
    }


def test_context_sizes_follow_the_modes_and_the_maxima():
    assert context_sizes({}) == (2, 1)
    assert context_sizes({"tts_context_mode": "off"}) == (0, 0)
    assert context_sizes(
        {"tts_context_mode": "before", "performance_context_before": 5}
    ) == (5, 0)
    # A stored null is the default, as the window reads it.
    assert context_sizes({"performance_context_before": None}) == (2, 1)
    with pytest.raises(ValueError, match="Context before must be an integer between 0 and 20"):
        context_sizes({"performance_context_before": 21})
    with pytest.raises(ValueError, match="Context after must be an integer between 0 and 20"):
        context_sizes({"performance_context_after": True})
    with pytest.raises(ValueError, match="tts_context_mode must be off, before, or both"):
        context_sizes({"tts_context_mode": "sideways"})


def test_the_whole_revision_still_reads_every_block_it_lists(revision):
    session, revision_id = revision
    assert [unit["id"] for unit in semantic_context_units(session, revision_id)] == [
        "b0",
        "b1",
        "b2",
        "b4",
        "b5",
    ]


@pytest.mark.parametrize(
    "around, before, after, expected",
    [
        # The two before a target, and the one after it across a removed block.
        ({"b2"}, 2, 1, ["b0", "b1", "b2", "b4"]),
        # The start of the book: fewer neighbours than asked for.
        ({"b0"}, 2, 1, ["b0", "b1"]),
        # The end of the book.
        ({"b5"}, 2, 1, ["b2", "b4", "b5"]),
        # A target that is not in the list contributes nothing.
        ({f"b{REMOVED}"}, 2, 1, []),
        # Sides of 0 read the target alone.
        ({"b4"}, 0, 0, ["b4"]),
    ],
)
def test_a_target_reads_its_neighbours_only(revision, around, before, after, expected):
    session, revision_id = revision
    units = semantic_context_units(
        session, revision_id, around=around, before=before, after=after
    )
    assert [unit["id"] for unit in units] == expected


@pytest.mark.parametrize("mode", ["both", "before", "off"])
@pytest.mark.parametrize("before, after", [(0, 0), (2, 1), (20, 20)])
@pytest.mark.parametrize("around", [{"b2"}, {"b0", "b4"}])
def test_the_window_over_the_neighbours_is_the_window_over_the_whole(
    revision, mode, before, after, around
):
    session, revision_id = revision
    whole = semantic_context_units(session, revision_id)
    near = semantic_context_units(
        session, revision_id, around=around, before=before, after=after
    )
    # The reduced list is the whole list's own blocks, in the same order.
    ids = [unit["id"] for unit in near]
    assert ids == [unit["id"] for unit in whole if unit["id"] in set(ids)]
    values = settings(before, after, tts_context_mode=mode)
    assert semantic_context_window(
        near, values, target_ids=around
    ) == semantic_context_window(whole, values, target_ids=around)
