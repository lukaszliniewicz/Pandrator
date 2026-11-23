"""Missing-only and stale-only starts list the takes they keep.

The write transaction used to copy every preserved take into the new run: a
deactivation of the source and an insert of the copy per take, 5,000 take rows
on a fully rendered 5,000-block book. The run lists the takes it keeps now, one
row per kept block and one INSERT executemany, and no take is inserted,
activated or deactivated. These tests pin the list and the untouched take
table, and count statements; never time.
"""

from __future__ import annotations

import unittest
from contextlib import contextmanager
from typing import Any

from sqlalchemy import event, select

from pandrator.web import plan_blocks, workspace
from pandrator.web.models import (
    AudioTake,
    GenerationRun,
    generation_run_takes_table,
)
from pandrator.web.workspace import RevisionConflict
from tests import test_generation_missing_only as missing_tests


class Statements:
    def __init__(self) -> None:
        self.items: list[str] = []

    def audio_writes(self) -> int:
        return sum(
            1 for text in self.items
            if text.lstrip().upper().split()[0] in {"INSERT", "UPDATE", "DELETE"}
            and "audio_takes" in text.split("(")[0]
        )

    def list_inserts(self) -> int:
        return sum(
            1 for text in self.items
            if text.lstrip().upper().startswith("INSERT")
            and "generation_run_takes" in text
        )


class PreservedTakeListTests(unittest.TestCase):
    setUp = missing_tests.GenerationMissingOnlyTests.setUp
    _override = staticmethod(missing_tests.GenerationMissingOnlyTests._override)
    _create_case = missing_tests.GenerationMissingOnlyTests._create_case
    _resolved = missing_tests.GenerationMissingOnlyTests._resolved
    _wave_path = missing_tests.GenerationMissingOnlyTests._wave_path
    _seed_completed = missing_tests.GenerationMissingOnlyTests._seed_completed

    @contextmanager
    def _statements(self):
        recorded = Statements()

        def record(_connection, _cursor, statement, _parameters, _context, _many):
            recorded.items.append(statement)

        engine = self.database.engine
        event.listen(engine, "before_cursor_execute", record)
        try:
            yield recorded
        finally:
            event.remove(engine, "before_cursor_execute", record)

    def _case(self, preserved: int, missing: int) -> tuple[str, list[str], dict[str, str]]:
        """A book of these blocks with a completed take on the first ones."""
        session_id, _revision, ids = self._create_case(
            texts=[f"Block number {index}." for index in range(preserved + missing)],
        )
        sources = self._seed_completed(session_id, ids[:preserved], self._override())
        return session_id, ids, sources

    def _take_rows(self, ids: list[str]) -> list[tuple[Any, ...]]:
        """Every take of these blocks, as stored: nothing is rewritten."""
        with self.database.session() as session:
            return sorted(
                (
                    take.id,
                    take.generation_segment_id,
                    take.artifact_id,
                    take.parent_take_id,
                    take.kind,
                    take.status,
                    take.is_active,
                    take.revision,
                )
                for take in session.scalars(
                    select(AudioTake).where(AudioTake.generation_segment_id.in_(ids))
                )
            )

    def _listed(self, run_id: str) -> list[tuple[str, str]]:
        with self.database.session() as session:
            return sorted(
                session.execute(
                    select(
                        generation_run_takes_table.c.block_id,
                        generation_run_takes_table.c.take_id,
                    ).where(generation_run_takes_table.c.run_id == run_id)
                ).tuples()
            )

    def _start(self, session_id: str, **mode: bool) -> dict[str, Any]:
        return self.generation.start(session_id, run_override=self._override(), **mode)

    def _check_listed(self, **mode: bool) -> None:
        session_id, ids, sources = self._case(preserved=5, missing=2)
        self.assertEqual(5, len(sources))
        # Distinct source values, so the list names the take that was kept
        # rather than matching by accident.
        self._vary_sources(ids)
        before = self._take_rows(ids)
        run = self._start(session_id, **mode)
        self.assertEqual(before, self._take_rows(ids))
        self.assertEqual(sorted(sources.items()), self._listed(run["id"]))

    def _vary_sources(self, ids: list[str]) -> None:
        """Give each preserved take its own kind, settings hash and duration."""
        position = {segment_id: index for index, segment_id in enumerate(ids)}
        with self.database.session() as session:
            for take in session.scalars(
                select(AudioTake).where(AudioTake.generation_segment_id.in_(ids))
            ):
                index = position[take.generation_segment_id]
                take.kind = "rvc" if index % 2 else "tts"
                take.settings_hash = f"settings-{index}"
                take.duration_ms = 1000 + index

    def test_missing_only_lists_every_preserved_take_once(self):
        self._check_listed(missing_only=True)

    def test_stale_only_lists_every_preserved_take_once(self):
        self._check_listed(stale_only=True)

    def test_listing_a_take_leaves_the_run_with_no_take_of_its_own(self):
        session_id, ids, sources = self._case(preserved=3, missing=1)
        run = self._start(session_id, missing_only=True)
        with self.database.session() as session:
            own = list(
                session.scalars(
                    select(AudioTake).where(AudioTake.generation_run_id == run["id"])
                )
            )
        self.assertEqual([], own)
        self.assertEqual(3, len(sources))

    def test_the_list_is_one_insert_however_many_takes(self):
        counts = []
        for preserved in (3, 9):
            session_id, ids, _sources = self._case(preserved=preserved, missing=1)
            with self._statements() as statements:
                run = self._start(session_id, missing_only=True)
            counts.append(
                (
                    statements.audio_writes(),
                    statements.list_inserts(),
                    len(self._listed(run["id"])),
                )
            )
        # No write to a take at all, one INSERT executemany for the list, one
        # row per kept block: the same whether three blocks are kept or nine.
        self.assertEqual([(0, 1, 3), (0, 1, 9)], counts)

    def test_no_list_rows_when_nothing_is_preserved(self):
        session_id, _ids, sources = self._case(preserved=0, missing=3)
        self.assertEqual({}, sources)
        with self._statements() as statements:
            run = self._start(session_id, missing_only=True)
        self.assertEqual([], self._listed(run["id"]))
        self.assertEqual((0, 0), (statements.audio_writes(), statements.list_inserts()))

    def test_a_take_missing_from_the_rechecked_state_conflicts(self):
        with self.database.session() as session, self.assertRaises(RevisionConflict):
            workspace._list_preserved_takes(
                session, run_id="run", plan_revision_id="revision",
                preserved_items={"segment": "take"},
                row_state={"segments": {}, "actives": {}, "artifacts": {}},
                missing_only=True, identities={},
            )
        with self.database.session() as session, self.assertRaises(RevisionConflict):
            workspace._list_preserved_takes(
                session, run_id="run", plan_revision_id="revision",
                preserved_items={"segment": "take"},
                row_state=None, missing_only=True, identities={},
            )

    def _rechecked_state(self, preserved: int = 2):
        """A started-like transaction's inputs: the row state and preserved takes."""
        from pandrator.web.generation_selection import collect_row_state

        session_id, ids = self._case(preserved=preserved, missing=1)[:2]
        with self.database.session() as session:
            revision_id = plan_blocks.block_by_id(session, ids[0]).plan_revision_id
            state = collect_row_state(session, revision_id)
        preserved_items = {
            segment_id: state["actives"][segment_id][0]["id"] for segment_id in ids[:preserved]
        }
        return session_id, revision_id, state, preserved_items

    def _list_for(
        self, session_id, revision_id, state, preserved_items, *,
        plan_revision_id=None, missing_only=True, identities=None,
    ):
        with self.database.session() as session:
            run = GenerationRun(
                session_id=session_id,
                plan_revision_id=revision_id,
                sequence_number=99,
                status="queued",
            )
            session.add(run)
            session.flush()
            workspace._list_preserved_takes(
                session, run_id=run.id, plan_revision_id=plan_revision_id or revision_id,
                preserved_items=preserved_items, row_state=state,
                missing_only=missing_only, identities=identities or {},
            )
            session.rollback()

    def test_the_rechecked_state_itself_lists_without_conflict(self):
        session_id, revision_id, state, preserved_items = self._rechecked_state()
        self._list_for(session_id, revision_id, state, preserved_items)

    def test_an_active_take_with_another_artifact_conflicts(self):
        session_id, revision_id, state, preserved_items = self._rechecked_state()
        segment_id = next(iter(preserved_items))
        state["actives"][segment_id][0]["artifact_id"] = "another-artifact"
        with self.assertRaises(RevisionConflict):
            self._list_for(session_id, revision_id, state, preserved_items)

    def test_a_deleted_artifact_conflicts(self):
        session_id, revision_id, state, preserved_items = self._rechecked_state()
        segment_id = next(iter(preserved_items))
        artifact_id = state["actives"][segment_id][0]["artifact_id"]
        state["artifacts"][artifact_id] = {**state["artifacts"][artifact_id], "state": "deleted"}
        with self.assertRaises(RevisionConflict):
            self._list_for(session_id, revision_id, state, preserved_items)

    def test_a_take_of_another_revision_conflicts(self):
        session_id, revision_id, state, preserved_items = self._rechecked_state()
        with self.assertRaises(RevisionConflict):
            self._list_for(
                session_id, revision_id, state, preserved_items,
                plan_revision_id="another-revision",
            )

    def test_a_stale_only_take_whose_identity_no_longer_matches_conflicts(self):
        session_id, revision_id, state, preserved_items = self._rechecked_state()
        identities = {segment_id: {"settings_hash": "not-this"} for segment_id in preserved_items}
        with self.assertRaises(RevisionConflict):
            self._list_for(
                session_id, revision_id, state, preserved_items,
                missing_only=False, identities=identities,
            )


if __name__ == "__main__":
    unittest.main()
