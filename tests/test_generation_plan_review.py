"""Regression coverage for revision-pinned generation and atomic speech-plan review."""

import json
import tempfile
import threading
import unittest
import uuid
import wave
from unittest.mock import patch

from sqlalchemy import func, select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.cast import plan_blocks
from pandrator.web.db.models import (
    Artifact,
    AudioTake,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    Job,
    OutcomePlan,
    generation_run_takes_table,
)
from pandrator.web.generation.generation_run_selection import resolve_generation_run_take_ids
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.plans.generation_audio_identity import IDENTITY_KEY, AudioIdentityContext
from pandrator.web.plans.speech_plan_context import plan_signature
from pandrator.web.settings.settings_policy import RevisionConflict, stable_hash


class GenerationPlanReviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        bootstrap = BootstrapTokenStore()
        self.app = create_app(
            data_root=self.temporary.name, testing=True, bootstrap_tokens=bootstrap
        )
        self.addCleanup(self.app.extensions["pandrator"]["database"].dispose)
        self.client = self.app.test_client()
        # Start token lifetime after potentially slow app setup.
        token = bootstrap.issue()
        self.headers = {
            "X-CSRF-Token": self.client.post(
                "/api/v1/auth/bootstrap", json={"token": token}
            ).get_json()["csrf_token"]
        }
        self.services = self.app.extensions["pandrator"]
        self.database = self.services["database"]
        self.generation = self.services["generation"]
        self.handlers = self.services["workflow_handlers"]
        self.session_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Speech-plan regression", "workflow_kind": "voiceover"},
            headers=self.headers,
        ).get_json()["id"]
        self.source_path = self.services["paths"].uploads / "source.srt"
        self.source_path.write_text(
            "1\n00:00:01,000 --> 00:00:03,000\nHello world.\n", encoding="utf-8"
        )
        self.source = self.services["artifacts"].register(
            self.source_path, kind="srt", role="transcription", session_id=self.session_id
        )
        text = "Hello world. These meetings, these interfaith circles."
        self.initial_text = text
        plan = self.generation.create_plan(
            self.session_id,
            source_revision_id=None,
            settings={"speech_block_max_chars": 120, "_source_artifact_id": self.source.id},
            segments=[
                {
                    "text": text,
                    "source_segment_ids": [1, 2],
                    "speech_block_provenance": {
                        "schema_version": 1,
                        "source_reference_namespace": "subtitle_ordinal",
                        "source_cues": [
                            {
                                "reference": 1,
                                "start_ms": 1000,
                                "end_ms": 2000,
                                "display_spans": [[0, 12]],
                                "speech_spans": [[0, 12]],
                            },
                            {
                                "reference": 2,
                                "start_ms": 2100,
                                "end_ms": 4000,
                                "display_spans": [[13, len(text)]],
                                "speech_spans": [[13, len(text)]],
                            },
                        ],
                    },
                },
                {"text": "Another complete sentence.", "source_segment_ids": [3]},
                {"text": "A final sentence.", "source_segment_ids": [4]},
            ],
        )
        self.revision_id = plan["active_revision_id"]
        self.segment_ids = [
            item["id"] for item in self.generation.list_segments(self.session_id)["items"]
        ]
        path = self.services["paths"].uploads / "reusable.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\x00\x00" * 1600)
        artifact = self.services["artifacts"].register(
            path, kind="audio", role="generation_take", session_id=self.session_id
        )
        with self.database.session() as session:
            last = plan_blocks.block_by_id(session, self.segment_ids[-1])
            last.status = "completed"
            take = AudioTake(
                generation_segment_id=last.id,
                artifact_id=artifact.id,
                status="completed",
                is_active=True,
                duration_ms=100,
            )
            session.add(take)
            session.flush()
            resolved, _ = self.services["workspace_settings"].resolve(self.session_id)
            managed_artifact = session.get(Artifact, artifact.id)
            managed_artifact.metadata_json = {
                **(managed_artifact.metadata_json or {}),
                IDENTITY_KEY: AudioIdentityContext(session, resolved).for_segment(last),
            }
            self.take_id = take.id

    def batch(self, operations, *, revision=None, key=None):
        expected = revision or self.revision_id
        return self.client.post(
            f"/api/v1/sessions/{self.session_id}/generation-plan/topology/batch",
            json={"expected_revision_id": expected, "operations": operations},
            headers={
                **self.headers,
                "If-Match": f'"{expected}"',
                "Idempotency-Key": key or f"batch-{uuid.uuid4().hex}",
            },
        )

    def split(self):
        response = self.batch(
            [
                {
                    "action": "split",
                    "segment_id": self.segment_ids[0],
                    "boundary": {"after_source_cue_id": 1},
                    "label": "opening",
                }
            ]
        )
        self.assertEqual(response.status_code, 201, response.get_json())
        return response.get_json()

    def test_batch_follows_original_ids_and_named_results_and_is_idempotent(self):
        rejected = self.batch(
            [
                {
                    "action": "split",
                    "ordinal": 0,
                    "boundary": {"after_sentence": 1},
                }
            ],
            key="batch-flat-ordinal-rejected",
        )
        self.assertEqual(422, rejected.status_code, rejected.get_json())
        operations = [
            {
                "action": "split",
                "segment": {"ordinal": 0},
                "boundary": {"after_sentence": 1},
                "label": "opening",
            },
            {
                "action": "split",
                "segment": {"result_ref": "opening.right"},
                "boundary": {"before_text": "these interfaith"},
                "label": "topic",
            },
            {"action": "merge", "left": {"ordinal": 1}, "right": {"ordinal": 2}, "label": "joined"},
        ]
        response = self.batch(operations, key="batch-idempotent-regression")
        self.assertEqual(response.status_code, 201, response.get_json())
        result = response.get_json()
        self.assertEqual(result["operation_count"], 3)
        self.assertEqual(len(result["changed_entries"][self.segment_ids[0]]), 2)
        self.assertNotIn(self.segment_ids[-1], result["changed_entries"])
        rows = self.generation.list_segments(self.session_id)["items"]
        self.assertEqual(
            [row["text"] for row in rows[:2]],
            ["Hello world.", "These meetings, these interfaith circles."],
        )
        self.assertEqual(rows[-1]["takes"][0]["status"], "completed")
        self.assertEqual(rows[0]["source_segment_ids"], [1])
        self.assertEqual(rows[1]["source_segment_ids"], [2])
        replay = self.batch(operations, key="batch-idempotent-regression")
        self.assertEqual(replay.status_code, 201, replay.get_json())
        self.assertEqual(replay.get_json()["plan_revision_id"], result["plan_revision_id"])
        self.assertEqual(replay.headers.get("Idempotency-Replayed"), "true")

    def _counts(self):
        with self.database.session() as session:
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session_id)
            )
            revisions = session.scalar(
                select(func.count())
                .select_from(GenerationPlanRevision)
                .where(GenerationPlanRevision.plan_id == plan.id)
            )
            segments = session.scalar(select(func.count()).select_from(GenerationSegment))
        return revisions, segments

    def test_batch_writes_one_revision_and_a_lean_receipt(self):
        revisions_before, segments_before = self._counts()
        operations = [
            {
                "action": "split",
                "segment": {"ordinal": 0},
                "boundary": {"after_sentence": 1},
                "label": "opening",
            },
            {
                "action": "split",
                "segment": {"result_ref": "opening.right"},
                "boundary": {"before_text": "these interfaith"},
                "label": "topic",
            },
            {
                "action": "merge",
                "left": {"result_ref": "topic.right"},
                "right": {"ordinal": 3},
                "label": "joined",
            },
        ]
        response = self.batch(operations)
        self.assertEqual(201, response.status_code, response.get_json())
        result = response.get_json()

        revisions_after, segments_after = self._counts()
        self.assertEqual(revisions_before + 1, revisions_after)
        # Rows are written once for the final plan, not once per edit.
        self.assertEqual(segments_before + result["segment_count"], segments_after)
        self.assertEqual([result["plan_revision_id"]], result["revision_ids"])
        self.assertEqual(self.revision_id, result["parent_revision_id"])
        self.assertNotIn("operation_json", result)
        self.assertNotIn("segment_ids", result)

        rows = self.generation.list_segments(self.session_id)["items"]
        self.assertEqual(
            [
                "Hello world.",
                "These meetings,",
                "these interfaith circles. Another complete sentence.",
                "A final sentence.",
            ],
            [row["text"] for row in rows],
        )
        self.assertEqual(result["result_refs"]["joined"], [rows[2]["id"]])
        self.assertEqual(result["result_refs"]["opening.left"], [rows[0]["id"]])
        self.assertEqual(
            {rows[0]["id"], rows[1]["id"], rows[2]["id"]}, set(result["affected_segment_ids"])
        )
        self.assertEqual(result["changed_entries"][self.segment_ids[1]], [rows[2]["id"]])
        self.assertEqual(rows[-1]["takes"][0]["status"], "completed")

        history = self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-plan/revisions"
        ).get_json()
        active = next(item for item in history["items"] if item["is_active"])
        self.assertEqual("batch", active["action"])
        self.assertEqual("Batch of 3 speech-block edits", active["summary"])

    def test_batch_leaves_a_block_still_being_synthesised_as_it_is(self):
        with self.database.session() as session:
            plan_blocks.block_by_id(session, self.segment_ids[-1]).status = "running"
            takes_before = list(
                session.scalars(
                    select(AudioTake.id).where(
                        AudioTake.generation_segment_id == self.segment_ids[-1]
                    )
                )
            )
        response = self.batch(
            [
                {
                    "action": "split",
                    "segment_id": self.segment_ids[0],
                    "boundary": {"after_sentence": 1},
                },
            ]
        )
        self.assertEqual(201, response.status_code, response.get_json())
        copy_id = self.segment_ids[-1]
        self.assertNotIn(copy_id, response.get_json()["changed_entries"])
        with self.database.session() as session:
            # The revision keeps the block, so it keeps the status a run owns.
            self.assertEqual("running", plan_blocks.block_by_id(session, copy_id).status)
            kept_takes = list(
                session.scalars(
                    select(AudioTake.id).where(AudioTake.generation_segment_id == copy_id)
                )
            )
            revision = session.get(GenerationPlanRevision, response.get_json()["plan_revision_id"])
            saved = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == revision.id)
                    .order_by(GenerationSegment.ordinal)
                )
            )
            # The hash covers the rows as the revision records them, with a row
            # it creates written as ready. A block it keeps is not written at
            # all, so its recorded value is ready while the block stays running.
            self.assertEqual(
                stable_hash(
                    {
                        "parent_revision_id": revision.parent_revision_id,
                        "operation": revision.operation_json,
                        "segments": [
                            {
                                **GenerationService._segment_copy_values(row),
                                **({"status": "ready"} if row.status == "running" else {}),
                            }
                            for row in saved
                        ],
                    }
                ),
                revision.content_hash,
            )
        self.assertEqual(takes_before, kept_takes)

    def test_batch_maps_sound_anchors_through_every_edit(self):
        captured = {}

        def capture(_session, _session_id, revision_id, mapping):
            captured.update(revision_id=revision_id, mapping=dict(mapping))

        first, second, third = self.segment_ids
        with patch(
            "pandrator.web.sounds.sound_project_revisions.rebase_sound_plan", side_effect=capture
        ):
            response = self.batch(
                [
                    {
                        "action": "split",
                        "segment_id": first,
                        "boundary": {"after_sentence": 1},
                        "label": "opening",
                    },
                    {
                        "action": "merge",
                        "left": {"result_ref": "opening.right"},
                        "right": {"segment_id": second},
                        "label": "joined",
                    },
                ]
            )
        self.assertEqual(201, response.status_code, response.get_json())
        result = response.get_json()
        opening, joined, final = (
            row["id"] for row in self.generation.list_segments(self.session_id)["items"]
        )
        self.assertEqual(result["plan_revision_id"], captured["revision_id"])
        mapping = captured["mapping"]
        self.assertEqual(opening, mapping[(first, "before_segment")])
        # The first block's end and the second block's start are now inside a block.
        self.assertNotIn((first, "after_segment"), mapping)
        self.assertNotIn((second, "before_segment"), mapping)
        self.assertEqual(joined, mapping[(second, "after_segment")])
        self.assertEqual(final, mapping[(third, "before_segment")])
        self.assertEqual(final, mapping[(third, "after_segment")])

    def test_ambiguous_later_anchor_rolls_back_all_prior_edits(self):
        response = self.batch(
            [
                {
                    "action": "split",
                    "segment_id": self.segment_ids[0],
                    "boundary": {"after_sentence": 1},
                    "label": "opening",
                },
                {
                    "action": "split",
                    "segment": {"result_ref": "opening.right"},
                    "boundary": {"before_text": " "},
                },
            ]
        )
        self.assertEqual(response.status_code, 422, response.get_json())
        with self.database.session() as session:
            plan = session.scalar(
                select(GenerationPlan).where(GenerationPlan.session_id == self.session_id)
            )
            self.assertEqual(plan.active_revision_id, self.revision_id)
            self.assertEqual(
                session.scalar(
                    select(func.count())
                    .select_from(GenerationPlanRevision)
                    .where(GenerationPlanRevision.plan_id == plan.id)
                ),
                1,
            )
            self.assertTrue(session.get(AudioTake, self.take_id).is_active)

    def test_compact_projection_and_context_keep_revision_identity(self):
        result = self.split()
        response = self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-segments",
            query_string={"view": "compact", "source_cue_id": "2", "radius": 1},
        )
        self.assertEqual(response.status_code, 200, response.get_json())
        payload = response.get_json()
        self.assertEqual(payload["plan_revision_id"], result["plan_revision_id"])
        self.assertEqual([item["ordinal"] for item in payload["items"]], [0, 1, 2])
        self.assertNotIn("speech_block_provenance", payload["items"][0])
        self.assertNotIn("takes", payload["items"][0])
        self.assertIn("has_usable_take", payload["items"][0])
        old = self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-segments",
            query_string={
                "plan_revision_id": self.revision_id,
                "fields": "text,source_segment_ids",
            },
        ).get_json()
        self.assertFalse(old["is_active_revision"])
        self.assertEqual(old["items"][0]["text"], self.initial_text)

    def test_around_ordinal_context_preserves_revision_and_source_cue_timing(self):
        for radius, ordinals, total in ((0, [1], 3), (1, [0, 1, 2], 3)):
            with self.subTest(radius=radius):
                response = self.client.get(
                    f"/api/v1/sessions/{self.session_id}/generation-segments",
                    query_string={"around_ordinal": 1, "radius": radius},
                )
                self.assertEqual(200, response.status_code, response.get_json())
                payload = response.get_json()
                self.assertEqual(self.revision_id, payload["plan_revision_id"])
                self.assertEqual(ordinals, [item["ordinal"] for item in payload["items"]])
                self.assertEqual(total, payload["total"])
                if radius == 1:
                    cues = payload["items"][0]["speech_block_provenance"]["source_cues"]
                    self.assertEqual([1000, 2100], [cue["start_ms"] for cue in cues])
                    self.assertEqual([2000, 4000], [cue["end_ms"] for cue in cues])
                    self.assertEqual([[0, 12]], cues[0]["display_spans"])
                    self.assertEqual([[0, 12]], cues[0]["speech_spans"])

    def test_segment_inspection_rejects_invalid_conflicting_and_foreign_identifiers(self):
        foreign_id = self.client.post(
            "/api/v1/sessions",
            json={"name": "Foreign inspection plan", "workflow_kind": "voiceover"},
            headers=self.headers,
        ).get_json()["id"]
        foreign_plan = self.generation.create_plan(
            foreign_id, source_revision_id=None, settings={}, segments=[{"text": "Foreign words."}]
        )
        with self.database.session() as session:
            run = GenerationRun(
                session_id=self.session_id, plan_revision_id=self.revision_id, sequence_number=1
            )
            foreign_run = GenerationRun(
                session_id=foreign_id,
                plan_revision_id=foreign_plan["active_revision_id"],
                sequence_number=1,
            )
            session.add_all([run, foreign_run])
            session.flush()
            run_id, foreign_run_id = run.id, foreign_run.id
        result = self.split()
        endpoint = f"/api/v1/sessions/{self.session_id}/generation-segments"
        missing_session = self.client.get("/api/v1/sessions/missing-session/generation-segments")
        self.assertEqual(404, missing_session.status_code, missing_session.get_json())
        for query in (
            {"generation_run_id": "missing-run"},
            {"plan_revision_id": "missing-revision"},
            {"generation_run_id": foreign_run_id},
            {"plan_revision_id": foreign_plan["active_revision_id"]},
        ):
            with self.subTest(query=query):
                response = self.client.get(endpoint, query_string=query)
                self.assertEqual(404, response.status_code, response.get_json())
        for query in (
            {"generation_run_id": run_id, "plan_revision_id": result["plan_revision_id"]},
            {"around_ordinal": 1, "source_cue_id": "1"},
            {"around_ordinal": -1},
            {"radius": -1},
            {"radius": 26},
            {"radius": "invalid"},
            {"cursor": 2, "end_ordinal": 1},
            {"source_cue_id": "unmatched"},
        ):
            with self.subTest(query=query):
                response = self.client.get(endpoint, query_string=query)
                self.assertEqual(422, response.status_code, response.get_json())
        response = self.client.get(
            endpoint,
            query_string={"generation_run_id": run_id, "plan_revision_id": self.revision_id},
        )
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual(self.revision_id, response.get_json()["plan_revision_id"])

    def test_revision_history_lists_automatic_and_manual_without_reusable_counts(self):
        result = self.split()
        response = self.client.get(f"/api/v1/sessions/{self.session_id}/generation-plan/revisions")
        self.assertEqual(response.status_code, 200, response.get_json())
        history = response.get_json()
        self.assertEqual(history["active_revision_id"], result["plan_revision_id"])
        self.assertEqual([item["origin"] for item in history["items"]], ["manual", "automatic"])
        self.assertIsNone(history["items"][0]["reusable_segment_count"])
        self.assertIsNone(history["items"][0]["stale_segment_count"])
        self.assertNotIn("lineage", json.dumps(history))
        detail = self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-plan/revisions/"
            f"{result['plan_revision_id']}"
        ).get_json()["revision"]
        self.assertEqual(detail["reusable_segment_count"], 1)
        self.assertEqual(detail["stale_segment_count"], 3)

    def test_explicit_revision_start_never_calls_plan_refresher(self):
        with patch.object(
            self.generation,
            "plan_refresher",
            side_effect=AssertionError("must not rebuild a selected plan"),
        ):
            result = self.generation.start(
                self.session_id, speech_plan_revision_id=self.revision_id
            )
        self.assertEqual(result["plan_revision_id"], self.revision_id)
        with self.database.session() as session:
            run = session.get(GenerationRun, result["id"])
            self.assertEqual(
                run.settings_snapshot_json["speech_plan_revision_id"], self.revision_id
            )

    def test_reviewed_automatic_plan_is_pinned_across_direct_workflow_and_worker_paths(self):
        with self.database.session() as session:
            signature = plan_signature(session, self.revision_id)
        reviewed = self.client.post(
            f"/api/v1/sessions/{self.session_id}/generation-plan/review",
            json={"revision_id": self.revision_id, "content_signature": signature},
            headers={**self.headers, "Idempotency-Key": f"review-{uuid.uuid4().hex}"},
        )
        self.assertEqual(200, reviewed.status_code, reviewed.get_json())

        with patch.object(
            self.generation,
            "plan_refresher",
            side_effect=AssertionError("reviewed automatic plan must stay pinned"),
        ):
            prepared = self.generation.prepare_start(self.session_id)
        self.assertEqual(self.revision_id, prepared["speech_plan_revision_id"])

        with self.database.session() as session:
            outcome = session.scalar(
                select(OutcomePlan).where(OutcomePlan.session_id == self.session_id)
            )
            if outcome is None:
                outcome = OutcomePlan(
                    session_id=self.session_id,
                    value_json={"inputs": {"generation": "source"}},
                )
                session.add(outcome)
            else:
                outcome.value_json = {
                    **(outcome.value_json or {}),
                    "inputs": {
                        **(outcome.value_json or {}).get("inputs", {}),
                        "generation": "source",
                    },
                }
        resolved = self.services["workflows"].resolve_stage(
            self.session_id,
            "generate_audio",
            {"source_artifact_id": self.source.id},
        )
        self.assertEqual(self.revision_id, resolved.payload["speech_plan_revision_id"])

        with patch.object(
            self.handlers,
            "_subtitle_generation_records",
            side_effect=AssertionError("reviewed plan must not be rematerialized"),
        ):
            materialized = self.handlers._materialize_subtitle_generation_plan(
                self.session_id,
                self.source,
                self.source_path,
                {},
                "en",
            )
        self.assertEqual(self.revision_id, materialized)

        queued = self.generation.start(self.session_id)
        with self.database.session() as session:
            run = session.get(GenerationRun, queued["id"])
            self.assertTrue(run.settings_snapshot_json["speech_plan_frozen"])
            self.assertEqual(signature, run.settings_snapshot_json["speech_plan_signature"])

    def test_changed_revision_between_prepare_and_queue_is_rejected(self):
        prepared = self.generation.prepare_start(
            self.session_id, speech_plan_revision_id=self.revision_id
        )
        self.split()
        with self.assertRaises(RevisionConflict), self.database.immediate_session() as session:
            self.generation.start_in_session(session, self.session_id, prepared=prepared)
        with self.database.session() as session:
            self.assertEqual(session.scalar(select(func.count()).select_from(GenerationRun)), 0)
            self.assertEqual(
                session.scalar(
                    select(func.count()).select_from(Job).where(Job.kind == "generation.run")
                ),
                0,
            )

    def test_stale_only_lists_the_unchanged_take_for_the_new_output_run(self):
        result = self.generation.start(
            self.session_id, speech_plan_revision_id=self.revision_id, stale_only=True
        )
        with self.database.session() as session:
            run = session.get(GenerationRun, result["id"])
            job = session.get(Job, run.job_id)
            self.assertEqual(set(job.payload_json["segment_ids"]), set(self.segment_ids[:-1]))
            listed = list(
                session.execute(
                    select(
                        generation_run_takes_table.c.block_id, generation_run_takes_table.c.take_id
                    ).where(generation_run_takes_table.c.run_id == run.id)
                )
            )
            self.assertEqual([(self.segment_ids[-1], self.take_id)], listed)
            # Nothing was copied, and the kept take is still the block's own.
            self.assertEqual(
                [],
                list(
                    session.scalars(select(AudioTake).where(AudioTake.generation_run_id == run.id))
                ),
            )
            self.assertTrue(session.get(AudioTake, self.take_id).is_active)
        # The run's assembly input, which workflow_output_assembly reads through
        # the same resolver, is the unchanged take.
        with self.database.session() as session:
            selected = resolve_generation_run_take_ids(
                session,
                session.get(GenerationRun, result["id"]),
                segment_ids=[self.segment_ids[-1]],
            )
        self.assertEqual({self.segment_ids[-1]: self.take_id}, selected)

    def test_workflow_generation_preserves_reviewed_plan(self):
        result = self.split()
        with (
            patch.object(
                self.handlers,
                "_subtitle_generation_records",
                side_effect=AssertionError("must not rebuild reviewed blocks"),
            ),
            patch.object(self.handlers, "run_generation", return_value={"status": "completed"}),
        ):
            self.handlers._run_reviewable_generation(
                {
                    "session_id": self.session_id,
                    "source_artifact_id": self.source.id,
                    "speech_plan_revision_id": result["plan_revision_id"],
                    "settings": {},
                },
                lambda *_: None,
                threading.Event(),
            )
        with self.database.session() as session:
            run = session.scalar(
                select(GenerationRun).where(GenerationRun.session_id == self.session_id)
            )
            self.assertEqual(run.plan_revision_id, result["plan_revision_id"])
            self.assertEqual(
                run.settings_snapshot_json["speech_plan_revision_id"], result["plan_revision_id"]
            )
