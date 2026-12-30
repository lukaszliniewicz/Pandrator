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

from pandrator.web.cast import plan_blocks
from pandrator.web.db.models import (
    Artifact,
    AudioTake,
    GenerationRun,
    Job,
    generation_run_takes_table,
)
from pandrator.web.generation import generation_service
from pandrator.web.settings.settings_policy import RevisionConflict
from tests import test_generation_missing_only as missing_tests


class Statements:
    def __init__(self) -> None:
        self.items: list[str] = []

    def audio_writes(self) -> int:
        return sum(
            1
            for text in self.items
            if text.lstrip().upper().split()[0] in {"INSERT", "UPDATE", "DELETE"}
            and "audio_takes" in text.split("(")[0]
        )

    def list_inserts(self) -> int:
        return sum(
            1
            for text in self.items
            if text.lstrip().upper().startswith("INSERT") and "generation_run_takes" in text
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
                )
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
                session.scalars(select(AudioTake).where(AudioTake.generation_run_id == run["id"]))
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
            generation_service._list_preserved_takes(
                session,
                run_id="run",
                plan_revision_id="revision",
                preserved_items={"segment": "take"},
                row_state={"segments": {}, "actives": {}, "artifacts": {}},
                missing_only=True,
                judged={},
            )
        with self.database.session() as session, self.assertRaises(RevisionConflict):
            generation_service._list_preserved_takes(
                session,
                run_id="run",
                plan_revision_id="revision",
                preserved_items={"segment": "take"},
                row_state=None,
                missing_only=True,
                judged={},
            )

    def _rechecked_state(self, preserved: int = 2):
        """A started-like transaction's inputs: the row state and preserved takes."""
        from pandrator.web.generation.generation_selection import collect_row_state

        session_id, ids = self._case(preserved=preserved, missing=1)[:2]
        with self.database.session() as session:
            revision_id = plan_blocks.block_by_id(session, ids[0]).plan_revision_id
            state = collect_row_state(session, revision_id)
        preserved_items = {
            segment_id: state["actives"][segment_id][0]["id"] for segment_id in ids[:preserved]
        }
        return session_id, revision_id, state, preserved_items

    def _list_for(
        self,
        session_id,
        revision_id,
        state,
        preserved_items,
        *,
        plan_revision_id=None,
        missing_only=True,
        judged=None,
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
            generation_service._list_preserved_takes(
                session,
                run_id=run.id,
                plan_revision_id=plan_revision_id or revision_id,
                preserved_items=preserved_items,
                row_state=state,
                missing_only=missing_only,
                judged=judged or {},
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
                session_id,
                revision_id,
                state,
                preserved_items,
                plan_revision_id="another-revision",
            )

    def _judged_fingerprints(self, preserved_items: dict[str, str]) -> dict[str, str]:
        """The fingerprints the stale selection hands over for these takes."""
        from pandrator.web.generation.generation_selection import stored_identity_fingerprint

        with self.database.session() as session:
            return {
                segment_id: stored_identity_fingerprint(
                    session.get_one(
                        Artifact, session.get_one(AudioTake, take_id).artifact_id
                    ).metadata_json
                )
                for segment_id, take_id in preserved_items.items()
            }

    def _distinct_identities(self, preserved_items: dict[str, str]) -> None:
        """Give each kept take its own stored identity, so equality is no accident.

        ``_seed_completed`` records the same identity on every artifact: the
        identity covers settings, voice and performance, not the text. The
        marker sits beside those fields, so nothing about reuse changes.
        """
        from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY

        with self.database.immediate_session() as session:
            for index, take_id in enumerate(preserved_items.values()):
                artifact = session.get_one(
                    Artifact, session.get_one(AudioTake, take_id).artifact_id
                )
                metadata = dict(artifact.metadata_json or {})
                artifact.metadata_json = {
                    **metadata,
                    IDENTITY_KEY: {
                        **metadata[IDENTITY_KEY],
                        "test_marker": f"identity-{index}",
                    },
                }

    def test_the_fingerprints_the_selection_judged_list_without_conflict(self):
        session_id, revision_id, state, preserved_items = self._rechecked_state()
        self._distinct_identities(preserved_items)
        judged = self._judged_fingerprints(preserved_items)
        # Distinct stored identities, so the equality is not an accident.
        self.assertEqual(len(preserved_items), len(set(judged.values())))
        self._list_for(
            session_id,
            revision_id,
            state,
            preserved_items,
            missing_only=False,
            judged=judged,
        )

    def test_one_wrong_fingerprint_conflicts(self):
        session_id, revision_id, state, preserved_items = self._rechecked_state()
        judged = self._judged_fingerprints(preserved_items)
        judged[next(iter(judged))] = "a" * 64
        with self.assertRaisesRegex(RevisionConflict, "A reusable take changed"):
            self._list_for(
                session_id,
                revision_id,
                state,
                preserved_items,
                missing_only=False,
                judged=judged,
            )

    def test_a_block_missing_from_the_judged_fingerprints_conflicts(self):
        session_id, revision_id, state, preserved_items = self._rechecked_state()
        judged = self._judged_fingerprints(preserved_items)
        judged.pop(next(iter(judged)))
        with self.assertRaisesRegex(RevisionConflict, "A reusable take changed"):
            self._list_for(
                session_id,
                revision_id,
                state,
                preserved_items,
                missing_only=False,
                judged=judged,
            )

    def _rewrite_stored_identity(self, take_id: str) -> None:
        from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY

        with self.database.immediate_session() as session:
            artifact = session.get_one(Artifact, session.get_one(AudioTake, take_id).artifact_id)
            metadata = dict(artifact.metadata_json or {})
            artifact.metadata_json = {
                **metadata,
                IDENTITY_KEY: {**metadata[IDENTITY_KEY], "settings_hash": "changed-on-purpose"},
            }

    def _runs(self, session_id: str) -> int:
        with self.database.session() as session:
            return len(
                list(
                    session.scalars(
                        select(GenerationRun.id).where(GenerationRun.session_id == session_id)
                    )
                )
            )

    def test_a_kept_take_whose_stored_identity_changes_between_the_steps_does_not_start(self):
        session_id, ids = self._case(preserved=2, missing=1)[:2]
        prepared = self.generation.prepare_start(
            session_id, run_override=self._override(), stale_only=True
        )
        try:
            self.assertEqual([ids[2]], prepared["requested_segment_ids"])
            self._rewrite_stored_identity(prepared["reusable_take_ids"][ids[1]])
            with (
                self.assertRaisesRegex(RevisionConflict, "A reusable take changed"),
                self.database.immediate_session() as session,
            ):
                self.generation.start_in_session(session, session_id, prepared=prepared)
            self.assertEqual(0, self._runs(session_id))
        finally:
            self.generation.cleanup_prepared_start(prepared)
        # Its control, without the rewrite, starts.
        session_id, ids = self._case(preserved=2, missing=1)[:2]
        prepared = self.generation.prepare_start(
            session_id, run_override=self._override(), stale_only=True
        )
        try:
            with self.database.immediate_session() as session:
                started = self.generation.start_in_session(session, session_id, prepared=prepared)
        finally:
            self.generation.cleanup_prepared_start(prepared)
        self.assertEqual(1, self._runs(session_id))
        with self.database.session() as session:
            job = session.get_one(Job, started["job_id"])
            self.assertEqual([ids[2]], job.payload_json["segment_ids"])


if __name__ == "__main__":
    unittest.main()
