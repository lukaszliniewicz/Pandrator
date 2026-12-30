"""Copy-on-write for blocks that more than one plan revision lists.

A block's content is shared by every revision that lists it, so a content write
goes to a successor that only the writing revision lists. Nothing shares a block
yet, so these tests give one a second listing by hand.
"""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterator

import pytest
from sqlalchemy import delete, event, func, insert, select

from pandrator.logic.speech_markup import parse_speech_markup, plain_speech_markup
from pandrator.web.cast import plan_blocks
from pandrator.web.db import models as m
from pandrator.web.db.database import Database
from pandrator.web.db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    PerformanceBatch,
    PerformancePlan,
    SoundVariant,
    generation_block_parents_table,
    generation_blocks_table,
    generation_revision_blocks_table,
)
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.jobs.jobs import JobQueue
from pandrator.web.plans import block_successors, performance_entries
from pandrator.web.plans.performance_plans import rename_blocks
from pandrator.web.plans.speech_plan_workspace import (
    HISTORICAL_PLAN_MESSAGE,
    SEGMENT_CHANGED_MESSAGE,
    SEGMENTS_CHANGED_MESSAGE,
)
from pandrator.web.projects.identity import initial_personal_workspace, session_project
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.settings.settings_policy import RevisionConflict
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from pandrator.web.sounds.sound_project_models import ProjectSoundCue, ProjectSoundPlan
from pandrator.web.sounds.sound_project_revisions import follow_blocks
from tests.web_test_support import prepare_web_test_data_root

TEXTS = tuple(f"Block {number}." for number in range(14))


def make_book(root: Path) -> SimpleNamespace:
    """A project whose plan holds two revisions of the same fourteen blocks."""

    paths = prepare_web_test_data_root(root)
    database = Database(paths.database)
    record = SessionService(database).create("Shared blocks", source_language="en")
    revisions: list[tuple[str, list[str]]] = []
    with database.immediate_session() as session:
        plan = GenerationPlan(session_id=record.id)
        session.add(plan)
        session.flush()
        for number in (1, 2):
            revision = GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=number,
                content_hash=f"hash-{number}",
            )
            session.add(revision)
            session.flush()
            rows = plan_blocks.add_blocks(
                session,
                revision.id,
                [
                    (
                        {
                            "ordinal": ordinal,
                            "text": TEXTS[ordinal],
                            "alignment_group": f"a{ordinal:04d}",
                        },
                        None,
                    )
                    for ordinal in range(len(TEXTS))
                ],
            )
            session.flush()
            revisions.append((revision.id, [row.id for row in rows]))
        plan.active_revision_id = revisions[1][0]
    return SimpleNamespace(
        database=database,
        session_id=record.id,
        first=revisions[0][0],
        second=revisions[1][0],
        first_ids=revisions[0][1],
        second_ids=revisions[1][1],
    )


@pytest.fixture
def book(tmp_path) -> Iterator[SimpleNamespace]:
    built = make_book(tmp_path / "book")
    try:
        yield built
    finally:
        built.database.dispose()


def share(book: SimpleNamespace, *ordinals: int) -> list[str]:
    """List the first revision's blocks at ``ordinals`` in the second as well."""

    shared = [book.first_ids[ordinal] for ordinal in ordinals]
    with book.database.immediate_session() as session:
        for ordinal in ordinals:
            session.execute(
                delete(generation_revision_blocks_table).where(
                    generation_revision_blocks_table.c.revision_id == book.second,
                    generation_revision_blocks_table.c.block_id == book.second_ids[ordinal],
                )
            )
            session.execute(
                delete(generation_blocks_table).where(
                    generation_blocks_table.c.id == book.second_ids[ordinal]
                )
            )
            session.execute(
                insert(generation_revision_blocks_table).values(
                    revision_id=book.second,
                    block_id=book.first_ids[ordinal],
                    ordinal=ordinal,
                    alignment_group=f"a{ordinal:04d}",
                    removed=False,
                )
            )
    return shared


def add_take(book: SimpleNamespace, block_id: str, **values: Any) -> str:
    with book.database.immediate_session() as session:
        project = session_project(session, book.session_id)
        artifact = Artifact(
            workspace_id=project.workspace_id,
            project_id=project.id,
            session_id=book.session_id,
            kind="audio",
            role="generation.take",
            relative_path=f"takes/{block_id}.wav",
            content_hash=f"hash-{block_id}-{len(values)}",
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
            **values,
        )
        session.add(take)
        session.flush()
        return take.id


@contextmanager
def statements(database: Database) -> Iterator[list[str]]:
    captured: list[str] = []

    def capture(
        _connection: object,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        captured.append(statement.lower())

    event.listen(database.engine, "before_cursor_execute", capture)
    try:
        yield captured
    finally:
        event.remove(database.engine, "before_cursor_execute", capture)


def test_own_block_returns_an_unshared_block_and_issues_one_select(book) -> None:
    with book.database.immediate_session() as session:
        block = plan_blocks.block_in_revision(session, book.second, book.second_ids[0])
        assert block is not None
        with statements(book.database) as captured:
            owned = block_successors.own_block(session, block)

    assert owned is block
    assert len(captured) == 1 and captured[0].startswith("select")


def test_own_blocks_writes_nothing_for_unshared_blocks(book) -> None:
    with book.database.immediate_session() as session:
        with statements(book.database) as captured:
            succeeded = block_successors.own_blocks(session, book.second, book.second_ids[:5])
        assert succeeded == {}

    assert len(captured) == 1 and captured[0].startswith("select")


def test_own_blocks_issues_the_same_statements_for_two_and_twelve_blocks(
    tmp_path,
) -> None:
    counts: dict[int, int] = {}
    for count in (2, 12):
        built = make_book(tmp_path / str(count))
        try:
            shared = share(built, *range(1, count + 1))
            with built.database.immediate_session() as session:
                with statements(built.database) as captured:
                    succeeded = block_successors.own_blocks(session, built.second, shared)
            assert len(succeeded) == count
            counts[count] = len(captured)
        finally:
            built.database.dispose()

    assert counts[2] == counts[12], counts


def test_own_block_forks_a_shared_block_and_keeps_the_original(book) -> None:
    (shared,) = share(book, 1)
    take_id = add_take(book, shared)
    with book.database.immediate_session() as session:
        session.add(
            AudioTake(
                generation_segment_id=shared,
                kind="tts",
                status="queued",
                is_active=False,
                revision=1,
            )
        )
        block = plan_blocks.block_in_revision(session, book.second, shared)
        assert block is not None
        before = plan_blocks.block_in_revision(session, book.first, shared)
        assert before is not None
        original = {
            name: getattr(before, name)
            for name in (*plan_blocks.STATE_FIELDS, *plan_blocks.TIMESTAMP_FIELDS)
        }
        successor = block_successors.own_block(session, block)
        assert successor is not block
        assert successor.id != shared
        assert successor.plan_revision_id == book.second

    with book.database.immediate_session() as session:
        forked = plan_blocks.block_in_revision(session, book.second, successor.id)
        assert forked is not None
        moved = {
            name: getattr(forked, name)
            for name in original
            if name not in {"id", "plan_revision_id", "ordinal"}
        }
        unchanged = {
            name: value
            for name, value in original.items()
            if name not in {"id", "plan_revision_id", "ordinal"}
        }
        assert moved == unchanged
        assert (forked.ordinal, forked.alignment_group, forked.removed) == (
            1,
            "a0001",
            False,
        )
        # The first revision still lists the block it always listed.
        kept = plan_blocks.block_in_revision(session, book.first, shared)
        assert kept is not None
        assert {
            name: getattr(kept, name)
            for name in (*plan_blocks.STATE_FIELDS, *plan_blocks.TIMESTAMP_FIELDS)
        } == original
        assert plan_blocks.block_in_revision(session, book.second, shared) is None
        # The successor names the block it was made from.
        assert session.execute(
            select(
                generation_block_parents_table.c.block_id,
                generation_block_parents_table.c.parent_id,
            )
        ).all() == [(successor.id, shared)]
        # The takes of the old block are untouched; the usable ones are cloned.
        original_takes = list(
            session.scalars(
                select(AudioTake)
                .where(AudioTake.generation_segment_id == shared)
                .order_by(AudioTake.id)
            )
        )
        assert len(original_takes) == 2
        clones = list(
            session.scalars(
                select(AudioTake).where(AudioTake.generation_segment_id == successor.id)
            )
        )
        assert len(clones) == 1
        clone = clones[0]
        source = next(take for take in original_takes if take.id == take_id)
        assert clone.parent_take_id == take_id
        assert (clone.artifact_id, clone.is_active, clone.status) == (
            source.artifact_id,
            source.is_active,
            source.status,
        )


def test_own_block_remaps_the_speech_markup_root(book) -> None:
    (shared,) = share(book, 1)
    with book.database.immediate_session() as session:
        block = plan_blocks.block_in_revision(session, book.second, shared)
        assert block is not None
        block.speech_plan_json = {
            "version": 1,
            "speech_xml": plain_speech_markup(shared, block.optimized_text or block.text),
        }
        successor = block_successors.own_block(session, block)
        assert successor.id != shared

    with book.database.snapshot_session() as session:
        forked = plan_blocks.block_in_revision(session, book.second, successor.id)
        assert forked is not None
        xml = (forked.speech_plan_json or {}).get("speech_xml")
        assert isinstance(xml, str) and f'id="{successor.id}"' in xml
        assert f'id="{shared}"' not in xml
        parsed = parse_speech_markup(
            xml,
            expected_segment_id=successor.id,
            expected_text=forked.text,
        )
        assert successor.id in parsed.xml


def test_list_successors_refuses_a_parent_this_revision_does_not_list(book) -> None:
    with book.database.immediate_session() as session:
        (row,) = plan_blocks.content_rows(session, [book.second_ids[0]])
        successor = {**row, "id": m.new_id()}
    with pytest.raises(RuntimeError, match="not listed by this revision"):
        with book.database.immediate_session() as session:
            plan_blocks.list_successors(
                session,
                book.second,
                [successor],
                {successor["id"]: book.first_ids[0]},
            )

    with book.database.snapshot_session() as session:
        stored = session.execute(
            select(generation_blocks_table.c.id).where(
                generation_blocks_table.c.id == successor["id"]
            )
        ).all()
        assert stored == []
        assert (
            session.execute(
                select(func.count()).select_from(generation_block_parents_table)
            ).scalar()
            == 0
        )


def plan_with_entries(book: SimpleNamespace, block_id: str, status: str) -> str:
    text = TEXTS[1]
    markup = parse_speech_markup(
        plain_speech_markup(block_id, text), expected_segment_id=block_id, expected_text=text
    ).xml
    with book.database.immediate_session() as session:
        plan = PerformancePlan(
            session_id=book.session_id,
            plan_revision_id=book.second,
            base_signature="signature",
            settings_json={"character_dictionary": []},
            status=status,
        )
        session.add(plan)
        session.flush()
        performance_entries.write_plan(
            session,
            plan,
            [
                {
                    "id": block_id,
                    "ordinal": 1,
                    "spoken_text": text,
                    "source_hash": "source-hash",
                    "speech_xml": markup,
                }
            ],
            {block_id: {"_speech_xml": markup, "locked": False}},
        )
        session.add(
            PerformanceBatch(
                performance_plan_id=plan.id,
                ordinal=1,
                segment_ids_json=[block_id],
            )
        )
        session.flush()
        return plan.id


def test_rename_blocks_moves_every_entry_of_the_revisions_plans(book) -> None:
    (shared,) = share(book, 1)
    adopted = plan_with_entries(book, shared, "adopted")
    draft = plan_with_entries(book, shared, "draft")

    with book.database.immediate_session() as session:
        block = plan_blocks.block_in_revision(session, book.second, shared)
        assert block is not None
        successor = block_successors.own_block(session, block)
        assert successor.id != shared

    with book.database.snapshot_session() as session:
        for plan_id in (adopted, draft):
            plan = session.get(PerformancePlan, plan_id)
            assert plan is not None
            units = performance_entries.units(session, plan)
            assert [unit["id"] for unit in units] == [successor.id]
            assert {
                name: unit[name]
                for unit in units
                for name in ("ordinal", "spoken_text", "source_hash")
            } == {
                "ordinal": 1,
                "spoken_text": TEXTS[1],
                "source_hash": "source-hash",
            }
            assert f'id="{successor.id}"' in units[0]["speech_xml"]
            records = performance_entries.annotations(session, plan)
            assert list(records) == [successor.id]
            assert f'id="{successor.id}"' in records[successor.id]["_speech_xml"]
            assert records[successor.id]["locked"] is False
            batch = session.scalar(
                select(PerformanceBatch).where(PerformanceBatch.performance_plan_id == plan_id)
            )
            assert batch is not None
            assert batch.segment_ids_json == [successor.id]


def test_rename_blocks_moves_a_non_canonical_annotation_markup(book) -> None:
    (shared,) = share(book, 1)
    text = TEXTS[1]
    # Stored markup whose root attributes are not in canonical order, as an
    # older record may hold it: _moved_markup must remap and validate it.
    legacy = f'<segment version="1" id="{shared}">{text}</segment>'
    with book.database.immediate_session() as session:
        plan = PerformancePlan(
            session_id=book.session_id,
            plan_revision_id=book.second,
            base_signature="signature",
            settings_json={"character_dictionary": []},
            status="adopted",
        )
        session.add(plan)
        session.flush()
        performance_entries.write_plan(
            session,
            plan,
            [{"id": shared, "ordinal": 1, "spoken_text": text}],
            {shared: {"_speech_xml": legacy, "locked": True}},
        )
        plan_id = plan.id

    with book.database.immediate_session() as session:
        block = plan_blocks.block_in_revision(session, book.second, shared)
        assert block is not None
        successor = block_successors.own_block(session, block)
        assert successor.id != shared

    with book.database.snapshot_session() as session:
        plan = session.get(PerformancePlan, plan_id)
        assert plan is not None
        records = performance_entries.annotations(session, plan)
        assert list(records) == [successor.id]
        record = records[successor.id]
        assert record["locked"] is True
        xml = record["_speech_xml"]
        assert f'id="{successor.id}"' in xml and f'id="{shared}"' not in xml
        parse_speech_markup(xml, expected_segment_id=successor.id, expected_text=text)


def test_a_fork_succeeds_when_an_entrys_markup_no_longer_validates(book) -> None:
    (shared,) = share(book, 1)
    # Markup written for other words than the entry's: it cannot be moved, so
    # the entry is left out and the block goes to review, as when a plan is
    # carried to a new revision. The edit that needed the successor succeeds.
    outdated = f'<segment version="1" id="{shared}">Other words entirely.</segment>'
    kept = book.second_ids[0]
    with book.database.immediate_session() as session:
        plan = PerformancePlan(
            session_id=book.session_id,
            plan_revision_id=book.second,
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
                {"id": kept, "ordinal": 0, "spoken_text": TEXTS[0]},
                {"id": shared, "ordinal": 1, "spoken_text": TEXTS[1], "speech_xml": outdated},
            ],
            {shared: {"_speech_xml": outdated}},
        )
        plan_id = plan.id

    with book.database.immediate_session() as session:
        block = plan_blocks.block_in_revision(session, book.second, shared)
        assert block is not None
        successor = block_successors.own_block(session, block)
        assert successor.id != shared

    with book.database.snapshot_session() as session:
        plan = session.get(PerformancePlan, plan_id)
        assert plan is not None
        assert [unit["id"] for unit in performance_entries.units(session, plan)] == [kept]
        assert performance_entries.annotations(session, plan) == {}


def test_rename_blocks_leaves_another_revisions_plan_alone(book) -> None:
    (shared,) = share(book, 1)
    text = TEXTS[1]
    markup = parse_speech_markup(
        plain_speech_markup(shared, text), expected_segment_id=shared, expected_text=text
    ).xml
    with book.database.immediate_session() as session:
        plan = PerformancePlan(
            session_id=book.session_id,
            plan_revision_id=book.first,
            base_signature="signature",
            settings_json={"character_dictionary": []},
            status="adopted",
        )
        session.add(plan)
        session.flush()
        performance_entries.write_plan(
            session,
            plan,
            [{"id": shared, "ordinal": 1, "spoken_text": text, "speech_xml": markup}],
            {shared: {"_speech_xml": markup}},
        )
        plan_id = plan.id
        rename_blocks(session, book.second, {shared: "some-successor"}, {"some-successor": text})

    with book.database.snapshot_session() as session:
        plan = session.get(PerformancePlan, plan_id)
        assert performance_entries.units(session, plan)[0]["id"] == shared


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
            session_id=book.session_id, revision=1, speech_plan_revision_id=book.second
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


def sound_versions(book: SimpleNamespace) -> tuple[int, list[dict[str, Any]]]:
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
        return len(plans), [
            {"anchor": row.anchor_json, "placement": row.placement_status} for row in rows
        ]


def test_follow_blocks_moves_the_anchors_in_one_new_version(book) -> None:
    first, second = share(book, 1, 2)
    sound_plan(
        book,
        [
            {"kind": "after_segment", "segment_id": first},
            {"kind": "before_segment", "segment_id": second},
            {"kind": "source_time", "time_seconds": 1.5},
        ],
    )
    with book.database.immediate_session() as session:
        succeeded = block_successors.own_blocks(session, book.second, [first, second])

    count, cues = sound_versions(book)
    assert count == 2
    anchored = sorted(cue["anchor"].get("segment_id") or "" for cue in cues)
    assert anchored == sorted(["", *succeeded.values()])
    assert {cue["placement"] for cue in cues} == {"ready"}


def test_follow_blocks_writes_nothing_without_a_cue_on_a_block(book) -> None:
    (shared,) = share(book, 1)
    sound_plan(book, [{"kind": "source_time", "time_seconds": 1.5}])
    with book.database.immediate_session() as session:
        follow_blocks(session, book.session_id, book.second, {shared: "some-successor"})
    count, _cues = sound_versions(book)
    assert count == 1


def generation(book: SimpleNamespace) -> GenerationService:
    return GenerationService(
        book.database,
        JobQueue(book.database),
        WorkspaceSettingsService(book.database),
    )


def edit(book: SimpleNamespace, block_id: str, changes: dict[str, Any]) -> dict[str, Any]:
    service = generation(book)
    with book.database.immediate_session() as session:
        block = plan_blocks.block_in_revision(session, book.second, block_id)
        assert block is not None
        return service.update_segment_in_session(session, block_id, block.revision, changes)


def test_editing_a_shared_block_writes_its_successor(book) -> None:
    (shared,) = share(book, 1)
    take_id = add_take(book, shared)
    with book.database.snapshot_session() as session:
        before = plan_blocks.block_in_revision(session, book.first, shared)
        assert before is not None
        original = {name: getattr(before, name) for name in plan_blocks.STATE_FIELDS}

    result = edit(book, shared, {"text": "Rewritten block."})

    assert result["id"] != shared
    assert result["previous_segment_id"] == shared
    with book.database.snapshot_session() as session:
        kept = plan_blocks.block_in_revision(session, book.first, shared)
        assert kept is not None
        assert {name: getattr(kept, name) for name in plan_blocks.STATE_FIELDS} == original
        kept_take = session.get(AudioTake, take_id)
        assert kept_take is not None and kept_take.status == "completed"
        forked = plan_blocks.block_in_revision(session, book.second, result["id"])
        assert forked is not None
        assert forked.text == "Rewritten block."
        clones = list(
            session.scalars(
                select(AudioTake).where(AudioTake.generation_segment_id == result["id"])
            )
        )
        assert [clone.status for clone in clones] == ["stale"]
        assert clones[0].parent_take_id == take_id


def test_a_batch_edit_marks_the_successors_takes_stale(book) -> None:
    (shared,) = share(book, 1)
    take_id = add_take(book, shared)
    with book.database.snapshot_session() as session:
        block = plan_blocks.block_in_revision(session, book.second, shared)
        assert block is not None
        revision = block.revision
    service = generation(book)
    with book.database.immediate_session() as session:
        result = service.update_segments_in_session(
            session,
            book.session_id,
            [{"id": shared, "revision": revision, "changes": {"text": "Rewritten block."}}],
        )
    (item,) = result["items"]
    assert item["id"] != shared and item["previous_segment_id"] == shared
    with book.database.snapshot_session() as session:
        kept = session.get(AudioTake, take_id)
        assert kept is not None and kept.status == "completed"
        clone = session.scalar(
            select(AudioTake).where(AudioTake.generation_segment_id == item["id"])
        )
        assert clone is not None
        assert (clone.parent_take_id, clone.status) == (take_id, "stale")


def test_a_batch_edit_forks_each_revisions_blocks_once(book) -> None:
    shared = share(book, 1, 2)
    service = generation(book)
    with book.database.snapshot_session() as session:
        revisions = {
            block_id: plan_blocks.block_in_revision(session, book.second, block_id).revision
            for block_id in shared
        }
    with book.database.immediate_session() as session:
        result = service.update_segments_in_session(
            session,
            book.session_id,
            [
                {
                    "id": block_id,
                    "revision": revisions[block_id],
                    "changes": {"text": f"Rewritten {index}."},
                }
                for index, block_id in enumerate(shared)
            ],
        )
    assert [item["previous_segment_id"] for item in result["items"]] == shared
    assert len({item["id"] for item in result["items"]}) == len(shared)
    assert {
        (item["previous_plan_revision_id"], item["plan_revision_id"]) for item in result["items"]
    } == {(book.second, book.second)}
    with book.database.snapshot_session() as session:
        assert session.execute(
            select(func.count()).select_from(generation_block_parents_table)
        ).scalar() == len(shared)


def test_editing_an_unshared_block_stays_in_place(book) -> None:
    block_id = book.second_ids[0]
    result = edit(book, block_id, {"text": "Rewritten block."})
    assert result["id"] == block_id
    assert "previous_segment_id" not in result


def test_naming_the_blocks_revision_edits_it_as_without_the_argument(book) -> None:
    block_id = book.second_ids[0]
    with book.database.snapshot_session() as session:
        block = plan_blocks.block_in_revision(session, book.second, block_id)
        assert block is not None
        revision, text = block.revision, block.text
    service = generation(book)
    with book.database.immediate_session() as session:
        result = service.update_segment_in_session(
            session,
            block_id,
            revision,
            {"text": "Rewritten block."},
            viewed_revision_id=book.second,
        )

    assert (result["id"], result["text"]) == (block_id, "Rewritten block.")
    assert (result["revision"], text) == (revision + 1, TEXTS[0])
    assert "previous_segment_id" not in result


def test_a_block_the_viewed_revision_does_not_list_is_refused_as_changed(book) -> None:
    block_id = book.second_ids[0]
    with book.database.snapshot_session() as session:
        block = plan_blocks.block_in_revision(session, book.second, block_id)
        assert block is not None
        revision, text = block.revision, block.text
    service = generation(book)
    with pytest.raises(RevisionConflict) as refusal:
        with book.database.immediate_session() as session:
            service.update_segment_in_session(
                session,
                block_id,
                revision,
                {"text": "Rewritten block."},
                viewed_revision_id=book.first,
            )
    assert str(refusal.value) == SEGMENT_CHANGED_MESSAGE

    with book.database.snapshot_session() as session:
        stored = plan_blocks.block_in_revision(session, book.second, block_id)
        assert stored is not None
        assert (stored.revision, stored.text) == (revision, text)


def test_a_batch_with_a_block_the_viewed_revision_does_not_list_writes_nothing(
    book,
) -> None:
    (shared,) = share(book, 1)
    unlisted = book.second_ids[0]
    with book.database.snapshot_session() as session:
        originals = {
            block_id: (block.revision, block.marked)
            for block_id in (shared, unlisted)
            if (block := plan_blocks.block_in_revision(session, book.second, block_id)) is not None
        }
    service = generation(book)
    with pytest.raises(RevisionConflict) as refusal:
        with book.database.immediate_session() as session:
            service.update_segments_in_session(
                session,
                book.session_id,
                [
                    {
                        "id": block_id,
                        "revision": originals[block_id][0],
                        "changes": {"marked": True},
                    }
                    for block_id in (shared, unlisted)
                ],
                viewed_revision_id=book.first,
            )
    assert str(refusal.value) == SEGMENTS_CHANGED_MESSAGE

    with book.database.snapshot_session() as session:
        for block_id in (shared, unlisted):
            kept = plan_blocks.block_in_revision(session, book.second, block_id)
            assert kept is not None
            assert (kept.revision, kept.marked) == originals[block_id]


def test_a_batch_through_an_older_revision_refuses_the_whole_batch(book) -> None:
    shared = share(book, 0, 1)
    with book.database.snapshot_session() as session:
        originals = {
            block_id: (block.revision, block.text)
            for block_id in shared
            if (block := plan_blocks.block_in_revision(session, book.second, block_id)) is not None
        }
    assert len(originals) == len(shared)
    service = generation(book)
    with pytest.raises(RevisionConflict) as refusal:
        with book.database.immediate_session() as session:
            service.update_segments_in_session(
                session,
                book.session_id,
                [
                    {
                        "id": block_id,
                        "revision": originals[block_id][0],
                        "changes": {"text": f"Rewritten {index}."},
                    }
                    for index, block_id in enumerate(shared)
                ],
                viewed_revision_id=book.first,
            )
    assert str(refusal.value) == HISTORICAL_PLAN_MESSAGE

    with book.database.snapshot_session() as session:
        assert (
            session.execute(
                select(func.count()).select_from(generation_block_parents_table)
            ).scalar()
            == 0
        )
        for block_id in shared:
            kept = plan_blocks.block_in_revision(session, book.first, block_id)
            assert kept is not None
            assert (kept.revision, kept.text) == originals[block_id]


def test_a_shared_block_is_refused_through_the_older_revision(book) -> None:
    (shared,) = share(book, 1)
    with book.database.snapshot_session() as session:
        block = plan_blocks.block_by_id(session, shared)
        assert block is not None and block.plan_revision_id == book.second
        revision, text = block.revision, block.text
    service = generation(book)
    with pytest.raises(RevisionConflict) as refusal:
        with book.database.immediate_session() as session:
            service.update_segment_in_session(
                session,
                shared,
                revision,
                {"text": "Rewritten block."},
                viewed_revision_id=book.first,
            )
    assert str(refusal.value) == HISTORICAL_PLAN_MESSAGE

    with book.database.snapshot_session() as session:
        kept = plan_blocks.block_in_revision(session, book.first, shared)
        assert kept is not None and (kept.revision, kept.text) == (revision, text)
        assert (
            session.execute(
                select(func.count()).select_from(generation_block_parents_table)
            ).scalar()
            == 0
        )

    # The same edit through the revision it is written to lands on a successor
    # the active revision alone lists, as a bare-ID edit does.
    with book.database.immediate_session() as session:
        result = service.update_segment_in_session(
            session,
            shared,
            revision,
            {"text": "Rewritten block."},
            viewed_revision_id=book.second,
        )
    assert result["id"] != shared and result["previous_segment_id"] == shared
    # Same revision before and after: a successor in place, not an edit copy.
    assert result["previous_plan_revision_id"] == result["plan_revision_id"] == book.second
    with book.database.snapshot_session() as session:
        assert plan_blocks.block_in_revision(session, book.second, result["id"]) is not None
        assert plan_blocks.block_in_revision(session, book.first, result["id"]) is None


def test_marking_a_shared_block_from_an_older_view_is_written_as_before(book) -> None:
    """A mark is not a content edit, so an older plan's view may still set it."""

    (shared,) = share(book, 1)
    with book.database.snapshot_session() as session:
        block = plan_blocks.block_in_revision(session, book.first, shared)
        assert block is not None and block.marked is False
        revision = block.revision
    service = generation(book)
    with book.database.immediate_session() as session:
        result = service.update_segment_in_session(
            session,
            shared,
            revision,
            {"marked": True},
            viewed_revision_id=book.first,
        )
    assert result["id"] == shared and "previous_segment_id" not in result
    assert result["plan_revision_id"] == book.first

    with book.database.snapshot_session() as session:
        older = plan_blocks.block_in_revision(session, book.first, shared)
        assert older is not None and older.marked is True
        assert (
            session.execute(
                select(func.count()).select_from(generation_block_parents_table)
            ).scalar()
            == 0
        )


def test_marking_a_shared_block_does_not_fork_it(book) -> None:
    (shared,) = share(book, 1)
    result = edit(book, shared, {"marked": True})
    assert result["id"] == shared
    assert "previous_segment_id" not in result
    with book.database.snapshot_session() as session:
        block = plan_blocks.block_in_revision(session, book.first, shared)
        assert block is not None and block.marked is True
        assert (
            session.execute(
                select(func.count()).select_from(generation_block_parents_table)
            ).scalar()
            == 0
        )


def test_the_settings_writer_resolves_a_block_as_the_block_writers_do(book) -> None:
    from pandrator.web.cast.project_segment_settings import _rows

    (shared,) = share(book, 1)
    historical = book.first_ids[2]
    with book.database.snapshot_session() as session:
        rows = _rows(session, book.session_id, [shared, historical])
        resolved = plan_blocks.blocks_by_id(session, [shared, historical])
        # The shared block as the active revision lists it, the other as the
        # only revision that has it does.
        assert rows[shared].plan_revision_id == book.second
        assert rows[historical].plan_revision_id == book.first
        assert {key: row.plan_revision_id for key, row in rows.items()} == {
            key: row.plan_revision_id for key, row in resolved.items()
        }
        with pytest.raises(KeyError):
            _rows(session, "another-session", [shared])

        # With a viewed revision, the block is the one that revision lists.
        assert (
            _rows(session, book.session_id, [shared], book.first)[shared].plan_revision_id
            == book.first
        )
        with pytest.raises(RevisionConflict) as changed:
            _rows(session, book.session_id, [book.second_ids[0]], book.first)
        assert str(changed.value) == SEGMENTS_CHANGED_MESSAGE
        with pytest.raises(KeyError):
            _rows(session, "another-session", [shared], book.first)


def test_blocks_by_id_prefers_the_active_revision_with_one_select(book) -> None:
    (shared,) = share(book, 1)

    with book.database.immediate_session() as session:
        with statements(book.database) as captured:
            found = plan_blocks.blocks_by_id(session, [shared])
        assert found[shared].plan_revision_id == book.second
        assert len(captured) == 1 and captured[0].startswith("select")
        assert plan_blocks.listing_revisions(session, [shared]) == {shared: book.second}

    # A block only an older revision lists comes back as that revision lists it.
    with book.database.snapshot_session() as session:
        older = plan_blocks.blocks_by_id(session, [book.first_ids[0]])
        assert older[book.first_ids[0]].plan_revision_id == book.first
        assert plan_blocks.listing_revisions(session, [book.first_ids[0]]) == {
            book.first_ids[0]: book.first
        }


def test_a_start_runs_a_shared_block_without_a_successor(book) -> None:
    (shared,) = share(book, 1)
    service = generation(book)

    prepared = service.prepare_start(book.session_id, segment_ids=[shared])
    with book.database.immediate_session() as session:
        started = service.start_in_session(session, book.session_id, prepared=prepared)

    assert prepared["requested_segment_ids"] == [shared]
    with book.database.snapshot_session() as session:
        run = session.get(m.GenerationRun, started["id"])
        assert run is not None
        assert run.settings_snapshot_json["generation_request_segment_ids"] == [shared]
        assert plan_blocks.block_in_revision(session, book.first, shared) is not None
        assert plan_blocks.block_in_revision(session, book.second, shared) is not None
        assert (
            session.execute(
                select(func.count()).select_from(generation_block_parents_table)
            ).scalar()
            == 0
        )
