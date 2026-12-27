"""A revision shares the blocks it keeps.

A derived revision lists the blocks it carries over and creates rows only for
the blocks it makes: the parts of a split, the result of a merge. Everything
here goes through the public services.
"""

from __future__ import annotations

import json
import random
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import patch

import pytest
from sqlalchemy import func, insert, select, text

from pandrator.web import models as m
from pandrator.web import performance_entries, performance_plans, plan_blocks
from pandrator.web.audiobook_resegmentation import copy_unchanged_annotations
from pandrator.web.database import Database
from pandrator.web.generation_review import revise_topology_batch_in_session
from pandrator.web.generation_topology import GenerationTopologyService, TopologyBatch
from pandrator.web.jobs import JobQueue
from pandrator.web.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    PerformancePlan,
    SoundVariant,
    generation_block_parents_table,
    generation_blocks_table,
    generation_revision_blocks_table,
)
from pandrator.web.projects.identity import initial_personal_workspace, session_project
from pandrator.web.sessions import SessionService
from pandrator.web.sound_mix_inputs import _take_data_in_session
from pandrator.web.sound_project_models import ProjectSoundCue, ProjectSoundPlan
from pandrator.web.sound_resolution_freshness import active_rows
from pandrator.web.speech_plan_context import plan_signature_parts
from pandrator.web.workspace import GenerationService
from pandrator.web.workspace_settings import WorkspaceSettingsService
from pandrator_mcp.tools.generation import _topology_receipt
from tests.web_test_support import prepare_web_test_data_root

TEXTS = tuple(f"Block {number} sentence." for number in range(1, 7))


def generation(database: Database) -> GenerationService:
    return GenerationService(
        database, JobQueue(database), WorkspaceSettingsService(database)
    )


def make_plan(tmp_path: Path) -> SimpleNamespace:
    """A plan of six blocks, through the service that creates one."""

    paths = prepare_web_test_data_root(tmp_path)
    database = Database(paths.database)
    record = SessionService(database).create("Shared blocks", source_language="en")
    service = generation(database)
    created = service.create_plan(
        record.id,
        source_revision_id=None,
        segments=[{"text": text} for text in TEXTS],
    )
    revision_id = created["active_revision_id"]
    return SimpleNamespace(
        database=database,
        paths=paths,
        session_id=record.id,
        service=service,
        plan_id=created["id"],
        revision_id=revision_id,
        block_ids=block_ids(database, revision_id),
    )


@pytest.fixture
def book(tmp_path: Path) -> Iterator[SimpleNamespace]:
    built = make_plan(tmp_path / "book")
    try:
        yield built
    finally:
        built.database.dispose()


def block_ids(database: Database, revision_id: str) -> list[str]:
    with database.snapshot_session() as session:
        return list(
            session.scalars(
                select(GenerationSegment.id)
                .where(GenerationSegment.plan_revision_id == revision_id)
                .order_by(GenerationSegment.ordinal)
            )
        )


def revision_rows(
    database: Database, revision_id: str
) -> list[tuple[str, int, bool]]:
    with database.snapshot_session() as session:
        return [
            (row.id, row.ordinal, row.removed)
            for row in session.scalars(
                select(GenerationSegment)
                .where(GenerationSegment.plan_revision_id == revision_id)
                .order_by(GenerationSegment.ordinal)
            )
        ]


def row_counts(database: Database) -> tuple[int, int]:
    """Block rows and revision list rows in the whole database."""

    with database.snapshot_session() as session:
        return (
            session.scalar(select(func.count()).select_from(generation_blocks_table)),
            session.scalar(
                select(func.count()).select_from(generation_revision_blocks_table)
            ),
        )


def lineage_of(database: Database, revision_id: str) -> dict[str, list[str]]:
    with database.snapshot_session() as session:
        revision = session.get(GenerationPlanRevision, revision_id)
        assert revision is not None
        return dict((revision.operation_json or {}).get("lineage") or {})


def parent_rows(database: Database) -> list[tuple[str, str]]:
    with database.snapshot_session() as session:
        return [
            (row.block_id, row.parent_id)
            for row in session.execute(
                select(
                    generation_block_parents_table.c.block_id,
                    generation_block_parents_table.c.parent_id,
                ).order_by(
                    generation_block_parents_table.c.block_id,
                    generation_block_parents_table.c.parent_id,
                )
            )
        ]


def split(book: SimpleNamespace, block_id: str, cursor: int = 2) -> dict[str, Any]:
    with book.database.immediate_session() as session:
        result = book.service.revise_topology_in_session(
            session,
            book.session_id,
            book.revision_id,
            {
                "action": "split",
                "segment_id": block_id,
                "cursor": cursor,
                "text_layer": "display",
            },
        )
    book.revision_id = result["plan_revision_id"]
    return result


def add_take(book: SimpleNamespace, block_id: str) -> str:
    with book.database.immediate_session() as session:
        project = session_project(session, book.session_id)
        artifact = Artifact(
            workspace_id=project.workspace_id,
            project_id=project.id,
            session_id=book.session_id,
            kind="audio",
            role="generation.take",
            relative_path=f"takes/{block_id}.wav",
            content_hash=f"hash-{block_id}",
        )
        session.add(artifact)
        session.flush()
        take = AudioTake(
            generation_segment_id=block_id,
            artifact_id=artifact.id,
            kind="tts",
            status="completed",
            is_active=True,
            settings_hash="take-identity",
            duration_ms=1200,
        )
        session.add(take)
        session.flush()
        return take.id


def take_ids_of(database: Database) -> list[str]:
    with database.snapshot_session() as session:
        return list(session.scalars(select(AudioTake.id).order_by(AudioTake.id)))


def test_a_split_lists_the_five_untouched_blocks_under_their_own_ids(book) -> None:
    first = book.revision_id
    (split_id, *untouched) = book.block_ids
    first_take = add_take(book, untouched[0])
    second_take = add_take(book, untouched[2])
    blocks_before, listings_before = row_counts(book.database)
    takes_before = take_ids_of(book.database)

    result = split(book, split_id)
    second = result["plan_revision_id"]
    (left, right) = result["affected_segment_ids"]

    # Two new block rows for the halves; the five untouched blocks are listed
    # by the new revision, not copied.
    assert row_counts(book.database) == (blocks_before + 2, listings_before + 7)
    assert len(result["segment_ids"]) == 7
    assert block_ids(book.database, second) == [left, right, *untouched]

    # The untouched blocks keep their takes: no row was added for them, and
    # the same take is the take of the block in both revisions.
    assert take_ids_of(book.database) == takes_before
    with book.database.snapshot_session() as session:
        for take_id, block_id in (
            (first_take, untouched[0]),
            (second_take, untouched[2]),
        ):
            take = session.get(AudioTake, take_id)
            assert take is not None
            assert take.generation_segment_id == block_id
            for revision_id in (first, second):
                assert (
                    plan_blocks.block_in_revision(session, revision_id, block_id)
                    is not None
                )

    lineage = lineage_of(book.database, second)
    assert set(lineage) == set(book.block_ids)
    assert lineage[split_id] == [left, right]
    for block_id in untouched:
        assert lineage[block_id] == [block_id]

    # Only the parts of the split name a parent.
    assert parent_rows(book.database) == sorted([(left, split_id), (right, split_id)])


def test_a_merge_lists_the_blocks_it_keeps(book) -> None:
    first = book.revision_id
    (left, right, *untouched) = book.block_ids
    add_take(book, untouched[0])
    blocks_before, listings_before = row_counts(book.database)
    takes_before = take_ids_of(book.database)

    with book.database.immediate_session() as session:
        result = book.service.revise_topology_in_session(
            session,
            book.session_id,
            first,
            {"action": "merge", "left_segment_id": left, "right_segment_id": right},
        )
    second = result["plan_revision_id"]
    (merged,) = result["affected_segment_ids"]

    assert row_counts(book.database) == (blocks_before + 1, listings_before + 5)
    assert block_ids(book.database, second) == [merged, *untouched]
    assert take_ids_of(book.database) == takes_before
    lineage = lineage_of(book.database, second)
    assert lineage[left] == [merged]
    assert lineage[right] == [merged]
    for block_id in untouched:
        assert lineage[block_id] == [block_id]
    assert parent_rows(book.database) == sorted([(merged, left), (merged, right)])


def test_a_batch_with_one_edit_lists_the_blocks_it_keeps(book) -> None:
    first = book.revision_id
    (split_id, *untouched) = book.block_ids
    add_take(book, untouched[1])
    blocks_before, listings_before = row_counts(book.database)
    takes_before = take_ids_of(book.database)

    with book.database.immediate_session() as session:
        result = revise_topology_batch_in_session(
            book.service,
            session,
            book.session_id,
            first,
            [{"action": "split", "segment_id": split_id, "cursor": 2}],
        )
    second = result["plan_revision_id"]
    (left, right) = result["affected_segment_ids"]

    assert row_counts(book.database) == (blocks_before + 2, listings_before + 7)
    assert block_ids(book.database, second) == [left, right, *untouched]
    assert take_ids_of(book.database) == takes_before
    lineage = lineage_of(book.database, second)
    for block_id in untouched:
        assert lineage[block_id] == [block_id]
    assert parent_rows(book.database) == sorted([(left, split_id), (right, split_id)])


def open_batch(book: SimpleNamespace, session: Any) -> TopologyBatch:
    plan = session.get(GenerationPlan, book.plan_id)
    current = session.get(GenerationPlanRevision, plan.active_revision_id)
    return book.service.topology_batch(session, book.session_id, plan, current)


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_batch_of_splits_and_merges_records_every_descendant(tmp_path, seed) -> None:
    chance = random.Random(seed)
    book = book_with(
        tmp_path, [{"text": f"Passage {number} has a few words."} for number in range(20)]
    )
    with book.database.immediate_session() as session:
        batch = open_batch(book, session)
        operations: list[dict[str, Any]] = []
        for _ in range(12):
            index = chance.randrange(len(batch.rows) - 1)
            row = batch.rows[index]
            if chance.random() < 0.5 and len(row.text) > 6:
                operation = {"action": "split", "segment_id": row.id, "cursor": 4}
                batch.split(row, operation)
            else:
                follower = batch.rows[index + 1]
                operation = {"action": "merge", "segment_ids": [row.id, follower.id]}
                batch.merge(row, follower)
            operations.append(operation)
        rows, origins = [row.id for row in batch.rows], batch.origins
        result = batch.commit(operations)
        saved = result["saved_ids"]
        # Every original block, with the saved blocks made from it, in order.
        expected = {
            original: [saved[row] for row in rows if original in origins[row]]
            for original in book.block_ids
        }
    assert list(result["lineage"].items()) == list(expected.items())
    assert lineage_of(book.database, result["plan_revision_id"]) == expected
    book.database.dispose()


class CountedOrigins(dict):
    """The batch's record of descent, counting how often it is read."""

    reads = 0

    def __getitem__(self, key: str) -> Any:
        self.reads += 1
        return super().__getitem__(key)


def test_one_split_in_a_long_book_reads_each_block_once(tmp_path) -> None:
    """Blocks times blocks held the write lock for 20 seconds in a real book."""

    size = 3000
    book = book_with(tmp_path, [{"text": f"Passage {number}."} for number in range(size)])
    with book.database.immediate_session() as session:
        batch = open_batch(book, session)
        batch.origins = CountedOrigins(batch.origins)
        operation = {"action": "split", "segment_id": book.block_ids[5], "cursor": 4}
        batch.split(batch.rows[5], operation)
        batch.commit([operation])
        assert batch.origins.reads <= 2 * size

    # What an assistant gets back for one more edit, without asking for it all.
    receipt = book.service.revise_topology(
        book.session_id,
        revision_of(book),
        {"action": "split", "segment_id": book.block_ids[9], "cursor": 4},
    )
    summary = _topology_receipt(receipt, "summary")
    assert len(json.dumps(summary)) < 5_000
    assert "operation_json.lineage" in summary["omitted"]
    assert len(summary["lineage"][book.block_ids[9]]) == 2
    assert _topology_receipt(receipt, "full") == receipt
    book.database.dispose()


def revision_of(book: SimpleNamespace) -> str:
    with book.database.snapshot_session() as session:
        return session.get(GenerationPlan, book.plan_id).active_revision_id


def test_a_kept_block_keeps_its_status_and_the_old_listing_is_not_written(book) -> None:
    first = book.revision_id
    (split_id, running_id, *_rest) = book.block_ids
    with book.database.immediate_session() as session:
        block = plan_blocks.block_in_revision(session, first, running_id)
        assert block is not None
        block.status = "running"

    before = revision_rows(book.database, first)
    split(book, split_id)
    second = book.revision_id

    with book.database.snapshot_session() as session:
        kept = plan_blocks.block_in_revision(session, second, running_id)
        assert kept is not None
        assert kept.status == "running"
        assert kept.revision == 1
        original = plan_blocks.block_in_revision(session, first, running_id)
        assert original is not None
        assert original.status == "running"
        assert original.ordinal == 1
    # The first revision's list rows are exactly what they were.
    assert revision_rows(book.database, first) == before


def test_a_restore_lists_the_first_revisions_blocks_again(book) -> None:
    first = book.revision_id
    first_ids = list(book.block_ids)
    takes_before = take_ids_of(book.database)
    split(book, first_ids[0])
    split_revision = book.revision_id

    with book.database.immediate_session() as session:
        result = book.service.revise_topology_in_session(
            session,
            book.session_id,
            split_revision,
            {"action": "restore", "target_revision_id": first},
        )
    restored_revision = result["plan_revision_id"]

    assert block_ids(book.database, restored_revision) == first_ids
    assert take_ids_of(book.database) == takes_before
    lineage = lineage_of(book.database, restored_revision)
    for block_id in first_ids:
        assert lineage[block_id] == [block_id]
    # The restore lists the first revision's blocks; it creates no block row,
    # so only the split's two halves name parents.
    assert parent_rows(book.database) == sorted(
        (child, first_ids[0])
        for child in lineage_of(book.database, split_revision)[first_ids[0]]
    )


def test_a_content_edit_after_the_split_forks_only_in_the_new_revision(book) -> None:
    first = book.revision_id
    (split_id, *untouched) = book.block_ids
    split(book, split_id)
    second = book.revision_id
    edited = untouched[0]

    with book.database.immediate_session() as session:
        block = plan_blocks.block_in_revision(session, second, edited)
        assert block is not None
        result = book.service.update_segment_in_session(
            session, edited, block.revision, {"text": "Rewritten block."}
        )

    assert result["id"] != edited
    assert result["previous_segment_id"] == edited
    with book.database.snapshot_session() as session:
        # The first revision still lists the original block with its text.
        original = plan_blocks.block_in_revision(session, first, edited)
        assert original is not None
        assert original.text == TEXTS[1]
        successor = plan_blocks.block_in_revision(session, second, result["id"])
        assert successor is not None
        assert successor.text == "Rewritten block."
        assert plan_blocks.block_in_revision(session, first, result["id"]) is None
    assert (result["id"], edited) in parent_rows(book.database)


def test_an_edit_on_a_used_revision_lists_the_same_blocks_but_one(book) -> None:
    (split_id, *untouched) = book.block_ids
    split(book, split_id)
    used = book.revision_id
    listed = block_ids(book.database, used)
    with book.database.immediate_session() as session:
        run = GenerationRun(
            session_id=book.session_id,
            plan_revision_id=used,
            sequence_number=1,
            status="completed",
        )
        session.add(run)
        session.flush()
        run_id = run.id

    with book.database.immediate_session() as session:
        block = plan_blocks.block_in_revision(session, used, listed[0])
        assert block is not None
        result = book.service.update_segment_in_session(
            session, listed[0], block.revision, {"text": "Rewritten block."}
        )

    assert result["previous_segment_id"] == listed[0]
    assert result["previous_plan_revision_id"] == used
    assert result["id"] != listed[0]
    with book.database.snapshot_session() as session:
        run_row = session.get(GenerationRun, run_id)
        assert run_row is not None
        assert run_row.plan_revision_id == used
        plan = session.get(GenerationPlan, book.plan_id)
        assert plan is not None
        active = plan.active_revision_id
        assert active != used
        assert block_ids(book.database, active) == [result["id"], *listed[1:]]
    # Only the edited block has a successor, so only one parent link exists
    # beside the split's.
    assert [pair for pair in parent_rows(book.database) if pair[1] == listed[0]] == [
        (result["id"], listed[0])
    ]


def annotated_plan(book: SimpleNamespace, ids: list[str]) -> str:
    """An adopted speaker plan whose units and annotations cover these blocks."""

    with book.database.immediate_session() as session:
        plan = PerformancePlan(
            session_id=book.session_id,
            plan_revision_id=book.revision_id,
            base_signature="signature",
            settings_json={"character_dictionary": []},
            status="adopted",
        )
        session.add(plan)
        session.flush()
        performance_entries.write_plan(
            session,
            plan,
            [
                {
                    "id": block_id,
                    "ordinal": ordinal,
                    "spoken_text": TEXTS[ordinal],
                    "source_hash": f"source-{ordinal}",
                }
                for ordinal, block_id in enumerate(ids)
            ],
            {
                block_id: {"locked": False, "source_hash": f"source-{ordinal}"}
                for ordinal, block_id in enumerate(ids)
            },
        )
        return plan.id


def sound_plan(book: SimpleNamespace, anchors: list[dict[str, Any]]) -> str:
    with book.database.immediate_session() as session:
        workspace_id = initial_personal_workspace(session).id
        artifact = Artifact(
            workspace_id=workspace_id,
            kind="audio",
            role="sound.original",
            relative_path="sound.wav",
            content_hash="sound-hash",
        )
        session.add(artifact)
        session.flush()
        variant = SoundVariant(
            workspace_id=artifact.workspace_id,
            artifact_id=artifact.id,
            state="ready",
            provenance_json={"display_name": "Bell"},
            duration_seconds=0.25,
        )
        session.add(variant)
        session.flush()
        plan = ProjectSoundPlan(
            session_id=book.session_id,
            revision=1,
            speech_plan_revision_id=book.revision_id,
        )
        session.add(plan)
        session.flush()
        for anchor in anchors:
            session.add(
                ProjectSoundCue(
                    logical_id=m.new_id(),
                    plan_id=plan.id,
                    variant_id=variant.id,
                    anchor_json=anchor,
                    playback_json={"mode": "overlay", "offset_ms": 0},
                    included=True,
                    placement_status="ready",
                )
            )
        session.flush()
        return plan.id


def sound_cues(book: SimpleNamespace) -> list[dict[str, Any]]:
    with book.database.snapshot_session() as session:
        plans = list(
            session.scalars(
                select(ProjectSoundPlan)
                .where(ProjectSoundPlan.session_id == book.session_id)
                .order_by(ProjectSoundPlan.revision)
            )
        )
        rows = list(
            session.scalars(
                select(ProjectSoundCue)
                .where(ProjectSoundCue.plan_id == plans[-1].id)
                .order_by(ProjectSoundCue.logical_id)
            )
        )
        return [
            {"anchor": dict(row.anchor_json), "placement": row.placement_status}
            for row in rows
        ]


def test_the_speaker_plan_and_sound_cues_follow_the_kept_blocks(book) -> None:
    (split_id, *untouched) = book.block_ids
    annotated_plan(book, book.block_ids)
    anchored = untouched[1]
    sound_plan(book, [{"kind": "after_segment", "segment_id": anchored}])

    split(book, split_id)
    second = book.revision_id

    with book.database.snapshot_session() as session:
        plan = session.scalar(
            select(PerformancePlan).where(PerformancePlan.plan_revision_id == second)
        )
        assert plan is not None
        assert [
            unit["id"]
            for unit in performance_entries.units(session, plan)
            if unit["id"] in untouched
        ] == list(untouched)
    cues = sound_cues(book)
    assert [cue["anchor"].get("segment_id") for cue in cues] == [anchored]
    assert [cue["placement"] for cue in cues] == ["ready"]


def units_of(book: SimpleNamespace, revision_id: str) -> list[dict[str, Any]]:
    with book.database.snapshot_session() as session:
        return [
            {
                "id": row.id,
                "ordinal": row.ordinal,
                "spoken_text": row.optimized_text or row.text,
                "speaker": row.speaker,
                "voice": row.voice,
                "language": row.language,
            }
            for row in session.scalars(
                select(GenerationSegment)
                .where(GenerationSegment.plan_revision_id == revision_id)
                .order_by(GenerationSegment.ordinal)
            )
        ]


def test_annotations_cross_a_successor_inside_a_revision(book) -> None:
    first = book.revision_id
    (split_id, *untouched) = book.block_ids
    annotated_plan(book, book.block_ids)
    edited = untouched[0]
    neighbour = untouched[1]
    # The blocks are shared from the split on, so the edit that follows gives
    # this revision a successor instead of writing the block in place.
    split(book, split_id)
    derived_from = book.revision_id
    with book.database.immediate_session() as session:
        block = plan_blocks.block_in_revision(session, derived_from, edited)
        assert block is not None
        result = book.service.update_segment_in_session(
            session, edited, block.revision, {"text": TEXTS[1]}
        )
    successor = result["id"]
    assert successor != edited
    assert (successor, edited) in parent_rows(book.database)
    split(book, block_ids(book.database, derived_from)[-1])
    derived = book.revision_id
    units = units_of(book, derived)

    with book.database.immediate_session() as session:
        previous = session.scalar(
            select(PerformancePlan).where(PerformancePlan.plan_revision_id == first)
        )
        assert previous is not None
        copied = copy_unchanged_annotations(
            session,
            previous,
            derived,
            units,
            [],
        )

    targets = {unit["id"] for unit in units}
    assert {successor, neighbour} <= targets
    # The edited block's annotation follows its successor; the untouched
    # neighbour's arrives as it always did.
    assert successor in copied
    assert neighbour in copied


def test_listed_successors_follows_the_links_the_revision_lists(book) -> None:
    first = book.revision_id
    with book.database.immediate_session() as session:
        (content,) = plan_blocks.content_rows(session, [book.block_ids[0]])
        first_successor = m.new_id()
        second_successor = m.new_id()
        session.execute(
            insert(generation_blocks_table),
            [
                {**content, "id": first_successor},
                {**content, "id": second_successor},
            ],
        )
        session.execute(
            insert(generation_block_parents_table),
            [
                {"block_id": first_successor, "parent_id": book.block_ids[0]},
                {"block_id": second_successor, "parent_id": first_successor},
            ],
        )
        # This revision lists the second successor in place of the block it
        # started from, two links away.
        session.execute(
            generation_revision_blocks_table.update()
            .where(
                generation_revision_blocks_table.c.revision_id == first,
                generation_revision_blocks_table.c.block_id == book.block_ids[0],
            )
            .values(block_id=second_successor)
        )
        session.flush()
        listed = plan_blocks.listed_successors(
            session,
            first,
            [book.block_ids[0], first_successor, book.block_ids[1], "missing"],
        )
    assert listed == {
        book.block_ids[0]: second_successor,
        first_successor: second_successor,
    }


def test_sound_freshness_reads_a_shared_block_through_one_listing(book) -> None:
    (split_id, *untouched) = book.block_ids
    take_id = add_take(book, untouched[0])
    split(book, split_id)
    second = book.revision_id

    with book.database.snapshot_session() as session:
        rows = active_rows(session, {untouched[0]}, second)

    ((segment, take, artifact),) = rows[untouched[0]]
    assert segment.plan_revision_id == second
    assert take is not None and take.id == take_id
    assert artifact is not None


def test_sound_mix_inputs_reads_takes_through_the_mix_revision(book) -> None:
    first = book.revision_id
    (split_id, *_untouched) = book.block_ids
    take_id = add_take(book, split_id)
    split(book, split_id)
    second = book.revision_id

    with book.database.snapshot_session() as session:
        # The split revision replaced this block, so this take is not its own.
        assert _take_data_in_session(session, {take_id}, book.session_id, second) == {}
        found = _take_data_in_session(session, {take_id}, book.session_id, first)
        assert found[take_id]["segment_plan_revision_id"] == first


def test_a_staged_revision_gets_its_own_copy_of_every_block(book) -> None:
    """A staged revision is rendered by its own run before anyone accepts it."""

    first = book.revision_id
    (split_id, *untouched) = book.block_ids
    original_take = add_take(book, untouched[0])
    listed_before = revision_rows(book.database, first)

    with book.database.immediate_session() as session:
        result = book.service.revise_topology_in_session(
            session,
            book.session_id,
            first,
            {
                "action": "split",
                "segment_id": split_id,
                "cursor": 2,
                "text_layer": "display",
            },
            activate=False,
        )
    staged = result["plan_revision_id"]
    staged_ids = block_ids(book.database, staged)

    # No block of the staged revision is a block of the plan it came from.
    assert len(staged_ids) == 7
    assert not set(staged_ids) & set(book.block_ids)
    lineage = lineage_of(book.database, staged)
    copies = {block_id: lineage[block_id] for block_id in untouched}
    assert all(len(children) == 1 for children in copies.values())
    assert [children[0] for children in copies.values()] == staged_ids[2:]

    with book.database.snapshot_session() as session:
        # The copy of a block with audio has a copy of the take; the take of
        # the plan people are working on is where it was.
        (clone,) = session.scalars(
            select(AudioTake).where(
                AudioTake.generation_segment_id == copies[untouched[0]][0]
            )
        )
        assert clone.parent_take_id == original_take
        original = session.get(AudioTake, original_take)
        assert original is not None
        assert original.generation_segment_id == untouched[0]
        plan = session.get(GenerationPlan, book.plan_id)
        assert plan is not None and plan.active_revision_id == first
        for copy_id in staged_ids:
            assert plan_blocks.block_in_revision(session, first, copy_id) is None
    assert revision_rows(book.database, first) == listed_before


def test_first_revisions_names_the_revision_that_created_each_block(book) -> None:
    first = book.revision_id
    (split_id, *untouched) = book.block_ids
    result = split(book, split_id)
    second = result["plan_revision_id"]
    (left, _right) = result["affected_segment_ids"]
    with book.database.immediate_session() as session:
        book.service.revise_topology_in_session(
            session,
            book.session_id,
            second,
            {"action": "restore", "target_revision_id": first},
        )

    with book.database.snapshot_session() as session:
        # Three revisions list the untouched block and two the split one; a
        # half was made by the second. An unknown block is left out.
        assert plan_blocks.first_revisions(
            session, [untouched[0], split_id, left, "no-such-block"]
        ) == {untouched[0]: first, split_id: first, left: second}


def test_the_review_refusal_numbers_a_block_as_its_revision_lists_it(book) -> None:
    from pandrator.web.generation_performance_snapshot import refuse_review_segments

    first = book.revision_id
    (split_id, *untouched) = book.block_ids
    second = split(book, split_id)["plan_revision_id"]

    # The block is second in the first revision and third after the split.
    with book.database.snapshot_session() as session:
        for revision_id, number in ((first, 2), (second, 3)):
            with pytest.raises(ValueError) as refusal:
                refuse_review_segments(
                    session,
                    {
                        "performance_snapshot": {"review_segment_ids": [untouched[0]]},
                        "speech_plan_revision_id": revision_id,
                    },
                    None,
                )
            assert f"block {number} ({untouched[0]})" in str(refusal.value)


def test_deleting_a_run_keeps_the_audio_a_later_revision_still_lists(book) -> None:
    """A derived revision used to get copies of the takes; now it has the takes."""

    first = book.revision_id
    (split_id, *untouched) = book.block_ids
    kept_take = add_take(book, untouched[0])
    gone_take = add_take(book, split_id)
    with book.database.immediate_session() as session:
        run = GenerationRun(
            session_id=book.session_id,
            plan_revision_id=first,
            sequence_number=1,
            status="completed",
        )
        session.add(run)
        session.flush()
        run_id = run.id
        for take_id in (kept_take, gone_take):
            take = session.get(AudioTake, take_id)
            assert take is not None
            take.generation_run_id = run_id
        artifacts = {
            take_id: session.get_one(AudioTake, take_id).artifact_id
            for take_id in (kept_take, gone_take)
        }
    # The split keeps one of the two blocks; only the first revision lists the
    # other.
    split(book, split_id)

    assert book.service.delete_run(run_id) == {"id": run_id, "status": "deleted"}

    with book.database.snapshot_session() as session:
        assert session.get(GenerationRun, run_id) is None
        kept = session.get(AudioTake, kept_take)
        assert kept is not None and kept.generation_run_id is None
        assert kept.is_active and kept.generation_segment_id == untouched[0]
        assert session.get(Artifact, artifacts[kept_take]) is not None
        assert session.get(AudioTake, gone_take) is None
        assert session.get(Artifact, artifacts[gone_take]) is None


# The listed path of a split or merge: the revision is read as the rows its
# list holds, the blocks an edit does not touch are neither read nor written.


def book_with(tmp_path: Path, segments: list[dict[str, Any]]) -> SimpleNamespace:
    """A plan built from these segments, through the service that creates one."""

    paths = prepare_web_test_data_root(tmp_path / "book")
    database = Database(paths.database)
    record = SessionService(database).create("Shared blocks", source_language="en")
    service = generation(database)
    created = service.create_plan(
        record.id, source_revision_id=None, segments=segments
    )
    revision_id = created["active_revision_id"]
    return SimpleNamespace(
        database=database,
        paths=paths,
        session_id=record.id,
        service=service,
        plan_id=created["id"],
        revision_id=revision_id,
        block_ids=block_ids(database, revision_id),
    )


@pytest.fixture
def wide_book(tmp_path: Path) -> Iterator[SimpleNamespace]:
    """A plan of sixty blocks."""

    built = book_with(
        tmp_path / "wide", [{"text": f"Block {number} sentence."} for number in range(1, 61)]
    )
    try:
        yield built
    finally:
        built.database.dispose()


def merge(book: SimpleNamespace, left_id: str, right_id: str) -> dict[str, Any]:
    with book.database.immediate_session() as session:
        result = book.service.revise_topology_in_session(
            session,
            book.session_id,
            book.revision_id,
            {
                "action": "merge",
                "left_segment_id": left_id,
                "right_segment_id": right_id,
            },
        )
    book.revision_id = result["plan_revision_id"]
    return result


def list_rows(
    book: SimpleNamespace, revision_id: str
) -> list[tuple[str, int, str | None, bool]]:
    """The revision's list rows as they are stored: block, ordinal, group, removed."""

    with book.database.snapshot_session() as session:
        return list(
            session.execute(
                select(
                    generation_revision_blocks_table.c.block_id,
                    generation_revision_blocks_table.c.ordinal,
                    generation_revision_blocks_table.c.alignment_group,
                    generation_revision_blocks_table.c.removed,
                )
                .where(generation_revision_blocks_table.c.revision_id == revision_id)
                .order_by(generation_revision_blocks_table.c.ordinal)
            )
        )


def full_values(book: SimpleNamespace, revision_id: str) -> list[dict[str, Any]]:
    """Every block of a revision as the values a writer would persist for it."""

    with book.database.snapshot_session() as session:
        return [
            {"id": row.id, **plan_blocks.block_values(row)}
            for row in session.scalars(
                select(GenerationSegment)
                .where(GenerationSegment.plan_revision_id == revision_id)
                .order_by(GenerationSegment.ordinal)
            )
        ]


def complete_plan(book: SimpleNamespace) -> str:
    """An adopted plan that fits its revision and holds a record for every block.

    Each unit carries the block's own hash, the four structure fields and
    markup in the block's own root, so a carry lists it as it stands.
    """

    with book.database.immediate_session() as session:
        signature, hashes = plan_signature_parts(session, book.revision_id)
        rows = list(
            session.scalars(
                select(GenerationSegment)
                .where(GenerationSegment.plan_revision_id == book.revision_id)
                .order_by(GenerationSegment.ordinal)
            )
        )
        plan = PerformancePlan(
            session_id=book.session_id,
            plan_revision_id=book.revision_id,
            base_signature=signature,
            settings_json={"character_dictionary": []},
            status="adopted",
        )
        session.add(plan)
        session.flush()
        markup = {
            row.id: f'<segment id="{row.id}">{row.text}</segment>' for row in rows
        }
        performance_entries.write_plan(
            session,
            plan,
            [
                {
                    "id": row.id,
                    "ordinal": row.ordinal,
                    "spoken_text": row.optimized_text or row.text,
                    "speaker": row.speaker,
                    "language": row.language,
                    "node_kind": row.node_kind,
                    "section_id": str(
                        (row.speech_block_provenance_json or {}).get("section_id") or ""
                    ),
                    "source_hash": hashes[row.id],
                    "speech_xml": markup[row.id],
                }
                for row in rows
            ],
            {
                row.id: {"locked": False, "_speech_xml": markup[row.id]}
                for row in rows
            },
        )
        return plan.id


def test_a_split_reads_and_writes_only_the_block_it_replaces(wide_book) -> None:
    book = wide_book
    complete_plan(book)
    before = book.revision_id
    split_id = book.block_ids[0]
    read: list[str] = []
    spoken: list[set[str]] = []
    real_block_values = plan_blocks.block_values
    real_spoken_blocks = performance_plans._spoken_blocks

    def recording_block_values(segment):
        read.append(segment.id)
        return real_block_values(segment)

    def recording_spoken_blocks(session, revision_id, block_ids):
        spoken.append(set(block_ids))
        return real_spoken_blocks(session, revision_id, block_ids)

    with (
        patch.object(plan_blocks, "block_values", recording_block_values),
        patch.object(
            GenerationTopologyService,
            "_recompute_alignment_groups",
            side_effect=AssertionError("a listed block needs no second alignment pass"),
        ),
        patch.object(
            performance_entries,
            "states",
            side_effect=AssertionError("the carry read every kept block's state"),
        ),
        patch.object(performance_plans, "_spoken_blocks", recording_spoken_blocks),
    ):
        result = split(book, split_id, cursor=6)

    # The block the split replaces is the only one whose values are read: the
    # fifty-nine it keeps are listed from their list rows.
    assert set(read) == {split_id}, read
    # Every kept block is listed with its record, so no kept block's text is
    # read to judge whether the plan is complete.
    assert spoken == [set()], spoken
    assert result["carried_performance_plan_id"] is not None
    assert list_rows(book, book.revision_id)[0][0] == result["segment_ids"][0]
    assert len(list_rows(book, before)) == 60


def test_a_merge_reads_and_writes_only_the_blocks_it_joins(wide_book) -> None:
    book = wide_book
    complete_plan(book)
    left_id, right_id = book.block_ids[:2]
    read: list[str] = []
    spoken: list[set[str]] = []
    real_block_values = plan_blocks.block_values
    real_spoken_blocks = performance_plans._spoken_blocks

    def recording_block_values(segment):
        read.append(segment.id)
        return real_block_values(segment)

    def recording_spoken_blocks(session, revision_id, block_ids):
        spoken.append(set(block_ids))
        return real_spoken_blocks(session, revision_id, block_ids)

    with (
        patch.object(plan_blocks, "block_values", recording_block_values),
        patch.object(
            GenerationTopologyService,
            "_recompute_alignment_groups",
            side_effect=AssertionError("a listed block needs no second alignment pass"),
        ),
        patch.object(
            performance_entries,
            "states",
            side_effect=AssertionError("the carry read every kept block's state"),
        ),
        patch.object(performance_plans, "_spoken_blocks", recording_spoken_blocks),
    ):
        result = merge(book, left_id, right_id)

    merged_id = result["segment_ids"][0]
    # The two blocks the merge joins, and the row it writes in their place.
    assert set(read) == {left_id, merged_id}, read
    assert spoken == [set()], spoken
    assert result["carried_performance_plan_id"] is not None
    assert len(list_rows(book, book.revision_id)) == 59
    with book.database.snapshot_session() as session:
        merged = plan_blocks.block_in_revision(session, book.revision_id, merged_id)
        assert merged is not None
        assert merged.text == "Block 1 sentence. Block 2 sentence."


def cue(reference: str, start: int, end: int, text: str) -> dict[str, Any]:
    """A source cue covering these characters of its block."""

    return {
        "reference": reference,
        "start_ms": None,
        "end_ms": None,
        "display_text": None,
        "speech_text": None,
        "display_spans": [[start, end]],
        "speech_spans": [[start, end]],
    }


def cue_run_book(tmp_path: Path) -> SimpleNamespace:
    """A plan whose blocks carry source cues in runs of two to four.

    One block covers two cues, so a split of it narrows each half to one cue
    and starts a new alignment group.
    """

    two_cues = "One two. Three four."
    # Runs of two to four blocks share a cue; ``None`` is the block that covers
    # the cues c3 and c4 in one piece.
    runs: tuple[str | None, ...] = (
        "c1", "c1", "c2", "c2", "c2", None, "c3", "c4", "c4", "c4", "c5", "c5",
    )
    segments: list[dict[str, Any]] = []
    for index, reference in enumerate(runs):
        if reference is None:
            segments.append(
                {
                    "text": two_cues,
                    "source_segment_ids": ["c3", "c4"],
                    "speech_block_provenance": {
                        "schema_version": 1,
                        "origin": "automatic",
                        "source_reference_namespace": "document_segment_id",
                        "source_cues": [
                            cue("c3", 0, 8, two_cues),
                            cue("c4", 9, len(two_cues), two_cues),
                        ],
                        "formation_events": [],
                        "risk_flags": [],
                    },
                }
            )
            continue
        segments.append(
            {
                "text": f"{reference} sentence number {index}.",
                "source_segment_ids": [reference],
            }
        )
    return book_with(tmp_path / "cues", segments)


def test_a_split_and_a_merge_regroup_from_the_source_cues(tmp_path: Path) -> None:
    book = cue_run_book(tmp_path)
    try:
        first = book.revision_id
        old_values = full_values(book, first)
        split_id = book.block_ids[5]
        split_result = split(book, split_id, cursor=9)
        left, right = split_result["lineage"][split_id]
        halves = {
            value["id"]: value
            for value in full_values(book, book.revision_id)
            if value["id"] in {left, right}
        }
        # The split narrows each half to one of the block's two cues, which is
        # what starts a new group.
        assert halves[left]["source_segment_ids_json"] == ["c3"]
        assert halves[right]["source_segment_ids_json"] == ["c4"]
        rows = list_rows(book, book.revision_id)
        assert rows[5][2] != rows[6][2], rows[5:7]
        # What the old writer's rule makes of the old revision's values with the
        # same two halves in place of the block it split.
        reference = [
            halves[value["id"]] if value["id"] in halves else dict(value)
            for value in old_values
            if value["id"] != split_id
        ]
        reference.insert(5, halves[left])
        reference.insert(6, halves[right])
        GenerationTopologyService._recompute_alignment_group_values(reference)
        assert [value["alignment_group"] for value in reference] == [
            group for _block, _ordinal, group, _removed in rows
        ]

        # A merge of the two halves joins their two groups again: one group
        # fewer than the split left.
        before_merge = book.revision_id
        merged = merge(book, left, right)
        merged_id = merged["lineage"][left][0]
        merged_value = {
            value["id"]: value for value in full_values(book, book.revision_id)
        }[merged_id]
        reference = [
            merged_value if value["id"] == left else dict(value)
            for value in full_values(book, before_merge)
            if value["id"] != right
        ]
        GenerationTopologyService._recompute_alignment_group_values(reference)
        rows = list_rows(book, book.revision_id)
        assert [value["alignment_group"] for value in reference] == [
            group for _block, _ordinal, group, _removed in rows
        ]
        # The half that held the other cue and the block after it were in
        # different groups; the merged block shares the group of the block it
        # now runs into.
        rows_before = list_rows(book, before_merge)
        assert rows_before[6][2] != rows_before[7][2]
        assert rows[5][2] == rows[6][2]
        assert len({group for _b, _o, group, _r in rows}) < len(
            {group for _b, _o, group, _r in rows_before}
        )
    finally:
        book.database.dispose()


def test_a_split_of_a_running_block_names_what_it_wrote(tmp_path: Path) -> None:
    book = book_with(
        tmp_path / "twenty", [{"text": f"Block {number} sentence."} for number in range(1, 21)]
    )
    try:
        ids = book.block_ids
        running = ids[7]
        with book.database.immediate_session() as session:
            block = plan_blocks.block_in_revision(session, book.revision_id, running)
            assert block is not None
            block.status = "running"
        result = split(book, ids[0], cursor=6)
        left, right = result["segment_ids"][:2]
        untouched = ids[1:]
        assert result["segment_ids"] == [left, right, *untouched]
        assert result["lineage"] == {
            ids[0]: [left, right],
            **{block_id: [block_id] for block_id in untouched},
        }
        # A block a run is still synthesising is not paired for reuse, so it is
        # not reported as unchanged.
        assert result["unchanged_segment_ids"] == [
            block_id for block_id in untouched if block_id != running
        ]
        assert result["affected_segment_ids"] == [left, right]
        with book.database.snapshot_session() as session:
            block = plan_blocks.block_in_revision(session, book.revision_id, running)
            assert block is not None and block.status == "running"
    finally:
        book.database.dispose()


def test_list_blocks_writes_a_long_list_in_one_call(tmp_path: Path) -> None:
    book = book_with(
        tmp_path / "long", [{"text": f"Block {number}."} for number in range(1, 1201)]
    )
    try:
        ids = book.block_ids
        rows = [
            (block_id, index, f"a{index // 2:04d}", index % 7 == 0)
            for index, block_id in enumerate(ids)
        ]
        with book.database.immediate_session() as session:
            plan = session.scalar(
                select(GenerationPlan).where(
                    GenerationPlan.session_id == book.session_id
                )
            )
            assert plan is not None
            revision = GenerationPlanRevision(
                plan_id=plan.id, revision_number=2, content_hash="hash-2"
            )
            session.add(revision)
            session.flush()
            plan_blocks.list_blocks(session, revision.id, rows)
        with book.database.snapshot_session() as session:
            stored = list(
                session.execute(
                    select(
                        generation_revision_blocks_table.c.block_id,
                        generation_revision_blocks_table.c.ordinal,
                        generation_revision_blocks_table.c.alignment_group,
                        generation_revision_blocks_table.c.removed,
                    )
                    .where(generation_revision_blocks_table.c.revision_id == revision.id)
                    .order_by(generation_revision_blocks_table.c.ordinal)
                )
            )
        assert stored == rows
        # The removed flag is stored as the Boolean column stored it: 1 or 0.
        with book.database.snapshot_session() as session:
            raw = session.execute(
                text(
                    "SELECT removed, typeof(removed) FROM generation_revision_blocks "
                    "WHERE revision_id = :revision ORDER BY ordinal LIMIT 8"
                ),
                {"revision": revision.id},
            ).all()
        assert raw == [(1, "integer"), (0, "integer")] + [
            (int(index % 7 == 0), "integer") for index in range(2, 8)
        ]
    finally:
        book.database.dispose()
