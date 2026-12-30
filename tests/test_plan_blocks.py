"""Loading blocks by ID, and the plain-row view of a block."""

from __future__ import annotations

import pytest
from sqlalchemy import event

from pandrator.web.cast import plan_blocks
from pandrator.web.db.database import Database
from pandrator.web.db.models import GenerationPlan, GenerationPlanRevision
from pandrator.web.project_copy.copy_speech_plan import SEGMENT_FIELDS
from pandrator.web.repair.repair_batches import repair_state_hash
from pandrator.web.sessions.sessions import SessionService
from tests.web_test_support import prepare_web_test_data_root


@pytest.fixture
def book(tmp_path):
    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    record = SessionService(database).create("Blocks", source_language="en")
    with database.session() as session:
        plan = GenerationPlan(session_id=record.id)
        session.add(plan)
        session.flush()
        revisions = []
        for number in (1, 2):
            revision = GenerationPlanRevision(
                plan_id=plan.id, revision_number=number, content_hash=f"hash-{number}"
            )
            session.add(revision)
            session.flush()
            rows = plan_blocks.add_blocks(
                session,
                revision.id,
                [({"ordinal": ordinal, "text": f"Block {ordinal}"}, None) for ordinal in range(3)],
            )
            session.flush()
            revisions.append((revision.id, [row.id for row in rows]))
    try:
        yield database, revisions
    finally:
        database.dispose()


def test_block_in_revision_knows_which_revision_lists_it(book):
    database, ((first, first_ids), (second, second_ids)) = book
    with database.session() as session:
        found = plan_blocks.block_in_revision(session, first, first_ids[1])
        assert found is not None and found.text == "Block 1"
        assert plan_blocks.block_in_revision(session, second, first_ids[1]) is None
        assert plan_blocks.block_in_revision(session, first, "missing") is None


def test_blocks_in_revision_returns_only_that_revisions_blocks(book):
    database, ((first, first_ids), (_second, second_ids)) = book
    with database.session() as session:
        found = plan_blocks.blocks_in_revision(
            session, first, [first_ids[0], second_ids[0], first_ids[2], first_ids[0], "missing"]
        )
        assert set(found) == {first_ids[0], first_ids[2]}
        assert plan_blocks.blocks_in_revision(session, first, []) == {}


def test_block_by_id_needs_no_revision(book):
    database, ((_first, first_ids), (second, second_ids)) = book
    with database.session() as session:
        found = plan_blocks.block_by_id(session, second_ids[2])
        assert found is not None and found.plan_revision_id == second
        assert plan_blocks.block_by_id(session, "missing") is None
        both = plan_blocks.blocks_by_id(session, [first_ids[0], second_ids[0], "missing"])
        assert set(both) == {first_ids[0], second_ids[0]}
        assert plan_blocks.blocks_by_id(session, []) == {}


def test_state_fields_are_the_rows_a_project_copy_carries():
    assert set(plan_blocks.STATE_FIELDS) == SEGMENT_FIELDS
    assert len(plan_blocks.STATE_FIELDS) == len(SEGMENT_FIELDS)
    definitions = plan_blocks.state_column_definitions()
    assert tuple(definitions) == plan_blocks.STATE_FIELDS
    assert definitions["text"].nullable is False
    assert definitions["speaker"].nullable is True


def test_rows_round_trip_through_the_plain_row_view(book):
    database, ((first, _first_ids), (second, _second_ids)) = book
    with database.session() as session:
        rows = plan_blocks.revision_block_rows(session, [second, first, first])
        assert [tuple(row) for row in rows] == [plan_blocks.STATE_FIELDS] * 6
        assert [(row["plan_revision_id"], row["ordinal"]) for row in rows] == sorted(
            (revision, ordinal) for revision in (first, second) for ordinal in range(3)
        )
        assert plan_blocks.revision_block_rows(session, []) == []

        plan_id = session.get(GenerationPlanRevision, first).plan_id
        third = GenerationPlanRevision(plan_id=plan_id, revision_number=3, content_hash="hash-3")
        session.add(third)
        session.flush()
        originals = [row for row in rows if row["plan_revision_id"] == first]
        plan_blocks.insert_block_rows(
            session,
            [
                {**row, "id": f"copy-{row['ordinal']}", "plan_revision_id": third.id}
                for row in originals
            ],
        )
        plan_blocks.insert_block_rows(session, [])
        copies = plan_blocks.revision_block_rows(session, [third.id])
        assert [row["id"] for row in copies] == ["copy-0", "copy-1", "copy-2"]
        placement = {"id": None, "plan_revision_id": None}
        assert [{**row, **placement} for row in copies] == [
            {**row, **placement} for row in originals
        ]


def test_revision_block_counts_read_the_list_alone(book):
    database, ((first, first_ids), (second, _second_ids)) = book
    statements: list[str] = []
    with database.session() as session:
        plan_blocks.block_in_revision(session, first, first_ids[0]).removed = True
        session.flush()
        connection = session.connection()
        event.listen(
            connection,
            "before_cursor_execute",
            lambda _c, _cursor, statement, *_rest: statements.append(statement),
        )
        counts = plan_blocks.revision_block_counts(session, [first, second, "missing"])
        assert counts == {first: (3, 2), second: (3, 3)}
        assert plan_blocks.revision_block_counts(session, []) == {}
    assert len(statements) == 1
    assert "generation_revision_blocks" in statements[0]
    assert "generation_segments" not in statements[0]


FIXED_REVISION = "00000000-0000-4000-8000-00000000000a"
FIXED_BLOCKS = (
    "00000000-0000-4000-8000-0000000000b1",
    "00000000-0000-4000-8000-0000000000b2",
)
GUARD_DIGEST = "4db0859f6123bad5ae927adb74c745cb56ca5002e4cab84a0d4f42d474e919cf"


def test_repair_guard_hash_does_not_follow_the_table_layout(tmp_path):
    """A guard hash stored before an upgrade must compare equal after it.

    The digest below was produced when a block was one row of one table. It
    covers every state field of two blocks with fixed IDs and nothing else of
    theirs, so it must never change.
    """

    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    record = SessionService(database).create("Guard", source_language="en")
    try:
        with database.session() as session:
            plan = GenerationPlan(session_id=record.id)
            session.add(plan)
            session.flush()
            session.add(
                GenerationPlanRevision(
                    id=FIXED_REVISION, plan_id=plan.id, revision_number=1, content_hash="fixed"
                )
            )
            session.flush()
            plan_blocks.add_blocks(
                session,
                FIXED_REVISION,
                [
                    (
                        {
                            "ordinal": 0,
                            "text": "One.",
                            "speaker": "Ada",
                            "language": "en",
                            "silence_after_ms": 250,
                            "alignment_group": "g1",
                            "source_segment_ids_json": [3, "s-4"],
                            "speech_plan_json": {"pause_kind": "sentence"},
                        },
                        FIXED_BLOCKS[0],
                    ),
                    (
                        {
                            "ordinal": 1,
                            "text": "Two.",
                            "optimized_text": "Two!",
                            "optimization_status": "optimized",
                            "node_kind": "heading",
                            "paragraph_break_after": True,
                            "marked": True,
                            "removed": True,
                            "status": "stale",
                            "revision": 4,
                        },
                        FIXED_BLOCKS[1],
                    ),
                ],
            )
            session.flush()
            assert repair_state_hash(session, FIXED_REVISION) == GUARD_DIGEST
    finally:
        database.dispose()
