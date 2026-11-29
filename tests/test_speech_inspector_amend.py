"""A speaker edit in the inspector amends the adopted plan instead of copying it.

The three calls an apply used to make (a manual copy of the adopted plan, the
edit, the adoption) rebuild every unit and record of the plan for the block
they change. An amendment lists the source plan's entries for the blocks it
does not change and writes only the entries that differ. These tests go through
the inspector's services, read plans back through ``performance_entries``, and
check that the amendment is what today's calls would have produced.
"""

from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import patch

from sqlalchemy import select, text

from pandrator.web import models as m
from pandrator.web import (
    performance_entries,
    performance_plans,
    plan_blocks,
    speech_plan_context,
    speech_selection,
    speech_selection_batch,
)
from pandrator.web.generation_controls import save_generation_controls
from pandrator.web.speech_selection_sounds import (
    apply_speech_selection,
    preview_speech_selection,
)
from tests.test_performance_plans import adopt, create, edit, get
from tests.test_performance_plans import case as case  # noqa: PLC0414

FIRST = "The request was rejected."
MIDDLE = "Yet this defeat would be temporary."
LAST = "Membership doubled soon afterwards."
TEXTS = (FIRST, MIDDLE, LAST)
ALICE = {"id": "alice", "display_name": "Alice", "voice_category": "female"}
CHARACTERS = [ALICE]


def adopted_xml(case):
    """An adopted XML plan holding a record for every block, as a cast book has."""

    with case["services"]["database"].session() as session:
        save_generation_controls(
            session,
            case["session_id"],
            expected_revision=0,
            characters=[dict(ALICE)],
        )
    plan = create(case, annotation_format="xml")
    with case["services"]["database"].session() as session:
        units = performance_entries.unit_map(session, session.get(m.PerformancePlan, plan["id"]))
    items = [
        {"segment_id": block, "speech_xml": units[block]["speech_xml"]}
        for block in case["segment_ids"]
    ]
    edited = case["post"](
        "/" + plan["id"],
        {"expected_version": plan["version"], "items": items},
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    return adopt(case, get(case, plan))


def body(case, index, **values):
    """The inspector's request for the first three characters of one block."""

    segment_id = case["segment_ids"][index]
    with case["services"]["database"].session() as session:
        revision = plan_blocks.block_by_id(session, segment_id).revision
    return {
        "revision_id": case["revision_id"],
        "segment_id": segment_id,
        "expected_segment_revision": revision,
        "start": 0,
        "end": 3,
        "speaker": "narrator",
        **values,
    }


def preview(case, payload):
    with case["services"]["database"].session() as session:
        return preview_speech_selection(
            case["services"], session, case["session_id"], payload
        )


def apply_one(case, index, **values):
    """One inspector apply: a preview, then the apply its guard allows."""

    payload = body(case, index, **values)
    seen = preview(case, payload)
    with case["services"]["database"].immediate_session() as session:
        return apply_speech_selection(
            case["services"],
            session,
            case["session_id"],
            {**payload, "expected_preview_revision": seen["preview_revision"]},
        )


def apply_batch(case, indexes):
    """One inspector batch apply over these blocks."""

    changes = [
        body(case, index, delivery={"pace": "slower"}) for index in indexes
    ]
    with case["services"]["database"].session() as session:
        seen = speech_selection_batch.preview_speech_selection_batch(
            case["services"], session, case["session_id"], {"changes": changes}
        )
    with case["services"]["database"].immediate_session() as session:
        return speech_selection_batch.apply_speech_selection_batch(
            case["services"],
            session,
            case["session_id"],
            {
                "changes": changes,
                "expected_preview_revision": seen["preview_revision"],
            },
        )


def entry_count(case) -> int:
    with case["services"]["database"].session() as session:
        return int(
            session.execute(text("SELECT COUNT(*) FROM performance_entries")).scalar_one()
        )


def listings(case, plan_id) -> dict[str, str]:
    """The plan's list rows: block ID to entry ID."""

    with case["services"]["database"].session() as session:
        return dict(
            session.execute(
                text(
                    "SELECT block_id, entry_id FROM performance_plan_entries "
                    "WHERE plan_id = :plan"
                ),
                {"plan": plan_id},
            ).all()
        )


def content(case, plan_id):
    """A plan's units and records, as the module returns them."""

    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, plan_id)
        return (
            performance_entries.unit_map(session, plan),
            performance_entries.annotations(session, plan),
        )


def plans_by_status(case) -> dict[str, int]:
    with case["services"]["database"].session() as session:
        rows = session.execute(
            select(m.PerformancePlan.status, text("COUNT(*)"))
            .where(m.PerformancePlan.plan_revision_id == case["revision_id"])
            .group_by(m.PerformancePlan.status)
        ).all()
    return {status: int(count) for status, count in rows}


def batches(case, plan_id):
    with case["services"]["database"].session() as session:
        return [
            (batch.ordinal, list(batch.segment_ids_json or []))
            for batch in session.scalars(
                select(m.PerformanceBatch)
                .where(m.PerformanceBatch.performance_plan_id == plan_id)
                .order_by(m.PerformanceBatch.ordinal)
            )
        ]


def test_one_apply_lists_the_blocks_it_does_not_change(case):
    adopted = adopted_xml(case)
    first, second, third = case["segment_ids"]
    source_rows = listings(case, adopted["id"])
    before_units, before_records = content(case, adopted["id"])
    rows_before = entry_count(case)

    result = apply_one(case, 0)

    new_id = result["performance_plan"]["id"]
    assert new_id != adopted["id"]
    # The response is the one the three calls gave, from the same keys.
    assert set(result) == {
        "id", "status", "version", "plan_revision_id", "accepted_unchanged",
        "adopted", "selection", "speech_xml", "source_performance_plan_id",
        "current_plan_revision", "current_plan_revision_id", "performance_plan",
        "current_flags", "sound_plan_revision", "sound_changes",
    }
    assert result["adopted"]["status"] == "adopted"
    assert result["adopted"]["version"] == 3
    assert result["performance_plan"]["version"] == 3
    assert result["adopted"]["accepted_unchanged"] == 0
    assert result["source_performance_plan_id"] == adopted["id"]
    assert result["selection"]["text"] == FIRST[:3]
    # One list row per block, and the untouched blocks list the old plan's
    # own entry rows.
    new_rows = listings(case, new_id)
    assert set(new_rows) == {first, second, third}
    assert {block: new_rows[block] for block in (second, third)} == {
        block: source_rows[block] for block in (second, third)
    }
    assert new_rows[first] != source_rows[first]
    # The touched block's entry is the only new row; the others are shared.
    assert entry_count(case) == rows_before + 1
    # The old plan reads back identical, and is superseded as before.
    assert content(case, adopted["id"]) == (before_units, before_records)
    with case["services"]["database"].session() as session:
        assert session.get(m.PerformancePlan, adopted["id"]).status == "superseded"
    assert plans_by_status(case) == {"adopted": 1, "superseded": 1}
    assert batches(case, new_id) == []
    units, records = content(case, new_id)
    assert set(units) == set(records) == {first, second, third}
    assert records[second] == before_records[second]
    assert "<narrator>" in records[first]["_speech_xml"]


def test_a_second_apply_rewrites_the_block_the_first_one_left_behind(case):
    adopted_xml(case)
    first, second, third = case["segment_ids"]
    first_apply = apply_one(case, 0)
    between_id = first_apply["performance_plan"]["id"]
    between_rows = listings(case, between_id)
    between_units, between_records = content(case, between_id)
    # The first apply left the touched block's unit holding its earlier markup.
    assert between_units[first]["speech_xml"] != between_records[first]["_speech_xml"]
    rows_before = entry_count(case)

    second_apply = apply_one(case, 1)

    new_id = second_apply["performance_plan"]["id"]
    new_rows = listings(case, new_id)
    units, records = content(case, new_id)
    # The block the first apply edited is rewritten with its record's markup.
    assert new_rows[first] != between_rows[first]
    assert units[first]["speech_xml"] == between_records[first]["_speech_xml"]
    assert records[first] == between_records[first]
    # Its own touched block is new, and the block neither apply touched lists
    # the entry the first apply listed.
    assert new_rows[second] != between_rows[second]
    assert new_rows[third] == between_rows[third]
    assert units[third] == between_units[third]
    assert entry_count(case) == rows_before + 2
    assert content(case, between_id) == (between_units, between_records)


def test_a_pssml_source_runs_the_three_calls(case):
    plan = edit(case, create(case))
    adopted = adopt(case, plan)
    source_rows = listings(case, adopted["id"])
    rows_before = entry_count(case)

    result = apply_one(case, 0)

    assert result["adopted"]["status"] == "adopted"
    assert result["adopted"]["version"] == 3
    new_rows = listings(case, result["performance_plan"]["id"])
    # The copy owns every entry, as the three calls write it.
    assert not set(new_rows.values()) & set(source_rows.values())
    assert set(new_rows) == set(case["segment_ids"])
    assert entry_count(case) == rows_before + len(case["segment_ids"])


def test_an_adopted_plan_missing_a_record_runs_the_three_calls(case):
    adopted = adopted_xml(case)
    first, second, third = case["segment_ids"]
    with case["services"]["database"].immediate_session() as session:
        plan = session.get(m.PerformancePlan, adopted["id"])
        performance_entries.drop(session, plan, [third])
    source_rows = listings(case, adopted["id"])
    rows_before = entry_count(case)

    result = apply_one(case, 0)

    new_id = result["performance_plan"]["id"]
    # Today's path accepts the block without a record unchanged and groups it
    # in a batch, which the amendment never writes.
    assert result["adopted"]["accepted_unchanged"] == 1
    assert batches(case, new_id)
    new_rows = listings(case, new_id)
    assert not set(new_rows.values()) & set(source_rows.values())
    assert set(new_rows) == {first, second, third}
    assert entry_count(case) == rows_before + 3
    units, records = content(case, new_id)
    assert set(records) == {first, second, third}


def test_no_adopted_plan_runs_the_three_calls(case):
    rows_before = entry_count(case)

    result = apply_one(case, 0)

    assert result["adopted"]["status"] == "adopted"
    assert result["adopted"]["version"] == 3
    assert result["adopted"]["accepted_unchanged"] == 2
    assert entry_count(case) == rows_before + len(case["segment_ids"])
    assert plans_by_status(case) == {"adopted": 1}


def test_a_batch_apply_amends_with_the_blocks_it_names(case, monkeypatch):
    adopted = adopted_xml(case)
    source_rows = listings(case, adopted["id"])
    rows_before = entry_count(case)
    before_units, before_records = content(case, adopted["id"])
    copied: list[str] = []
    real_create = performance_plans.create_plan

    def counting_create(*args, **kwargs):
        copied.append(str(args[1]))
        return real_create(*args, **kwargs)

    monkeypatch.setattr(performance_plans, "create_plan", counting_create)

    result = apply_batch(case, [0, 1, 2])

    # The batch amended: the copy of the adopted plan never ran.
    assert copied == []
    new_id = result["performance_plan"]["id"]
    assert result["adopted"]["status"] == "adopted"
    assert result["adopted"]["version"] == 3
    assert result["affected_segment_ids"] == case["segment_ids"]
    new_rows = listings(case, new_id)
    assert set(new_rows) == set(case["segment_ids"])
    assert not set(new_rows.values()) & set(source_rows.values())
    assert entry_count(case) == rows_before + 3
    assert batches(case, new_id) == []
    assert content(case, adopted["id"]) == (before_units, before_records)


def test_a_character_added_between_applies_is_in_the_amendments_dictionary(case):
    adopted = adopted_xml(case)
    first, second, third = case["segment_ids"]
    apply_one(case, 0)
    with case["services"]["database"].session() as session:
        save_generation_controls(
            session,
            case["session_id"],
            expected_revision=1,
            characters=[dict(ALICE), {"id": "bob", "display_name": "Bob"}],
        )
    rows_before = entry_count(case)
    source_rows = listings(case, adopted["id"])

    result = apply_one(case, 1, speaker="character", character_id="bob")

    new_id = result["performance_plan"]["id"]
    with case["services"]["database"].session() as session:
        settings = session.get(m.PerformancePlan, new_id).settings_json
    # The amendment reads the touched markup against the merged dictionary,
    # and its row carries that dictionary and the controls revision.
    assert {item["id"] for item in settings["character_dictionary"]} == {
        "alice",
        "bob",
    }
    assert settings["character_dictionary_revision"] == 2
    # It amended: the block it did not touch lists the adopted plan's entry.
    assert listings(case, new_id)[third] == listings(case, result["source_performance_plan_id"])[third]
    assert entry_count(case) == rows_before + 2
    units, records = content(case, new_id)
    assert "bob" in records[second]["_speech_xml"]
    assert set(source_rows) == {first, second, third}


def test_an_apply_resolves_and_reads_only_what_it_changes(case, monkeypatch):
    # The suite recomputes the hashes a signature read uses to prove them; this
    # test counts the reads, so it reads them once.
    monkeypatch.delenv(speech_plan_context.VERIFY_ENV, raising=False)
    adopted_xml(case)
    payload = body(case, 0)
    seen = preview(case, payload)
    request = {**payload, "expected_preview_revision": seen["preview_revision"]}
    calls: list[tuple[str, list[str] | None]] = []
    parts_reads: list[str] = []
    signature_reads: list[str] = []
    compiled: list[str] = []
    real = {
        name: getattr(performance_entries, name)
        for name in ("units", "unit_map", "annotations")
    }

    def recording(name):
        def wrapper(session, plan, block_ids=None):
            calls.append((name, None if block_ids is None else list(block_ids)))
            return real[name](session, plan, block_ids)

        return wrapper

    def counting(real_reader, reads):
        def wrapper(session, revision_id):
            reads.append(revision_id)
            return real_reader(session, revision_id)

        return wrapper

    real_preview = performance_plans.preview_segment

    def counting_preview(*args, **kwargs):
        compiled.append(str(args[2]))
        return real_preview(*args, **kwargs)

    real_parts = speech_plan_context.plan_signature_parts
    real_signature = speech_plan_context.plan_signature
    with ExitStack() as stack:
        for name in real:
            stack.enter_context(patch.object(performance_entries, name, recording(name)))
        for module in (speech_plan_context, performance_plans, speech_selection):
            stack.enter_context(
                patch.object(
                    module, "plan_signature_parts", counting(real_parts, parts_reads)
                )
            )
            stack.enter_context(
                patch.object(
                    module, "plan_signature", counting(real_signature, signature_reads)
                )
            )
        stack.enter_context(
            patch.object(performance_plans, "preview_segment", counting_preview)
        )
        with case["services"]["database"].immediate_session() as session:
            apply_speech_selection(
                case["services"], session, case["session_id"], request
            )

    # One resolution: the revision's signature is read once, as its parts.
    assert len(parts_reads) + len(signature_reads) == 1
    assert parts_reads == [case["revision_id"]]
    assert calls and all(block_ids is not None for _name, block_ids in calls), calls
    # The apply compiles nothing: the preview that handed out the guard did.
    assert compiled == []
