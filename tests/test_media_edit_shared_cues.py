"""Moving a cut stores no captions again, and nobody waits for the answer to a save."""

from __future__ import annotations

import json
import sqlite3
from unittest.mock import patch

import pytest
from alembic import command

from pandrator.web.db.database import Database
from pandrator.web.db.models import MediaEditPlanRevision
from tests.test_account_authentication_ownership import _config
from tests.test_web_media_edit import MediaEditServiceTests

CUTS = [{"start_cue_id": "cue-000002", "end_at_media_end": True, "reason": "The end."}]
RANGES = [{"start_ms": 0, "end_ms": 2_500}, {"start_ms": 3_000, "end_ms": 5_000}]


@pytest.fixture
def case():
    case = MediaEditServiceTests("runTest")
    case.setUp()
    case._seed_external()
    try:
        yield case
    finally:
        case.tearDown()


def _stored(case) -> dict[int, tuple[bool, str | None]]:
    """For each revision: does it hold captions itself, and whose does it name?"""
    with sqlite3.connect(case.paths.database) as connection:
        rows = connection.execute(
            "SELECT revision_number, cues_json, cues_revision_id FROM media_edit_plan_revisions"
        ).fetchall()
    connection.close()
    return {number: (json.loads(cues) != [], holder) for number, cues, holder in rows}


def test_every_kind_of_change_shares_the_captions_of_the_preparation(case):
    service = case._service()
    first = service.prepare(case.session_id)["plan"]
    changed = service.update(case.session_id, 1, keep_ranges=RANGES)["plan"]
    service.refine_boundary(case.session_id, 2, cut_index=1, edge="start", delta_ms=-100)
    proposed = service.apply_proposal(case.session_id, 3, CUTS)["plan"]

    held = first["revision_id"]
    assert _stored(case) == {1: (True, None), 2: (False, held), 3: (False, held), 4: (False, held)}
    assert first["cues"] and first["cues"] == changed["cues"] == proposed["cues"]
    assert service.revision(case.session_id, 3)["cues"] == first["cues"]
    # What a revision is known by has not changed: it is made from the captions as before.
    with case.database.session() as session:
        for number in range(1, 5):
            row = session.query(MediaEditPlanRevision).filter_by(revision_number=number).one()
            assert row.content_hash == service._content_hash(service._revision_snapshot(row))

    prepared = service.prepare(case.session_id, force=True)["plan"]
    service.update(case.session_id, 5, keep_ranges=RANGES)
    assert _stored(case)[5] == (True, None)
    assert _stored(case)[6] == (False, prepared["revision_id"])


def test_others_can_save_while_the_answer_is_put_together(case):
    service = case._service()
    build = service._state_in_session
    free = []

    def answer(*asked):
        other = sqlite3.connect(case.paths.database, timeout=0, isolation_level=None)
        try:
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
            free.append(True)
        finally:
            other.close()
        return build(*asked)

    with patch.object(service, "_state_in_session", side_effect=answer):
        service.prepare(case.session_id)
        service.prepare(case.session_id)
        service.update(case.session_id, 1, keep_ranges=RANGES)
        service.update(case.session_id, 2, keep_ranges=RANGES)
        service.apply_proposal(case.session_id, 2, CUTS)
    assert len(free) == 5


def test_a_later_change_does_not_change_the_answer_to_an_earlier_one(case):
    service = case._service()
    service.prepare(case.session_id)
    saved = service.update(case.session_id, 1, keep_ranges=RANGES)
    service.update(case.session_id, 2, keep_ranges=[{"start_ms": 0, "end_ms": 1_000}])
    again = service.state(case.session_id, saved["plan"]["revision_id"])
    assert again == saved
    with pytest.raises(KeyError):
        service.state(case.session_id, "of another project")


def test_an_older_version_gets_the_captions_back_in_every_revision(case):
    service = case._service()
    service.prepare(case.session_id)
    service.update(case.session_id, 1, keep_ranges=RANGES)
    before = [service.revision(case.session_id, number) for number in (1, 2)]
    case.database.dispose()

    command.downgrade(_config(case.paths.database), "0103_artifact_sizes")
    with sqlite3.connect(case.paths.database) as connection:
        rows = connection.execute("SELECT cues_json FROM media_edit_plan_revisions").fetchall()
    connection.close()
    assert len(rows) == 2 and rows[0] == rows[1] and json.loads(rows[0][0])

    # Revisions from before hold their own copy, and a new change shares the last one.
    command.upgrade(_config(case.paths.database), "head")
    case.database = Database(case.paths.database)
    service = case._service()
    assert [service.revision(case.session_id, number) for number in (1, 2)] == before
    service.update(case.session_id, 2, keep_ranges=[{"start_ms": 0, "end_ms": 1_000}])
    assert _stored(case)[2] == (True, None)
    assert _stored(case)[3] == (False, before[1]["revision_id"])
    assert service.state(case.session_id)["plan"]["cues"] == before[0]["cues"]
