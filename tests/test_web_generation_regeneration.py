import tempfile
import threading
import unittest
from contextlib import contextmanager
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

from pydub import AudioSegment
from sqlalchemy import select

from pandrator.web.accounts.execution_actor import (
    actor_from_storage,
    execution_actor_scope,
)
from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.job_execution import current_job_lease
from pandrator.web.jobs import WORKER_LEASE_SECONDS, JobQueue
from pandrator.web.model_base import utcnow
from pandrator.web.models import (
    Artifact,
    AudioTake,
    GenerationPlanRevision,
    GenerationRun,
    Job,
    JobActorRecord,
    JobEvent,
    SessionRecord,
)
from pandrator.web.tts_providers import (
    TtsBatchResult,
    TtsCapabilities,
    TtsProviderError,
)


class GenerationRegenerationTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.bootstrap = BootstrapTokenStore()
        token = self.bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=self.bootstrap,
        )
        self.client = self.app.test_client()
        self.headers = {
            "X-CSRF-Token": self.client.post(
                "/api/v1/auth/bootstrap", json={"token": token}
            ).get_json()["csrf_token"]
        }
        self.database = self.app.extensions["pandrator"]["database"]
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Regeneration", "workflow_kind": "audiobook"},
            headers=self.headers,
        )
        self.session_id = created.get_json()["id"]
        plan = self.client.post(
            f"/api/v1/sessions/{self.session_id}/generation-plan",
            json={
                "segments": [
                    {"text": "One"},
                    {"text": "Two"},
                    {"text": "Three"},
                ]
            },
            headers=self.headers,
        )
        self.assertEqual(201, plan.status_code, plan.get_json())
        self.segment_ids = [
            item["id"]
            for item in self.client.get(
                f"/api/v1/sessions/{self.session_id}/generation-segments"
            ).get_json()["items"]
        ]

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def _create_session_with_plan(self, name="Regeneration extra"):
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": name, "workflow_kind": "audiobook"},
            headers=self.headers,
        )
        self.assertEqual(201, created.status_code, created.get_json())
        session_id = created.get_json()["id"]
        plan = self.client.post(
            f"/api/v1/sessions/{session_id}/generation-plan",
            json={
                "segments": [
                    {"text": "One"},
                    {"text": "Two"},
                    {"text": "Three"},
                ]
            },
            headers=self.headers,
        )
        self.assertEqual(201, plan.status_code, plan.get_json())
        segments = self.client.get(
            f"/api/v1/sessions/{session_id}/generation-segments"
        )
        return session_id, [item["id"] for item in segments.get_json()["items"]]

    def _start(self, session_id=None, **payload):
        session_id = session_id or self.session_id
        response = self.client.post(
            f"/api/v1/sessions/{session_id}/generation-runs",
            json=payload,
            headers=self.headers,
        )
        self.assertEqual(202, response.status_code, response.get_json())
        return response.get_json()

    def test_history_groups_before_limiting_large_http_response(self):
        root = self._start()
        with self.database.session() as session:
            root_run = session.get(GenerationRun, root["id"])
            root_run.status = "completed"
            session.get(Job, root["job_id"]).status = "succeeded"
            revision = session.get(GenerationPlanRevision, root_run.plan_revision_id)
            source_id = root_run.id
            # Repeated snapshots reproduce a raw history exceeding the MCP's
            # 8 MiB response cap without synthesizing or storing any audio.
            for index in range(133):
                child_revision = GenerationPlanRevision(
                    plan_id=revision.plan_id,
                    parent_revision_id=revision.id,
                    revision_number=revision.revision_number + index + 1,
                    content_hash=f"repair-{index}",
                    operation_json={
                        "reason": "early_timing_repair",
                        "source_generation_run_id": root_run.id,
                        "repair_status": "applied",
                    },
                )
                session.add(child_revision)
                session.flush()
                child = GenerationRun(
                    session_id=self.session_id,
                    plan_revision_id=child_revision.id,
                    source_generation_run_id=source_id,
                    sequence_number=index + 2,
                    status="completed",
                    settings_snapshot_json={
                        "early_repair_parent_run_id": root_run.id,
                        "tts": {"generation_prompt": "x" * 65_536},
                    },
                )
                session.add(child)
                session.flush()
                source_id = child.id
            final_id = source_id

        route = f"/api/v1/sessions/{self.session_id}/generation-runs"
        raw = self.client.get(route)
        self.assertEqual(200, raw.status_code)
        self.assertEqual(134, len(raw.get_json()["items"]))
        self.assertGreater(len(raw.data), 8 * 1024 * 1024)

        grouped = self.client.get(route + "?include_repairs=false&limit=1")
        self.assertEqual(200, grouped.status_code)
        self.assertLess(len(grouped.data), 128 * 1024)
        items = grouped.get_json()["items"]
        self.assertEqual([root["id"]], [item["id"] for item in items])
        self.assertEqual(final_id, items[0]["result_generation_run_id"])
        self.assertEqual(133, items[0]["timing_repair"]["applied_count"])
        self.assertEqual(133, len(items[0]["timing_repair"]["versions"]))

        bounded_raw = self.client.get(route + "?include_repairs=true&limit=1")
        self.assertEqual(
            [final_id], [item["id"] for item in bounded_raw.get_json()["items"]]
        )

    def test_history_rejects_invalid_query_parameters(self):
        route = f"/api/v1/sessions/{self.session_id}/generation-runs"
        for query in ("limit=0", "limit=101", "limit=bad", "include_repairs=bad"):
            with self.subTest(query=query):
                self.assertEqual(422, self.client.get(f"{route}?{query}").status_code)

    @contextmanager
    def _fake_tts(self, calls, batch_calls, *, batch_size):
        handlers = self.app.extensions["pandrator"]["workflow_handlers"]

        def synthesize(text, _settings, **_kwargs):
            calls.append(text)
            return AudioSegment.silent(duration=20)

        def synthesize_batch(items, **_kwargs):
            batch_calls.append([item.id for item in items])
            for item in items:
                calls.append(item.text)
                yield TtsBatchResult(
                    id=item.id,
                    audio=AudioSegment.silent(duration=20),
                )

        capabilities = TtsCapabilities(
            batch_synthesis=batch_size > 1,
            streaming_batch=batch_size > 1,
                max_batch_size=max(1, batch_size),
        )
        with (
            patch.object(
                handlers.tts_providers,
                "synthesize",
                side_effect=synthesize,
            ),
            patch.object(
                handlers.tts_providers,
                "synthesize_batch",
                side_effect=synthesize_batch,
            ),
            patch.object(
                handlers.tts_providers,
                "synthesis_capabilities",
                return_value=capabilities,
            ),
        ):
            yield handlers

    @staticmethod
    def _progress(_value, _detail=None):
        return None

    @contextmanager
    def _worker_authority(self, payload):
        """Run a handler exactly as the durable worker would.

        The queue claims the job (running + live lease), the worker decodes the
        job's own recorded actor, and the payload it executes is the stored one
        plus the fenced ``_job_id``/``_lease_generation`` injections. Tests may
        describe a scenario the enqueue route did not persist (for example a
        partial segment selection); in that case the stored payload is updated
        first so the fixture still submits the job's own payload, never an
        unrecorded one.
        """
        run_id = payload.get("generation_run_id")
        self.assertTrue(run_id, "Generation worker payload needs a run id")
        supplied = {
            key: value
            for key, value in payload.items()
            if key not in {"_job_id", "_lease_generation"}
        }
        owner_id = "generation-test-worker"
        with self.database.immediate_session() as session:
            run = session.get(GenerationRun, run_id)
            self.assertIsNotNone(run)
            job = session.get(Job, run.job_id)
            self.assertIsNotNone(job)
            stored = dict(job.payload_json or {})
            executed = {**stored, **supplied}
            if executed != stored:
                job.payload_json = executed
            lease_generation = int(job.lease_generation or 0) + 1
            job.status = "running"
            job.lease_owner = owner_id
            job.lease_generation = lease_generation
            job.lease_expires_at = utcnow() + timedelta(minutes=5)
            record = session.get(JobActorRecord, job.id)
            self.assertIsNotNone(record, "The job must record its creating actor")
            actor = actor_from_storage(
                record.user_id, record.auth_revision, record.context_json
            )
            self.assertIsNotNone(actor)
            job_id = job.id
        lease_token = current_job_lease.set(
            {
                "job_id": job_id,
                "owner_id": owner_id,
                "lease_generation": lease_generation,
            }
        )
        try:
            with execution_actor_scope(actor):
                yield {
                    **executed,
                    "_job_id": job_id,
                    "_lease_generation": lease_generation,
                }
        finally:
            current_job_lease.reset(lease_token)

    def _run_job(self, handlers, payload):
        with self._worker_authority(payload) as worker_payload:
            return handlers.run_generation(
                worker_payload,
                self._progress,
                threading.Event(),
            )

    @contextmanager
    def _recorded_actor_scope(self, job_id):
        """Re-enter the caller's captured credential, as an HTTP route does."""
        with self.database.session() as session:
            record = session.get(JobActorRecord, job_id)
            self.assertIsNotNone(record, "The job must record its creating actor")
            actor = actor_from_storage(
                record.user_id, record.auth_revision, record.context_json
            )
            self.assertIsNotNone(actor)
        with execution_actor_scope(actor):
            yield

    def _resume_run(self, run_id):
        """Resume a run under the authenticated caller, like the resume route."""
        generation = self.app.extensions["pandrator"]["generation"]
        with self.database.session() as session:
            run = session.get(GenerationRun, run_id)
            self.assertIsNotNone(run)
            job_id = run.job_id
        with self._recorded_actor_scope(job_id):
            return generation.resume(run_id)

    def test_cloud_pause_saves_current_wave_and_resume_keeps_its_takes(self):
        root = self._start(
            run_override={"tts": {"service": "openai", "tts_concurrent_requests": 2}}
        )
        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        calls = []
        barrier = threading.Barrier(2)

        def synthesize(text, _settings, **_options):
            calls.append(text)
            barrier.wait(timeout=5)
            if text == "One":
                with self.database.session() as session:
                    session.get(GenerationRun, root["id"]).pause_requested = True
            return AudioSegment.silent(duration=20)

        with patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize):
            result = self._run_job(handlers, {"generation_run_id": root["id"]})
        self.assertEqual("paused", result["status"])
        self.assertCountEqual(["One", "Two"], calls)
        with self.database.session() as session:
            takes = list(
                session.scalars(
                    select(AudioTake).where(AudioTake.generation_run_id == root["id"])
                )
            )
            self.assertEqual(2, len(takes))
            run = session.get(GenerationRun, root["id"])
            run.pause_requested = False

        calls.clear()

        def resume_synthesis(text, _settings, **_options):
            calls.append(text)
            return AudioSegment.silent(duration=20)

        with patch.object(
            handlers.tts_providers, "synthesize", side_effect=resume_synthesis
        ):
            result = self._run_job(
                handlers, {"generation_run_id": root["id"], "operation": "resume"}
            )
        self.assertEqual(["Three"], calls)
        self.assertEqual("completed", result["status"])
        with self.database.session() as session:
            self.assertEqual(
                3,
                len(
                    list(
                        session.scalars(
                            select(AudioTake).where(
                                AudioTake.generation_run_id == root["id"]
                            )
                        )
                    )
                ),
            )

    def test_cloud_failure_saves_other_wave_results_without_extra_retry(self):
        root = self._start(
            run_override={"tts": {"service": "openai", "tts_concurrent_requests": 2}}
        )
        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        calls = []
        error = TtsProviderError(
            "openai", "synthesize", "Rate limit exhausted", retryable=True
        )

        def synthesize(text, _settings, **_options):
            calls.append(text)
            if text == "One":
                raise error
            return AudioSegment.silent(duration=20)

        with patch.object(handlers.tts_providers, "synthesize", side_effect=synthesize):
            with self.assertRaises(TtsProviderError) as raised:
                self._run_job(handlers, {"generation_run_id": root["id"]})
        self.assertIs(error, raised.exception)
        self.assertCountEqual(["One", "Two"], calls)
        with self.database.session() as session:
            takes = list(
                session.scalars(
                    select(AudioTake).where(AudioTake.generation_run_id == root["id"])
                )
            )
            self.assertEqual(
                [self.segment_ids[1]], [take.generation_segment_id for take in takes]
            )
            self.assertEqual("failed", session.get(GenerationRun, root["id"]).status)
        calls.clear()

        def resume_synthesis(text, _settings, **_options):
            calls.append(text)
            return AudioSegment.silent(duration=20)

        with patch.object(
            handlers.tts_providers, "synthesize", side_effect=resume_synthesis
        ):
            result = self._run_job(
                handlers, {"generation_run_id": root["id"], "operation": "resume"}
            )
        self.assertCountEqual(["One", "Three"], calls)
        self.assertEqual("completed", result["status"])

    def test_repeated_default_regeneration_replaces_single_root_baton(self):
        root = self._start()
        first = self._start(operation="regenerate", segment_ids=[self.segment_ids[0]])
        second = self._start(operation="regenerate", segment_ids=[self.segment_ids[1]])

        with self.database.session() as session:
            root_run = session.get(GenerationRun, root["id"])
            first_run = session.get(GenerationRun, first["id"])
            second_run = session.get(GenerationRun, second["id"])
            first_job = session.get(Job, first["job_id"])
            second_job = session.get(Job, second["job_id"])
            self.assertEqual(root["id"], first_run.source_generation_run_id)
            self.assertEqual(root["id"], second_run.source_generation_run_id)
            self.assertEqual(root["id"], first_run.output_generation_run_id)
            self.assertEqual(root["id"], second_run.output_generation_run_id)
            self.assertTrue(root_run.pause_requested)
            self.assertEqual("pausing", root_run.status)
            self.assertFalse(first_run.resume_source_on_completion)
            self.assertNotIn(
                "auto_resume_source_generation_run_id", first_job.payload_json
            )
            self.assertTrue(second_run.resume_source_on_completion)
            self.assertEqual(
                root["id"],
                second_job.payload_json["auto_resume_source_generation_run_id"],
            )

            root_run.status = "paused"

            # Terminal callbacks run after these replacements have finished.
            # A still-queued sibling must receive the permission instead of
            # letting the full run resume ahead of it.
            first_run.status = "partial"
            second_run.status = "partial"
            first_job.status = "succeeded"
            second_job.status = "succeeded"

        listed = self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-runs"
        ).get_json()["items"]
        self.assertEqual({root["id"]}, {
            item["output_generation_run_id"] or item["id"]
            for item in listed
        })
        self.assertTrue(
            next(item for item in listed if item["id"] == root["id"])["label"].startswith(
                "Run 1:"
            )
        )
        self.assertTrue(
            next(item for item in listed if item["id"] == first["id"])["label"].startswith(
                "Run 1:"
            )
        )

        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        self.assertIsNone(
            handlers._resume_generation_after_regeneration(first["id"], root["id"])
        )
        resumed_job_id = handlers._resume_generation_after_regeneration(
            second["id"], root["id"]
        )
        self.assertIsNotNone(resumed_job_id)
        with self.database.session() as session:
            self.assertEqual("queued", session.get(GenerationRun, root["id"]).status)
            self.assertEqual(
                resumed_job_id, session.get(GenerationRun, root["id"]).job_id
            )

    def test_new_regeneration_pauses_root_again_after_previous_resume(self):
        root = self._start()
        first = self._start(operation="regenerate", segment_ids=[self.segment_ids[0]])
        with self.database.session() as session:
            session.get(GenerationRun, root["id"]).status = "paused"
            session.get(GenerationRun, first["id"]).status = "completed"

        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        resumed_job_id = handlers._resume_generation_after_regeneration(
            first["id"], root["id"]
        )
        self.assertIsNotNone(resumed_job_id)
        second = self._start(operation="regenerate", segment_ids=[self.segment_ids[1]])

        with self.database.session() as session:
            root_run = session.get(GenerationRun, root["id"])
            second_run = session.get(GenerationRun, second["id"])
            self.assertEqual("pausing", root_run.status)
            self.assertTrue(root_run.pause_requested)
            self.assertEqual(root["id"], second_run.source_generation_run_id)
            self.assertTrue(second_run.resume_source_on_completion)

    def test_running_regeneration_replacement_keeps_one_baton_when_root_paused(self):
        root = self._start()
        first = self._start(operation="regenerate", segment_ids=[self.segment_ids[0]])
        with self.database.session() as session:
            root_run = session.get(GenerationRun, root["id"])
            first_run = session.get(GenerationRun, first["id"])
            first_job = session.get(Job, first["job_id"])
            root_run.status = "paused"
            first_run.status = "running"
            first_job.status = "running"

        second = self._start(operation="regenerate", segment_ids=[self.segment_ids[1]])
        with self.database.session() as session:
            root_run = session.get(GenerationRun, root["id"])
            first_run = session.get(GenerationRun, first["id"])
            second_run = session.get(GenerationRun, second["id"])
            first_job = session.get(Job, first["job_id"])
            second_job = session.get(Job, second["job_id"])
            self.assertEqual(root["id"], first_run.source_generation_run_id)
            self.assertEqual(root["id"], second_run.source_generation_run_id)
            self.assertTrue(root_run.pause_requested)
            self.assertFalse(first_run.resume_source_on_completion)
            self.assertNotIn(
                "auto_resume_source_generation_run_id", first_job.payload_json
            )
            self.assertTrue(second_run.resume_source_on_completion)
            self.assertEqual(
                root["id"],
                second_job.payload_json["auto_resume_source_generation_run_id"],
            )

    def test_replacement_transfers_baton_after_child_terminal_status_commits(self):
        root = self._start()
        first = self._start(operation="regenerate", segment_ids=[self.segment_ids[0]])
        with self.database.session() as session:
            session.get(GenerationRun, root["id"]).status = "paused"
            # run_generation commits this status immediately before opening
            # the transaction that consumes the resume baton.
            session.get(GenerationRun, first["id"]).status = "partial"

        second = self._start(operation="regenerate", segment_ids=[self.segment_ids[1]])
        with self.database.session() as session:
            first_run = session.get(GenerationRun, first["id"])
            second_run = session.get(GenerationRun, second["id"])
            self.assertFalse(first_run.resume_source_on_completion)
            self.assertTrue(second_run.resume_source_on_completion)
            self.assertEqual(root["id"], second_run.source_generation_run_id)

        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        self.assertIsNone(
            handlers._resume_generation_after_regeneration(first["id"], root["id"])
        )
        self.assertIsNotNone(
            handlers._resume_generation_after_regeneration(second["id"], root["id"])
        )

    def test_default_selection_flattens_legacy_nested_regeneration_chain(self):
        root = self._start()
        first = self._start(
            operation="regenerate",
            segment_ids=[self.segment_ids[0]],
            generation_run_id=root["id"],
        )
        with self.database.session() as session:
            session.get(GenerationRun, root["id"]).status = "failed"
            session.get(Job, root["job_id"]).status = "failed"
            session.get(GenerationRun, first["id"]).status = "failed"
            session.get(Job, first["job_id"]).status = "failed"
        nested = self._start(
            operation="regenerate",
            segment_ids=[self.segment_ids[1]],
            generation_run_id=first["id"],
        )
        with self.database.session() as session:
            session.get(GenerationRun, nested["id"]).status = "failed"
            session.get(Job, nested["job_id"]).status = "failed"

        flattened = self._start(
            operation="regenerate", segment_ids=[self.segment_ids[0]]
        )
        self.assertEqual(root["id"], flattened["source_generation_run_id"])

    def test_explicit_pause_cancels_stale_terminal_baton(self):
        root = self._start()
        first = self._start(
            operation="regenerate",
            segment_ids=[self.segment_ids[0]],
            generation_run_id=root["id"],
        )
        with self.database.session() as session:
            root_run = session.get(GenerationRun, root["id"])
            first_run = session.get(GenerationRun, first["id"])
            root_run.status = "paused"
            first_run.status = "completed"

        pause = self.client.post(
            f"/api/v1/generation-runs/{root['id']}/pause", headers=self.headers
        )
        self.assertEqual(202, pause.status_code, pause.get_json())

        replacement = self._start(
            operation="regenerate", segment_ids=[self.segment_ids[0]]
        )
        with self.database.session() as session:
            replacement_run = session.get(GenerationRun, replacement["id"])
            self.assertEqual(root["id"], replacement_run.source_generation_run_id)
            self.assertFalse(replacement_run.resume_source_on_completion)
            first_run = session.get(GenerationRun, first["id"])
            first_job = session.get(Job, first["job_id"])
            self.assertFalse(first_run.resume_source_on_completion)
            self.assertNotIn(
                "auto_resume_source_generation_run_id", first_job.payload_json
            )

        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        self.assertIsNone(
            handlers._resume_generation_after_regeneration(first["id"], root["id"])
        )
        with self.database.session() as session:
            self.assertEqual("paused", session.get(GenerationRun, root["id"]).status)

    def _run_checkpoint_matrix(self, session_id, segment_ids, *, batch_size):
        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        # A cloud service keeps this matrix about run-local checkpoint takes:
        # the native audio_cpp path binds project speech references, and a
        # later selected voice override would (correctly) be refused for
        # disagreeing with that retained binding.
        root_a = self._start(
            session_id,
            run_override={"tts": {"service": "openai", "tts_batch_size": batch_size}},
        )
        calls: list[str] = []
        batch_calls: list[list[str]] = []
        with self._fake_tts(calls, batch_calls, batch_size=batch_size):
            self._run_job(
                handlers,
                {
                    "generation_run_id": root_a["id"],
                    "segment_ids": segment_ids[:2],
                    "operation": "generate",
                },
            )

        with self.database.session() as session:
            session.get(GenerationRun, root_a["id"]).status = "canceled"
            session.get(Job, root_a["job_id"]).status = "canceled"

        root_b = self._start(
            session_id,
            run_override={
                "tts": {
                    "service": "openai",
                    "tts_batch_size": batch_size,
                    "model": "root-model",
                    "voice": "root-voice",
                }
            },
        )
        calls.clear()
        batch_calls.clear()
        with self._fake_tts(calls, batch_calls, batch_size=batch_size):
            self._run_job(
                handlers,
                {
                    "generation_run_id": root_b["id"],
                    "segment_ids": [segment_ids[0]],
                    "operation": "generate",
                },
            )

        with self.database.session() as session:
            root_b_run = session.get(GenerationRun, root_b["id"])
            root_b_run.status = "running"
            original_snapshot = deepcopy(root_b_run.settings_snapshot_json)

        child = self._start(
            session_id,
            operation="regenerate",
            segment_ids=[segment_ids[0]],
            generation_run_id=root_b["id"],
            selected_segment_override={
                "tts": {"model": "child-model", "voice": "child-voice"}
            },
        )
        with self.database.session() as session:
            root_b_run = session.get(GenerationRun, root_b["id"])
            child_run = session.get(GenerationRun, child["id"])
            child_job = session.get(Job, child["job_id"])
            old_take = session.scalar(
                select(AudioTake)
                .where(
                    AudioTake.generation_run_id == root_b["id"],
                    AudioTake.generation_segment_id == segment_ids[0],
                )
                .order_by(AudioTake.created_at)
            )
            child_payload = dict(child_job.payload_json)
            self.assertEqual("pausing", root_b_run.status)
            self.assertTrue(child_run.resume_source_on_completion)
            self.assertEqual(root_b["id"], child_run.output_generation_run_id)
            self.assertIsNotNone(old_take)
            root_b_run.status = "paused"

        calls.clear()
        batch_calls.clear()
        with self._fake_tts(calls, batch_calls, batch_size=batch_size):
            child_result = self._run_job(handlers, child_payload)

        with self.database.session() as session:
            root_b_run = session.get(GenerationRun, root_b["id"])
            resume_job = session.get(Job, root_b_run.job_id)
            child_run = session.get(GenerationRun, child["id"])
            self.assertEqual("queued", root_b_run.status)
            self.assertEqual("resume", resume_job.payload_json["operation"])
            self.assertEqual(root_b["id"], child_run.output_generation_run_id)
            self.assertEqual("partial", child_result["status"])
            resume_payload = dict(resume_job.payload_json)

        calls.clear()
        batch_calls.clear()
        with self._fake_tts(calls, batch_calls, batch_size=batch_size):
            resume_result = self._run_job(handlers, resume_payload)

        with self.database.session() as session:
            root_a_run = session.get(GenerationRun, root_a["id"])
            root_b_run = session.get(GenerationRun, root_b["id"])
            child_run = session.get(GenerationRun, child["id"])
            takes = list(
                session.scalars(
                    select(AudioTake)
                    .where(AudioTake.generation_run_id == root_b["id"])
                    .order_by(AudioTake.created_at)
                ).all()
            )
            replacement = next(
                take
                for take in takes
                if take.generation_segment_id == segment_ids[0]
                and take.id != old_take.id
            )
            old_take = session.get(AudioTake, old_take.id)
            replacement_artifact = session.get(Artifact, replacement.artifact_id)
            self.assertEqual("canceled", root_a_run.status)
            self.assertEqual("completed", root_b_run.status)
            self.assertEqual(original_snapshot, root_b_run.settings_snapshot_json)
            self.assertEqual("completed", old_take.status)
            self.assertFalse(old_take.is_active)
            self.assertTrue(replacement.is_active)
            self.assertEqual(old_take.id, replacement.parent_take_id)
            self.assertEqual(root_b["id"], replacement.generation_run_id)
            self.assertEqual(child["id"], replacement_artifact.metadata_json["generation_task_run_id"])
            self.assertEqual(root_b["id"], replacement_artifact.metadata_json["generation_run_id"])
            self.assertEqual(
                "child-model",
                child_run.settings_snapshot_json["selected_segment_override"]["tts"]["model"],
            )
            self.assertEqual(1, resume_result["skipped"])
            self.assertEqual(2, resume_result["generated"])
            self.assertEqual("completed", resume_result["status"])
            self.assertEqual(1.0, self.app.extensions["pandrator"]["generation"]._run_payload(session, root_b_run)["progress"])

        self.assertEqual({"Two", "Three"}, set(calls))
        self.assertEqual(2, len(calls))
        return batch_calls

    def test_grouped_regeneration_checkpoint_uses_output_run_local_takes(self):
        session_id, segment_ids = self._create_session_with_plan("Checkpoint matrix")
        batch_calls = self._run_checkpoint_matrix(
            session_id,
            segment_ids,
            batch_size=1,
        )
        self.assertEqual([], batch_calls)

    def test_resume_checkpoint_filtering_uses_streaming_batch_path(self):
        session_id, segment_ids = self._create_session_with_plan("Batch checkpoint")
        batch_calls = self._run_checkpoint_matrix(
            session_id,
            segment_ids,
            batch_size=2,
        )
        self.assertTrue(batch_calls)
        self.assertEqual(2, len(batch_calls[-1]))
        self.assertNotIn(segment_ids[0], batch_calls[-1])

    def test_stale_or_missing_artifact_takes_do_not_satisfy_resume_checkpoint(self):
        root = self._start(run_override={"tts": {"tts_batch_size": 1}})
        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        calls: list[str] = []
        with self._fake_tts(calls, [], batch_size=1):
            self._run_job(
                handlers,
                {
                    "generation_run_id": root["id"],
                    "segment_ids": [self.segment_ids[0]],
                    "operation": "generate",
                },
            )
        with self.database.session() as session:
            take = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_run_id == root["id"],
                    AudioTake.generation_segment_id == self.segment_ids[0],
                )
            )
            take.status = "stale"
            session.add(
                AudioTake(
                    generation_segment_id=self.segment_ids[1],
                    generation_run_id=root["id"],
                    status="completed",
                    artifact_id=None,
                )
            )
            session.get(GenerationRun, root["id"]).status = "paused"

        calls.clear()
        with self._fake_tts(calls, [], batch_size=1):
            result = self._run_job(
                handlers,
                {
                    "generation_run_id": root["id"],
                    "segment_ids": [],
                    "operation": "resume",
                },
            )
        self.assertEqual("completed", result["status"])
        self.assertEqual(0, result["skipped"])
        self.assertEqual(3, result["generated"])
        self.assertEqual({"One", "Two", "Three"}, set(calls))

    def test_failed_replacement_keeps_previous_active_take_and_wav(self):
        root = self._start(run_override={"tts": {"tts_batch_size": 1}})
        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        with self._fake_tts([], [], batch_size=1):
            self._run_job(
                handlers,
                {
                    "generation_run_id": root["id"],
                    "segment_ids": [self.segment_ids[0]],
                    "operation": "generate",
                },
            )
        with self.database.session() as session:
            root_run = session.get(GenerationRun, root["id"])
            root_run.status = "failed"
            session.get(Job, root["job_id"]).status = "failed"
            old_take = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_run_id == root["id"],
                    AudioTake.generation_segment_id == self.segment_ids[0],
                )
            )
            old_artifact = session.get(Artifact, old_take.artifact_id)
            old_path = self.app.extensions["pandrator"]["artifacts"].paths.managed_path(
                old_artifact.relative_path
            )

        child = self._start(
            operation="regenerate",
            segment_ids=[self.segment_ids[0]],
            generation_run_id=root["id"],
        )
        with patch.object(
            handlers.tts_providers,
            "synthesize",
            side_effect=RuntimeError("replacement failed"),
        ), self.assertRaises(RuntimeError):
            self._run_job(
                handlers,
                {
                    "generation_run_id": child["id"],
                    "segment_ids": [self.segment_ids[0]],
                    "operation": "regenerate",
                },
            )

        with self.database.session() as session:
            takes = list(
                session.scalars(
                    select(AudioTake).where(
                        AudioTake.generation_run_id == root["id"],
                        AudioTake.generation_segment_id == self.segment_ids[0],
                    )
                ).all()
            )
            self.assertEqual([old_take.id], [take.id for take in takes])
            self.assertTrue(takes[0].is_active)
            self.assertIsNone(takes[0].parent_take_id)
        self.assertTrue(old_path.is_file())

    def test_terminal_parent_filled_by_grouped_regeneration_becomes_completed(self):
        root = self._start(run_override={"tts": {"tts_batch_size": 1}})
        with self.database.session() as session:
            session.get(GenerationRun, root["id"]).status = "canceled"
            session.get(Job, root["job_id"]).status = "canceled"
        child = self._start(
            operation="regenerate",
            segment_ids=list(self.segment_ids),
            generation_run_id=root["id"],
        )
        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        with self._fake_tts([], [], batch_size=1):
            result = self._run_job(
                handlers,
                {
                    "generation_run_id": child["id"],
                    "segment_ids": list(self.segment_ids),
                    "operation": "regenerate",
                },
            )
        self.assertEqual("completed", result["status"])
        latest = self.client.get(
            f"/api/v1/generation-runs/{root['id']}"
        ).get_json()
        self.assertEqual(root["id"], latest["id"])
        self.assertEqual("completed", latest["status"])
        self.assertEqual(1.0, latest["progress"])
        self.assertIsNone(latest["error_message"])

    def test_delete_root_rejects_active_child_then_removes_inactive_group(self):
        root = self._start()
        child = self._start(
            operation="regenerate",
            segment_ids=[self.segment_ids[0]],
            generation_run_id=root["id"],
        )
        other = self._start()
        generation = self.app.extensions["pandrator"]["generation"]
        with self.database.session() as session:
            session.get(GenerationRun, root["id"]).status = "completed"
            session.get(Job, root["job_id"]).status = "succeeded"
            session.get(GenerationRun, child["id"]).status = "queued"
            session.get(GenerationRun, other["id"]).status = "completed"
            session.add(
                AudioTake(
                    generation_segment_id=self.segment_ids[0],
                    generation_run_id=root["id"],
                    status="completed",
                )
            )

        with self.assertRaisesRegex(ValueError, "grouped regeneration"):
            generation.delete_run(root["id"])

        with self.database.session() as session:
            session.get(GenerationRun, child["id"]).status = "completed"
            session.get(Job, child["job_id"]).status = "running"
        with self.assertRaisesRegex(ValueError, "grouped regeneration"):
            generation.delete_run(root["id"])
        with self.database.session() as session:
            session.get(Job, child["job_id"]).status = "succeeded"
        self.assertEqual({"id": root["id"], "status": "deleted"}, generation.delete_run(root["id"]))
        with self.database.session() as session:
            self.assertIsNone(session.get(GenerationRun, root["id"]))
            self.assertIsNone(session.get(GenerationRun, child["id"]))
            self.assertIsNone(session.get(Job, child["job_id"]))
            self.assertIsNone(
                session.scalar(
                    select(AudioTake).where(
                        AudioTake.generation_run_id == root["id"]
                    )
                )
            )
            self.assertIsNotNone(session.get(GenerationRun, other["id"]))

    def _paused_root_with_replacement(self, session_id, segment_ids):
        """One run interrupted by a replacement that still holds its baton."""
        root = self._start(session_id)
        replacement = self._start(
            session_id,
            operation="regenerate",
            segment_ids=[segment_ids[0]],
        )
        with self.database.immediate_session() as session:
            session.get(GenerationRun, root["id"]).status = "paused"
            child_run = session.get(GenerationRun, replacement["id"])
            self.assertTrue(child_run.resume_source_on_completion)
        return root, replacement

    def _mark_replacement_running(self, replacement, *, owner, expires_at):
        with self.database.immediate_session() as session:
            job = session.get(Job, replacement["job_id"])
            job.status = "running"
            job.attempts = 1
            job.max_attempts = 1
            job.lease_owner = owner
            job.lease_generation = 1
            job.lease_expires_at = expires_at
            job.updated_at = utcnow()

    def _released_outcome(self, root, replacement):
        """What a terminal replacement leaves for the parent and the baton."""
        with self.database.session() as session:
            root_run = session.get(GenerationRun, root["id"])
            child_run = session.get(GenerationRun, replacement["id"])
            child_job = session.get(Job, replacement["job_id"])
            resume_job = session.get(Job, root_run.job_id)
            resume_payload = dict(resume_job.payload_json or {})
            self.assertEqual(root["id"], resume_payload.get("generation_run_id"))
            return {
                "root_status": root_run.status,
                "root_pause_requested": root_run.pause_requested,
                "child_status": child_run.status,
                "child_baton": child_run.resume_source_on_completion,
                "child_marker": (
                    "auto_resume_source_generation_run_id"
                    in (child_job.payload_json or {})
                ),
                "child_job_status": child_job.status,
                "parent_job_operation": resume_payload.get("operation"),
            }

    def test_reaped_replacement_releases_its_paused_parent_like_a_failure(self):
        queue = JobQueue(self.database)

        failed_root, failed_replacement = self._paused_root_with_replacement(
            self.session_id, self.segment_ids
        )
        self._mark_replacement_running(
            failed_replacement,
            owner="terminal-replacement-worker",
            expires_at=utcnow() + timedelta(minutes=5),
        )
        self.assertTrue(
            queue.fail(
                failed_replacement["job_id"],
                "terminal-replacement-worker",
                "worker_lease_expired",
                "The worker stopped before this job completed.",
                lease_generation=1,
            )
        )
        # The terminal transition leaves the baton; the worker's claim releases it.
        queue.reconcile()
        expected = self._released_outcome(failed_root, failed_replacement)
        self.assertEqual("queued", expected["root_status"])
        self.assertEqual("resume", expected["parent_job_operation"])

        other_session_id, other_segments = self._create_session_with_plan()
        reaped_root, reaped_replacement = self._paused_root_with_replacement(
            other_session_id, other_segments
        )
        self._mark_replacement_running(
            reaped_replacement,
            owner="reaped-replacement-worker",
            expires_at=utcnow()
            + timedelta(seconds=WORKER_LEASE_SECONDS - 40),
        )
        queue.reconcile()
        with self.database.session() as session:
            reaped_job = session.get(Job, reaped_replacement["job_id"])
            self.assertEqual(
                (reaped_job.status, reaped_job.error_code),
                ("failed", "worker_lease_expired"),
            )

        self.assertEqual(
            self._released_outcome(reaped_root, reaped_replacement),
            expected,
        )

    def test_reaped_replacement_whose_parent_cannot_resume_is_released_later(self):
        """A refused release leaves the reaper's pass standing and is retried."""
        queue = JobQueue(self.database)
        root, replacement = self._paused_root_with_replacement(
            self.session_id, self.segment_ids
        )
        self._mark_replacement_running(
            replacement,
            owner="reaped-replacement-worker",
            expires_at=utcnow() + timedelta(seconds=WORKER_LEASE_SECONDS - 40),
        )
        with self.database.immediate_session() as session:
            root_job_id = session.get(GenerationRun, root["id"]).job_id
            # Enqueueing work for a trashed session is refused.
            session.get(SessionRecord, self.session_id).trashed_at = utcnow()

        with self.assertLogs("pandrator.web.jobs", level="WARNING") as logs:
            queue.reconcile()

        self.assertIn(replacement["id"], "\n".join(logs.output))
        with self.database.session() as session:
            child_job = session.get(Job, replacement["job_id"])
            child_run = session.get(GenerationRun, replacement["id"])
            root_run = session.get(GenerationRun, root["id"])
            self.assertEqual(
                ("failed", "worker_lease_expired"),
                (child_job.status, child_job.error_code),
            )
            # The baton survives the refused release, so it can be retried.
            self.assertTrue(child_run.resume_source_on_completion)
            self.assertEqual("paused", root_run.status)
            self.assertEqual(root_job_id, root_run.job_id)

        with self.database.immediate_session() as session:
            session.get(SessionRecord, self.session_id).trashed_at = None
        queue.reconcile()

        with self.database.session() as session:
            child_run = session.get(GenerationRun, replacement["id"])
            root_run = session.get(GenerationRun, root["id"])
            resume_job = session.get(Job, root_run.job_id)
            self.assertFalse(child_run.resume_source_on_completion)
            self.assertEqual("queued", root_run.status)
            self.assertEqual("resume", (resume_job.payload_json or {}).get("operation"))

    def test_a_refused_release_is_retried_while_the_queue_serves(self):
        """No restart is needed: the reaper's pass tries it again when due."""
        queue = JobQueue(self.database)
        root, replacement = self._paused_root_with_replacement(
            self.session_id, self.segment_ids
        )
        self._mark_replacement_running(
            replacement,
            owner="reaped-replacement-worker",
            expires_at=utcnow() + timedelta(seconds=WORKER_LEASE_SECONDS - 40),
        )
        with self.database.immediate_session() as session:
            session.get(SessionRecord, self.session_id).trashed_at = utcnow()
        clock = [1_000.0]
        with patch("pandrator.web.jobs.time.monotonic", lambda: clock[0]):
            with self.assertLogs("pandrator.web.jobs", level="WARNING"):
                queue.list()  # an ordinary read runs the reaper's pass
            with self.database.immediate_session() as session:
                session.get(SessionRecord, self.session_id).trashed_at = None
            queue.list()  # not due yet
            with self.database.session() as session:
                self.assertEqual("paused", session.get(GenerationRun, root["id"]).status)
            clock[0] += 3_600  # well past any retry interval
            queue.list()

        with self.database.session() as session:
            child_run = session.get(GenerationRun, replacement["id"])
            root_run = session.get(GenerationRun, root["id"])
            resume_job = session.get(Job, root_run.job_id)
            self.assertFalse(child_run.resume_source_on_completion)
            self.assertEqual("queued", root_run.status)
            self.assertEqual("resume", (resume_job.payload_json or {}).get("operation"))

    def test_an_idle_workers_polls_retry_a_refused_release(self):
        """No read, no restart: the worker's own empty polls try it again."""
        queue = JobQueue(self.database)
        root, replacement = self._paused_root_with_replacement(
            self.session_id, self.segment_ids
        )
        self._mark_replacement_running(
            replacement,
            owner="reaped-replacement-worker",
            expires_at=utcnow() + timedelta(seconds=WORKER_LEASE_SECONDS - 40),
        )
        with self.database.immediate_session() as session:
            session.get(SessionRecord, self.session_id).trashed_at = utcnow()
        clock = [1_000.0]
        with patch("pandrator.web.jobs.time.monotonic", lambda: clock[0]):
            with self.assertLogs("pandrator.web.jobs", level="WARNING"):
                queue.reconcile()
            with self.database.immediate_session() as session:
                session.get(SessionRecord, self.session_id).trashed_at = None
            clock[0] += 3_600  # well past any retry interval
            # A lane that claims nothing queued here, so the poll stays idle.
            self.assertIsNone(queue.claim("idle-worker", kinds={"noop"}))

        with self.database.session() as session:
            child_run = session.get(GenerationRun, replacement["id"])
            root_run = session.get(GenerationRun, root["id"])
            self.assertFalse(child_run.resume_source_on_completion)
            self.assertEqual("queued", root_run.status)

    def test_a_reaped_replacement_announces_its_pausing_parent_running_again(self):
        queue = JobQueue(self.database)
        root, replacement = self._paused_root_with_replacement(
            self.session_id, self.segment_ids
        )
        self._mark_replacement_running(
            replacement,
            owner="reaped-replacement-worker",
            expires_at=utcnow() + timedelta(seconds=WORKER_LEASE_SECONDS - 40),
        )
        with self.database.immediate_session() as session:
            root_run = session.get(GenerationRun, root["id"])
            root_run.status = "pausing"
            # The parent is still pausing, so its own worker holds a fresh lease.
            root_job = session.get(Job, root_run.job_id)
            root_job.status = "running"
            root_job.attempts = 1
            root_job.lease_owner = "pausing-root-worker"
            root_job.lease_generation = 1
            root_job.lease_expires_at = utcnow() + timedelta(seconds=WORKER_LEASE_SECONDS)
            root_job.updated_at = utcnow()
            root_job_id = root_job.id
        queue.reconcile()

        with self.database.session() as session:
            self.assertEqual("running", session.get(GenerationRun, root["id"]).status)
            failed_at = session.scalar(
                select(JobEvent.id).where(
                    JobEvent.job_id == replacement["job_id"],
                    JobEvent.event_type == "job.failed",
                )
            )
            announced = session.scalars(
                select(JobEvent).where(
                    JobEvent.job_id == root_job_id,
                    JobEvent.event_type == "job.progress",
                    JobEvent.id > failed_at,
                )
            ).all()
        self.assertEqual(1, len(announced))
        self.assertEqual("running", announced[0].payload_json["status"])
        self.assertEqual(root["id"], announced[0].payload_json["generation_run_id"])

if __name__ == "__main__":
    unittest.main()
