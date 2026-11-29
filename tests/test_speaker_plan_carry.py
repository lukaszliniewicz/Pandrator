"""A speaker plan that follows an edit reads and writes only what it changes.

The carry of a speaker plan onto a new revision lists the entries of the blocks
the revision keeps and writes entries only for the blocks the edit created, so
the plan it was carried from keeps its own rows. These tests go through the
services the application uses, and read plans back through
``performance_entries``.
"""

from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import patch

import pytest
from sqlalchemy import select, text

from pandrator.web import models as m
from pandrator.web import (
    performance_entries,
    performance_plans,
    plan_blocks,
    speech_plan_context,
)
from pandrator.web.block_successors import own_blocks
from pandrator.web.performance_validity import plan_validity
from pandrator.web.speech_plan_context import plan_signature_parts
from tests.test_performance_plans import adopt, create, get
from tests.test_performance_plans import case as case  # noqa: F401

FIRST = "The request was rejected."
MIDDLE = "Yet this defeat would be temporary."
LAST = "Membership doubled soon afterwards."


def adopted_xml(case):
    """An adopted XML plan: a locked delivery, an event, an unlocked delivery."""

    plan = create(case, annotation_format="xml")
    first, middle, last = case["segment_ids"]
    items = [
        {
            "segment_id": first,
            "speech_xml": f'<segment id="{first}"><em>cross</em>{FIRST}</segment>',
            "locked": True,
        },
        {
            "segment_id": middle,
            "speech_xml": (
                f'<segment id="{middle}">Yet this defeat<event kind="laugh"/>'
                " would be temporary.</segment>"
            ),
            "locked": True,
        },
        {
            "segment_id": last,
            "speech_xml": f'<segment id="{last}"><em>calm</em>{LAST}</segment>',
        },
    ]
    edited = case["post"](
        "/" + plan["id"],
        {"expected_version": plan["version"], "items": items},
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    return adopt(case, get(case, plan))


def revise(case, revision_id, **operation):
    """One topology revision through the public service."""

    return case["services"]["generation"].revise_topology(
        case["session_id"], revision_id, operation
    )


def change_text(case, block_id, text):
    """A content edit of one block, as the editor writes it."""

    with case["services"]["database"].session() as session:
        plan_blocks.block_by_id(session, block_id).text = text


def plan_content(case, plan_id):
    """A plan's units and records, read through the module."""

    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, plan_id)
        return performance_entries.unit_map(
            session, plan
        ), performance_entries.annotations(session, plan)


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


@pytest.mark.parametrize("operation", ["split", "merge"])
def test_a_carried_plan_lists_the_entries_it_keeps(case, operation):
    adopted = adopted_xml(case)
    ids = case["segment_ids"]
    before = entry_count(case)
    if operation == "split":
        replaced = {ids[0]}
        created = 2
        result = revise(
            case,
            case["revision_id"],
            action="split",
            segment_id=ids[0],
            cursor=11,
            text_layer="display",
        )
    else:
        replaced = {ids[0], ids[1]}
        created = 1
        result = revise(
            case,
            case["revision_id"],
            action="merge",
            left_segment_id=ids[0],
            right_segment_id=ids[1],
        )
    kept = set(ids) - replaced
    # The carry's premise: a block both revisions list is carried as itself.
    assert {block: result["lineage"][block] for block in kept} == {
        block: [block] for block in kept
    }
    source_rows = listings(case, adopted["id"])
    carried_rows = listings(case, result["carried_performance_plan_id"])
    # The kept blocks list the source plan's own entry rows, and only the
    # blocks the edit created have new ones.
    assert {block: carried_rows[block] for block in kept} == {
        block: source_rows[block] for block in kept
    }
    assert len(carried_rows) == len(kept) + created
    assert entry_count(case) == before + created


def test_a_shared_entry_survives_the_carried_plans_own_edit(case):
    adopted = adopted_xml(case)
    ids = case["segment_ids"]
    result = revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=ids[2],
        cursor=18,
        text_layer="display",
    )
    carried_id = result["carried_performance_plan_id"]
    before = plan_content(case, adopted["id"])
    # The split itself leaves the source plan's rows as they were.
    assert plan_content(case, adopted["id"]) == before
    # A content edit on a block the carried revision shares with its source
    # gives it a successor, which every plan of the revision follows.
    with case["services"]["database"].immediate_session() as session:
        succeeded = own_blocks(session, result["plan_revision_id"], [ids[0]])
    (successor,) = succeeded.values()
    assert plan_content(case, adopted["id"]) == before
    units, records = plan_content(case, carried_id)
    assert successor in units and successor in records
    assert units[successor]["spoken_text"] == FIRST
    assert records[successor]["locked"] is True
    assert records[successor]["_speech_xml"].startswith(f'<segment id="{successor}"')


def test_a_plan_made_before_block_hashes_is_rewritten_once(case):
    adopted = adopted_xml(case)
    ids = case["segment_ids"]
    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, adopted["id"])
        performance_entries.set_units(
            session,
            plan,
            [
                {
                    key: value
                    for key, value in unit.items()
                    if key
                    not in {"source_hash", "speaker", "language", "node_kind", "section_id"}
                }
                for unit in performance_entries.unit_map(session, plan).values()
            ],
        )
    before = entry_count(case)
    result = revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=ids[2],
        cursor=18,
        text_layer="display",
    )
    # Two kept entries rewritten and two blocks created.
    assert entry_count(case) == before + 4
    with case["services"]["database"].session() as session:
        carried = session.get(m.PerformancePlan, result["carried_performance_plan_id"])
        units = performance_entries.unit_map(session, carried)
        block_hashes = plan_signature_parts(session, result["plan_revision_id"])[1]
    for block in (ids[0], ids[1]):
        assert units[block]["source_hash"] == block_hashes[block]
        assert {"speaker", "language", "node_kind", "section_id"} <= set(units[block])
        assert units[block]["speaker"] == "A"
    # The next split lists them: it writes entries for the created blocks only.
    before = entry_count(case)
    revise(
        case,
        result["plan_revision_id"],
        action="split",
        segment_id=ids[0],
        cursor=11,
        text_layer="display",
    )
    assert entry_count(case) == before + 2


@pytest.mark.parametrize("stale", [False, True])
def test_non_canonical_markup_is_rewritten_once(case, stale):
    adopted = adopted_xml(case)
    ids = case["segment_ids"]
    elsewhere = f'<segment id="elsewhere">{FIRST}</segment>'
    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, adopted["id"])
        unit = performance_entries.unit_map(session, plan)[ids[0]]
        performance_entries.set_units(
            session, plan, [{**unit, "speech_xml": elsewhere}]
        )
        record = performance_entries.annotations(session, plan)[ids[0]]
        performance_entries.set_annotations(
            session, plan, {ids[0]: {**record, "_speech_xml": elsewhere}}, manual=True
        )
    if stale:
        change_text(case, ids[1], "Yet this defeat would be temporary, they said.")
    before = entry_count(case)
    result = revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=ids[2],
        cursor=18,
        text_layer="display",
    )
    # One kept entry rewritten and two blocks created.
    assert entry_count(case) == before + 3
    units, records = plan_content(case, result["carried_performance_plan_id"])
    assert units[ids[0]]["speech_xml"].startswith(f'<segment id="{ids[0]}"')
    assert records[ids[0]]["_speech_xml"].startswith(f'<segment id="{ids[0]}"')
    # Rewritten once: the next edit lists it as it is.
    before = entry_count(case)
    revise(
        case,
        result["plan_revision_id"],
        action="split",
        segment_id=ids[1],
        cursor=10,
        text_layer="display",
    )
    assert entry_count(case) == before + 2


def test_a_stale_source_is_listed_and_judged_as_it_was(case):
    adopted = adopted_xml(case)
    ids = case["segment_ids"]
    change_text(case, ids[0], "The request was rejected outright.")
    assert get(case, adopted)["stale"]
    before = entry_count(case)
    result = revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=ids[2],
        cursor=18,
        text_layer="display",
    )
    kept = {ids[0], ids[1]}
    source_rows = listings(case, adopted["id"])
    carried_rows = listings(case, result["carried_performance_plan_id"])
    # Every kept entry with a unit is listed as it was, the edited block's too.
    assert {block: carried_rows[block] for block in kept} == {
        block: source_rows[block] for block in kept
    }
    assert entry_count(case) == before + 2
    # And the carried plan judges the edited block as the source does.
    with case["services"]["database"].session() as session:
        source = plan_validity(
            session,
            session.get(m.PerformancePlan, adopted["id"]),
            case["revision_id"],
        )
        carried = plan_validity(
            session,
            session.get(m.PerformancePlan, result["carried_performance_plan_id"]),
            result["plan_revision_id"],
            block_ids=sorted(kept),
        )
    assert carried.entries == {
        block: entry for block, entry in source.entries.items() if block in kept
    }
    assert carried.changed_ids == tuple(
        block for block in source.changed_ids if block in kept
    )
    assert carried.review == tuple(item for item in source.review if item[1] in kept)


def test_an_edit_reads_only_the_blocks_it_touches(case, monkeypatch):
    # The suite recomputes handed-down signatures to prove they still hold;
    # this test measures what an edit reads, so it reads them once.
    monkeypatch.delenv(speech_plan_context.VERIFY_ENV, raising=False)
    adopted_xml(case)
    ids = case["segment_ids"]
    calls: list[tuple[str, list[str] | None]] = []
    parts_reads: dict[str, int] = {}
    signature_reads: dict[str, int] = {}
    real = {
        name: getattr(performance_entries, name)
        for name in ("units", "unit_map", "annotations")
    }

    def recording(name):
        def wrapper(session, plan, block_ids=None):
            calls.append((name, None if block_ids is None else list(block_ids)))
            return real[name](session, plan, block_ids)

        return wrapper

    def counting(real_reader, counts):
        def wrapper(session, revision_id):
            counts[revision_id] = counts.get(revision_id, 0) + 1
            return real_reader(session, revision_id)

        return wrapper

    real_parts = speech_plan_context.plan_signature_parts
    real_signature = speech_plan_context.plan_signature
    with ExitStack() as stack:
        for name in real:
            stack.enter_context(patch.object(performance_entries, name, recording(name)))
        for module in (speech_plan_context, performance_plans):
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
        split = revise(
            case,
            case["revision_id"],
            action="split",
            segment_id=ids[0],
            cursor=11,
            text_layer="display",
        )
        assert all(block_ids is not None for _name, block_ids in calls), calls
        assert max(parts_reads.values()) == 1
        # The split reads the edited revision's signature parts once, and the
        # carry hands the one it read for the new revision to the review
        # answer: nothing reads a revision's signature again.
        assert not signature_reads, signature_reads
        calls.clear()
        parts_reads.clear()
        signature_reads.clear()
        revise(
            case,
            split["plan_revision_id"],
            action="merge",
            left_segment_id=split["segment_ids"][0],
            right_segment_id=split["segment_ids"][1],
        )
        assert calls and all(block_ids is not None for _name, block_ids in calls), calls
        assert max(parts_reads.values()) == 1
        assert not signature_reads, signature_reads


@pytest.mark.parametrize("subset", ["all", "ends", "review"])
def test_a_restricted_judgement_matches_the_whole_one(case, subset):
    adopted = adopted_xml(case)
    first, middle, last = case["segment_ids"]
    change_text(case, first, "The request was firmly rejected.")
    change_text(case, middle, "Temporary.")
    chosen = {
        "all": [first, middle, last],
        "ends": [first, last],
        "review": [middle, last],
    }[subset]
    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, adopted["id"])
        full = plan_validity(session, plan, case["revision_id"])
        part = plan_validity(
            session, plan, case["revision_id"], block_ids=chosen
        )
    assert full.changed_ids and full.review
    assert part.entries == {
        block: entry for block, entry in full.entries.items() if block in chosen
    }
    assert part.changed_ids == tuple(
        block for block in full.changed_ids if block in chosen
    )
    assert part.review == tuple(item for item in full.review if item[1] in chosen)


def adopted_xml_except(case, skipped):
    """The adopted XML plan of ``adopted_xml``, with items for every block but one."""

    plan = create(case, annotation_format="xml")
    texts = dict(zip(case["segment_ids"], (FIRST, MIDDLE, LAST), strict=True))
    items = [
        {
            "segment_id": block_id,
            "speech_xml": f'<segment id="{block_id}">{texts[block_id]}</segment>',
            "locked": True,
        }
        for block_id in case["segment_ids"]
        if block_id != skipped
    ]
    edited = case["post"](
        "/" + plan["id"],
        {"expected_version": plan["version"], "items": items},
        method="patch",
    )
    assert edited.status_code == 200, edited.get_json()
    return adopt(case, get(case, plan))


def carried_fits(case, result) -> bool:
    """Whether the plan a revision was carried with fits that revision."""

    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, result["carried_performance_plan_id"])
        assert plan is not None
        return plan.base_signature == speech_plan_context.plan_signature(
            session, result["plan_revision_id"]
        )


def test_a_kept_spoken_block_without_a_record_holds_the_plan_back(case):
    adopted = adopted_xml(case)
    first, _middle, last = case["segment_ids"]
    with case["services"]["database"].session() as session:
        plan = session.get(m.PerformancePlan, adopted["id"])
        unit = performance_entries.unit_map(session, plan)[first]
        # The block keeps its unit and loses its record.
        performance_entries.drop(session, plan, [first])
        performance_entries.set_units(session, plan, [unit])
    result = revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=last,
        cursor=18,
        text_layer="display",
    )
    # A spoken block the plan lists without a record is a block a person has to
    # look at, so the carried plan is not stamped with the new revision.
    assert result["carried_performance_plan_id"] is not None
    assert not carried_fits(case, result)


def test_a_kept_blank_block_without_an_entry_does_not(case):
    blank = case["segment_ids"][2]
    change_text(case, blank, "")
    adopted = adopted_xml_except(case, blank)
    assert blocks_without_an_entry(case, adopted["id"]) == {blank}
    result = revise(
        case,
        case["revision_id"],
        action="split",
        segment_id=case["segment_ids"][0],
        cursor=11,
        text_layer="display",
    )
    # A block with nothing to say needs no entry, so the plan is complete.
    assert result["carried_performance_plan_id"] is not None
    assert carried_fits(case, result)


def blocks_without_an_entry(case, plan_id) -> set[str]:
    """The blocks of the plan's revision the plan holds nothing at all for."""

    with case["services"]["database"].session() as session:
        plan = session.get_one(m.PerformancePlan, plan_id)
        held = set(performance_entries.unit_map(session, plan)) | set(
            performance_entries.annotations(session, plan)
        )
        listed = set(
            session.scalars(
                select(m.GenerationSegment.id).where(
                    m.GenerationSegment.plan_revision_id == plan.plan_revision_id
                )
            )
        )
    return listed - held


def test_a_handed_down_signature_is_checked_under_verify(case, monkeypatch):
    adopted = adopted_xml(case)
    monkeypatch.setenv(speech_plan_context.VERIFY_ENV, "1")
    with case["services"]["database"].session() as session:
        plan = session.get_one(m.PerformancePlan, adopted["id"])
        with pytest.raises(AssertionError, match="handed-down signature"):
            performance_plans.has_review_blocks(
                session, plan, live="v2:not-this-revision"
            )
        live = speech_plan_context.plan_signature(session, case["revision_id"])
        # The right signature is trusted, and a fitting plan still needs no
        # review.
        assert performance_plans.has_review_blocks(session, plan, live=live) is False
