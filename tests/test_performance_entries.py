"""A speaker plan's entries are rows, read and written by one module.

Every test here goes through ``performance_entries``, or through a service that
does: no test names either table except where it proves a row is gone.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text

from pandrator.web import models as m
from pandrator.web import performance_entries, plan_blocks, speech_plan_context, speech_plan_preview
from pandrator.web import performance_plans as plans
from pandrator.web.database import Database, sqlite_url, upgrade_database
from pandrator.web.session_purge import SessionPurgeService
from pandrator.web.sessions import SessionService
from pandrator.web.speech_plan_context import semantic_context_window
from pandrator.web.speech_selection import (
    get_speech_selection_context,
    preview_speech_selection,
)
from tests.test_performance_plans import adopt, create, edit, get
from tests.test_performance_plans import case as case  # noqa: F401
from tests.web_test_support import prepare_web_test_data_root

MIGRATIONS = Path(__file__).resolve().parents[1] / "pandrator/web/migrations"
BEFORE_ENTRIES = "0092_block_content_hash"
AFTER_ENTRIES = "0093_performance_plan_entries"
TEXTS = (
    "The request was rejected.",
    "Yet this defeat would be temporary.",
    "Membership doubled soon afterwards.",
)
# The four fields a unit records about its block's structure.
STRUCTURE = {"speaker": "A", "language": "", "node_kind": "paragraph", "section_id": ""}


def stored_plan(session, case, *, status="draft") -> m.PerformancePlan:
    """A plan row with no content of its own."""

    plan = m.PerformancePlan(
        session_id=case["session_id"],
        plan_revision_id=case["revision_id"],
        base_signature="signature",
        settings_json={"character_dictionary": []},
        status=status,
    )
    session.add(plan)
    session.flush()
    return plan


def units_for(ids) -> list[dict]:
    return [
        {
            "id": block_id,
            "ordinal": ordinal,
            "text": TEXTS[ordinal],
            "spoken_text": TEXTS[ordinal],
            "speech_xml": f'<segment id="{block_id}">{TEXTS[ordinal]}</segment>',
        }
        for ordinal, block_id in enumerate(ids)
    ]


def test_a_written_plan_reads_back_as_it_was_written(case):
    ids = case["segment_ids"]
    units = [
        {
            "id": ids[0],
            "ordinal": 7,
            "text": TEXTS[0],
            "spoken_text": TEXTS[0],
            "section_id": None,
            "timing": {"start_ms": 0},
            "speech_xml": f'<segment id="{ids[0]}">{TEXTS[0]}</segment>',
        },
        {
            "id": ids[1],
            "ordinal": 8,
            "text": TEXTS[1],
            "spoken_text": TEXTS[1],
            "source_hash": "v2:abc",
            "node_kind": "paragraph",
        },
    ]
    records = {
        ids[0]: {"decision": "steer", "locked": False},
        ids[2]: {"decision": "none", "locked": True},
    }
    with case["services"]["database"].immediate_session() as session:
        plan = stored_plan(session, case)
        performance_entries.write_plan(session, plan, units, records)
        read_units = performance_entries.units(session, plan)
        by_id = performance_entries.unit_map(session, plan)
        read_records = performance_entries.annotations(session, plan)
        missing = performance_entries.unannotated(session, plan)
        count = performance_entries.unit_count(session, plan)

    assert [unit["id"] for unit in read_units] == [ids[0], ids[1]]
    first = by_id[ids[0]]
    # A key whose value is None is kept, and a key the unit never had stays out.
    assert first["section_id"] is None
    assert "source_hash" not in first and "node_kind" not in first
    assert first["timing"] == {"start_ms": 0}
    assert first["speech_xml"] == units[0]["speech_xml"]
    second = by_id[ids[1]]
    assert second["source_hash"] == "v2:abc" and second["node_kind"] == "paragraph"
    assert "section_id" not in second and "timing" not in second
    assert read_records == records
    assert missing == [ids[1]]
    assert count == 2


def test_a_units_position_comes_from_the_plans_revision(case):
    ids = case["segment_ids"]
    with case["services"]["database"].immediate_session() as session:
        plan = stored_plan(session, case)
        performance_entries.write_plan(
            session,
            plan,
            [{"id": ids[2], "ordinal": 99, "spoken_text": TEXTS[2]}],
            {},
        )
        unit = performance_entries.unit_map(session, plan)[ids[2]]
    assert unit["ordinal"] == 2


def test_a_batch_record_never_replaces_a_manual_one(case):
    ids = case["segment_ids"]
    with case["services"]["database"].immediate_session() as session:
        plan = stored_plan(session, case)
        performance_entries.write_plan(
            session,
            plan,
            units_for(ids),
            {ids[0]: {"decision": "steer", "delivery": {"instruction": "A person"}}},
        )
        performance_entries.set_annotations(
            session, plan, {ids[0]: {"decision": "none"}}, manual=False
        )
        performance_entries.set_annotations(
            session, plan, {ids[1]: {"decision": "none"}}, manual=False
        )
        after_batch = performance_entries.annotations(session, plan)
        performance_entries.set_annotations(
            session,
            plan,
            {ids[0]: {"decision": "none", "delivery": {"instruction": "A later person"}}},
            manual=True,
        )
        after_manual = performance_entries.annotations(session, plan)

    assert after_batch[ids[0]]["delivery"]["instruction"] == "A person"
    assert after_batch[ids[1]] == {"decision": "none"}
    assert after_manual[ids[0]]["delivery"]["instruction"] == "A later person"


def test_a_manual_edit_made_during_a_lease_survives_the_batch(case):
    plan = create(case, mode="passive")
    claim = case["post"]("/" + plan["id"] + "/claim").get_json()
    edit(case, plan, index=0, instruction="Written while leased")
    items = [
        {"segment_id": key, "annotation": {"decision": "none"}}
        for key in case["segment_ids"]
    ]
    submitted = case["post"](
        f"/{plan['id']}/batches/{claim['batch_id']}/submit",
        {"lease_token": claim["lease_token"], "items": items},
    )
    assert submitted.status_code == 200, submitted.get_json()
    with case["services"]["database"].session() as session:
        records = performance_entries.annotations(
            session, session.get(m.PerformancePlan, plan["id"])
        )
    first = records[case["segment_ids"][0]]
    assert first["locked"] is True
    assert first["delivery"]["instruction"] == "Written while leased"
    assert records[case["segment_ids"][1]] == {"decision": "none", "confidence": "medium",
        "delivery": {"cadence": "", "emotion": "", "emotion_intensity": None,
            "emphasis": "", "instruction": "", "pace": ""},
        "events": [], "locked": False, "reason": "", "schema": "pandrator.performance/v1",
        "spans": []}


def test_a_plan_count_reads_a_batch_record_and_a_manual_one(case):
    plan = create(case, mode="passive")
    claim = case["post"]("/" + plan["id"] + "/claim").get_json()
    items = [
        {"segment_id": case["segment_ids"][0], "annotation": {"decision": "none"}},
        {
            "segment_id": case["segment_ids"][1],
            "annotation": {
                "decision": "steer",
                "delivery": {"instruction": "From the batch"},
            },
        },
        {"segment_id": case["segment_ids"][2], "annotation": {"decision": "none"}},
    ]
    submitted = case["post"](
        f"/{plan['id']}/batches/{claim['batch_id']}/submit",
        {"lease_token": claim["lease_token"], "items": items},
    )
    assert submitted.status_code == 200, submitted.get_json()
    plan = edit(case, get(case, plan), index=2, instruction="A person", locked=True)
    assert (plan["analysed_count"], plan["steered_count"], plan["locked_count"]) == (3, 2, 1)


def test_move_and_drop(case):
    ids = case["segment_ids"]
    with case["services"]["database"].immediate_session() as session:
        plan = stored_plan(session, case)
        performance_entries.write_plan(
            session,
            plan,
            units_for(ids[:2]),
            {ids[0]: {"decision": "steer"}},
        )
        performance_entries.move(
            session,
            plan,
            ids[0],
            ids[2],
            {"id": ids[2], "text": TEXTS[2], "spoken_text": TEXTS[2]},
            {"decision": "steer"},
        )
        moved = performance_entries.unit_map(session, plan)
        after_move = performance_entries.annotations(session, plan)
        performance_entries.drop(session, plan, [ids[1]])
        remaining = performance_entries.units(session, plan)
        after_drop = performance_entries.annotations(session, plan)

    assert list(moved) == [ids[1], ids[2]]
    assert moved[ids[2]]["text"] == TEXTS[2]
    assert moved[ids[2]]["ordinal"] == 2
    assert after_move == {ids[2]: {"decision": "steer"}}
    assert [unit["id"] for unit in remaining] == [ids[2]]
    assert after_drop == {ids[2]: {"decision": "steer"}}


def entry_rows(session) -> int:
    """How many entry rows the database holds."""

    return int(session.execute(text("SELECT COUNT(*) FROM performance_entries")).scalar_one())


def listing_rows(session, plan) -> dict[str, str]:
    """The plan's list rows: block ID to entry ID."""

    return dict(
        session.execute(
            text(
                "SELECT block_id, entry_id FROM performance_plan_entries "
                "WHERE plan_id = :plan"
            ),
            {"plan": plan.id},
        ).all()
    )


def test_a_shared_plan_writes_its_own_rows(case):
    """After a share, a write changes the new plan and not the source's rows."""

    ids = case["segment_ids"]
    with case["services"]["database"].immediate_session() as session:
        source = stored_plan(session, case, status="adopted")
        unit_values = units_for(ids)
        performance_entries.write_plan(
            session,
            source,
            unit_values,
            {ids[0]: {"decision": "steer"}, ids[1]: {"decision": "none"}},
        )
        source_units = performance_entries.units(session, source)
        source_records = performance_entries.annotations(session, source)
        plan = stored_plan(session, case)
        assert performance_entries.share(session, plan, source, ids) == set(ids)
        # Listing them changes nothing: both plans read the same content.
        assert performance_entries.units(session, plan) == source_units
        assert performance_entries.annotations(session, plan) == source_records
        # A record written on the new plan is the new plan's.
        performance_entries.set_annotations(
            session, plan, {ids[0]: {"decision": "none"}}, manual=True
        )
        assert performance_entries.annotations(session, source) == source_records
        assert performance_entries.annotations(session, plan)[ids[0]] == {
            "decision": "none"
        }
        # So is a unit written on it.
        changed = {**unit_values[1], "spoken_text": TEXTS[0]}
        performance_entries.set_units(session, plan, [changed])
        assert performance_entries.unit_map(session, source)[ids[1]]["spoken_text"] == (
            TEXTS[1]
        )
        assert performance_entries.unit_map(session, plan)[ids[1]]["spoken_text"] == (
            TEXTS[0]
        )
        # A move and a drop on the new plan leave the source's rows as they were.
        performance_entries.drop(session, plan, [ids[2]])
        performance_entries.move(
            session,
            plan,
            ids[0],
            ids[2],
            changed,
            {"decision": "steer"},
        )
        assert performance_entries.units(session, source) == source_units
        assert performance_entries.annotations(session, source) == source_records
        carried = performance_entries.unit_map(session, plan)
        assert sorted(carried) == sorted([ids[1], ids[2]])
        assert carried[ids[2]]["spoken_text"] == TEXTS[0]


def test_an_entry_only_one_plan_lists_is_updated_in_place(case):
    """A plan on its own rows still writes them where they are."""

    ids = case["segment_ids"]
    with case["services"]["database"].immediate_session() as session:
        plan = stored_plan(session, case)
        unit_values = units_for(ids)
        performance_entries.write_plan(session, plan, unit_values, {})
        written = entry_rows(session)
        performance_entries.set_annotations(
            session, plan, {ids[0]: {"decision": "steer"}}, manual=True
        )
        performance_entries.set_units(
            session, plan, [{**unit_values[1], "spoken_text": TEXTS[0]}]
        )
        assert entry_rows(session) == written
        assert performance_entries.annotations(session, plan)[ids[0]] == {
            "decision": "steer"
        }
        assert performance_entries.unit_map(session, plan)[ids[1]]["spoken_text"] == (
            TEXTS[0]
        )


def test_deleting_one_of_two_plans_leaves_the_other_whole(case):
    ids = case["segment_ids"]
    with case["services"]["database"].immediate_session() as session:
        source = stored_plan(session, case, status="adopted")
        performance_entries.write_plan(
            session, source, units_for(ids), {ids[0]: {"decision": "steer"}}
        )
        plan = stored_plan(session, case)
        performance_entries.share(session, plan, source, ids)
        units = performance_entries.units(session, source)
        records = performance_entries.annotations(session, source)
        rows = entry_rows(session)
        performance_entries.delete_plans(session, [plan.id])
        assert entry_rows(session) == rows
        assert listing_rows(session, source) != {}
        assert performance_entries.units(session, source) == units
        assert performance_entries.annotations(session, source) == records
        performance_entries.delete_plans(session, [source.id])
        assert entry_rows(session) == 0
        assert listing_rows(session, source) == {}


def test_states_reports_what_an_entry_holds(case):
    ids = case["segment_ids"]
    with case["services"]["database"].immediate_session() as session:
        # A fourth block, for an entry that holds a record and no unit.
        (extra,) = plan_blocks.add_blocks(
            session,
            case["revision_id"],
            [({"ordinal": 3, "text": TEXTS[0], "alignment_group": None}, None)],
        )
        session.flush()
        plan = stored_plan(session, case)
        performance_entries.write_plan(
            session,
            plan,
            [
                {
                    "id": ids[0],
                    "ordinal": 0,
                    "text": TEXTS[0],
                    "spoken_text": TEXTS[0],
                    "source_hash": "v2:abcd",
                    "speech_xml": f'<segment id="{ids[0]}">{TEXTS[0]}</segment>',
                    **STRUCTURE,
                },
                # A unit whose markup names another block, with a record whose
                # markup does too.
                {
                    "id": ids[1],
                    "ordinal": 1,
                    "text": TEXTS[1],
                    "spoken_text": TEXTS[1],
                    "speech_xml": f'<segment id="elsewhere">{TEXTS[1]}</segment>',
                    **STRUCTURE,
                },
                # A unit in its own form, with a record whose markup does not.
                {
                    "id": ids[2],
                    "ordinal": 2,
                    "text": TEXTS[2],
                    "spoken_text": TEXTS[2],
                    "speech_xml": f'<segment id="{ids[2]}">{TEXTS[2]}</segment>',
                    "source_hash": "v2:ef01",
                    **STRUCTURE,
                },
            ],
            {
                ids[0]: {
                    "decision": "steer",
                    "_speech_xml": f'<segment id="{ids[0]}">{TEXTS[0]}</segment>',
                },
                ids[1]: {
                    "decision": "none",
                    "_speech_xml": f'<segment id="{ids[0]}">{TEXTS[1]}</segment>',
                },
                ids[2]: {
                    "decision": "none",
                    "_speech_xml": f'<segment id="{ids[0]}">{TEXTS[2]}</segment>',
                },
                extra.id: {"decision": "none"},
            },
        )
        states = performance_entries.states(session, plan, ids + [extra.id])
        # A unit made before the structure fields were recorded, with its
        # record put into its own root's form so only the fields are missing.
        performance_entries.set_units(
            session, plan, [{"id": ids[1], "spoken_text": TEXTS[1]}]
        )
        performance_entries.set_annotations(
            session,
            plan,
            {
                ids[1]: {
                    "decision": "none",
                    "_speech_xml": f'<segment id="{ids[1]}">{TEXTS[1]}</segment>',
                }
            },
            manual=True,
        )
        stripped = performance_entries.states(session, plan, [ids[1]])[ids[1]]
    assert states[ids[0]] == performance_entries.EntryState(
        has_unit=True,
        has_record=True,
        source_hash="v2:abcd",
        canonical=True,
        has_structure=True,
        unit_markup_is_record=True,
    )
    assert states[ids[1]] == performance_entries.EntryState(
        has_unit=True,
        has_record=True,
        source_hash=None,
        canonical=False,
        has_structure=True,
        unit_markup_is_record=False,
    )
    assert states[ids[2]] == performance_entries.EntryState(
        has_unit=True,
        has_record=True,
        source_hash="v2:ef01",
        canonical=False,
        has_structure=True,
        unit_markup_is_record=False,
    )
    # A unit made without markup is not its record's markup.
    assert stripped == performance_entries.EntryState(
        has_unit=True,
        has_record=True,
        source_hash=None,
        canonical=True,
        has_structure=False,
        unit_markup_is_record=False,
    )
    assert states[extra.id] == performance_entries.EntryState(
        has_unit=False,
        has_record=True,
        source_hash=None,
        canonical=True,
        has_structure=False,
        unit_markup_is_record=False,
    )


def test_a_null_structure_field_is_recorded_and_a_longer_root_is_not_its_own(case):
    """``states`` reads the unit as ``judge_block`` does.

    A block without a node kind stores ``"node_kind": null``: the field is
    recorded, so the entry can be listed, not rewritten at every carry. A root
    whose ID only begins with the block's ID names another block.
    """

    ids = case["segment_ids"]
    with case["services"]["database"].immediate_session() as session:
        plan = stored_plan(session, case)
        performance_entries.write_plan(
            session,
            plan,
            [
                {
                    "id": ids[0],
                    "ordinal": 0,
                    "spoken_text": TEXTS[0],
                    "speech_xml": f'<segment id="{ids[0]}">{TEXTS[0]}</segment>',
                    **STRUCTURE,
                    "node_kind": None,
                },
                {
                    "id": ids[1],
                    "ordinal": 1,
                    "spoken_text": TEXTS[1],
                    "speech_xml": f'<segment id="{ids[1]}-2">{TEXTS[1]}</segment>',
                    **STRUCTURE,
                },
            ],
            {},
        )
        states = performance_entries.states(session, plan, ids[:2])

    assert states[ids[0]].has_structure and states[ids[0]].canonical
    assert states[ids[1]].has_structure and not states[ids[1]].canonical


def test_states_tells_a_unit_that_is_its_records_markup_from_one_that_is_not(case):
    """A unit holding its record's markup is what a copy of the entry builds.

    The unit an apply leaves behind holds the markup the block had before the
    edit, while the record holds the new one: such an entry must be written,
    not listed, the next time the plan is copied.
    """

    ids = case["segment_ids"]
    same = f'<segment id="{ids[0]}">{TEXTS[0]}</segment>'
    other = f'<segment id="{ids[1]}">{TEXTS[1]}</segment>'
    with case["services"]["database"].immediate_session() as session:
        plan = stored_plan(session, case)
        performance_entries.write_plan(
            session,
            plan,
            [
                {"id": ids[0], "ordinal": 0, "spoken_text": TEXTS[0],
                 "speech_xml": same},
                {"id": ids[1], "ordinal": 1, "spoken_text": TEXTS[1],
                 "speech_xml": other},
                # A unit with no markup at all, for a record with one.
                {"id": ids[2], "ordinal": 2, "spoken_text": TEXTS[2]},
            ],
            {
                ids[0]: {"decision": "none", "_speech_xml": same},
                ids[1]: {"decision": "none", "_speech_xml": same},
                ids[2]: {"decision": "none", "_speech_xml": other},
            },
        )
        states = performance_entries.states(session, plan)
        chosen = performance_entries.states(session, plan, [ids[1]])

    assert states[ids[0]].unit_markup_is_record is True
    assert states[ids[1]].unit_markup_is_record is False
    assert states[ids[2]].unit_markup_is_record is False
    # Without block IDs every entry the plan lists is read.
    assert set(states) == set(ids)
    assert chosen[ids[1]] == states[ids[1]]


def test_a_purged_session_leaves_no_entry_behind(tmp_path):
    paths = prepare_web_test_data_root(tmp_path / "purge")
    database = Database(paths.database)
    try:
        record = SessionService(database).create("Entry purge", source_language="en")
        with database.immediate_session() as session:
            plan = m.GenerationPlan(session_id=record.id)
            session.add(plan)
            session.flush()
            revision = m.GenerationPlanRevision(
                plan_id=plan.id, revision_number=1, content_hash="hash"
            )
            session.add(revision)
            session.flush()
            (block,) = plan_blocks.add_blocks(
                session,
                revision.id,
                [({"ordinal": 0, "text": TEXTS[0], "alignment_group": None}, None)],
            )
            session.flush()
            plan.active_revision_id = revision.id
            performed = m.PerformancePlan(
                session_id=record.id,
                plan_revision_id=revision.id,
                base_signature="signature",
                settings_json={},
            )
            session.add(performed)
            session.flush()
            performance_entries.write_plan(
                session,
                performed,
                [{"id": block.id, "ordinal": 0, "spoken_text": TEXTS[0]}],
                {block.id: {"decision": "none"}},
            )
        trashed = SessionService(database).trash(record.id, record.revision)
        purge = SessionPurgeService(database, paths)
        preview = purge.preview(record.id)
        assert preview["can_purge"], preview
        result = purge.purge(record.id, trashed.revision, preview["impact_token"])
        assert result["state"] == "complete"
        with database.session() as session:
            assert session.execute(
                text("SELECT COUNT(*) FROM performance_entries")
            ).scalar_one() == 0
            assert session.execute(
                text("SELECT COUNT(*) FROM performance_plan_entries")
            ).scalar_one() == 0
    finally:
        database.dispose()


def _more_block(session, case, ordinal: int, text: str) -> str:
    """One more block in the case's revision, after the three it was built with."""

    plan_id = session.scalar(
        select(m.GenerationPlan.id).where(
            m.GenerationPlan.session_id == case["session_id"]
        )
    )
    block = m.GenerationSegment(
        plan_id=plan_id,
        plan_revision_id=case["revision_id"],
        ordinal=ordinal,
        text=text,
        speaker="A",
    )
    session.add(block)
    session.flush()
    return block.id


def _units(block_ids) -> list[dict]:
    return [
        {
            "id": block_id,
            "ordinal": ordinal,
            "text": f"Block {ordinal}.",
            "spoken_text": f"Block {ordinal}.",
            "speech_xml": f'<segment id="{block_id}">Block {ordinal}.</segment>',
        }
        for ordinal, block_id in enumerate(block_ids)
    ]


def entries_case(case) -> tuple[str, list[str], str]:
    """A plan over five blocks, with a record-only entry and an unlisted one.

    Blocks 0 to 4 are listed by the revision. The plan has a unit for all but
    the fourth, a record alone for the fourth, and a record for a block a split
    created, which this revision does not list.
    """

    ids = [*case["segment_ids"]]
    with case["services"]["database"].immediate_session() as session:
        ids.append(_more_block(session, case, 3, "The fourth block."))
        ids.append(_more_block(session, case, 4, "The fifth block."))
    split = case["services"]["generation"].revise_topology(
        case["session_id"],
        case["revision_id"],
        {
            "action": "split",
            "segment_id": ids[2],
            "cursor": 10,
            "text_layer": "display",
        },
    )
    with case["services"]["database"].session() as session:
        listed = set(
            session.scalars(
                select(m.GenerationSegment.id).where(
                    m.GenerationSegment.plan_revision_id == case["revision_id"]
                )
            )
        )
    # A half of the split block that this revision does not list.
    unlisted = next(
        block for block in split["lineage"][ids[2]] if block not in listed
    )
    with case["services"]["database"].immediate_session() as session:
        plan = stored_plan(session, case)
        performance_entries.write_plan(
            session,
            plan,
            _units([ids[0], ids[1], ids[2], ids[4]]),
            {
                ids[0]: {"decision": "steer", "locked": False},
                ids[1]: {"decision": "none", "locked": True},
                ids[2]: {"decision": "steer", "locked": True},
                ids[3]: {"decision": "none", "locked": False},
                unlisted: {"decision": "none", "locked": False},
            },
        )
        return plan.id, ids, unlisted


def test_counts_and_a_page_read_the_entries_columns(case):
    plan_id, ids, unlisted = entries_case(case)
    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, plan_id)
        counts = performance_entries.record_counts(session, plan)
        whole = performance_entries.units(session, plan)
        total, page = performance_entries.unit_page(session, plan, offset=0, limit=100)

    # Every record, including the two the units do not give: one entry holds a
    # record alone and one is for a block this revision does not list.
    assert counts == performance_entries.RecordCounts(
        records=5, steered=2, locked=2
    )
    assert [unit["id"] for unit in whole] == [ids[0], ids[1], ids[2], ids[4]]
    assert total == len(whole) == 4
    assert page == whole


def test_each_filter_counts_and_pages_where_it_pages(case):
    plan_id, ids, unlisted = entries_case(case)
    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, plan_id)
        read = lambda **options: performance_entries.unit_page(  # noqa: E731
            session, plan, **{"offset": 0, "limit": 100, **options}
        )
        assert read() == (4, performance_entries.units(session, plan))
        assert [unit["id"] for unit in read(filter="directed")[1]] == [ids[0], ids[2]]
        assert read(filter="directed")[0] == 2
        assert [unit["id"] for unit in read(filter="unreviewed")[1]] == [ids[4]]
        assert read(filter="unreviewed")[0] == 1
        assert [unit["id"] for unit in read(filter="locked")[1]] == [ids[1], ids[2]]
        assert read(filter="locked")[0] == 2
        # A block whose entry holds a record alone, and one the revision does
        # not list, match no unit whatever the filter.
        assert read(block_ids=[ids[3]]) == (0, [])
        assert read(block_ids=[unlisted]) == (0, [])
        # Offsets page in the order units() uses, and past the end is empty.
        assert [unit["id"] for unit in read(offset=1, limit=2)[1]] == [ids[1], ids[2]]
        assert read(offset=9, limit=2) == (4, [])
        # A page limited to blocks and to a filter at once.
        assert [unit["id"] for unit in read(block_ids=[ids[0], ids[4]], filter="unreviewed")[1]] == [ids[4]]
        assert read(block_ids=[ids[0], ids[4]], filter="directed")[0] == 1
        # No page at all: a caller that needs only the count.
        assert performance_entries.unit_page(
            session, plan, filter="locked", offset=0, limit=None
        ) == (2, [])


def test_the_page_and_the_inspector_read_their_own_blocks(case, monkeypatch):
    """No read on these paths may ask for a whole plan.

    The plan page, the inspector's context and its preview each read what they
    show: a page of units, one block's record and the neighbours of one block's
    context window.
    """

    ids = case["segment_ids"]
    plan = create(case, annotation_format="xml")
    first = ids[0]
    xml = f'<segment id="{first}"><em>cross</em>{TEXTS[0]}</segment>'
    changed = case["post"](
        "/" + plan["id"],
        {
            "expected_version": plan["version"],
            "items": [{"segment_id": first, "speech_xml": xml}],
        },
        method="patch",
    )
    assert changed.status_code == 200, changed.get_json()
    adopt(case, get(case, plan))
    with case["services"]["database"].session() as session:
        revision = plan_blocks.block_by_id(session, first).revision

    reads: list[tuple[str, object]] = []
    originals = {
        name: getattr(performance_entries, name)
        for name in ("units", "unit_map", "annotations")
    }
    for name, original in originals.items():

        def counted(session, row, block_ids=None, *, name=name, original=original):
            reads.append((name, block_ids))
            return original(session, row, block_ids)

        monkeypatch.setattr(performance_entries, name, counted)
    contexts: list[object] = []
    original_contexts = speech_plan_context.semantic_context_units

    def counted_contexts(session, revision_id, *, around=None, before=0, after=0):
        contexts.append(around)
        return original_contexts(
            session, revision_id, around=around, before=before, after=after
        )

    monkeypatch.setattr(plans, "semantic_context_units", counted_contexts)
    monkeypatch.setattr(speech_plan_preview, "semantic_context_units", counted_contexts)

    # The plan page, its default filter and view.
    page = get(case, plan)
    assert [item["id"] for item in page["items"]] == ids
    # The inspector's context and its preview of one block.
    request = {
        "revision_id": case["revision_id"],
        "segment_id": first,
        "expected_segment_revision": revision,
        "start": 0,
        "end": 1,
    }
    with case["services"]["database"].session() as session:
        context = get_speech_selection_context(
            case["services"], session, case["session_id"], request
        )
        preview = preview_speech_selection(
            case["services"], session, case["session_id"], request
        )

    assert context["speech_xml"] == xml
    assert preview["speech_xml"]
    assert reads and contexts
    assert [block_ids for _name, block_ids in reads if block_ids is None] == []
    assert [around for around in contexts if around is None] == []
    # The page reads its page's records and the inspector its own block's.
    assert [block_ids for name, block_ids in reads if name == "annotations"][0] == ids
    assert [first] in [block_ids for name, block_ids in reads if name == "annotations"]


def test_neighbour_units_read_the_plans_own_units(case):
    plan_id, ids, _unlisted = entries_case(case)
    settings = {
        "performance_context_before": 2,
        "performance_context_after": 1,
        "tts_context_mode": "both",
    }
    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, plan_id)
        whole = performance_entries.units(session, plan)

        def near(targets, before, after):
            return [
                unit["id"]
                for unit in performance_entries.neighbour_units(
                    session, plan, targets, before, after
                )
            ]

        # The fourth block holds a record alone, so the unit before the fifth
        # one is the second, not the fourth: neighbours are the plan's units.
        assert near([ids[4]], 2, 1) == [ids[1], ids[2], ids[4]]
        # The start of the book reads fewer, the end of it nothing after.
        assert near([ids[0]], 2, 1) == [ids[0], ids[1]]
        assert near([ids[4]], 0, 1) == [ids[4]]
        assert near([ids[0], ids[4]], 1, 1) == [ids[0], ids[1], ids[2], ids[4]]
        # The window over the neighbours is the window over the whole plan.
        for targets in ([ids[4]], [ids[0], ids[2]]):
            assert semantic_context_window(
                performance_entries.neighbour_units(session, plan, targets, 2, 1),
                settings,
                target_ids=set(targets),
            ) == semantic_context_window(whole, settings, target_ids=set(targets))


def _config(path: Path) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS))
    config.set_main_option("sqlalchemy.url", sqlite_url(path))
    return config


def _insert_plan(session, values: dict) -> None:
    """Write one plan at the schema before the entries existed."""

    session.execute(
        text(
            "INSERT INTO performance_plans (id, session_id, plan_revision_id, "
            "base_signature, settings_json, units_json, manual_annotations_json, "
            "status, version, created_at, adopted_at) VALUES (:id, :session_id, "
            ":plan_revision_id, :base_signature, :settings_json, :units_json, "
            ":manual_annotations_json, :status, :version, :created_at, NULL)"
        ),
        {
            **values,
            "settings_json": json.dumps(values["settings_json"]),
            "units_json": json.dumps(values["units_json"]),
            "manual_annotations_json": json.dumps(values["manual_annotations_json"]),
            "created_at": m.utcnow(),
        },
    )


def test_the_migration_moves_every_plan_to_entries(tmp_path):
    path = tmp_path / "entries.sqlite3"
    upgrade_database(path)
    command.downgrade(_config(path), BEFORE_ENTRIES)
    database = Database(path)
    try:
        record = SessionService(database).create("Migrated entries", source_language="en")
        with database.immediate_session() as session:
            plan = m.GenerationPlan(session_id=record.id)
            session.add(plan)
            session.flush()
            revision = m.GenerationPlanRevision(
                plan_id=plan.id, revision_number=1, content_hash="hash"
            )
            older = m.GenerationPlanRevision(
                plan_id=plan.id, revision_number=0, content_hash="older"
            )
            session.add_all([revision, older])
            session.flush()
            blocks = plan_blocks.add_blocks(
                session,
                revision.id,
                [
                    (
                        {
                            "ordinal": ordinal,
                            "text": TEXTS[ordinal],
                            "alignment_group": None,
                        },
                        None,
                    )
                    for ordinal in range(3)
                ],
            )
            (unlisted,) = plan_blocks.add_blocks(
                session,
                older.id,
                [({"ordinal": 0, "text": TEXTS[0], "alignment_group": None}, None)],
            )
            session.flush()
            first, second, third = (block.id for block in blocks)
            draft_units_json = [
                {
                    "id": first,
                    "ordinal": 0,
                    "text": TEXTS[0],
                    "spoken_text": TEXTS[0],
                    "speech_xml": f'<segment id="{first}">{TEXTS[0]}</segment>',
                },
                {
                    "id": second,
                    "ordinal": 1,
                    "text": TEXTS[1],
                    "spoken_text": TEXTS[1],
                },
                {
                    "id": unlisted.id,
                    "ordinal": 0,
                    "text": TEXTS[0],
                    "spoken_text": TEXTS[0],
                },
                {
                    "id": "no-such-block",
                    "ordinal": 2,
                    "spoken_text": TEXTS[2],
                },
            ]
            batch_first = {first: {"decision": "steer"}, "no-such-block": {"decision": "none"}}
            batch_second = {second: {"decision": "none"}}
            manual_batch = {first: {"decision": "steer", "locked": True}}
            manual_extra = {third: {"decision": "none"}}
            expected_manual = {**manual_batch, **manual_extra}
            _insert_plan(
                session,
                {
                    "id": "draft-plan",
                    "session_id": record.id,
                    "plan_revision_id": revision.id,
                    "base_signature": "signature",
                    "settings_json": {"character_dictionary": []},
                    "units_json": draft_units_json,
                    "manual_annotations_json": expected_manual,
                    "status": "draft",
                    "version": 4,
                },
            )
            session.add_all(
                [
                    m.PerformanceBatch(
                        performance_plan_id="draft-plan",
                        ordinal=0,
                        segment_ids_json=[first],
                        status="completed",
                        annotations_json=batch_first,
                    ),
                    m.PerformanceBatch(
                        performance_plan_id="draft-plan",
                        ordinal=1,
                        segment_ids_json=[second],
                        status="completed",
                        annotations_json=batch_second,
                    ),
                    m.PerformanceBatch(
                        performance_plan_id="draft-plan",
                        ordinal=2,
                        segment_ids_json=[third],
                        status="pending",
                        annotations_json=manual_extra,
                    ),
                ]
            )
            adopted_units_json = [
                {
                    "id": first,
                    "ordinal": 0,
                    "text": TEXTS[0],
                    "spoken_text": TEXTS[0],
                },
                {
                    "id": second,
                    "ordinal": 1,
                    "text": TEXTS[1],
                    "spoken_text": TEXTS[1],
                },
            ]
            adopted_record = {second: {"decision": "steer", "locked": False}}
            _insert_plan(
                session,
                {
                    "id": "adopted-plan",
                    "session_id": record.id,
                    "plan_revision_id": revision.id,
                    "base_signature": "signature",
                    "settings_json": {"character_dictionary": []},
                    "units_json": adopted_units_json,
                    "manual_annotations_json": adopted_record,
                    "status": "adopted",
                    "version": 1,
                },
            )
    finally:
        database.dispose()

    command.upgrade(_config(path), AFTER_ENTRIES)

    database = Database(path)
    try:
        with database.session() as session:
            draft = session.get(m.PerformancePlan, "draft-plan")
            adopted = session.get(m.PerformancePlan, "adopted-plan")
            assert draft is not None and adopted is not None
            draft_units = performance_entries.units(session, draft)
            draft_records = performance_entries.annotations(session, draft)
            adopted_units = performance_entries.units(session, adopted)
            adopted_records = performance_entries.annotations(session, adopted)
            manual_flags = dict(
                session.execute(
                    text(
                        "SELECT block_id, manual FROM performance_entries "
                        "WHERE session_id = :session_id"
                    ),
                    {"session_id": record.id},
                ).all()
            )
            columns = {
                row[0]
                for row in session.execute(
                    text("PRAGMA table_info(performance_plans)")
                ).all()
            }
        # Key for key: a unit the revision lists comes back as the document
        # held it; a unit whose block it does not list, or whose block is gone,
        # does not come back at all.
        assert draft_units == draft_units_json[:2]
        assert adopted_units == adopted_units_json
        # A completed batch's records are merged in its order, the manual ones
        # on top; a pending batch's are not read.
        assert draft_records == {
            first: expected_manual[first],
            second: batch_second[second],
            third: expected_manual[third],
        }
        assert adopted_records == adopted_record
        assert bool(manual_flags[first]) and bool(manual_flags[third])
        assert not manual_flags[second]
        assert "units_json" not in columns and "manual_annotations_json" not in columns
    finally:
        database.dispose()

    # The rows are the only copy of these plans now, so going back is refused
    # rather than leaving the plans empty.
    with pytest.raises(RuntimeError, match="entries back into two documents"):
        command.downgrade(_config(path), BEFORE_ENTRIES)


# What a carry asks about the entries of the blocks two revisions list: one
# statement over both lists, and one listing of the entries it keeps.


def second_revision(session, case) -> str:
    """A revision that lists the case's blocks again, as an edit would."""

    plan = session.scalar(
        select(m.GenerationPlan).where(m.GenerationPlan.session_id == case["session_id"])
    )
    assert plan is not None
    number = (
        int(
            session.scalar(
                select(func.max(m.GenerationPlanRevision.revision_number)).where(
                    m.GenerationPlanRevision.plan_id == plan.id
                )
            )
            or 0
        )
        + 1
    )
    revision = m.GenerationPlanRevision(
        plan_id=plan.id, revision_number=number, content_hash=f"hash-{number}"
    )
    session.add(revision)
    session.flush()
    plan_blocks.list_blocks(
        session,
        revision.id,
        [
            (block_id, index, f"a{index + 1:04d}", False)
            for index, block_id in enumerate(case["segment_ids"])
        ],
    )
    session.flush()
    return revision.id


def entry_shapes(case) -> tuple[str, str, list[str]]:
    """A plan holding one entry of each shape a carry decides on, and its revision.

    One entry is complete, one holds a unit without a record, one a record
    without a unit, one markup naming another block, one no ``node_kind``, and
    one block the plan holds nothing for.
    """

    texts = [f"Entry {index} stays as it is." for index in range(6)]
    created = case["services"]["generation"].create_plan(
        case["session_id"],
        source_revision_id=None,
        settings={},
        segments=[{"text": text, "speaker": "A"} for text in texts],
    )
    revision_id = created["active_revision_id"]
    with case["services"]["database"].immediate_session() as session:
        ids = list(
            session.scalars(
                select(m.GenerationSegment.id)
                .where(m.GenerationSegment.plan_revision_id == revision_id)
                .order_by(m.GenerationSegment.ordinal)
            )
        )
        target = second_revision(session, {"session_id": case["session_id"], "segment_ids": ids})
        plan = stored_plan(session, {**case, "revision_id": revision_id}, status="adopted")
        unit = lambda block_id, ordinal, **extra: {  # noqa: E731
            "id": block_id,
            "ordinal": ordinal,
            "spoken_text": texts[ordinal],
            "speaker": "A",
            "language": "",
            "node_kind": "paragraph",
            "section_id": "",
            "speech_xml": f'<segment id="{block_id}">{texts[ordinal]}</segment>',
            **extra,
        }
        performance_entries.write_plan(
            session,
            plan,
            [
                unit(ids[0], 0),
                unit(ids[1], 1),
                unit(
                    ids[3],
                    3,
                    speech_xml=f'<segment id="{ids[0]}">another block</segment>',
                ),
                {
                    key: value
                    for key, value in unit(ids[4], 4).items()
                    if key != "node_kind"
                },
            ],
            {
                ids[0]: {"locked": False, "_speech_xml": unit(ids[0], 0)["speech_xml"]},
                ids[2]: {"locked": False},
            },
        )
        return plan.id, revision_id, ids, target


def test_kept_states_answers_as_states_does(case):
    plan_id, revision_id, ids, target = entry_shapes(case)
    with case["services"]["database"].immediate_session() as session:
        plan = session.get_one(m.PerformancePlan, plan_id)
        kept = set(ids)
        whole = performance_entries.states(session, plan, kept)
        mine = performance_entries.kept_states(session, plan, revision_id, target)
    # One entry of each shape: a complete one, a unit without a record, a
    # record without a unit, foreign markup, a unit without a structure field.
    assert len(mine) == len(whole) == 5
    for block_id, state in whole.items():
        kept_state = mine[block_id]
        assert (
            kept_state.has_unit,
            kept_state.has_record,
            kept_state.source_hash,
            kept_state.canonical,
            kept_state.has_structure,
        ) == (
            state.has_unit,
            state.has_record,
            state.source_hash,
            state.canonical,
            state.has_structure,
        )
    assert mine[ids[0]].has_unit and mine[ids[0]].has_record
    assert mine[ids[0]].canonical and mine[ids[0]].has_structure
    assert mine[ids[1]].has_unit and not mine[ids[1]].has_record
    assert not mine[ids[2]].has_unit and mine[ids[2]].has_record
    assert not mine[ids[3]].canonical
    assert not mine[ids[4]].has_structure


def listings_of(session, plan_id: str) -> dict[str, str]:
    """A plan's list rows: block ID to entry ID."""

    return {
        block_id: entry_id
        for block_id, entry_id in session.execute(
            select(
                m.performance_plan_entries_table.c.block_id,
                m.performance_plan_entries_table.c.entry_id,
            ).where(m.performance_plan_entries_table.c.plan_id == plan_id)
        )
    }


def source_with_units(case, session):
    """An adopted source plan whose entries all hold a unit, and a target revision."""

    ids = case["segment_ids"]
    source = stored_plan(session, case, status="adopted")
    performance_entries.write_plan(
        session,
        source,
        [
            {
                "id": block_id,
                "ordinal": ordinal,
                "spoken_text": TEXTS[ordinal],
                "speech_xml": f'<segment id="{block_id}">{TEXTS[ordinal]}</segment>',
            }
            for ordinal, block_id in enumerate(ids)
        ],
        {ids[1]: {"locked": False}},
    )
    return source, ids, second_revision(session, case)


def test_share_kept_lists_what_share_lists(case):
    with case["services"]["database"].immediate_session() as session:
        source, ids, target = source_with_units(case, session)
        shared = stored_plan(session, case)
        direct = stored_plan(session, case)
        listed = performance_entries.share_kept(
            session, shared, source, case["revision_id"], target, []
        )
        expected = performance_entries.share(session, direct, source, ids)
        assert listed == expected == set(ids)
        assert listings_of(session, shared.id) == listings_of(session, direct.id)
        assert set(listings_of(session, shared.id)) == set(ids)


def test_share_kept_honours_what_the_edit_rewrote(case):
    with case["services"]["database"].immediate_session() as session:
        source, ids, target = source_with_units(case, session)
        plan = stored_plan(session, case)
        listed = performance_entries.share_kept(
            session, plan, source, case["revision_id"], target, [ids[0], ids[1]]
        )
        assert listed == {ids[2]}
        assert set(listings_of(session, plan.id)) == {ids[2]}


def test_share_kept_lists_only_entries_that_hold_a_unit(case):
    with case["services"]["database"].immediate_session() as session:
        source, ids, target = source_with_units(case, session)
        # A record without a unit is not carried, so it is not listed.
        performance_entries.drop(session, source, [ids[2]])
        performance_entries.set_annotations(
            session, source, {ids[2]: {"locked": True}}, manual=True
        )
        plan = stored_plan(session, case)
        listed = performance_entries.share_kept(
            session, plan, source, case["revision_id"], target, []
        )
        direct = stored_plan(session, case)
        everything = performance_entries.share(session, direct, source, ids)
    assert everything == set(ids)
    assert listed == {ids[0], ids[1]}


def test_share_kept_takes_a_long_exclusion_list_as_blocks(case, monkeypatch):
    """A long exclusion list lists what the short one does, and nothing more."""

    calls: list[list[str]] = []
    real_share = performance_entries.share

    def counting(session, plan, source, block_ids):
        calls.append(sorted(block_ids))
        return real_share(session, plan, source, block_ids)

    monkeypatch.setattr(performance_entries, "share", counting)
    with case["services"]["database"].immediate_session() as session:
        source, ids, target = source_with_units(case, session)
        # A record without a unit is not carried, so no branch lists it.
        performance_entries.drop(session, source, [ids[2]])
        performance_entries.set_annotations(
            session, source, {ids[2]: {"locked": True}}, manual=True
        )
        # More exclusions than one statement should name, one of them a kept
        # block with a unit.
        long_excluded = [ids[1], *(f"gone-{index}" for index in range(500))]
        long_way = stored_plan(session, case)
        listed_long = performance_entries.share_kept(
            session, long_way, source, case["revision_id"], target, long_excluded
        )
        short_way = stored_plan(session, case)
        listed_short = performance_entries.share_kept(
            session, short_way, source, case["revision_id"], target, [ids[1]]
        )
        assert listings_of(session, long_way.id) == listings_of(
            session, short_way.id
        )
    # The long way round asks the source's own entries for the blocks it keeps,
    # which leaves out the block without a unit as well as the excluded one.
    assert calls == [[ids[0]]]
    assert listed_long == listed_short == {ids[0]}
