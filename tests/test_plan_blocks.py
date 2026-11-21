"""Loading blocks by ID: within a revision, or by the ID alone."""

from __future__ import annotations

import pytest

from pandrator.web import plan_blocks
from pandrator.web.database import Database
from pandrator.web.models import GenerationPlan, GenerationPlanRevision
from pandrator.web.sessions import SessionService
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
