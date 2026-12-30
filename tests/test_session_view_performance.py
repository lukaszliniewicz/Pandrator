"""Session-view performance guards: query budgets, no global caches, row-set equivalence.

These tests pin the profiled session-view bottlenecks without wall-clock
assertions:
- revision_detail must not issue per-segment SQL (deferred-column N+1),
  including with performance/casting enabled;
- provider catalogue builds are request-scoped (a second identical read
  rebuilds) and bounded by distinct catalogue inputs, not by segments;
- the segment-driven takes/artifacts split counts exactly the inner-join
  row set, including adversarial take/artifact states;
- repair_state_hash stays deterministic across calls.
"""

import inspect
import re
import tempfile
import unittest
import uuid
import wave
from collections import Counter
from datetime import datetime, timedelta
from time import perf_counter
from unittest.mock import patch

from sqlalchemy import event, func, select
from sqlalchemy.orm import Session as OrmSession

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
    UsageEvent,
    utcnow,
)
from pandrator.web.generation import generation_history_reads as history_reads
from pandrator.web.generation.generation_history_reads import (
    COMPACT_RUN_SNAPSHOT_KEYS,
    GenerationHistoryReader,
    project_generation_run,
)
from pandrator.web.generation.generation_review import revision_detail
from pandrator.web.ownership.job_identity import job_creation_ownership
from pandrator.web.ownership.usage_identity import bind_usage_ownership
from pandrator.web.plans.generation_audio_identity import (
    IDENTITY_KEY,
    AudioIdentityContext,
)
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership


class SessionViewPerformanceTests(unittest.TestCase):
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
        self.addCleanup(self.database.dispose)

    def _create_session(self, name="Session-view perf"):
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": f"{name} {uuid.uuid4().hex[:8]}", "workflow_kind": "audiobook"},
            headers=self.headers,
        )
        self.assertEqual(201, created.status_code, created.get_json())
        return created.get_json()["id"]

    def _wave_path(self, label):
        directory = self.services["paths"].uploads / "session-view-perf"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{label}-{uuid.uuid4().hex}.wav"
        with wave.open(str(path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\x00\x00" * 1600)
        return path

    def _plan(self, session_id, count, *, voices=("v-a", "v-b", None)):
        segments = []
        for index in range(count):
            voice = voices[index % len(voices)]
            segments.append(
                {
                    "text": f"Speech block number {index} with enough words.",
                    "language": "de" if index % 2 else "en",
                    **({"voice": voice} if voice else {}),
                    "speech_block_provenance": {
                        "schema_version": 1,
                        "source_reference_namespace": "subtitle_ordinal",
                        "source_cues": [
                            {
                                "reference": index,
                                "start_ms": index * 1000,
                                "end_ms": index * 1000 + 900,
                                "display_spans": [[0, 10]],
                                "speech_spans": [[0, 10]],
                            }
                        ],
                    },
                }
            )
        return self.generation.create_plan(
            session_id, source_revision_id=None, settings={}, segments=segments
        )

    def _seed_reusable_takes(self, session_id, revision_id, override):
        snapshot, _ = self.services["workspace_settings"].resolve(session_id, run_override=override)
        with self.database.session() as session:
            context = AudioIdentityContext(session, snapshot)
            segment_ids = list(
                session.scalars(
                    select(GenerationSegment.id)
                    .where(GenerationSegment.plan_revision_id == revision_id)
                    .order_by(GenerationSegment.ordinal)
                )
            )
            expected = {
                segment.id: context.for_segment(segment)
                for segment in session.scalars(
                    select(GenerationSegment).where(GenerationSegment.id.in_(segment_ids))
                )
            }
        for segment_id in segment_ids:
            artifact = self.services["artifacts"].register(
                self._wave_path(segment_id),
                kind="audio",
                role="generation_take",
                session_id=session_id,
                metadata={IDENTITY_KEY: expected[segment_id]},
            )
            with self.database.session() as session:
                segment = plan_blocks.block_by_id(session, segment_id)
                segment.status = "completed"
                session.add(
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=artifact.id,
                        status="completed",
                        is_active=True,
                        duration_ms=100,
                    )
                )
        return segment_ids

    def _statement_log(self):
        log = []

        def _record(conn, cursor, statement, parameters, context, executemany):
            log.append(statement)

        event.listen(self.database.engine, "before_cursor_execute", _record)
        self.addCleanup(event.remove, self.database.engine, "before_cursor_execute", _record)
        return log

    def test_segment_reads_batch_takes_and_artifacts_at_constant_query_budget(self):
        log = self._statement_log()
        counts_by_read = {}
        for count in (1, 10, 50):
            session_id = self._create_session("Segment-read perf")
            plan = self._plan(session_id, count)
            segment_ids = self._seed_reusable_takes(session_id, plan["active_revision_id"], {})
            for name, options in (
                ("full", {}),
                ("compact", {"view": "compact"}),
                ("provenance", {"view": "provenance"}),
                ("search", {"q": "Speech", "text_field": "spoken"}),
                ("source-cue", {"source_cue_id": "0", "radius": 2}),
            ):
                with self.subTest(count=count, read=name):
                    log.clear()
                    payload = self.generation.list_segments(session_id, limit=250, **options)
                    selects = [sql for sql in log if sql.lstrip().upper().startswith("SELECT")]
                    # Include fixed workspace validation and assembly-pause
                    # reads; measured counts stay flat at 1, 10 and 50 segments.
                    budget = {
                        "full": 33,
                        "compact": 30,
                        "provenance": 30,
                        "search": 34,
                        "source-cue": 34,
                    }[name]
                    self.assertLessEqual(len(selects), budget, f"{name}: {count} segments")
                    counts_by_read.setdefault(name, []).append(len(selects))
                    self.assertEqual(1, sum("FROM audio_takes" in sql for sql in selects))
                    # Isolate page take-artifact retrieval by primary key from
                    # any artifact reads used to resolve the settings context.
                    self.assertLessEqual(
                        sum(
                            "FROM artifacts" in sql and "artifacts.id IN" in sql for sql in selects
                        ),
                        1,
                    )
                    expected_count = min(count, 3) if name == "source-cue" else count
                    self.assertEqual(expected_count, len(payload["items"]))
                    self.assertEqual(
                        segment_ids[:expected_count], [item["id"] for item in payload["items"]]
                    )
                    self.assertEqual(plan["active_revision_id"], payload["plan_revision_id"])
                    for item in payload["items"]:
                        self.assertNotIn("plan_revision_id", item)
                        if name == "provenance":
                            self.assertNotIn("takes", item)
                        else:
                            self.assertTrue(item["has_reusable_take"])
                            self.assertEqual("reusable", item["audio_reuse_reason"])
                        if name == "compact":
                            self.assertEqual(1, item["take_count"])
                            self.assertTrue(item["active_take_id"])
                            self.assertTrue(item["has_usable_take"])
                            self.assertNotIn("speech_block_provenance", item)
                        else:
                            cue = item["speech_block_provenance"]["source_cues"][0]
                            self.assertEqual(item["ordinal"] * 1000, cue["start_ms"])
                            self.assertEqual(item["ordinal"] * 1000 + 900, cue["end_ms"])
                            self.assertEqual([[0, 10]], cue["display_spans"])
                            self.assertEqual([[0, 10]], cue["speech_spans"])
                            if name != "provenance":
                                self.assertTrue(item["takes"][0]["is_active"])
                                self.assertEqual(100, item["takes"][0]["duration_ms"])
                        if name == "search":
                            self.assertEqual([{"start": 0, "end": 6}], item["search_matches"])
        for name, counts in counts_by_read.items():
            self.assertEqual(1, len(set(counts)), (name, counts))

    def test_segment_read_computes_the_plan_signature_once_and_only_with_a_cast(self):
        session_id = self._create_session()
        plan = self._plan(session_id, 4)
        self._seed_reusable_takes(session_id, plan["active_revision_id"], self._override())
        for casting in (False, True):
            with self.subTest(casting=casting):
                response = self.client.patch(
                    f"/api/v1/sessions/{session_id}/settings/tts",
                    json={"value": {"casting_enabled": casting}},
                    headers={
                        **self.headers,
                        "If-Match": self.client.get(
                            f"/api/v1/sessions/{session_id}/settings/tts", headers=self.headers
                        ).headers["ETag"],
                    },
                )
                self.assertEqual(200, response.status_code, response.get_json())
                log = self._statement_log()
                self.generation.list_segments(session_id, limit=10)
                signature_reads = [
                    sql
                    for sql in log
                    if "generation_segments.content_hash, generation_revision_blocks.removed" in sql
                ]
                self.assertEqual(int(casting), len(signature_reads), log)

    def test_standalone_segment_reader_matches_facade_and_forwards_every_keyword(self):
        from pandrator.web.generation.generation_segment_reads import GenerationSegmentReader

        session_id = self._create_session()
        self._plan(session_id, 2)
        reader = GenerationSegmentReader(self.database, self.generation.settings)
        self.assertEqual(
            inspect.signature(type(self.generation).list_segments),
            inspect.signature(GenerationSegmentReader.list_segments),
        )
        self.assertEqual(
            reader.list_segments(session_id), self.generation.list_segments(session_id)
        )
        options = {
            "cursor": 3,
            "limit": 17,
            "status": "completed",
            "marked": True,
            "verification": "issues",
            "generation_run_id": "run",
            "plan_revision_id": "revision",
            "view": "provenance",
            "fields": ["text"],
            "end_ordinal": 9,
            "around_ordinal": 5,
            "source_cue_id": "cue",
            "radius": 4,
            "q": "needle",
            "match_case": True,
            "whole_word": True,
            "text_field": "spoken",
            "boundary_flags": False,
            "audio_version_side": "before",
            "take_history": "selected",
            "segment_ids": ["segment-1", "segment-2"],
            "operation": "full",
            "doubtful_only": True,
        }
        replacement_database, replacement_settings = object(), object()
        with (
            patch.object(self.generation, "database", replacement_database),
            patch.object(self.generation, "settings", replacement_settings),
            patch(
                "pandrator.web.generation.generation_service.GenerationSegmentReader"
            ) as reader_class,
        ):
            expected = {"items": []}
            reader_class.return_value.list_segments.return_value = expected
            self.assertIs(expected, self.generation.list_segments(session_id, **options))
            reader_class.assert_called_once_with(replacement_database, replacement_settings)
            reader_class.return_value.list_segments.assert_called_once_with(session_id, **options)

    def test_updated_segment_projection_reads_uncommitted_caller_state_without_session(self):
        from pandrator.web.generation.generation_segment_reads import updated_segment_payload

        session_id = self._create_session()
        plan = self._plan(session_id, 1)
        with self.database.session() as session:
            segment = session.scalar(
                select(GenerationSegment).where(
                    GenerationSegment.plan_revision_id == plan["active_revision_id"]
                )
            )
            segment.text = "Uncommitted caller text"
            segment.marked = True
            session.flush()
            with patch.object(
                self.database, "session", side_effect=AssertionError("nested session")
            ):
                payload = updated_segment_payload(segment)
                self.assertEqual(payload, self.generation._updated_segment_payload(segment))
            self.assertEqual("Uncommitted caller text", payload["text"])
            self.assertTrue(payload["marked"])
            self.assertEqual(plan["active_revision_id"], payload["plan_revision_id"])

    def test_segment_take_metadata_defaults_do_not_bleed_between_takes(self):
        session_id = self._create_session()
        plan = self._plan(session_id, 1)
        segment_id = self._seed_reusable_takes(session_id, plan["active_revision_id"], {})[0]
        rich = {
            "generation_task_run_id": "task-rich",
            "source_text": "source-rich",
            "synthesized_text": "spoken-rich",
            "llm_optimized": "yes",
            "llm_model": "model-rich",
            "audio_verification": {"status": "warning"},
        }
        with self.database.session() as session:
            active = session.scalar(
                select(AudioTake).where(AudioTake.generation_segment_id == segment_id)
            )
            artifact = session.get(Artifact, active.artifact_id)
            artifact.metadata_json = {**artifact.metadata_json, **rich}
            empty = Artifact(
                session_id=session_id,
                kind="audio",
                role="generation_take",
                relative_path=f"empty-{uuid.uuid4().hex}.wav",
                metadata_json={},
            )
            ownership = resolve_artifact_ownership(session, session_id=empty.session_id)
            empty.workspace_id = ownership.workspace_id
            empty.project_id = ownership.project_id
            session.add(empty)
            session.flush()
            active.created_at = datetime(2025, 1, 2, 3, 4, 5)
            session.add_all(
                [
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=artifact.id,
                        created_at=active.created_at - timedelta(seconds=1),
                    ),
                    AudioTake(
                        generation_segment_id=segment_id,
                        artifact_id=empty.id,
                        created_at=active.created_at - timedelta(seconds=2),
                    ),
                    AudioTake(
                        generation_segment_id=segment_id,
                        created_at=active.created_at - timedelta(seconds=3),
                    ),
                ]
            )
        takes = self.generation.list_segments(session_id)["items"][0]["takes"]
        self.assertEqual(4, len(takes))
        for take in takes[:2]:
            for key, value in rich.items():
                self.assertEqual(True if key == "llm_optimized" else value, take[key])
        for take in takes[2:]:
            for key in rich:
                self.assertEqual(False if key == "llm_optimized" else None, take[key])
        self.assertTrue(takes[0]["is_active"])
        self.assertIsNone(takes[-1]["artifact_id"])
        self.assertEqual(
            [
                "2025-01-02T03:04:05+00:00",
                "2025-01-02T03:04:04+00:00",
                "2025-01-02T03:04:03+00:00",
                "2025-01-02T03:04:02+00:00",
            ],
            [take["created_at"] for take in takes],
        )
        for index, take in enumerate(takes):
            self.assertEqual("tts", take["kind"])
            self.assertEqual("completed" if index == 0 else "queued", take["status"])
            self.assertEqual(100 if index == 0 else None, take["duration_ms"])
            self.assertEqual(index == 0, take["is_active"])
            self.assertEqual(1, take["revision"])
            self.assertIsNone(take["generation_run_id"])
            self.assertIsNone(take["parent_take_id"])
            self.assertTrue(take["id"])
        self.assertEqual(takes[0]["artifact_id"], takes[1]["artifact_id"])
        self.assertNotEqual(takes[1]["artifact_id"], takes[2]["artifact_id"])

    def _run_history_fixture(self, count, *, run_status, job_status):
        session_id = self._create_session("Run-history perf")
        plan = self._plan(session_id, 1)
        run_ids = []
        with self.database.session() as session:
            ownership = None
            for sequence in range(1, count + 1):
                job = Job(
                    session_id=session_id,
                    kind="generation",
                    status=job_status,
                    payload_json={"segment_ids": [f"segment-{sequence}"]},
                )
                if ownership is None:
                    ownership = job_creation_ownership(session, session_id=job.session_id)
                job.workspace_id = ownership.workspace_id
                job.project_id = ownership.project_id
                session.add(job)
                session.flush()
                run = GenerationRun(
                    session_id=session_id,
                    plan_revision_id=plan["active_revision_id"],
                    job_id=job.id,
                    sequence_number=sequence,
                    status=run_status,
                    settings_snapshot_json={"tts": {"voice": "history-voice"}},
                )
                session.add(run)
                session.flush()
                run_ids.append(run.id)
        return session_id, run_ids

    @staticmethod
    def _history_selects(log):
        selects = [item for item in log if item.lstrip().upper().startswith("SELECT")]
        blockers = [
            item for item in selects if "FROM jobs" in item and "jobs.lease_expires_at >" in item
        ]
        return selects, blockers

    def _history_assembly(self, session, session_id, run_id, job, *, created_at):
        assembly = OutputAssembly(
            session_id=session_id,
            generation_run_id=run_id,
            job_id=job.id if job else None,
            status="running",
            settings_json={"history_run": run_id},
            created_at=created_at,
        )
        session.add(assembly)
        session.flush()
        session.refresh(assembly)
        return self.generation._assembly_payload(assembly, job)

    def _run_history_assembly_fixture(self, count, *, run_status, job_status):
        session_id, run_ids = self._run_history_fixture(
            count, run_status=run_status, job_status=job_status
        )
        expected = {}
        now = utcnow()
        with self.database.session() as session:
            ownership = None
            for index, run_id in enumerate(run_ids, start=1):
                old_job = Job(session_id=session_id, kind="output.assembly", status="queued")
                if ownership is None:
                    ownership = job_creation_ownership(session, session_id=old_job.session_id)
                old_job.workspace_id = ownership.workspace_id
                old_job.project_id = ownership.project_id
                latest_job = Job(
                    session_id=session_id,
                    kind="output.assembly",
                    status="running",
                    progress=0.25,
                    progress_detail=f"assembly-{index}-running",
                )
                latest_job.workspace_id = ownership.workspace_id
                latest_job.project_id = ownership.project_id
                session.add_all([old_job, latest_job])
                session.flush()
                self._history_assembly(
                    session,
                    session_id,
                    run_id,
                    old_job,
                    created_at=now - timedelta(seconds=1),
                )
                expected[run_id] = self._history_assembly(
                    session,
                    session_id,
                    run_id,
                    latest_job,
                    created_at=now,
                )
        return session_id, run_ids, expected

    def test_run_history_batches_latest_assembly_jobs_with_constant_queries(self):
        log = self._statement_log()
        for run_status, job_status in (("completed", "succeeded"), ("queued", "queued")):
            for count in (1, 10, 50):
                session_id, run_ids, expected = self._run_history_assembly_fixture(
                    count, run_status=run_status, job_status=job_status
                )
                for read_name, read in (
                    ("full", lambda session_id=session_id: self.generation.list_runs(session_id)),
                    (
                        "limit",
                        lambda session_id=session_id: self.generation.list_runs(
                            session_id, limit=1
                        ),
                    ),
                    (
                        "latest",
                        lambda session_id=session_id: [self.generation.latest_run(session_id)],
                    ),
                ):
                    with self.subTest(run_status=run_status, count=count, read=read_name):
                        log.clear()
                        items = read()
                        selects, blockers = self._history_selects(log)
                        self.assertEqual(count if read_name == "full" else 1, len(items))
                        self.assertEqual(run_ids[-1], items[0]["id"])
                        for item in items:
                            self.assertEqual(expected[item["id"]], item["assembly"])
                            self.assertEqual(0.25, item["assembly"]["progress"])
                            self.assertEqual(
                                f"assembly-{item['sequence_number']}-running",
                                item["assembly"]["progress_detail"],
                            )
                        self.assertEqual(
                            [],
                            [
                                sql
                                for sql in selects
                                if "FROM jobs" in sql and "WHERE jobs.id =" in sql
                            ],
                        )
                        # Bounded reads add exactly one lightweight ancestry
                        # query; payload queries stay batched independently of N.
                        budget = 9 if job_status == "queued" else 8
                        self.assertLessEqual(len(selects), budget + (read_name != "full"))
                        self.assertEqual(
                            0 if read_name == "full" else 1,
                            sum("AS history_markers" in sql for sql in selects),
                        )
                        self.assertEqual(1 if job_status == "queued" else 0, len(blockers))

    def test_assembly_job_batch_skips_missing_reused_and_older_jobs(self):
        session_id, run_ids = self._run_history_fixture(
            3, run_status="completed", job_status="succeeded"
        )
        expected = {}
        generation_job_ids = set()
        now = utcnow()
        with self.database.session() as session:
            for run_id in run_ids:
                generation_job_ids.add(session.get(GenerationRun, run_id).job_id)
            reused_job = session.get(Job, session.get(GenerationRun, run_ids[1]).job_id)
            reused_job.progress = 0.6
            reused_job.progress_detail = "reused-generation-job"
            selected_job = Job(
                session_id=session_id,
                kind="output.assembly",
                status="queued",
                progress=0.25,
                progress_detail="selected-queued-assembly-job",
            )
            ownership = job_creation_ownership(session, session_id=selected_job.session_id)
            selected_job.workspace_id = ownership.workspace_id
            selected_job.project_id = ownership.project_id
            session.add(selected_job)
            session.flush()
            selected_job_id = selected_job.id
            for run_id, selected in zip(run_ids, (None, reused_job, selected_job), strict=True):
                older_job = Job(
                    session_id=session_id,
                    kind="output.assembly",
                    status="queued",
                    progress_detail="unused-old-assembly-job",
                )
                older_job.workspace_id = ownership.workspace_id
                older_job.project_id = ownership.project_id
                session.add(older_job)
                session.flush()
                self._history_assembly(
                    session,
                    session_id,
                    run_id,
                    older_job,
                    created_at=now - timedelta(seconds=1),
                )
                expected[run_id] = self._history_assembly(
                    session,
                    session_id,
                    run_id,
                    selected,
                    created_at=now,
                )

        job_batches = []

        def record_job_batch(conn, cursor, statement, parameters, context, executemany):
            if "FROM jobs" in statement and "WHERE jobs.id IN" in statement:
                job_batches.append(set(parameters))

        event.listen(self.database.engine, "before_cursor_execute", record_job_batch)
        self.addCleanup(
            event.remove, self.database.engine, "before_cursor_execute", record_job_batch
        )
        log = self._statement_log()
        items = self.generation.list_runs(session_id)
        selects, blockers = self._history_selects(log)
        self.assertEqual(
            [
                generation_job_ids | {session_id, "generation.repair-existing"},
                {selected_job_id},
            ],
            job_batches,
        )
        self.assertEqual([], blockers)
        self.assertLessEqual(len(selects), 8)
        self.assertEqual(
            [], [sql for sql in selects if "FROM jobs" in sql and "WHERE jobs.id =" in sql]
        )
        self.assertEqual(expected, {item["id"]: item["assembly"] for item in items})
        self.assertEqual(0.0, expected[run_ids[0]]["progress"])
        self.assertIsNone(expected[run_ids[0]]["progress_detail"])
        self.assertEqual(0.6, expected[run_ids[1]]["progress"])
        self.assertEqual("reused-generation-job", expected[run_ids[1]]["progress_detail"])
        self.assertEqual(0.25, expected[run_ids[2]]["progress"])
        self.assertEqual("selected-queued-assembly-job", expected[run_ids[2]]["progress_detail"])

    def test_run_history_queries_are_constant_for_completed_and_queued_runs(self):
        log = self._statement_log()
        for run_status, job_status in (("completed", "succeeded"), ("queued", "queued")):
            for count in (1, 10, 50):
                with self.subTest(run_status=run_status, count=count):
                    session_id, run_ids = self._run_history_fixture(
                        count, run_status=run_status, job_status=job_status
                    )
                    log.clear()
                    items = self.generation.list_runs(session_id)
                    selects, blockers = self._history_selects(log)
                    self.assertEqual(count, len(items))
                    self.assertEqual(run_ids[-1], items[0]["id"])
                    self.assertEqual(count, items[0]["sequence_number"])
                    self.assertEqual(
                        {"tts": {"voice": "history-voice"}},
                        items[0]["settings_snapshot"],
                    )
                    self.assertLessEqual(
                        len(selects),
                        8,
                        f"{len(selects)} SELECTs ({len(blockers)} blockers) for {count} runs",
                    )
                    self.assertEqual(1 if job_status == "queued" else 0, len(blockers))

                    for read in (
                        lambda session_id=session_id: self.generation.list_runs(
                            session_id, limit=1
                        )[0],
                        lambda session_id=session_id: self.generation.latest_run(session_id),
                    ):
                        log.clear()
                        latest = read()
                        selects, blockers = self._history_selects(log)
                        self.assertEqual(run_ids[-1], latest["id"])
                        self.assertEqual(count, latest["sequence_number"])
                        self.assertLessEqual(len(selects), 9)
                        self.assertEqual(1, sum("AS history_markers" in sql for sql in selects))
                        self.assertLessEqual(len(blockers), 1)

    def test_database_only_history_reader_preserves_service_payloads(self):
        session_id, _ = self._run_history_fixture(2, run_status="completed", job_status="succeeded")
        reader = GenerationHistoryReader(self.database)
        self.assertEqual(self.generation.list_runs(session_id), reader.list_runs(session_id))
        self.assertEqual(self.generation.latest_run(session_id), reader.latest_run(session_id))

    def test_limited_and_latest_history_hydrate_only_selected_ordinary_runs(self):
        for count in (10, 200):
            session_id, _ = self._run_history_fixture(
                count, run_status="completed", job_status="succeeded"
            )
            with self.database.session() as session:
                runs = session.scalars(
                    select(GenerationRun).where(GenerationRun.session_id == session_id)
                ).all()
                for run in runs:
                    run.settings_snapshot_json = {
                        "tts": {"voice": "history-voice"},
                        "unused": "x" * 4096,
                    }
                    usage_event = UsageEvent(
                        session_id=session_id,
                        generation_run_id=run.id,
                        provider_key="fixture",
                        model_id="fixture-model",
                        input_tokens=1,
                    )
                    bind_usage_ownership(session, usage_event)
                    session.add(usage_event)
                    for offset in (0, 1):
                        session.add(
                            OutputAssembly(
                                session_id=session_id,
                                generation_run_id=run.id,
                                job_id=run.job_id,
                                status="completed",
                                settings_json={"large_setting": "x" * 4096},
                                created_at=utcnow() + timedelta(seconds=offset),
                            )
                        )
            reader = GenerationHistoryReader(self.database)
            all_items = reader.list_runs(session_id)
            for latest in (False, True):
                loaded = Counter()

                def record_load(_session, instance, counts=loaded):
                    counts[type(instance).__name__] += 1

                event.listen(OrmSession, "loaded_as_persistent", record_load)
                started = perf_counter()
                try:
                    actual = (
                        reader.latest_run(session_id)
                        if latest
                        else reader.list_runs(session_id, limit=3)
                    )
                finally:
                    elapsed = perf_counter() - started
                    event.remove(OrmSession, "loaded_as_persistent", record_load)
                self.assertEqual(all_items[0] if latest else all_items[:3], actual)
                print(
                    {
                        "history_size": count,
                        "latest": latest,
                        "loaded": dict(loaded),
                        "seconds": elapsed,
                    }
                )
                self.assertEqual(1 if latest else 3, loaded["GenerationRun"])
                self.assertEqual(1 if latest else 3, loaded["Job"])
                self.assertEqual(1 if latest else 3, loaded["OutputAssembly"])
                # Usage is aggregated in SQL, never loaded as ORM rows.
                self.assertEqual(0, loaded["UsageEvent"])

    def test_history_hydrates_one_assembly_per_selected_run(self):
        for attempts in (1, 150):
            session_id, run_ids = self._run_history_fixture(
                3, run_status="completed", job_status="succeeded"
            )
            expected = {}
            now = utcnow()
            with self.database.session() as session:
                for run_id in run_ids:
                    for index in range(attempts):
                        session.add(
                            OutputAssembly(
                                session_id=session_id,
                                generation_run_id=run_id,
                                status="completed",
                                settings_json={
                                    "attempt": index,
                                    "large_setting": "x" * 4096,
                                },
                                # Also preserve existing selection for tied dates.
                                created_at=now + timedelta(seconds=index // 2),
                            )
                        )
                session.flush()
                for run_id in run_ids:
                    assembly = session.scalars(
                        select(OutputAssembly)
                        .where(OutputAssembly.generation_run_id == run_id)
                        .order_by(OutputAssembly.created_at.desc())
                    ).first()
                    session.refresh(assembly)
                    expected[run_id] = self.generation._assembly_payload(assembly, None)
                # An uncommitted newest assembly remains visible to its caller.
                newest = OutputAssembly(
                    session_id=session_id,
                    generation_run_id=run_ids[-1],
                    status="queued",
                    settings_json={"uncommitted": True},
                    created_at=now + timedelta(seconds=attempts + 1),
                )
                session.add(newest)
                actual = GenerationHistoryReader(self.database)._run_payload(
                    session, session.get(GenerationRun, run_ids[-1])
                )
                self.assertEqual(newest.id, actual["assembly"]["id"])
                session.refresh(newest)
                expected[run_ids[-1]] = self.generation._assembly_payload(newest, None)

            reader = GenerationHistoryReader(self.database)
            full = reader.list_runs(session_id)
            self.assertEqual(expected, {item["id"]: item["assembly"] for item in full})
            for latest in (False, True):
                loaded = Counter()

                def record_load(_session, instance, counts=loaded):
                    counts[type(instance).__name__] += 1

                event.listen(OrmSession, "loaded_as_persistent", record_load)
                try:
                    actual = (
                        reader.latest_run(session_id)
                        if latest
                        else reader.list_runs(session_id, limit=2)
                    )
                finally:
                    event.remove(OrmSession, "loaded_as_persistent", record_load)
                self.assertEqual(full[0] if latest else full[:2], actual)
                self.assertEqual(1 if latest else 2, loaded["OutputAssembly"])

    def test_bounded_history_preserves_repairs_grouped_usage_and_malformed_markers(self):
        session_id, run_ids = self._run_history_fixture(
            18, run_status="completed", job_status="succeeded"
        )
        other_id, foreign_runs = self._run_history_fixture(
            1, run_status="completed", job_status="succeeded"
        )
        with self.database.session() as session:
            runs = [session.get(GenerationRun, run_id) for run_id in run_ids]
            base = session.get(GenerationPlanRevision, runs[0].plan_revision_id)
            root = runs[0]
            root.settings_snapshot_json = {
                "tts": {"voice": "root-voice", "early_timing_repair": True}
            }
            for index, run in enumerate(runs[1:14], start=1):
                revision = GenerationPlanRevision(
                    plan_id=base.plan_id,
                    revision_number=base.revision_number + index,
                    content_hash=f"history-revision-{index}",
                    settings_json={"large_unused_setting": "x" * 4096},
                    operation_json={
                        "reason": "passage_regroup" if index == 2 else "early_timing_repair",
                        "source_generation_run_id": root.id,
                        "repair_status": "not_applied" if index == 3 else "applied",
                    },
                )
                session.add(revision)
                session.flush()
                run.plan_revision_id = revision.id
                run.source_generation_run_id = root.id if index == 1 else runs[1].id
                run.settings_snapshot_json = {
                    "tts": {"voice": f"child-{index}"},
                    "early_repair_parent_run_id": f"  {root.id}  ",
                }
                if index == 2:
                    run.settings_snapshot_json = {"regroup_parent_run_id": root.id}
                elif index == 4:
                    run.status = "failed"
                elif 5 <= index < 13:
                    marker = [True, 1, 1.5, None, {"bad": root.id}, [root.id], "", foreign_runs[0]]
                    run.settings_snapshot_json = {"early_repair_parent_run_id": marker[index - 5]}
                if index == 13:
                    run.settings_snapshot_json = {
                        "early_repair_parent_run_id": root.id,
                        "regroup_parent_run_id": runs[2].id,
                    }
            # A grouped replacement owns the root's output and usage; a newer
            # unrelated plan must not enter its logical usage summary.
            runs[14].output_generation_run_id = root.id
            runs[14].status = "running"
            runs[15].output_generation_run_id = root.id
            runs[15].plan_revision_id = runs[1].plan_revision_id
            runs[16].output_generation_run_id = root.id
            runs[16].plan_revision_id = runs[5].plan_revision_id
            runs[17].source_generation_run_id = foreign_runs[0]
            for index, run in enumerate(runs):
                usage_event = UsageEvent(
                    session_id=session_id,
                    generation_run_id=run.id,
                    provider_key="fixture",
                    model_id="fixture-model",
                    input_tokens=index + 1,
                    output_tokens=2,
                    cost_usd=0.01 * (index + 1),
                )
                bind_usage_ownership(session, usage_event)
                session.add(usage_event)

        reader = GenerationHistoryReader(self.database)
        for include_repairs in (True, False):
            all_items = reader.list_runs(session_id, include_repairs=include_repairs)
            by_id = {item["id"]: item for item in all_items}

            def root_id(item, by_id=by_id):
                parent = item.get("output_generation_run_id")
                if parent and parent in by_id:
                    return parent
                early = item.get("early_repair_parent_run_id")
                if early and early in by_id:
                    return early
                return item["id"]

            roots = [item for item in all_items if root_id(item) == item["id"]]
            for limit in (0, 1, 3, 13, 30):
                with self.subTest(include_repairs=include_repairs, limit=limit):
                    newest = {item["id"] for item in roots[:limit]}
                    # Work that goes on is listed however old its recording is.
                    working = {root_id(item) for item in all_items if item["status"] == "running"}
                    chosen = newest | working
                    expected = [item for item in all_items if root_id(item) in chosen]
                    self.assertEqual(
                        [item["id"] for item in expected],
                        [
                            item["id"]
                            for item in reader.list_runs(
                                session_id,
                                include_repairs=include_repairs,
                                limit=limit,
                                view="compact",
                            )
                        ],
                    )
                    # A full run can be large, so there the limit counts runs.
                    self.assertEqual(
                        all_items[:limit],
                        reader.list_runs(session_id, include_repairs=include_repairs, limit=limit),
                    )
                    self.assertEqual(
                        len(chosen), sum(1 for item in expected if root_id(item) == item["id"])
                    )
        full = reader.list_runs(session_id)
        root_payload = next(item for item in full if item["id"] == run_ids[0])
        self.assertEqual(run_ids[2], root_payload["result_generation_run_id"])
        self.assertEqual(4, root_payload["timing_repair"]["attempt_count"])
        # The newest ordinary run follows the active grouped replacement in
        # list order, but latest must still prefer the active replacement.
        expected_latest = next(item for item in full if item["id"] == run_ids[14])
        self.assertEqual(expected_latest, reader.latest_run(session_id))
        self.assertEqual(foreign_runs[0], reader.latest_run(other_id)["id"])

    def test_the_short_list_holds_work_on_old_recordings_and_children_of_children(self):
        session_id, run_ids = self._run_history_fixture(
            8, run_status="completed", job_status="succeeded"
        )
        oldest, repair, again = run_ids[0], run_ids[1], run_ids[7]
        with self.database.session() as session:
            root = session.get(GenerationRun, oldest)
            child = session.get(GenerationRun, repair)
            child.source_generation_run_id = root.id
            child.settings_snapshot_json = {"early_repair_parent_run_id": root.id}
            base = session.get(GenerationPlanRevision, root.plan_revision_id)
            revision = GenerationPlanRevision(
                plan_id=base.plan_id,
                revision_number=base.revision_number + 1,
                content_hash="repair-of-the-oldest",
                settings_json={},
                operation_json={
                    "reason": "early_timing_repair",
                    "source_generation_run_id": root.id,
                    "repair_status": "applied",
                },
            )
            session.add(revision)
            session.flush()
            child.plan_revision_id = revision.id
            # Recorded again, into what the repair had made.
            session.get(GenerationRun, again).output_generation_run_id = child.id

        def listed(limit):
            return [
                item["id"]
                for item in GenerationHistoryReader(self.database).list_runs(
                    session_id, limit=limit, view="compact"
                )
            ]

        self.assertEqual([run_ids[6], run_ids[5]], listed(2))
        self.assertEqual(set(run_ids), set(listed(6)))
        with self.database.session() as session:
            session.get(GenerationRun, again).status = "running"
        self.assertEqual([again, run_ids[6], run_ids[5], repair, oldest], listed(2))

    def _compact_history_fixture(self):
        session_id, run_ids = self._run_history_fixture(
            9, run_status="completed", job_status="succeeded"
        )
        pad = {"sentinel_padding": "SENTINEL" * 512}
        with self.database.session() as session:
            runs = [session.get(GenerationRun, run_id) for run_id in run_ids]
            base = session.get(GenerationPlanRevision, runs[0].plan_revision_id)
            root = runs[0]
            root.settings_snapshot_json = {
                "tts": {"voice": "root-voice", "speech_block_early_repair_enabled": True},
                "rvc": {"model": "m"},
                "audio": {"x": 1},
                "generation_control_snapshot": pad,
                **pad,
            }
            for index, run in enumerate(runs[1:5], start=1):
                revision = GenerationPlanRevision(
                    plan_id=base.plan_id,
                    revision_number=base.revision_number + index,
                    content_hash=f"compact-revision-{index}",
                    settings_json={},
                    operation_json={
                        "reason": "passage_regroup" if index == 2 else "early_timing_repair",
                        "source_generation_run_id": root.id,
                        "repair_status": "applied",
                    },
                )
                session.add(revision)
                session.flush()
                run.plan_revision_id = revision.id
                run.source_generation_run_id = root.id
                run.settings_snapshot_json = {
                    "tts": {"voice": f"child-{index}"},
                    "selected_segment_override": {"tts": {"voice": "o"}},
                    "performance_snapshot": pad,
                    (
                        "regroup_parent_run_id" if index == 2 else "early_repair_parent_run_id"
                    ): root.id,
                }
            # A malformed marker, an empty snapshot and explicit nulls.
            runs[5].settings_snapshot_json = {"early_repair_parent_run_id": {"bad": root.id}}
            runs[6].settings_snapshot_json = {}
            runs[7].settings_snapshot_json = {
                "tts": None,
                "rvc": None,
                "audio": None,
                "selected_segment_override": None,
                "early_repair_parent_run_id": None,
                "regroup_parent_run_id": None,
                **pad,
            }
            runs[8].status = "queued"
            queued_job = session.get(Job, runs[8].job_id)
            queued_job.status = "queued"
            running = Job(
                session_id=session_id,
                kind="generation",
                status="running",
                lease_expires_at=utcnow() + timedelta(minutes=5),
            )
            ownership = job_creation_ownership(session, session_id=session_id)
            running.workspace_id = ownership.workspace_id
            running.project_id = ownership.project_id
            session.add(running)
            # Recast: before and after assemblies on one run, plus padded ones.
            now = utcnow()
            for offset, side in enumerate((None, "before", "after", "before")):
                settings = {"history_run": root.id, **pad, "pinned_takes": [pad] * 3}
                if side is not None:
                    settings["audio_version_side"] = side
                session.add(
                    OutputAssembly(
                        session_id=session_id,
                        generation_run_id=root.id,
                        status="completed",
                        settings_json=settings,
                        created_at=now + timedelta(seconds=offset),
                    )
                )
            session.add(
                OutputAssembly(
                    session_id=session_id,
                    generation_run_id=runs[6].id,
                    status="completed",
                    settings_json={},
                    created_at=now,
                )
            )
            runs[4].audio_version_json = {
                "version": 1,
                "kind": "recast",
                "selectors": [{"key": "voice", "label": "Voice"}],
                "target_segment_ids": ["s1", "s2"],
                "before_take_ids": {"s1": "t1"},
                "after_take_ids": {"s1": "t1"},
                "generated_take_ids": {"s1": "t2"},
                "applied_take_ids": {},
                "applied_take_revisions": {},
                "undone": False,
            }
            for offset, side in enumerate(("before", "after", "before")):
                session.add(
                    OutputAssembly(
                        session_id=session_id,
                        generation_run_id=runs[4].id,
                        status="completed",
                        settings_json={"audio_version_side": side, **pad},
                        created_at=now + timedelta(seconds=offset),
                    )
                )
            # An explicit null side is keyed None in the versions map, unlike
            # an absent side, which is keyed "after".
            session.add(
                OutputAssembly(
                    session_id=session_id,
                    generation_run_id=runs[3].id,
                    status="completed",
                    settings_json={"audio_version_side": None, **pad},
                    created_at=now,
                )
            )
            runs[3].audio_version_json = dict(runs[4].audio_version_json)
        return session_id

    def _compact_voiceover_fixtures(self):
        """Voiceover sessions in which every compact snapshot key decides an output."""

        def voiceover(count):
            session_id, run_ids = self._run_history_fixture(
                count, run_status="running", job_status="running"
            )
            with self.database.session() as session:
                session.get(SessionRecord, session_id).workflow_kind = "voiceover"
            return session_id, run_ids

        early = {"speech_block_early_repair_enabled": True}
        pad = {"sentinel_padding": "SENTINEL" * 512}
        mixed_id, run_ids = voiceover(5)
        with self.database.session() as session:
            runs = [session.get(GenerationRun, run_id) for run_id in run_ids]
            root, child = runs[0], runs[4]
            base = session.get(GenerationPlanRevision, root.plan_revision_id)
            root.settings_snapshot_json = {
                "tts": {"voice": "root-voice", **early},
                "rvc": {"model": "m"},
                **pad,
            }
            # Audio or the override can each turn the second pass off.
            runs[1].settings_snapshot_json = {
                "tts": {"voice": "v1", **early},
                "audio": {"performance_enabled": True},
                **pad,
            }
            runs[2].settings_snapshot_json = {
                "tts": {"voice": "v2", **early},
                "selected_segment_override": {"tts": {"casting_enabled": True}},
                **pad,
            }
            runs[3].operation = "rvc"
            runs[3].settings_snapshot_json = {
                "tts": {"voice": "v3"},
                "rvc": {"model": "rvc-model"},
                **pad,
            }
            revision = GenerationPlanRevision(
                plan_id=base.plan_id,
                revision_number=base.revision_number + 1,
                content_hash="compact-voiceover-revision",
                settings_json={},
                operation_json={
                    "reason": "early_timing_repair",
                    "source_generation_run_id": root.id,
                    "repair_status": "applied",
                },
            )
            session.add(revision)
            session.flush()
            child.plan_revision_id = revision.id
            child.source_generation_run_id = root.id
            child.settings_snapshot_json = {
                "tts": {"voice": "child"},
                "early_repair_parent_run_id": root.id,
                **pad,
            }
        sessions = [mixed_id]
        # Audio or the override can each select the second pass on their own.
        for enabling in ({"audio": early}, {"selected_segment_override": {"tts": early}}):
            session_id, (run_id,) = voiceover(1)
            with self.database.session() as session:
                run = session.get(GenerationRun, run_id)
                run.settings_snapshot_json = {"tts": {"voice": "solo"}, **enabling, **pad}
                ownership = job_creation_ownership(session, session_id=session_id)
                repair_job = Job(
                    session_id=session_id,
                    kind="generation.repair-existing",
                    status="succeeded",
                    payload_json={"generation_run_id": run_id},
                )
                repair_job.workspace_id = ownership.workspace_id
                repair_job.project_id = ownership.project_id
                session.add(repair_job)
            sessions.append(session_id)
        # A run that kept earlier audio for some blocks gets no second pass.
        partial_id, (partial_run_id,) = voiceover(1)
        with self.database.session() as session:
            session.get(GenerationRun, partial_run_id).settings_snapshot_json = {
                "tts": {"voice": "partial", **early},
                "generation_selection_scope": "blocks",
                **pad,
            }
        sessions.append(partial_id)
        # One that voices what an interrupted run left names that run.
        completing_id, (interrupted_run_id, completing_run_id) = voiceover(2)
        with self.database.session() as session:
            session.get(GenerationRun, completing_run_id).settings_snapshot_json = {
                "tts": {"voice": "completing", **early},
                "generation_selection_scope": "completion",
                "completes_generation_run_id": interrupted_run_id,
                **pad,
            }
        sessions.append(completing_id)
        return sessions

    def _compact_pairs(self, session_id):
        reader = GenerationHistoryReader(self.database)
        for include_repairs in (True, False):
            for limit in (None, 2, 25):
                actual = [
                    project_generation_run(item, view="compact")
                    for item in reader.list_runs(
                        session_id,
                        include_repairs=include_repairs,
                        limit=limit,
                        view="compact",
                    )
                ]
                # The limit counts something else in the full view.
                listed = {item["id"] for item in actual}
                expected = [
                    project_generation_run(item, view="compact")
                    for item in reader.list_runs(session_id, include_repairs=include_repairs)
                    if item["id"] in listed
                ]
                yield include_repairs, limit, expected, actual

    def test_compact_run_list_equals_projected_full_list(self):
        sessions = [self._compact_history_fixture(), *self._compact_voiceover_fixtures()]
        for index, session_id in enumerate(sessions):
            for include_repairs, limit, expected, actual in self._compact_pairs(session_id):
                with self.subTest(session=index, include_repairs=include_repairs, limit=limit):
                    self.assertTrue(expected)
                    self.assertEqual(expected, actual)
        reader = GenerationHistoryReader(self.database)
        items = reader.list_runs(sessions[0], view="compact")
        self.assertTrue(any(item["early_repair_parent_run_id"] for item in items))
        self.assertTrue(any(item.get("audio_version") for item in items))
        self.assertTrue(any(None in (item.get("audio_version_assemblies") or {}) for item in items))
        second_passes = [
            item["second_pass"]
            for session_id in sessions[1:]
            for item in reader.list_runs(session_id, view="compact")
        ]
        self.assertIn("repair", second_passes)
        self.assertIn(None, second_passes)

    def test_each_compact_snapshot_key_decides_some_compact_output(self):
        sessions = [self._compact_history_fixture(), *self._compact_voiceover_fixtures()]
        for key in COMPACT_RUN_SNAPSHOT_KEYS:
            omitted = tuple(item for item in COMPACT_RUN_SNAPSHOT_KEYS if item != key)
            with self.subTest(omitted=key):
                with patch.object(history_reads, "COMPACT_RUN_SNAPSHOT_KEYS", omitted):
                    differs = any(
                        expected != actual
                        for session_id in sessions
                        for _, _, expected, actual in self._compact_pairs(session_id)
                    )
                self.assertTrue(differs, f"no fixture output depends on {key!r}")

    def test_unknown_run_list_view_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unknown run list view"):
            self.generation.list_runs("no-such-session", view="compact ")

    def test_run_window_limits_roots_and_keeps_their_children(self):
        """The 25-run window holds visible runs, not hidden regeneration children."""
        session_id, run_ids = self._run_history_fixture(
            27, run_status="completed", job_status="succeeded"
        )
        with self.database.session() as session:
            root = session.get(GenerationRun, run_ids[0])
            for number, run_id in enumerate(run_ids, start=1):
                run = session.get(GenerationRun, run_id)
                run.sequence_number = number
                if run is not root:
                    run.operation = "regenerate"
                    run.plan_revision_id = root.plan_revision_id
                    run.source_generation_run_id = root.id
                    run.output_generation_run_id = root.id
        items = self.generation.list_runs(session_id, limit=25, view="compact")
        self.assertEqual(27, len(items))
        self.assertEqual(1, sum(1 for item in items if not item.get("output_generation_run_id")))
        self.assertIn(run_ids[0], {item["id"] for item in items})
        self.assertEqual(
            self.generation.list_runs(session_id, view="compact"),
            items,
        )

    def test_thirty_regenerations_stay_in_the_run_window_with_the_whole_cost(self):
        from tests.web_test_support import usage_summary

        session_id, run_ids = self._run_history_fixture(
            31, run_status="completed", job_status="succeeded"
        )
        root_id = run_ids[0]
        with self.database.session() as session:
            root = session.get(GenerationRun, root_id)
            root.operation = "generate"
            for sequence, run_id in enumerate(run_ids[1:], start=2):
                run = session.get(GenerationRun, run_id)
                run.operation = "regenerate"
                run.sequence_number = sequence
                run.source_generation_run_id = root_id
                run.output_generation_run_id = root_id
            events = []
            for _index in range(31):
                event = UsageEvent(
                    session_id=session_id,
                    generation_run_id=root_id,
                    stage="tts_generation",
                    provider_key="paid",
                    model_id="tts-1",
                    input_tokens=20,
                    cached_input_tokens=0,
                    output_tokens=0,
                    cost_usd=0.01,
                    raw_usage_json={"commercial": True, "estimated": True},
                )
                bind_usage_ownership(session, event)
                events.append(event)
            session.add_all(events)
            session.flush()
            expected_cost = usage_summary(events)["total_cost_usd"]

        items = self.client.get(
            f"/api/v1/sessions/{session_id}/generation-runs?limit=25&view=compact",
            headers=self.headers,
        ).get_json()["items"]
        root = next(item for item in items if item["id"] == root_id)
        self.assertIsNone(root["output_generation_run_id"])
        self.assertEqual(
            30, sum(1 for item in items if item["output_generation_run_id"] == root_id)
        )
        self.assertAlmostEqual(expected_cost, root["usage"]["total_cost_usd"], delta=1e-9)
        self.assertEqual(31, root["usage"]["event_count"])

    def test_run_window_pages_follow_root_ordinals_without_overlap(self):
        session_id, run_ids = self._run_history_fixture(
            60, run_status="completed", job_status="succeeded"
        )
        with self.database.session() as session:
            ordered = sorted(
                (session.get(GenerationRun, run_id) for run_id in run_ids),
                key=lambda run: run.sequence_number,
            )
            # The 30 newer runs are roots; each older run is one root's
            # hidden regeneration child.
            for index, run in enumerate(ordered[:30]):
                run.output_generation_run_id = ordered[30 + index].id
                run.operation = "regenerate"
        first = self.generation.list_runs(session_id, limit=25, view="compact")
        roots = [item for item in first if not item.get("output_generation_run_id")]
        children = [item for item in first if item.get("output_generation_run_id")]
        self.assertEqual(25, len(roots))
        self.assertEqual(25, len(children))
        self.assertEqual(
            {item["output_generation_run_id"] for item in children}, {item["id"] for item in roots}
        )
        older_roots = [
            item
            for item in self.generation.list_runs(session_id, view="compact")
            if not item.get("output_generation_run_id")
            and item["id"] not in {root["id"] for root in roots}
        ]
        self.assertEqual(5, len(older_roots))
        self.assertFalse({item["id"] for item in older_roots} & {item["id"] for item in first})

    def test_early_repair_children_stay_in_the_window(self):
        repair_session_id = self._compact_history_fixture()
        repair_items = self.generation.list_runs(repair_session_id, limit=5, view="compact")
        repair_children = [item for item in repair_items if item.get("early_repair_parent_run_id")]
        self.assertEqual(9, len(repair_items))
        self.assertEqual(4, len(repair_children))
        self.assertEqual(1, len({item["early_repair_parent_run_id"] for item in repair_children}))

    def test_compact_run_keeps_three_tts_labels(self):
        payload = {
            "id": "run-1",
            "settings_snapshot": {
                "tts": {
                    "service": "openai",
                    "model": "gpt-4o-mini-tts",
                    "voice": "coral",
                    "speed": 1.2,
                    "api_key": "sk-secret",
                },
                "rvc": {"model": "hidden"},
            },
        }
        compact = project_generation_run(payload, view="compact")
        self.assertNotIn("settings_snapshot", compact)
        self.assertEqual(
            {"service": "openai", "model": "gpt-4o-mini-tts", "voice": "coral"},
            compact["speech_settings"],
        )

    # A whole settings column as a select-list item. Key extracts and JSON
    # probes pass the column as a function argument, after "(" instead.
    _WHOLE_SETTINGS_COLUMN = re.compile(
        r"(?:\bSELECT|,)\s+"
        r"(?:generation_runs\.settings_snapshot_json|output_assemblies\.settings_json)"
        r"(?:\s+AS\s+\w+)?\s*(?:,|\bFROM\b)"
    )

    def _record_settings_loads(self, read):
        """Run ``read`` and report its run and assembly loads and whole-column selects.

        A load is ``(kind, whole)``, where ``whole`` means the settings column
        was already in the instance state when the row loaded.
        """
        seen = []
        statements = []

        def record_load(_session, instance):
            if isinstance(instance, GenerationRun):
                seen.append(("run", "settings_snapshot_json" in instance.__dict__))
            elif isinstance(instance, OutputAssembly):
                seen.append(("assembly", "settings_json" in instance.__dict__))

        def record_statement(conn, cursor, statement, parameters, context, executemany):
            if self._WHOLE_SETTINGS_COLUMN.search(statement):
                statements.append(statement)

        event.listen(OrmSession, "loaded_as_persistent", record_load)
        event.listen(self.database.engine, "before_cursor_execute", record_statement)
        try:
            result = read()
        finally:
            event.remove(self.database.engine, "before_cursor_execute", record_statement)
            event.remove(OrmSession, "loaded_as_persistent", record_load)
        return result, seen, statements

    def _stored_settings(self, session_id):
        with self.database.session() as session:
            runs = {
                run.id: run.settings_snapshot_json
                for run in session.scalars(
                    select(GenerationRun).where(GenerationRun.session_id == session_id)
                )
            }
            assemblies = {
                assembly.id: assembly.settings_json
                for assembly in session.scalars(
                    select(OutputAssembly).where(OutputAssembly.session_id == session_id)
                )
            }
        return runs, assemblies

    def test_compact_run_list_never_loads_whole_snapshots_or_settings(self):
        session_id = self._compact_history_fixture()
        stored = self._stored_settings(session_id)
        reader = GenerationHistoryReader(self.database)
        # The pattern does match the full view's loads, so its silence below
        # means the compact view selected no whole column.
        _, _, full_statements = self._record_settings_loads(
            lambda: reader.list_runs(session_id, limit=3)
        )
        self.assertTrue(full_statements)
        for limit in (None, 3):
            with self.subTest(limit=limit):
                items, seen, statements = self._record_settings_loads(
                    lambda limit=limit: reader.list_runs(session_id, limit=limit, view="compact")
                )
                self.assertTrue(items)
                self.assertTrue(any(kind == "run" for kind, _ in seen))
                self.assertTrue(any(kind == "assembly" for kind, _ in seen))
                self.assertFalse([entry for entry in seen if entry[1]])
                self.assertEqual([], statements)
                self.assertNotIn("SENTINEL", repr(items))
        # The narrowed values are never written back, including by the
        # no-limit branch, whose session commits on exit.
        self.assertEqual(stored, self._stored_settings(session_id))

    def test_compact_run_list_route_never_loads_whole_snapshots_or_settings(self):
        session_id = self._compact_history_fixture()
        stored = self._stored_settings(session_id)
        url = f"/api/v1/sessions/{session_id}/generation-runs"
        _, _, full_statements = self._record_settings_loads(
            lambda: self.client.get(f"{url}?limit=25", headers=self.headers)
        )
        self.assertTrue(full_statements)
        for query in ("view=compact&limit=25", "view=compact"):
            with self.subTest(query=query):
                response, seen, statements = self._record_settings_loads(
                    lambda query=query: self.client.get(f"{url}?{query}", headers=self.headers)
                )
                self.assertEqual(200, response.status_code, response.get_json())
                self.assertTrue(response.get_json()["items"])
                self.assertTrue(any(kind == "run" for kind, _ in seen))
                self.assertFalse([entry for entry in seen if entry[1]])
                self.assertEqual([], statements)
        self.assertEqual(stored, self._stored_settings(session_id))

    def test_history_selection_and_hydration_share_a_read_snapshot(self):
        session_id, run_ids = self._run_history_fixture(
            2, run_status="completed", job_status="succeeded"
        )
        reader = GenerationHistoryReader(self.database)
        expected = reader.list_runs(session_id)[0]
        read_index = reader._history_index
        writer_connections = []

        def write_after_index(session, selected_session_id):
            indexed = read_index(session, selected_session_id)
            with self.database.immediate_session() as writer:
                self.assertIsNot(session.connection().connection, writer.connection().connection)
                writer_connections.append(True)
                run = writer.get(GenerationRun, run_ids[-1])
                run.status = "failed"
                job = writer.get(Job, run.job_id)
                job.status = "failed"
                job.error_message = "committed during history read"
            return indexed

        with patch.object(reader, "_history_index", side_effect=write_after_index):
            self.assertEqual(expected, reader.latest_run(session_id))
        self.assertEqual([True], writer_connections)
        current = reader.latest_run(session_id)
        self.assertEqual("failed", current["status"])
        self.assertEqual("committed during history read", current["error_message"])

    def test_empty_history_remains_empty(self):
        reader = GenerationHistoryReader(self.database)
        session_id = self._create_session("Empty history")
        self.assertEqual([], reader.list_runs(session_id, limit=3))
        self.assertIsNone(reader.latest_run(session_id))

    def test_history_payload_reads_changes_in_caller_session(self):
        session_id, run_ids = self._run_history_fixture(
            1, run_status="completed", job_status="succeeded"
        )
        reader = GenerationHistoryReader(self.database)
        with self.database.session() as session:
            run = session.get(GenerationRun, run_ids[0])
            run.status = "paused"
            run.settings_snapshot_json = {"tts": {"voice": "uncommitted-voice"}}
            with patch.object(
                self.database, "session", side_effect=AssertionError("nested transaction")
            ):
                projected = reader._run_payload(session, run)
            self.assertEqual(session_id, projected["session_id"])
            self.assertEqual("paused", projected["status"])
            self.assertEqual(
                {"tts": {"voice": "uncommitted-voice"}}, projected["settings_snapshot"]
            )

    def _run_payload_parity_history(self):
        """A history carrying every payload kind one run's read must reproduce.

        Built from the compact-history fixture (plain runs, verified repair
        and regroup children, a queued run, a recast audio version with its
        before/after assemblies, and assemblies on several runs), plus a
        regenerate that outputs into an earlier ordinary run.
        """
        session_id = self._compact_history_fixture()
        with self.database.session() as session:
            runs = list(
                session.scalars(
                    select(GenerationRun)
                    .where(GenerationRun.session_id == session_id)
                    .order_by(GenerationRun.sequence_number)
                )
            )
            source = runs[1]
            job = Job(session_id=session_id, kind="generation", status="succeeded")
            ownership = job_creation_ownership(session, session_id=session_id)
            job.workspace_id = ownership.workspace_id
            job.project_id = ownership.project_id
            session.add(job)
            session.flush()
            regenerated = GenerationRun(
                session_id=session_id,
                plan_revision_id=source.plan_revision_id,
                job_id=job.id,
                sequence_number=(runs[-1].sequence_number or 0) + 1,
                operation="regenerate",
                status="completed",
                source_generation_run_id=source.id,
                output_generation_run_id=source.id,
                settings_snapshot_json={
                    "tts": {"voice": "regenerated-voice"},
                    "selected_segment_override": {"tts": {"voice": "regenerated-voice"}},
                },
            )
            session.add(regenerated)
            session.flush()
            run_ids = [run.id for run in runs] + [regenerated.id]
        return session_id, run_ids

    def test_one_run_payload_equals_the_whole_history_payload(self):
        session_id, run_ids = self._run_payload_parity_history()
        reader = GenerationHistoryReader(self.database)
        with self.database.session() as session:
            full = reader._run_history_context(session, session_id)
            runs = list(full["runs"])
            reasons = {
                operation.get("reason")
                for history in full["histories"].values()
                for operation in history.repair_operations.values()
            }
            # The kinds this history proves, so a thinner fixture cannot make
            # the parity check pass vacuously.
            self.assertTrue(
                any(run.operation == "regenerate" and run.output_generation_run_id for run in runs)
            )
            self.assertTrue(any(run.audio_version_json for run in runs))
            self.assertTrue(full["assemblies_by_run_id"])
            self.assertTrue(any(full["histories"][run.id].is_repair_child(run.id) for run in runs))
            self.assertIn("passage_regroup", reasons)
            self.assertTrue(any(run.status == "queued" for run in runs))
        for run_id in run_ids:
            with self.subTest(run=run_id), self.database.session() as session:
                actual = reader._run_payload(session, session.get(GenerationRun, run_id))
            with self.database.session() as session:
                context = reader._run_history_context(session, session_id)
                expected = reader._run_payload(
                    session, context["runs_by_id"][run_id], _context=context
                )
            self.assertEqual(expected, actual)

    def test_one_run_payload_loads_only_the_runs_it_needs(self):
        reader = GenerationHistoryReader(self.database)
        loaded = {}
        for earlier in (2, 6):
            session_id, run_ids = self._run_history_fixture(
                earlier + 1, run_status="completed", job_status="succeeded"
            )
            selected = run_ids[-1]

            def read(selected=selected):
                with self.database.session() as session:
                    return reader._run_payload(session, session.get(GenerationRun, selected))

            payload, seen, statements = self._record_settings_loads(read)
            self.assertEqual(selected, payload["id"])
            whole_runs = [entry for entry in seen if entry[0] == "run" and entry[1]]
            run_statements = [
                statement
                for statement in statements
                if "generation_runs.settings_snapshot_json" in statement
            ]
            loaded[earlier] = (len(whole_runs), len(run_statements))
        # The selected run itself, in full, whatever the number of earlier
        # runs; the unchanged tree loads every run of the session (three with
        # two earlier runs, seven with six).
        self.assertEqual(loaded[2], loaded[6])
        self.assertLessEqual(loaded[2][0], 1)
        self.assertLessEqual(loaded[2][1], 2)

    def test_queued_run_selects_earliest_live_same_session_blocker(self):
        session_id, run_ids = self._run_history_fixture(1, run_status="queued", job_status="queued")
        other_session_id = self._create_session("Other blocker session")
        now = utcnow()
        with self.database.session() as session:
            candidates = []
            for index, (owner, status, lease) in enumerate(
                (
                    (other_session_id, "running", now + timedelta(hours=1)),
                    (session_id, "running", now - timedelta(seconds=1)),
                    (session_id, "running", None),
                    (session_id, "succeeded", now + timedelta(hours=1)),
                    (session_id, "running", now + timedelta(hours=1)),
                    (session_id, "running", now + timedelta(hours=1)),
                    (session_id, "running", now + timedelta(hours=1)),
                )
            ):
                candidate = Job(
                    session_id=owner,
                    kind=f"blocker-{index}",
                    status=status,
                    lease_expires_at=lease,
                    created_at=now + timedelta(seconds=index),
                    progress_detail=f"detail-{index}",
                )
                ownership = job_creation_ownership(session, session_id=candidate.session_id)
                candidate.workspace_id = ownership.workspace_id
                candidate.project_id = ownership.project_id
                session.add(candidate)
                session.flush()
                candidates.append(candidate.id)
        log = self._statement_log()
        item = self.generation.list_runs(session_id)[0]
        self.assertEqual(
            {"id": candidates[4], "kind": "blocker-4", "progress_detail": "detail-4"},
            item["waiting_for_job"],
        )
        self.assertEqual(["segment-1"], item["queued_segment_ids"])
        self.assertEqual(1, len(self._history_selects(log)[1]))
        with self.database.session() as session:
            context = self.generation._run_history_context(session, session_id)
            self.assertEqual(candidates[4:6], [job.id for job in context["blocking_jobs"]])
            run = context["runs_by_id"][run_ids[0]]
            # Simulate a queued Job becoming a running candidate between the
            # batch job read and blocker query: identity still excludes itself.
            own_job = context["jobs_by_id"][run.job_id]
            context["blocking_jobs"] = [own_job, context["blocking_jobs"][0]]
            log.clear()
            projected = self.generation._run_payload(session, run, _context=context)
            self.assertEqual(item["waiting_for_job"], projected["waiting_for_job"])
            self.assertEqual([], self._history_selects(log)[0])
            context["blocking_jobs"].reverse()
            projected = self.generation._run_payload(session, run, _context=context)
            self.assertEqual(item["waiting_for_job"], projected["waiting_for_job"])
            self.assertEqual([], self._history_selects(log)[0])

    def test_running_job_does_not_wait_for_itself_or_query_blockers(self):
        session_id, run_ids = self._run_history_fixture(
            1, run_status="running", job_status="running"
        )
        with self.database.session() as session:
            run = session.get(GenerationRun, run_ids[0])
            job = session.get(Job, run.job_id)
            job.lease_expires_at = utcnow() + timedelta(hours=1)
        log = self._statement_log()
        item = self.generation.list_runs(session_id)[0]
        self.assertIsNone(item["waiting_for_job"])
        self.assertEqual([], item["queued_segment_ids"])
        self.assertEqual([], self._history_selects(log)[1])
        with self.database.session() as session:
            context = self.generation._run_history_context(session, session_id)
            self.assertEqual([], context["blocking_jobs"])

    @staticmethod
    def _override(**tts):
        return {
            "tts": {
                "service": "openai",
                "model": "model-a",
                "voice": "voice-a",
                "language": "en",
                "tts_batch_size": 1,
                **tts,
            }
        }

    def test_revision_detail_has_no_per_segment_queries_with_casting(self):
        from pandrator.web.cast.generation_controls import save_generation_controls

        session_id = self._create_session()
        first = self._plan(session_id, 40)
        with self.database.session() as session:
            save_generation_controls(
                session,
                session_id,
                expected_revision=0,
                characters=[],
                cast={"narrator": {"voice": "voice-a"}},
            )
        self._seed_reusable_takes(session_id, first["active_revision_id"], self._override())
        current = self.client.get(
            f"/api/v1/sessions/{session_id}/settings/tts", headers=self.headers
        ).get_json()
        changed = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {**current["effective"], "casting_enabled": True}},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, changed.status_code, changed.get_json())

        log = self._statement_log()
        revision_detail(self.database, session_id, first["active_revision_id"])
        segment_selects = [item for item in log if "FROM generation_segments" in item]
        take_selects = [item for item in log if "FROM audio_takes" in item]
        artifact_selects = [item for item in log if "FROM artifacts" in item]
        # Statement budget scales with the single inspected revision, never
        # with segments: 40 segments must not add ~40 queries.
        self.assertLessEqual(
            len(segment_selects),
            6,
            f"{len(segment_selects)} generation_segments SELECTs in {len(log)} statements",
        )
        self.assertLessEqual(len(take_selects), 4)
        # Settings resolution issues one artifact lookup per role (~14);
        # the identity loop itself adds a single IN query.
        self.assertLessEqual(len(artifact_selects), 20)

    def test_catalogue_is_built_once_per_distinct_inputs_process_wide(self):
        from pandrator.logic import tts_service_catalogue

        session_id = self._create_session()
        plan = self._plan(session_id, 60)
        self._seed_reusable_takes(session_id, plan["active_revision_id"], self._override())
        with patch.object(
            tts_service_catalogue,
            "_default_service_config_templates",
            wraps=tts_service_catalogue._default_service_config_templates,
        ) as builds:
            revision_detail(self.database, session_id, plan["active_revision_id"])
            first_call = builds.call_count
            revision_detail(self.database, session_id, plan["active_revision_id"])
            second_call = builds.call_count - first_call
        # Bounded by distinct catalogue inputs (3 voice combos share one
        # snapshot catalogue), not by the 60 segments.
        self.assertLessEqual(first_call, 3, f"catalogue rebuilt {first_call}x")
        # The same inputs read again are served from the process memo: the
        # catalogue is built once per distinct input, not once per read.
        self.assertEqual(second_call, 0, f"catalogue rebuilt {second_call}x")

    def test_identity_split_matches_join_row_set_on_adversarial_takes(self):
        session_id = self._create_session()
        plan = self._plan(session_id, 4, voices=("v-a",))
        revision_id = plan["active_revision_id"]
        segment_ids = self._seed_reusable_takes(session_id, revision_id, self._override())
        # revision_detail inspects current session settings, so persist the
        # override the takes were seeded with before counting reuse.
        current = self.client.get(
            f"/api/v1/sessions/{session_id}/settings/tts", headers=self.headers
        ).get_json()
        changed = self.client.put(
            f"/api/v1/sessions/{session_id}/settings/tts",
            json={"value": {**current["effective"], **self._override()["tts"]}},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, changed.status_code, changed.get_json())
        with self.database.session() as session:
            # Inactive duplicate take: inner join row set ignores it.
            session.add(
                AudioTake(
                    generation_segment_id=segment_ids[1],
                    artifact_id=None,
                    status="completed",
                    is_active=False,
                    duration_ms=50,
                )
            )
            # Take whose artifact is deleted: excluded like the join filter.
            doomed = self.services["artifacts"].register(
                self._wave_path("doomed"),
                kind="audio",
                role="generation_take",
                session_id=session_id,
            )
            session.add(
                AudioTake(
                    generation_segment_id=segment_ids[2],
                    artifact_id=doomed.id,
                    status="completed",
                    is_active=True,
                    duration_ms=100,
                )
            )
            session.flush()
            session.get(Artifact, doomed.id).state = "deleted"
            # Removed segment with a completed take: totals keep it, the
            # identity loop skips it exactly like the removed filter.
            removed = plan_blocks.block_by_id(session, segment_ids[3])
            removed.removed = True
        item = revision_detail(self.database, session_id, revision_id)["revision"]
        self.assertEqual(4, item["segment_count"])
        self.assertEqual(3, item["active_segment_count"])
        self.assertEqual(3, item["reusable_segment_count"])
        self.assertEqual(0, item["stale_segment_count"])
        self.assertEqual(0, item["audio_identity_unknown_segment_count"])

    def test_generation_progress_counts_use_the_revision_listing_index(self):
        session_id = self._create_session()
        plan = self._plan(session_id, 1)
        revision_id = plan["active_revision_id"]
        other_session_id = self._create_session("Other progress plan")
        other_plan = self._plan(other_session_id, 1)

        with self.database.session() as session:
            current_segment = session.scalar(
                select(GenerationSegment).where(GenerationSegment.plan_revision_id == revision_id)
            )
            current_segment.status = "ready"
            session.add_all(
                [
                    GenerationSegment(
                        plan_revision_id=revision_id,
                        ordinal=2,
                        text="Included completed segment",
                        status="completed",
                    ),
                    GenerationSegment(
                        plan_revision_id=revision_id,
                        ordinal=3,
                        text="Removed completed segment",
                        status="completed",
                        removed=True,
                    ),
                    GenerationSegment(
                        plan_revision_id=revision_id,
                        ordinal=4,
                        text="Removed ready segment",
                        status="ready",
                        removed=True,
                    ),
                ]
            )
            other_segment = session.scalar(
                select(GenerationSegment).where(
                    GenerationSegment.plan_revision_id == other_plan["active_revision_id"]
                )
            )
            other_segment.status = "completed"

        with self.database.session() as session:
            total = session.scalar(
                select(func.count())
                .select_from(GenerationSegment)
                .where(
                    GenerationSegment.plan_revision_id == revision_id,
                    GenerationSegment.removed.is_(False),
                )
            )
            completed = session.scalar(
                select(func.count())
                .select_from(GenerationSegment)
                .where(
                    GenerationSegment.plan_revision_id == revision_id,
                    GenerationSegment.removed.is_(False),
                    GenerationSegment.status == "completed",
                )
            )
            ready = session.scalar(
                select(func.count())
                .select_from(GenerationSegment)
                .where(
                    GenerationSegment.plan_revision_id == revision_id,
                    GenerationSegment.removed.is_(False),
                    GenerationSegment.status == "ready",
                )
            )
        self.assertEqual(2, total)
        self.assertEqual(1, completed)
        self.assertEqual(1, ready)

        with self.database.engine.connect() as connection:
            self.assertIsNone(
                connection.exec_driver_sql(
                    "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_stat1'"
                ).scalar_one_or_none()
            )
            query_plan = connection.exec_driver_sql(
                "EXPLAIN QUERY PLAN SELECT count(*) "
                "FROM generation_revision_blocks AS l "
                "JOIN generation_segments AS s ON s.id = l.block_id "
                "WHERE l.revision_id = ? AND l.removed IS 0 AND s.status = ?",
                (revision_id, "completed"),
            ).all()
        details = [str(row[3]).upper() for row in query_plan]
        # 0090 split the block table: the revision's listing is searched by
        # revision and each block by its ID, so the count is still index-served
        # and never scans a whole table.
        self.assertTrue(details, details)
        self.assertTrue(
            all("USING" in detail and "INDEX" in detail for detail in details),
            details,
        )

    def test_repair_state_hash_is_deterministic(self):
        from pandrator.web.repair import repair_batches as batches

        session_id = self._create_session()
        plan = self._plan(session_id, 6)
        self._seed_reusable_takes(session_id, plan["active_revision_id"], self._override())
        with self.database.session() as session:
            first = batches.repair_state_hash(session, plan["active_revision_id"])
        with self.database.session() as session:
            second = batches.repair_state_hash(session, plan["active_revision_id"])
        self.assertEqual(first, second)


if __name__ == "__main__":
    unittest.main()
