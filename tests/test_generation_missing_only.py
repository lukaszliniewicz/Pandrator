"""Regression coverage for safe missing-only generation (issue 117)."""

import json
import tempfile
import threading
import unittest
import uuid
import wave
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

from sqlalchemy import func, select

from pandrator.logic.dubbing.passage_regroup import (
    select_second_pass,
    selection_is_partial,
)
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.cast import plan_blocks
from pandrator.web.db.models import (
    Artifact,
    AudioTake,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    Job,
    OutputAssembly,
    SessionRecord,
    generation_run_takes_table,
    utcnow,
)
from pandrator.web.exports.output_assembly import expected_output_assembly_snapshot
from pandrator.web.generation.generation_operations import get_generation_run_coverage
from pandrator.web.generation.generation_run_selection import resolve_generation_run_take_ids
from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY
from pandrator.web.providers.tts_providers import TtsCapabilities
from pandrator.web.sessions.session_purge import SessionPurgeService
from pandrator.web.settings.settings_policy import RevisionConflict, stable_hash
from tests.web_test_support import assemblies_of


class GenerationMissingOnlyTests(unittest.TestCase):
    def test_missing_plan_rejects_automatic_start_without_queued_jobs(self):
        session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "missing-plan-contract", "workflow_kind": "audiobook"},
            headers=self.headers,
        ).get_json()["id"]
        with self.database.session() as session:
            before_jobs = session.scalar(select(func.count()).select_from(Job))
        for options, message in (
            ({"missing_only": True}, "There are no missing speech blocks to generate."),
            ({"stale_only": True}, "There are no missing or stale speech blocks to generate."),
        ):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                self.generation.start(session_id, run_override=self._override(), **options)
        with self.assertRaises(RevisionConflict):
            self.generation.start(
                session_id,
                run_override=self._override(),
                expected_selection_hash="outdated-selection",
            )
        with self.database.session() as session:
            self.assertEqual(before_jobs, session.scalar(select(func.count()).select_from(Job)))
            self.assertEqual(
                0,
                session.scalar(
                    select(func.count())
                    .select_from(GenerationRun)
                    .where(GenerationRun.session_id == session_id)
                ),
            )

    def test_segment_null_rejection_and_mixed_field_update_preserve_contract(self):
        _session_id, _revision, ids = self._create_case(texts=["Original"])
        with self.database.session() as session:
            original = plan_blocks.block_by_id(session, ids[0])
            revision = original.revision
            original_silence = original.silence_after_ms
        headers = {**self.headers, "If-Match": f'"{revision}"'}
        response = self.client.patch(
            f"/api/v1/generation-segments/{ids[0]}",
            json={"text": "Changed", "node_kind": None},
            headers=headers,
        )
        self.assertEqual(422, response.status_code)
        self.assertEqual("node_kind cannot be null.", response.get_json()["error"]["message"])
        with self.database.session() as session:
            unchanged = plan_blocks.block_by_id(session, ids[0])
            self.assertEqual(
                ("Original", revision, original_silence),
                (unchanged.text, unchanged.revision, unchanged.silence_after_ms),
            )
        response = self.client.patch(
            f"/api/v1/generation-segments/{ids[0]}",
            json={"text": " Changed ", "optimized_text": " Spoken ", "silence_after_ms": 250},
            headers=headers,
        )
        self.assertEqual(200, response.status_code, response.get_json())
        with self.database.session() as session:
            changed = plan_blocks.block_by_id(session, ids[0])
            self.assertEqual(
                ("Changed", "Spoken", 250, revision + 1),
                (changed.text, changed.optimized_text, changed.silence_after_ms, changed.revision),
            )

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
        )
        self.client = self.app.test_client()
        self.headers = {
            "X-CSRF-Token": self.client.post(
                "/api/v1/auth/bootstrap", json={"token": token}
            ).get_json()["csrf_token"]
        }
        self.services = self.app.extensions["pandrator"]
        self.database = self.services["database"]
        self.generation = self.services["generation"]
        self.handlers = self.services["workflow_handlers"]
        self.addCleanup(self.database.dispose)

    @staticmethod
    def _override(**tts):
        return {
            "tts": {
                "service": "openai",
                "model": "model-a",
                "voice": "voice-a",
                "language": "en",
                "temperature": 0.75,
                "speed": 1.0,
                "tts_batch_size": 1,
                **tts,
            }
        }

    def _create_case(self, texts=None, name="missing-only"):
        created = self.client.post(
            "/api/v1/sessions",
            json={
                "name": f"{name} {uuid.uuid4().hex[:8]}",
                "workflow_kind": "audiobook",
            },
            headers=self.headers,
        )
        self.assertEqual(201, created.status_code, created.get_json())
        session_id = created.get_json()["id"]
        plan = self.generation.create_plan(
            session_id,
            source_revision_id=None,
            settings={},
            segments=[{"text": text} for text in (texts or ["One", "Two", "Three", "Four"])],
        )
        with self.database.session() as session:
            ids = list(
                session.scalars(
                    select(GenerationSegment.id)
                    .where(GenerationSegment.plan_revision_id == plan["active_revision_id"])
                    .order_by(GenerationSegment.ordinal)
                )
            )
        return session_id, plan["active_revision_id"], ids

    def _resolved(self, session_id, override):
        snapshot, _ = self.services["workspace_settings"].resolve(session_id, run_override=override)
        return snapshot

    def _wave_path(self, label):
        directory = self.services["paths"].uploads / "generation-missing-only"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{label}-{uuid.uuid4().hex}.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\x00\x00" * 1600)
        return path

    def _seed_completed(self, session_id, segment_ids, override, *, include_identity=True):
        from pandrator.web.plans.generation_audio_identity import AudioIdentityContext

        snapshot = self._resolved(session_id, override)
        with self.database.session() as session:
            context = AudioIdentityContext(session, snapshot)
            expected = {
                segment.id: context.for_segment(segment)
                for segment in session.scalars(
                    select(GenerationSegment).where(GenerationSegment.id.in_(segment_ids))
                )
            }
        take_ids = {}
        for segment_id in segment_ids:
            metadata = {IDENTITY_KEY: expected[segment_id]} if include_identity else {}
            artifact = self.services["artifacts"].register(
                self._wave_path(segment_id),
                kind="audio",
                role="generation_take",
                session_id=session_id,
                metadata=metadata,
            )
            with self.database.session() as session:
                segment = plan_blocks.block_by_id(session, segment_id)
                segment.status = "completed"
                take = AudioTake(
                    generation_segment_id=segment_id,
                    artifact_id=artifact.id,
                    status="completed",
                    is_active=True,
                    duration_ms=100,
                )
                session.add(take)
                session.flush()
                take_ids[segment_id] = take.id
        return take_ids

    def _segment_revision(self, segment_id):
        with self.database.session() as session:
            return plan_blocks.block_by_id(session, segment_id).revision

    def _job_payload(self, job_id):
        with self.database.session() as session:
            return dict(session.get(Job, job_id).payload_json or {})

    def _counts(self, session_id):
        with self.database.session() as session:
            runs = int(
                session.scalar(
                    select(func.count())
                    .select_from(GenerationRun)
                    .where(GenerationRun.session_id == session_id)
                )
                or 0
            )
            jobs = int(session.scalar(select(func.count()).select_from(Job)) or 0)
        return runs, jobs

    # --- selection semantics ---

    def test_many_completed_one_failed_generates_only_failed(self):
        session_id, _revision, segment_ids = self._create_case()
        self._seed_completed(session_id, segment_ids[:-1], self._override())
        with self.database.session() as session:
            failed = plan_blocks.block_by_id(session, segment_ids[-1])
            failed.status = "failed"

        preview = self.client.post(
            f"/api/v1/sessions/{session_id}/generation-runs/preview",
            json={"missing_only": True, "run_override": self._override()},
            headers=self.headers,
        )
        self.assertEqual(200, preview.status_code, preview.get_json())
        body = preview.get_json()
        self.assertEqual("missing", body["mode"])
        self.assertEqual(4, body["total_count"])
        self.assertEqual(1, body["generate_count"])
        self.assertEqual(3, body["preserve_count"])
        self.assertEqual(0, body["replace_count"])
        self.assertEqual(1, body["missing_count"])
        self.assertEqual(1, body["reasons"]["missing_audio"])

        result = self.generation.start(
            session_id,
            run_override=self._override(),
            missing_only=True,
            expected_selection_hash=body["selection_hash"],
        )
        self.assertEqual([segment_ids[-1]], self._job_payload(result["job_id"])["segment_ids"])

    def test_edited_block_reports_replacement_not_missing(self):
        session_id, _revision, segment_ids = self._create_case(texts=["Keep", "Edit me"])
        old_takes = self._seed_completed(session_id, segment_ids, self._override())
        self.generation.update_segment(
            segment_ids[1],
            self._segment_revision(segment_ids[1]),
            {"text": "Edited text"},
        )
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_ids[1])
            take = session.get(AudioTake, old_takes[segment_ids[1]])
            self.assertEqual("stale", segment.status)
            self.assertEqual("stale", take.status)

        body = self.generation.preview_selection(
            session_id, run_override=self._override(), missing_only=True
        )
        self.assertEqual(1, body["generate_count"])
        self.assertEqual(1, body["preserve_count"])
        self.assertEqual(1, body["replace_count"])
        self.assertEqual(0, body["missing_count"])
        self.assertEqual(1, body["reasons"]["edited_or_failed"])
        self.assertEqual(0, body["reasons"]["missing_audio"])

        result = self.generation.start(
            session_id,
            run_override=self._override(),
            missing_only=True,
            expected_selection_hash=body["selection_hash"],
        )
        self.assertEqual([segment_ids[1]], self._job_payload(result["job_id"])["segment_ids"])

    def test_unknown_identity_preserved_by_missing_regenerated_by_stale(self):
        session_id, _revision, segment_ids = self._create_case(texts=["Legacy"])
        self._seed_completed(session_id, segment_ids, self._override(), include_identity=False)

        missing = self.generation.preview_selection(
            session_id, run_override=self._override(), missing_only=True
        )
        self.assertEqual(0, missing["generate_count"])
        self.assertEqual(1, missing["preserve_count"])
        self.assertIn("blocked_reason", missing)

        stale = self.generation.preview_selection(
            session_id, run_override=self._override(), stale_only=True
        )
        self.assertEqual(1, stale["generate_count"])
        self.assertEqual(1, stale["reasons"]["identity_unknown"])

    def test_settings_change_preserved_by_missing_regenerated_by_stale(self):
        session_id, _revision, segment_ids = self._create_case(texts=["Stable"])
        self._seed_completed(session_id, segment_ids, self._override())

        missing = self.generation.preview_selection(
            session_id, run_override=self._override(voice="voice-b"), missing_only=True
        )
        self.assertEqual(0, missing["generate_count"])

        stale = self.generation.preview_selection(
            session_id, run_override=self._override(voice="voice-b"), stale_only=True
        )
        self.assertEqual(1, stale["generate_count"])
        self.assertEqual(1, stale["reasons"]["settings_changed"])

    def test_all_mode_uses_requested_bucket(self):
        session_id, _revision, segment_ids = self._create_case(texts=["A", "B"])
        self._seed_completed(session_id, segment_ids, self._override())
        body = self.generation.preview_selection(session_id, run_override=self._override())
        self.assertEqual("all", body["mode"])
        self.assertEqual(2, body["generate_count"])
        self.assertEqual(0, body["preserve_count"])
        self.assertEqual(2, body["reasons"]["requested"])
        self.assertEqual(0, body["reasons"]["identity_unknown"])

    def test_duplicate_active_rows_do_not_broaden_stale_selection(self):
        # A newer failed active take must not hide the older completed active
        # take: legacy semantics keep the row reusable.
        session_id, _revision, segment_ids = self._create_case(texts=["Dup", "Other"])
        takes = self._seed_completed(session_id, segment_ids[:1], self._override())
        with self.database.session() as session:
            old_take = session.get(AudioTake, takes[segment_ids[0]])
            old_take.created_at = utcnow() - timedelta(hours=1)
            newer = AudioTake(
                generation_segment_id=segment_ids[0],
                artifact_id=old_take.artifact_id,
                status="failed",
                is_active=True,
                duration_ms=50,
                created_at=utcnow(),
            )
            session.add(newer)

        stale = self.generation.preview_selection(
            session_id, run_override=self._override(), stale_only=True
        )
        self.assertEqual(1, stale["generate_count"])
        prepared = self.generation.prepare_start(
            session_id, run_override=self._override(), stale_only=True
        )
        self.assertEqual([segment_ids[1]], prepared["requested_segment_ids"])
        self.assertEqual(takes[segment_ids[0]], prepared["reusable_take_ids"][segment_ids[0]])

    # --- preview endpoint behaviour ---

    def test_preview_has_no_side_effects(self):
        session_id, revision_id, segment_ids = self._create_case()
        self._seed_completed(session_id, segment_ids[:1], self._override())
        before = self._counts(session_id)
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/generation-runs/preview",
            json={"missing_only": True, "run_override": self._override()},
            headers=self.headers,
        )
        self.assertEqual(200, response.status_code, response.get_json())
        body = response.get_json()
        self.assertEqual(revision_id, body["speech_plan_revision_id"])
        self.assertEqual(before, self._counts(session_id))
        with self.database.session() as session:
            from pandrator.web.db.models import GenerationPlan

            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == session_id)
            )
            self.assertEqual(revision_id, plan.active_revision_id)

    def test_preview_rejects_invalid_combinations(self):
        session_id, _revision, segment_ids = self._create_case()
        for payload in (
            {"stale_only": True, "missing_only": True},
            {"missing_only": True, "segment_ids": segment_ids[:1]},
            {"missing_only": True, "operation": "rvc"},
            {"stale_only": True, "operation": "regenerate"},
            {"segment_ids": segment_ids[:1]},
        ):
            response = self.client.post(
                f"/api/v1/sessions/{session_id}/generation-runs/preview",
                json=payload,
                headers=self.headers,
            )
            self.assertEqual(409, response.status_code, payload)

    def test_start_rejects_invalid_missing_combinations(self):
        session_id, _revision, segment_ids = self._create_case()
        with self.assertRaises(ValueError):
            self.generation.prepare_start(session_id, stale_only=True, missing_only=True)
        with self.assertRaises(ValueError):
            self.generation.prepare_start(
                session_id, missing_only=True, segment_ids=segment_ids[:1]
            )
        with self.assertRaises(ValueError):
            self.generation.prepare_start(session_id, missing_only=True, operation="rvc")

    # --- optimism guard ---

    def test_guarded_start_conflicts_after_take_mutation(self):
        session_id, _revision, segment_ids = self._create_case(texts=["A", "B"])
        body = self.generation.preview_selection(session_id, run_override=self._override())
        self._seed_completed(session_id, segment_ids[:1], self._override())
        with self.assertRaises(RevisionConflict):
            self.generation.prepare_start(
                session_id,
                run_override=self._override(),
                expected_selection_hash=body["selection_hash"],
            )
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/generation-runs",
            json={
                "run_override": self._override(),
                "expected_selection_hash": body["selection_hash"],
            },
            headers=self.headers,
        )
        self.assertEqual(409, response.status_code, response.get_json())

    def test_guarded_start_conflicts_after_settings_change(self):
        session_id, _revision, segment_ids = self._create_case(texts=["A"])
        self._seed_completed(session_id, segment_ids, self._override())
        body = self.generation.preview_selection(
            session_id, run_override=self._override(), stale_only=True
        )
        with self.assertRaises(RevisionConflict):
            self.generation.prepare_start(
                session_id,
                run_override=self._override(voice="voice-b"),
                stale_only=True,
                expected_selection_hash=body["selection_hash"],
            )

    def test_all_mode_guarded_start_conflicts_on_mutation(self):
        session_id, _revision, segment_ids = self._create_case(texts=["A", "B"])
        body = self.generation.preview_selection(session_id, run_override=self._override())
        self._seed_completed(session_id, segment_ids[:1], self._override())
        with self.assertRaises(RevisionConflict):
            self.generation.prepare_start(
                session_id,
                run_override=self._override(),
                expected_selection_hash=body["selection_hash"],
            )

    def test_second_start_with_same_hash_conflicts_once_queued(self):
        session_id, _revision, _segment_ids = self._create_case(texts=["A", "B"])
        body = self.generation.preview_selection(
            session_id, run_override=self._override(), missing_only=True
        )
        first = self.generation.start(
            session_id,
            run_override=self._override(),
            missing_only=True,
            expected_selection_hash=body["selection_hash"],
        )
        self.assertIn("id", first)
        with self.assertRaises(RevisionConflict):
            self.generation.prepare_start(
                session_id,
                run_override=self._override(),
                missing_only=True,
                expected_selection_hash=body["selection_hash"],
            )

    # --- the snapshot holds the identities the run compares ---

    def test_a_missing_only_start_freezes_whether_it_covers_the_whole_plan(self):
        whole_session, _revision, _segment_ids = self._create_case(name="whole-plan")
        whole = self.generation.start(
            whole_session, run_override=self._override(), missing_only=True
        )
        with self.database.session() as session:
            snapshot = session.get(GenerationRun, whole["id"]).settings_snapshot_json
        self.assertEqual("plan", snapshot["generation_selection_scope"])

        partial_session, _revision, segment_ids = self._create_case(name="partial")
        self._seed_completed(partial_session, [segment_ids[0]], self._override())
        partial = self.generation.start(
            partial_session, run_override=self._override(), missing_only=True
        )
        with self.database.session() as session:
            snapshot = session.get(GenerationRun, partial["id"]).settings_snapshot_json
        self.assertEqual("blocks", snapshot["generation_selection_scope"])

        # The Generate button's first start is stale-only (Refresh changed
        # audio); with nothing rendered it covers the whole plan too.
        fresh_session, _revision, _segment_ids = self._create_case(name="stale-fresh")
        fresh = self.generation.start(fresh_session, run_override=self._override(), stale_only=True)
        with self.database.session() as session:
            snapshot = session.get(GenerationRun, fresh["id"]).settings_snapshot_json
        self.assertEqual("plan", snapshot["generation_selection_scope"])

    def _start_missing_only(self, session_id):
        """Start a missing-only run; its id, scope and the run it completes."""
        started = self.generation.start(
            session_id, run_override=self._override(), missing_only=True
        )
        with self.database.session() as session:
            snapshot = session.get(GenerationRun, started["id"]).settings_snapshot_json
        return (
            started["id"],
            snapshot["generation_selection_scope"],
            snapshot.get("completes_generation_run_id"),
        )

    def _end_run(self, run_id, status):
        with self.database.session() as session:
            run = session.get(GenerationRun, run_id)
            run.status = status
            job = session.get(Job, run.job_id)
            job.status = "succeeded"

    def test_a_run_started_from_a_completion_is_not_one_itself(self):
        session_id, _revision, segment_ids = self._create_case(name="again")
        first = self.generation.start(session_id, run_override=self._override())
        self._end_run(first["id"], "paused")
        self._seed_completed(session_id, segment_ids[:2], self._override())
        self._back_to_ready(segment_ids[2:])
        second, _scope, completes = self._start_missing_only(session_id)
        self.assertEqual(first["id"], completes)
        self._end_run(second, "completed")
        again = self.generation.start(
            session_id,
            segment_ids=[segment_ids[0]],
            operation="regenerate",
            generation_run_id=second,
        )
        with self.database.session() as session:
            snapshot = session.get(GenerationRun, again["id"]).settings_snapshot_json
        self.assertEqual("blocks", snapshot["generation_selection_scope"])
        self.assertNotIn("completes_generation_run_id", snapshot)

    def test_a_missing_only_start_records_the_interrupted_run_it_completes(self):
        for status in ("paused", "canceled", "failed", "partial"):
            with self.subTest(status=status):
                session_id, _revision, segment_ids = self._create_case(name=status)
                first = self.generation.start(session_id, run_override=self._override())
                self._end_run(first["id"], status)
                self._seed_completed(session_id, segment_ids[:2], self._override())
                self._back_to_ready(segment_ids[2:])
                second, scope, completes = self._start_missing_only(session_id)
                self.assertEqual(("completion", first["id"]), (scope, completes))

                # Stopped again, the next one still completes the first run.
                self._end_run(second, "failed")
                self._seed_completed(session_id, [segment_ids[2]], self._override())
                self._back_to_ready([segment_ids[3]])
                third, scope, completes = self._start_missing_only(session_id)
                self.assertEqual(("completion", first["id"]), (scope, completes))

                # Once it is complete, a missing block was changed since.
                self._end_run(third, "completed")
                _fourth, scope, completes = self._start_missing_only(session_id)
                self.assertEqual(("blocks", None), (scope, completes))

    def test_a_workflow_run_takes_the_whole_plan_scope_and_is_completed_with_timing_repair(self):
        created = self.client.post(
            "/api/v1/sessions",
            json={
                "name": f"workflow completion {uuid.uuid4().hex[:8]}",
                "workflow_kind": "voiceover",
            },
            headers=self.headers,
        )
        self.assertEqual(201, created.status_code, created.get_json())
        session_id = created.get_json()["id"]
        source_path = self.services["paths"].uploads / f"workflow-{uuid.uuid4().hex}.json"
        source_path.write_text(json.dumps([{"text": "One."}, {"text": "Two."}]), encoding="utf-8")
        source = self.services["artifacts"].register(
            source_path, kind="json", role="prepared_text", session_id=session_id
        )
        override = self._override(speech_block_early_repair_enabled=True)
        with patch.object(self.handlers, "run_generation", return_value={"status": "completed"}):
            self.handlers._run_reviewable_generation(
                {
                    "session_id": session_id,
                    "source_artifact_id": source.id,
                    "settings": {
                        "service": "XTTS",
                        "llm_tts_optimization": False,
                    },
                },
                lambda *_args: None,
                threading.Event(),
            )
        with self.database.session() as session:
            run = session.scalar(
                select(GenerationRun).where(GenerationRun.session_id == session_id)
            )
            self.assertEqual("plan", run.settings_snapshot_json["generation_selection_scope"])
            run_id = run.id
            segment_ids = list(
                session.scalars(
                    select(GenerationSegment.id)
                    .where(GenerationSegment.plan_revision_id == run.plan_revision_id)
                    .order_by(GenerationSegment.ordinal)
                )
            )
            run.status = "failed"
        self.assertEqual(2, len(segment_ids))
        self._seed_completed(session_id, segment_ids[:1], override)
        started = self.generation.start(session_id, run_override=override, missing_only=True)
        with self.database.session() as session:
            completion = session.get(GenerationRun, started["id"])
            snapshot = dict(completion.settings_snapshot_json)
        self.assertEqual("completion", snapshot["generation_selection_scope"])
        self.assertEqual(run_id, snapshot["completes_generation_run_id"])
        self.assertEqual(
            "repair",
            select_second_pass(
                snapshot,
                operation="generate",
                has_selected_ids=selection_is_partial(snapshot, None),
                workflow_kind="voiceover",
            ),
        )

    def test_an_edit_between_the_two_runs_still_completes_the_interrupted_one(self):
        session_id, revision_id, segment_ids = self._create_case()
        first = self.generation.start(session_id, run_override=self._override())
        self._end_run(first["id"], "failed")
        self._seed_completed(session_id, segment_ids[:2], self._override())
        self._back_to_ready(segment_ids[2:])
        with self.database.session() as session:
            from pandrator.web.generation.generation_completion import interrupted_run_to_complete

            before = session.get(GenerationPlanRevision, revision_id)
            edited = GenerationPlanRevision(
                plan_id=before.plan_id,
                revision_number=before.revision_number + 1,
                parent_revision_id=before.id,
                content_hash="edited",
            )
            unrelated = GenerationPlanRevision(
                plan_id=before.plan_id,
                revision_number=before.revision_number + 2,
                content_hash="unrelated",
            )
            session.add_all([edited, unrelated])
            session.flush()
            self.assertEqual(
                first["id"], interrupted_run_to_complete(session, session_id, edited.id)
            )
            self.assertIsNone(interrupted_run_to_complete(session, session_id, unrelated.id))

    def test_a_chosen_block_voiced_in_between_leaves_the_rest_to_complete(self):
        session_id, _revision, segment_ids = self._create_case()
        first = self.generation.start(session_id, run_override=self._override())
        self._end_run(first["id"], "failed")
        self._seed_completed(session_id, segment_ids[:1], self._override())
        self._back_to_ready(segment_ids[1:])
        chosen = self.generation.start(
            session_id, run_override=self._override(), segment_ids=[segment_ids[1]]
        )
        self._end_run(chosen["id"], "completed")
        self._seed_completed(session_id, [segment_ids[1]], self._override())
        self._back_to_ready(segment_ids[2:])
        _second, scope, completes = self._start_missing_only(session_id)
        self.assertEqual(("completion", first["id"]), (scope, completes))

    def test_an_interrupted_partial_run_is_nothing_to_complete(self):
        session_id, _revision, segment_ids = self._create_case()
        self._seed_completed(session_id, segment_ids[:2], self._override())
        first, scope, _completes = self._start_missing_only(session_id)
        self.assertEqual("blocks", scope)
        self._end_run(first, "failed")
        self._back_to_ready(segment_ids[2:])
        _second, scope, completes = self._start_missing_only(session_id)
        self.assertEqual(("blocks", None), (scope, completes))

    def test_a_translation_refresh_start_is_pinned_to_its_plan(self):
        # The refresh prepares a stale-only start over every block, as the
        # Generate button does, but the run must not change the plan it pins.
        session_id, _revision, _segment_ids = self._create_case(name="refresh")
        prepared = self.generation.prepare_start(
            session_id, run_override=self._override(), stale_only=True
        )
        prepared["pinned_plan"] = True
        try:
            with self.database.immediate_session() as session:
                run = self.generation.start_in_session(
                    session, session_id, prepared=prepared, include_history=False
                )
        finally:
            self.generation.cleanup_prepared_start(prepared)
        with self.database.session() as session:
            snapshot = session.get(GenerationRun, run["id"]).settings_snapshot_json
        self.assertEqual("pinned", snapshot["generation_selection_scope"])
        with_repair = {**snapshot, "tts": {"speech_block_early_repair_enabled": True}}
        for scope, expected in (
            ("plan", "repair"),
            ("completion", "repair"),
            ("blocks", None),
            ("pinned", None),
        ):
            with self.subTest(scope=scope):
                frozen = {**with_repair, "generation_selection_scope": scope}
                self.assertEqual(
                    expected,
                    select_second_pass(
                        frozen,
                        operation="generate",
                        has_selected_ids=selection_is_partial(frozen, None),
                        workflow_kind="voiceover",
                    ),
                )

    def _late_character(self, session_id):
        from pandrator.web.cast.generation_controls import save_generation_controls

        with self.database.immediate_session() as edit:
            save_generation_controls(
                edit,
                session_id,
                expected_revision=0,
                characters=[{"id": "late", "display_name": "Late"}],
            )

    def _stale_case(self):
        session_id, _revision, segment_ids = self._create_case()
        self._seed_completed(session_id, segment_ids, self._override())
        self._back_to_ready([segment_ids[-1]])
        return session_id

    def test_a_cast_edit_around_the_selection_refuses_a_stale_start(self):
        """The guard is taken before the selection and compared at the freeze.

        The selection's session holds no read snapshot (SQLite's legacy mode
        does not BEGIN for SELECTs), so an edit can land before the selection
        reads, while it reads or after it; all three lie between the two
        guards. The two ends of that window are driven here.
        """
        import pandrator.web.generation.generation_selection as selection_module
        from pandrator.web.generation.generation_start_preparation import SNAPSHOT_GUARD_CONFLICT

        real = selection_module.compute_selection
        for when in ("before", "after"):
            with self.subTest(edit=when):
                session_id = self._stale_case()
                seen = []

                def then_edit(*args, _when=when, _session_id=session_id, _seen=seen, **kwargs):
                    if _when == "before":
                        self._late_character(_session_id)
                    selection = real(*args, **kwargs)
                    if _when == "after":
                        self._late_character(_session_id)
                    _seen.append(selection["mode"])
                    return selection

                with patch.object(selection_module, "compute_selection", then_edit):
                    with self.assertRaisesRegex(RevisionConflict, SNAPSHOT_GUARD_CONFLICT):
                        self.generation.prepare_start(
                            session_id, run_override=self._override(), stale_only=True
                        )
                self.assertEqual(["stale"], seen)

    def test_a_cast_edit_between_the_two_guards_refuses_a_stale_start(self):
        import pandrator.web.generation.generation_start_preparation as preparation
        from pandrator.web.generation.generation_start_preparation import SNAPSHOT_GUARD_CONFLICT

        session_id = self._stale_case()
        real = preparation.snapshot_guard
        calls = []

        def then_edit(session, *args, **kwargs):
            value = real(session, *args, **kwargs)
            if not calls:
                self._late_character(session_id)
            calls.append(value)
            return value

        with patch.object(preparation, "snapshot_guard", then_edit):
            with self.assertRaisesRegex(RevisionConflict, SNAPSHOT_GUARD_CONFLICT):
                self.generation.prepare_start(
                    session_id, run_override=self._override(), stale_only=True
                )
        # The selection's guard and the freeze's, and the edit between them.
        self.assertEqual(2, len(calls))
        self.assertNotEqual(calls[0], calls[1])
        # Its control, without the edit landing in between, prepares.
        prepared = self.generation.prepare_start(
            session_id, run_override=self._override(), stale_only=True
        )
        try:
            self.assertIsNotNone(prepared["selection_snapshot_guard"])
            self.assertEqual(prepared["selection_snapshot_guard"], prepared["snapshot_guard"])
        finally:
            self.generation.cleanup_prepared_start(prepared)

    def test_a_missing_only_start_takes_no_selection_guard(self):
        session_id, _revision, segment_ids = self._create_case()
        self._seed_completed(session_id, segment_ids[:-1], self._override())
        prepared = self.generation.prepare_start(
            session_id, run_override=self._override(), missing_only=True
        )
        try:
            self.assertIsNone(prepared["selection_snapshot_guard"])
            self.assertEqual({}, prepared["reusable_take_identities"])
        finally:
            self.generation.cleanup_prepared_start(prepared)

    def _stored_identities(self, run_id):
        with self.database.session() as session:
            return dict(
                (session.get(GenerationRun, run_id).settings_snapshot_json or {}).get(
                    "generation_audio_identities"
                )
                or {}
            )

    def test_a_missing_only_start_stores_the_identities_of_the_blocks_it_renders(self):
        session_id, revision_id, segment_ids = self._create_case()
        self._seed_completed(session_id, segment_ids[:-1], self._override())
        started = self.generation.start(
            session_id, run_override=self._override(), missing_only=True
        )
        stored = self._stored_identities(started["id"])
        self.assertEqual([segment_ids[-1]], list(stored))
        with self.database.session() as session:
            from pandrator.web.plans.generation_audio_identity import plan_audio_identities

            snapshot = dict(session.get(GenerationRun, started["id"]).settings_snapshot_json or {})
            whole = plan_audio_identities(session, revision_id, snapshot)
        self.assertEqual(segment_ids, list(whole))
        for segment_id, identity in stored.items():
            self.assertEqual(whole[segment_id], identity)

    def test_an_explicit_start_stores_the_identities_of_the_blocks_it_renders(self):
        session_id, revision_id, segment_ids = self._create_case()
        self._seed_completed(session_id, segment_ids, self._override())
        requested = [segment_ids[0], segment_ids[2]]
        started = self.generation.start(
            session_id, run_override=self._override(), segment_ids=requested
        )
        stored = self._stored_identities(started["id"])
        self.assertEqual(requested, list(stored))
        with self.database.session() as session:
            from pandrator.web.plans.generation_audio_identity import plan_audio_identities

            snapshot = dict(session.get(GenerationRun, started["id"]).settings_snapshot_json or {})
            whole = plan_audio_identities(session, revision_id, snapshot)
        self.assertEqual(segment_ids, list(whole))
        for segment_id, identity in stored.items():
            self.assertEqual(whole[segment_id], identity)

    def test_a_stale_only_start_stores_the_identities_of_the_blocks_it_renders(self):
        session_id, revision_id, segment_ids = self._create_case()
        self._seed_completed(session_id, segment_ids, self._override())
        self._back_to_ready([segment_ids[-1]])
        started = self.generation.start(session_id, run_override=self._override(), stale_only=True)
        self.assertEqual([segment_ids[-1]], self._job_payload(started["job_id"])["segment_ids"])
        stored = self._stored_identities(started["id"])
        self.assertEqual([segment_ids[-1]], list(stored))
        with self.database.session() as session:
            from pandrator.web.plans.generation_audio_identity import plan_audio_identities

            snapshot = dict(session.get(GenerationRun, started["id"]).settings_snapshot_json or {})
            whole = plan_audio_identities(session, revision_id, snapshot)
        self.assertEqual(segment_ids, list(whole))
        for segment_id, identity in stored.items():
            self.assertEqual(whole[segment_id], identity)

    def _distinct_stored_identities(self, take_ids) -> None:
        """Give each take's artifact its own identity, so equality is no accident.

        The marker sits beside the compared fields, so every blocked take stays
        reusable: the identity covers settings, voice and performance, and two
        takes of the same settings are otherwise identical.
        """
        from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY

        with self.database.immediate_session() as session:
            for index, take_id in enumerate(take_ids):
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

    def test_a_stale_selection_hands_over_the_fingerprints_it_judged(self):
        from pandrator.web.generation.generation_selection import (
            compute_selection,
            stored_identity_fingerprint,
        )

        session_id, revision_id, segment_ids = self._create_case()
        takes = self._seed_completed(session_id, segment_ids, self._override())
        self._back_to_ready([segment_ids[-1]])
        self._distinct_stored_identities([takes[sid] for sid in segment_ids[:3]])
        snapshot = self._resolved(session_id, self._override())
        with self.database.session() as session:
            stale = compute_selection(session, revision_id, snapshot, "stale")
            missing = compute_selection(session, revision_id, snapshot, "missing")
            expected = {
                segment_id: stored_identity_fingerprint(
                    session.get_one(
                        Artifact, session.get_one(AudioTake, take_id).artifact_id
                    ).metadata_json
                )
                for segment_id, take_id in stale["preserve_take_ids"].items()
            }
        self.assertEqual(segment_ids[:3], list(stale["preserve_take_ids"]))
        self.assertEqual(expected, stale["preserve_identity_fingerprints"])
        self.assertEqual(3, len(set(expected.values())))
        self.assertEqual({}, missing["preserve_identity_fingerprints"])
        preview = self.generation.preview_selection(
            session_id, run_override=self._override(), stale_only=True
        )
        self.assertNotIn("preserve_identity_fingerprints", preview)

    def test_stale_preview_skips_identity_for_blocks_without_a_take(self):
        from pandrator.web.generation.generation_selection import compute_selection

        session_id, revision_id, segment_ids = self._create_case(texts=["A", "B", "C"])
        snapshot = self._resolved(session_id, self._override())
        with patch(
            "pandrator.web.plans.generation_audio_identity.AudioIdentityContext.for_segment",
            side_effect=AssertionError("no take means no identity to compile"),
        ):
            with self.database.session() as session:
                selection = compute_selection(session, revision_id, snapshot, "stale")
        self.assertEqual(len(segment_ids), selection["generate_count"])
        self.assertEqual(len(segment_ids), selection["reasons"]["missing_audio"])
        self.assertEqual(0, selection["preserve_count"])

    def test_selection_hash_binds_cast_speaker_plan_and_saved_voice_references(self):
        from pandrator.web.cast.generation_controls import (
            get_generation_controls,
            save_generation_controls,
        )
        from pandrator.web.cast.project_speech_references import put_project_speech_reference
        from pandrator.web.db.models import PerformancePlan
        from pandrator.web.settings.settings_policy import RevisionConflict

        session_id, revision_id, _segment_ids = self._create_case(
            texts=["One", "Two"], name="spoken-state"
        )
        preview = self.generation.preview_selection(
            session_id, run_override=self._override(), stale_only=True
        )
        hash_before = preview["selection_hash"]

        def refused():
            with self.assertRaises(RevisionConflict):
                self.generation.prepare_start(
                    session_id,
                    run_override=self._override(),
                    stale_only=True,
                    expected_selection_hash=hash_before,
                )

        # (1) Another voice for a character.
        with self.database.immediate_session() as edit:
            controls = get_generation_controls(edit, session_id)
            save_generation_controls(
                edit,
                session_id,
                expected_revision=controls["revision"],
                cast={"narrator": {"voice": "Different voice"}},
            )
        refused()
        fresh = self.generation.preview_selection(
            session_id, run_override=self._override(), stale_only=True
        )
        hash_before = fresh["selection_hash"]

        # (2) The adopted speaker plan changes its entries.
        with self.database.immediate_session() as edit:
            edit.add(
                PerformancePlan(
                    session_id=session_id,
                    plan_revision_id=revision_id,
                    base_signature="spoken-state-signature",
                    settings_json={"performance_enabled": True},
                    status="adopted",
                    version=2,
                )
            )
        refused()
        fresh = self.generation.preview_selection(
            session_id, run_override=self._override(), stale_only=True
        )
        hash_before = fresh["selection_hash"]

        # (3) A saved voice reference is replaced.
        with self.database.immediate_session() as edit:
            put_project_speech_reference(
                edit,
                session_id,
                "cast:narrator",
                selector={"voice": "Referenced voice"},
                binding={
                    "adapter": "audio_cpp",
                    "model": "model",
                    "voice": "Referenced voice",
                    "display_name": "Referenced voice",
                },
                pin=None,
                expected_revision=0,
                authorization_guard=lambda _s: None,
            )
        refused()
        hash_before = self.generation.preview_selection(
            session_id, run_override=self._override(), stale_only=True
        )["selection_hash"]
        # An unrelated project's cast does not invalidate this preview.
        other_id, _, _ = self._create_case(texts=["Other book"], name="spoken-state-other")
        with self.database.immediate_session() as edit:
            save_generation_controls(
                edit,
                other_id,
                expected_revision=0,
                cast={"narrator": {"voice": "Somebody else"}},
            )
        accepted = self.generation.prepare_start(
            session_id,
            run_override=self._override(),
            stale_only=True,
            expected_selection_hash=hash_before,
        )
        self.assertTrue(accepted["requested_segment_ids"])

    def test_identity_context_stays_lazy_outside_stale_preview(self):
        session_id, _revision, segment_ids = self._create_case(texts=["A"])
        self._seed_completed(session_id, segment_ids, self._override())
        with patch(
            "pandrator.web.plans.generation_audio_identity.AudioIdentityContext",
            side_effect=AssertionError("must stay lazy"),
        ):
            missing = self.generation.preview_selection(
                session_id, run_override=self._override(), missing_only=True
            )
            full = self.generation.preview_selection(session_id, run_override=self._override())
        self.assertEqual(0, missing["generate_count"])
        self.assertEqual(1, full["generate_count"])
        stale = self.generation.preview_selection(
            session_id, run_override=self._override(), stale_only=True
        )
        self.assertEqual(0, stale["generate_count"])

    def test_guarded_full_with_no_rows_rejects_start(self):
        session_id, _revision, segment_ids = self._create_case(texts=["A", "B"])
        revisions = {}
        with self.database.session() as session:
            for segment_id in segment_ids:
                revisions[segment_id] = plan_blocks.block_by_id(session, segment_id).revision
        self.generation.update_segments(
            session_id,
            [
                {
                    "id": segment_id,
                    "revision": revisions[segment_id],
                    "changes": {"removed": True},
                }
                for segment_id in segment_ids
            ],
        )
        body = self.generation.preview_selection(session_id, run_override=self._override())
        self.assertEqual(0, body["total_count"])
        self.assertEqual(0, body["generate_count"])
        self.assertIn("blocked_reason", body)
        with self.assertRaises(ValueError):
            self.generation.prepare_start(
                session_id,
                run_override=self._override(),
                expected_selection_hash=body["selection_hash"],
            )
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/generation-runs",
            json={
                "run_override": self._override(),
                "expected_selection_hash": body["selection_hash"],
            },
            headers=self.headers,
        )
        self.assertEqual(409, response.status_code, response.get_json())

    def test_targeted_start_and_paused_resume_unchanged(self):
        session_id, _revision, segment_ids = self._create_case(texts=["A", "B"])
        full = self.generation.start(session_id, run_override=self._override())
        with self.database.session() as session:
            run = session.get(GenerationRun, full["id"])
            run.status = "paused"
            run.pause_requested = False
        resumed = self.generation.resume(full["id"])
        self.assertEqual("queued", resumed["status"])
        with self.database.session() as session:
            payload = dict(session.get(Job, resumed["job_id"]).payload_json or {})
        self.assertEqual("resume", payload["operation"])

        targeted = self.generation.start(
            session_id,
            run_override=self._override(),
            segment_ids=segment_ids[:1],
            generation_run_id=full["id"],
            operation="regenerate",
        )
        self.assertEqual(segment_ids[:1], self._job_payload(targeted["job_id"])["segment_ids"])

    # --- central acceptance: worker executes only the edited block ---

    def test_worker_synthesizes_only_edited_block_and_keeps_history(self):
        from pydub import AudioSegment

        texts = ["Alpha", "Bravo", "Charlie", "Delta"]
        session_id, _revision, segment_ids = self._create_case(texts=texts)
        base = self._override()
        # Legacy unknown-identity recording plus mismatched-identity recordings.
        self._seed_completed(session_id, segment_ids[:1], base, include_identity=False)
        self._seed_completed(session_id, segment_ids[1:3], base, include_identity=True)
        self._seed_completed(session_id, segment_ids[3:], base, include_identity=True)
        with self.database.session() as session:
            before_artifacts = {
                take.generation_segment_id: take.artifact_id
                for take in session.scalars(
                    select(AudioTake).where(
                        AudioTake.generation_segment_id.in_(segment_ids),
                        AudioTake.is_active.is_(True),
                    )
                )
            }
            before_metadata = {
                artifact_id: dict(session.get(Artifact, artifact_id).metadata_json or {})
                for artifact_id in before_artifacts.values()
            }
            old_take_ids = {
                take.generation_segment_id: take.id
                for take in session.scalars(
                    select(AudioTake).where(
                        AudioTake.generation_segment_id.in_(segment_ids),
                        AudioTake.is_active.is_(True),
                    )
                )
            }
        # New settings mismatch every stored identity; the edit marks one row stale.
        changed = self._override(voice="voice-b")
        self.generation.update_segment(
            segment_ids[2],
            self._segment_revision(segment_ids[2]),
            {"text": "Charlie edited"},
        )

        preview = self.generation.preview_selection(
            session_id, run_override=changed, missing_only=True
        )
        self.assertEqual(
            [segment_ids[2]],
            self.generation.prepare_start(
                session_id,
                run_override=changed,
                missing_only=True,
                expected_selection_hash=preview["selection_hash"],
            )["requested_segment_ids"],
        )
        started = self.generation.start(
            session_id,
            run_override=changed,
            missing_only=True,
            expected_selection_hash=preview["selection_hash"],
        )
        payload = self._job_payload(started["job_id"])
        self.assertEqual([segment_ids[2]], payload["segment_ids"])
        self.assertEqual("generate", payload["operation"])

        calls = []
        capabilities = TtsCapabilities(batch_synthesis=False, streaming_batch=False)

        def synthesize(text, _settings, **_kwargs):
            calls.append(text)
            return AudioSegment.silent(duration=20)

        with (
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=synthesize),
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=capabilities,
            ),
        ):
            finished = self.handlers.run_generation(
                {
                    "generation_run_id": started["id"],
                    "segment_ids": payload["segment_ids"],
                    "operation": payload["operation"],
                },
                lambda *_: None,
                threading.Event(),
            )
        self.assertEqual("completed", finished["status"])
        self.assertEqual(["Charlie edited"], calls)

        with self.database.session() as session:
            run_takes = list(
                session.scalars(
                    select(AudioTake).where(AudioTake.generation_run_id == started["id"])
                )
            )
            # Only the edited block was rendered; the run lists the others.
            self.assertEqual(
                [segment_ids[2]],
                [take.generation_segment_id for take in run_takes],
            )
            rendered = run_takes[0]
            self.assertEqual("completed", rendered.status)
            self.assertTrue(rendered.is_active)
            listed = dict(
                session.execute(
                    select(
                        generation_run_takes_table.c.block_id,
                        generation_run_takes_table.c.take_id,
                    ).where(generation_run_takes_table.c.run_id == started["id"])
                ).all()
            )
            # Preserved rows are the takes the blocks already had, listed.
            self.assertEqual(
                {
                    segment_id: old_take_ids[segment_id]
                    for segment_id in (segment_ids[0], segment_ids[1], segment_ids[3])
                },
                listed,
            )
            for take_id in listed.values():
                self.assertTrue(session.get(AudioTake, take_id).is_active)
            # The edited row got fresh audio.
            self.assertNotEqual(
                before_artifacts[segment_ids[2]],
                rendered.artifact_id,
            )
            # Old takes and artifacts survive untouched.
            for take_id in old_take_ids.values():
                self.assertIsNotNone(session.get(AudioTake, take_id))
            for artifact_id, metadata in before_metadata.items():
                artifact = session.get(Artifact, artifact_id)
                self.assertIsNotNone(artifact)
                self.assertNotEqual("deleted", artifact.state)
                if IDENTITY_KEY in metadata:
                    self.assertEqual(
                        metadata[IDENTITY_KEY],
                        (artifact.metadata_json or {}).get(IDENTITY_KEY),
                    )
            edited = plan_blocks.block_by_id(session, segment_ids[2])
            self.assertEqual("completed", edited.status)

    # --- what a run keeps, it lists ---

    def _render(self, started):
        """Run the queued generation job with the stubbed speech engine."""
        from pydub import AudioSegment

        payload = self._job_payload(started["job_id"])
        calls = []
        capabilities = TtsCapabilities(batch_synthesis=False, streaming_batch=False)

        def synthesize(text, _settings, **_kwargs):
            calls.append(text)
            return AudioSegment.silent(duration=20)

        with (
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=synthesize),
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=capabilities,
            ),
        ):
            finished = self.handlers.run_generation(
                {
                    "generation_run_id": started["id"],
                    "segment_ids": payload["segment_ids"],
                    "operation": payload["operation"],
                },
                lambda *_: None,
                threading.Event(),
            )
        # The queue settles the job when the handler returns; these tests call
        # the handler directly, so the row is settled here.
        with self.database.session() as session:
            job = session.get(Job, started["job_id"])
            if job is not None and job.status in {"queued", "running"}:
                job.status = "succeeded"
        return finished, calls

    def _listed(self, run_id):
        with self.database.session() as session:
            return sorted(
                session.execute(
                    select(
                        generation_run_takes_table.c.block_id,
                        generation_run_takes_table.c.take_id,
                    ).where(generation_run_takes_table.c.run_id == run_id)
                )
            )

    def _run_resolved(self, run_id, segment_ids):
        with self.database.session() as session:
            return resolve_generation_run_take_ids(
                session,
                session.get(GenerationRun, run_id),
                segment_ids=list(segment_ids),
            )

    def _back_to_ready(self, segment_ids):
        with self.database.session() as session:
            for segment_id in segment_ids:
                plan_blocks.block_by_id(session, segment_id).status = "ready"

    def _run_missing_only(self, session_id, source_ids, rendered_ids):
        """A missing-only start that keeps ``source_ids`` and renders the rest."""
        self._back_to_ready(rendered_ids)
        started = self.generation.start(
            session_id, run_override=self._override(), missing_only=True
        )
        self.assertEqual(rendered_ids, self._job_payload(started["job_id"])["segment_ids"])
        finished, calls = self._render(started)
        self.assertEqual("completed", finished["status"])
        self.assertEqual(len(rendered_ids), len(calls))
        self.assertEqual(
            sorted(self._kept(source_ids).items()),
            self._listed(started["id"]),
        )
        return started

    def _kept(self, segment_ids):
        with self.database.session() as session:
            return {
                take.generation_segment_id: take.id
                for take in session.scalars(
                    select(AudioTake).where(
                        AudioTake.generation_segment_id.in_(segment_ids),
                        AudioTake.is_active.is_(True),
                    )
                )
            }

    def test_a_missing_only_run_that_renders_some_blocks_finishes_completed_and_adds_no_take(self):
        session_id, _revision, segment_ids = self._create_case()
        sources = self._seed_completed(session_id, segment_ids[:-1], self._override())
        started = self._run_missing_only(session_id, segment_ids[:-1], [segment_ids[-1]])
        with self.database.session() as session:
            self.assertEqual("completed", session.get(GenerationRun, started["id"]).status)
            own = list(
                session.scalars(
                    select(AudioTake).where(AudioTake.generation_run_id == started["id"])
                )
            )
            # Only the block it rendered has a take of the run.
            self.assertEqual([segment_ids[-1]], [take.generation_segment_id for take in own])
            self.assertEqual(sorted(sources.items()), self._listed(started["id"]))
            # A kept block still holds the take it had, active and unchanged.
            for take_id in sources.values():
                self.assertTrue(session.get(AudioTake, take_id).is_active)

    def test_the_coverage_of_a_run_that_lists_takes_counts_them_as_its_own_audio(self):
        session_id, revision, segment_ids = self._create_case()
        self._seed_completed(session_id, segment_ids[:-1], self._override())
        started = self._run_missing_only(session_id, segment_ids[:-1], [segment_ids[-1]])
        self.assertEqual(
            {
                "run_id": started["id"],
                "plan_revision_id": revision,
                "audio_version_side": "after",
                "included_count": 4,
                "effective_audio_count": 4,
                # The copies made this four of four before, three of them
                # inherited from the take they shared an artifact with.
                "run_audio_count": 4,
                "inherited_audio_count": 3,
                "generated_audio_count": 1,
                "missing_audio_count": 0,
                "unavailable_artifact_count": 0,
                "missing_file_count": 0,
                "missing_segment_ordinals": [],
                "export_ready": True,
            },
            get_generation_run_coverage(self.database, started["id"]),
        )

    def test_selecting_another_take_after_the_run_leaves_its_audio_unchanged(self):
        session_id, _revision, segment_ids = self._create_case()
        sources = self._seed_completed(session_id, segment_ids[:-1], self._override())
        started = self._run_missing_only(session_id, segment_ids[:-1], [segment_ids[-1]])
        before = self._run_resolved(started["id"], segment_ids)
        self.assertEqual(sources[segment_ids[0]], before[segment_ids[0]])
        with self.database.session() as session:
            original = session.get(AudioTake, sources[segment_ids[0]])
            alternate = AudioTake(
                generation_segment_id=segment_ids[0],
                artifact_id=original.artifact_id,
                settings_hash=original.settings_hash,
                duration_ms=original.duration_ms,
                status="completed",
                is_active=False,
            )
            session.add(alternate)
            session.flush()
            alternate_id = alternate.id
        self.generation.select_take(
            segment_ids[0], alternate_id, self._segment_revision(segment_ids[0])
        )
        with self.database.session() as session:
            self.assertEqual(
                [alternate_id],
                list(
                    session.scalars(
                        select(AudioTake.id).where(
                            AudioTake.generation_segment_id == segment_ids[0],
                            AudioTake.is_active.is_(True),
                        )
                    )
                ),
            )
        # The run's audio is what it kept, not what the block selects now.
        self.assertEqual(before, self._run_resolved(started["id"], segment_ids))

    def test_deleting_the_run_that_made_a_listed_take_keeps_it_without_a_run(self):
        session_id, _revision, segment_ids = self._create_case()
        first = self.generation.start(session_id, run_override=self._override())
        self._render(first)
        kept_take_ids = self._kept(segment_ids[:-1])
        second = self._run_missing_only(session_id, segment_ids[:-1], [segment_ids[-1]])
        coverage = get_generation_run_coverage(self.database, second["id"])
        resolved = self._run_resolved(second["id"], segment_ids)
        self.assertEqual(kept_take_ids, {k: v for k, v in resolved.items() if k != segment_ids[-1]})

        self.generation.delete_run(first["id"])

        with self.database.session() as session:
            for segment_id, take_id in kept_take_ids.items():
                take = session.get(AudioTake, take_id)
                self.assertIsNotNone(take, segment_id)
                self.assertIsNone(take.generation_run_id)
                path = self.services["paths"].managed_path(
                    session.get(Artifact, take.artifact_id).relative_path
                )
                self.assertTrue(path.is_file())
            # The take the second run rendered belonged to the deleted run only.
            self.assertEqual(
                {segment_ids[-1]},
                {
                    take.generation_segment_id
                    for take in session.scalars(
                        select(AudioTake).where(AudioTake.generation_segment_id == segment_ids[-1])
                    )
                },
            )
        self.assertEqual(coverage, get_generation_run_coverage(self.database, second["id"]))
        self.assertEqual(resolved, self._run_resolved(second["id"], segment_ids))

    def test_deleting_a_run_that_only_listed_leaves_every_take_and_selection(self):
        session_id, _revision, segment_ids = self._create_case()
        first = self.generation.start(session_id, run_override=self._override())
        self._render(first)
        second = self._run_missing_only(session_id, segment_ids[:-1], [segment_ids[-1]])
        listed = dict(self._listed(second["id"]))
        self.assertEqual(set(segment_ids[:-1]), set(listed))
        with self.database.session() as session:
            before = sorted(
                (
                    take.id,
                    take.generation_run_id,
                    take.artifact_id,
                    take.is_active,
                    take.revision,
                )
                for take in session.scalars(
                    select(AudioTake).where(AudioTake.generation_segment_id.in_(segment_ids[:-1]))
                )
            )

        self.generation.delete_run(second["id"])

        with self.database.session() as session:
            after = sorted(
                (
                    take.id,
                    take.generation_run_id,
                    take.artifact_id,
                    take.is_active,
                    take.revision,
                )
                for take in session.scalars(
                    select(AudioTake).where(AudioTake.generation_segment_id.in_(segment_ids[:-1]))
                )
            )
            self.assertEqual(before, after)
            for take_id in listed.values():
                take = session.get(AudioTake, take_id)
                self.assertEqual(first["id"], take.generation_run_id)
                self.assertTrue(take.is_active)
                self.assertTrue(
                    self.services["paths"]
                    .managed_path(session.get(Artifact, take.artifact_id).relative_path)
                    .is_file()
                )
        self.assertEqual([], self._listed(second["id"]))

    def test_purging_the_session_leaves_no_list_row(self):
        session_id, _revision, segment_ids = self._create_case()
        first = self.generation.start(session_id, run_override=self._override())
        self._render(first)
        started = self._run_missing_only(session_id, segment_ids[:-1], [segment_ids[-1]])
        self.assertEqual(3, len(self._listed(started["id"])))
        with self.database.session() as session:
            record_revision = session.get(SessionRecord, session_id).revision
        trashed = self.services["sessions"].trash(session_id, record_revision)
        purge = SessionPurgeService(self.database, self.services["paths"])
        preview = purge.preview(session_id)
        self.assertTrue(preview["can_purge"], preview)
        result = purge.purge(session_id, trashed.revision, preview["impact_token"])
        self.assertEqual("complete", result["state"])
        with self.database.session() as session:
            self.assertEqual(
                0,
                session.scalar(select(func.count()).select_from(generation_run_takes_table)),
            )
            self.assertEqual(
                0,
                session.scalar(
                    select(func.count())
                    .select_from(GenerationRun)
                    .where(GenerationRun.session_id == session_id)
                ),
            )

    # --- the pauses a run assembles ---

    def _repaused_case(self):
        """A book whose sentence pause was changed after its plan was made."""
        session_id, _revision, ids = self._create_case(
            texts=["One.", "Two.", "Three.", "Four."], name="pauses"
        )
        settings = self.services["workspace_settings"]
        current = settings.get(session_id, "audio")
        settings.patch(session_id, "audio", current["revision"], {"sentence_silence_ms": 400})
        return session_id, ids

    def _assembled_pauses(self, session_id, run_id):
        """Assemble the run and return the pause the output put after each block."""
        queued = assemblies_of(self.generation).create(
            session_id, generation_run_id=run_id, run_override={"output": {"format": "wav"}}
        )
        result = self.handlers.assemble_generation_output(
            {"output_assembly_id": queued["id"]}, lambda *_: None, threading.Event()
        )
        with self.database.session() as session:
            takes = session.get(Artifact, result["artifact_id"]).metadata_json["takes"]
        return [item["silence_after_ms"] for item in takes]

    def test_a_missing_only_run_assembles_the_pauses_a_full_run_assembles(self):
        full_session, _full_ids = self._repaused_case()
        full = self.generation.start(full_session, run_override=self._override())
        finished, _calls = self._render(full)
        self.assertEqual("completed", finished["status"])
        full_pauses = self._assembled_pauses(full_session, full["id"])
        # Every block takes the run's sentence pause; the last has none.
        self.assertEqual([400, 400, 400, 0], full_pauses)

        # The same book with its middle blocks already rendered: a
        # missing-only run renders the first and the last, keeps the others.
        partial_session, ids = self._repaused_case()
        self._seed_completed(partial_session, ids[1:3], self._override())
        partial = self.generation.start(
            partial_session, run_override=self._override(), missing_only=True
        )
        self.assertEqual([ids[0], ids[3]], self._job_payload(partial["job_id"])["segment_ids"])
        finished, _calls = self._render(partial)
        self.assertEqual("completed", finished["status"])
        self.assertEqual(full_pauses, self._assembled_pauses(partial_session, partial["id"]))

    def test_an_assembly_of_each_run_stays_fresh_against_that_run(self):
        """A later run's pause map is its own; neither assembly holds keys."""
        from pandrator.web.exports.output_assembly import find_matching_output_assembly

        session_id, ids = self._repaused_case()
        # Nothing is rendered yet, so the missing-only run names every block.
        first = self.generation.start(session_id, run_override=self._override(), missing_only=True)
        self.assertEqual(ids, self._job_payload(first["job_id"])["segment_ids"])
        finished, _calls = self._render(first)
        self.assertEqual("completed", finished["status"])
        first_assembly, _pauses = self._assembled(session_id, first["id"])
        # Block 0 alone is missing again: the others keep the run's takes.
        self._back_to_ready([ids[0]])
        second = self.generation.start(session_id, run_override=self._override(), missing_only=True)
        self.assertEqual([ids[0]], self._job_payload(second["job_id"])["segment_ids"])
        finished, _calls = self._render(second)
        self.assertEqual("completed", finished["status"])
        second_assembly, _pauses = self._assembled(session_id, second["id"])
        resolved = self._resolved(session_id, {"output": {"format": "wav"}})
        with self.database.session() as session:
            for run_id, assembly_id in (
                (first["id"], first_assembly.id),
                (second["id"], second_assembly.id),
            ):
                match, _expected, _hash = find_matching_output_assembly(
                    session,
                    session_id=session_id,
                    run=session.get(GenerationRun, run_id),
                    resolved_settings_snapshot=resolved,
                )
                self.assertIsNotNone(match, run_id)
                self.assertEqual(assembly_id, match.id)
                resolved_settings = session.get(OutputAssembly, assembly_id).settings_json[
                    "resolved"
                ]
                self.assertNotIn("speech_boundary_keys", resolved_settings)

    # --- a run frozen before every block kept its pause ---

    def _run_with_partial_map(self):
        """A completed run whose stored map leaves the blocks it kept out.

        A 0.15 start for some blocks froze the rendered ones alone and paired
        the voice gap over those alone, so the map covers the first and the
        last block and the first carries a gap its neighbour does not warrant.
        The whole book's pause is 400 ms.
        """
        session_id, ids = self._repaused_case()
        self._seed_completed(session_id, ids[1:3], self._override())
        started = self.generation.start(
            session_id, run_override=self._override(), missing_only=True
        )
        finished, _calls = self._render(started)
        self.assertEqual("completed", finished["status"])
        with self.database.session() as session:
            run = session.get(GenerationRun, started["id"])
            whole = run.settings_snapshot_json["speech_boundaries"]
            partial = {
                ids[0]: {**whole[ids[0]], "silence_after_ms": 700},
                ids[3]: dict(whole[ids[3]]),
            }
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "speech_boundaries": partial,
            }
        return session_id, ids, started["id"], partial

    def _assembled(self, session_id, run_id):
        """Assemble the run and return its assembly row and take silences."""
        queued = assemblies_of(self.generation).create(
            session_id,
            generation_run_id=run_id,
            run_override={"output": {"format": "wav"}},
        )
        result = self.handlers.assemble_generation_output(
            {"output_assembly_id": queued["id"]}, lambda *_: None, threading.Event()
        )
        with self.database.session() as session:
            assembly = session.get(OutputAssembly, queued["id"])
            takes = session.get(Artifact, result["artifact_id"]).metadata_json["takes"]
        return assembly, [item["silence_after_ms"] for item in takes]

    def test_a_partial_run_map_is_repaired_for_assembly_and_export(self):
        session_id, ids, run_id, _partial = self._run_with_partial_map()
        assembly, pauses = self._assembled(session_id, run_id)
        # The whole re-frozen map: the kept blocks take the run's 400 ms, the
        # stored 700 ms on the first block is gone, the last has no pause.
        self.assertEqual([400, 400, 400, 0], pauses)
        resolved = self._resolved(session_id, {"output": {"format": "wav"}})
        with self.database.session() as session:
            run = session.get(GenerationRun, run_id)
            expected = expected_output_assembly_snapshot(session, run, resolved)
        self.assertEqual(set(ids), set(expected["speech_boundaries"]))
        self.assertEqual(
            expected["speech_boundaries"],
            assembly.settings_json["resolved"]["speech_boundaries"],
        )
        # The expected and the stored map agree, so exporting the new assembly
        # directly does not ask to reassemble it.
        result = self.handlers.export(
            {
                "session_id": session_id,
                "settings": {**dict(resolved["output"]), "generation_run_id": run_id},
                "resolved_settings_snapshot": resolved,
            },
            lambda *_args: None,
            threading.Event(),
        )
        self.assertTrue(result["artifact_ids"])

    def test_an_assembly_of_a_partial_map_is_not_exported_as_it_stands(self):
        session_id, _ids, run_id, partial = self._run_with_partial_map()
        assembly, _pauses = self._assembled(session_id, run_id)
        # What an assembly made before the fix stored: the partial map it was
        # built from, and the hash of that snapshot.
        with self.database.session() as session:
            row = session.get(OutputAssembly, assembly.id)
            resolved = deepcopy(row.settings_json["resolved"])
            resolved["speech_boundaries"] = partial
            row.settings_json = {**row.settings_json, "resolved": resolved}
            row.settings_hash = stable_hash(resolved)
        resolved = self._resolved(session_id, {"output": {"format": "wav"}})
        with self.assertRaisesRegex(
            ValueError,
            "synchronization/output settings changed.*Reassemble",
        ):
            self.handlers.export(
                {
                    "session_id": session_id,
                    "settings": {**dict(resolved["output"]), "generation_run_id": run_id},
                    "resolved_settings_snapshot": resolved,
                },
                lambda *_args: None,
                threading.Event(),
            )

    def test_a_partial_run_map_is_repaired_for_the_block_list(self):
        session_id, ids, run_id, _partial = self._run_with_partial_map()
        _assembly, pauses = self._assembled(session_id, run_id)
        # A page that starts after the first block, so its rows are kept
        # blocks the stored map leaves out.
        listing = self.generation.list_segments(
            session_id,
            generation_run_id=run_id,
            cursor=1,
            limit=2,
            fields=["id", "assembly_silence_after_ms"],
            take_history="selected",
        )
        self.assertEqual([ids[1], ids[2]], [item["id"] for item in listing["items"]])
        self.assertEqual(
            [400, 400],
            [item["assembly_silence_after_ms"] for item in listing["items"]],
        )
        self.assertEqual(
            pauses[1:3],
            [item["assembly_silence_after_ms"] for item in listing["items"]],
        )

    def test_a_partial_run_map_is_read_without_refreezing(self):
        """A run's pauses are resolved from its boundary facts (resolve_run_boundaries):
        a block the map leaves out is read from its markup, so nothing is re-frozen and a
        freeze that would fail changes neither the assembly nor the block list."""
        from pandrator.web.plans import speech_boundaries

        session_id, _ids, run_id, _partial = self._run_with_partial_map()

        def failing(*_args, **_kwargs):
            raise ValueError("the pause map cannot be rebuilt")

        with patch.object(speech_boundaries, "freeze_boundaries", failing):
            _assembly, pauses = self._assembled(session_id, run_id)
            listing = self.generation.list_segments(
                session_id,
                generation_run_id=run_id,
                cursor=0,
                limit=2,
                fields=["id", "assembly_silence_after_ms"],
                take_history="selected",
            )
        self.assertEqual([400, 400, 400, 0], pauses)
        self.assertEqual(
            [400, 400],
            [item["assembly_silence_after_ms"] for item in listing["items"]],
        )


if __name__ == "__main__":
    unittest.main()
