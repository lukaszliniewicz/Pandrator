import tempfile
import threading
import unittest
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pydub import AudioSegment
from pydub.generators import Sine
from sqlalchemy import func, insert, select, update

from pandrator.logic.dubbing.audio_sync import align_audio_blocks
from pandrator.logic.dubbing.models import AudioAlignmentBlock
from pandrator.web.cast import plan_blocks
from pandrator.web.db.database import Database
from pandrator.web.db.models import (
    Artifact,
    AudioTake,
    Document,
    DocumentRevision,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    Job,
    Segment,
    generation_blocks_table,
    generation_run_takes_table,
    utcnow,
)
from pandrator.web.generation.generation_review import revision_history
from pandrator.web.generation.generation_service import GenerationService
from pandrator.web.ownership.job_identity import job_creation_ownership
from pandrator.web.projects.models import Project
from pandrator.web.repair.rejected_attempts import clear_rejected_attempts
from pandrator.web.repair.voiceover_repair import (
    _load_groups,
    advance_timing,
    preview_early_blocks,
)
from pandrator.web.sessions.sessions import SessionService
from pandrator.web.settings.workspace_settings import WorkspaceSettingsService
from pandrator.web.workflow.workflow_handlers import WorkflowHandlers
from tests.web_test_support import (
    place_test_sounds,
    placed_test_sounds,
    prepare_web_test_data_root,
    timing_repairs_of,
)


class VoiceoverRepairTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = prepare_web_test_data_root(self.temporary.name)
        self.database = Database(self.paths.database)
        self.handlers = WorkflowHandlers(self.database, self.paths)
        self.record = SessionService(self.database).create(
            "Early repair", workflow_kind="voiceover"
        )
        (self.paths.sessions / self.record.storage_key).mkdir()
        self.first = "The first complete sentence."
        self.second = "The second complete sentence."

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def plan(
        self,
        *,
        enabled=True,
        previous=False,
        groups=1,
        tail=(),
        record=None,
        cue_times=((0, 3000), (5000, 8000)),
        stride=10000,
        audio=None,
    ):
        """Build one voiceover fixture.

        ``record`` builds the same plan in another session and returns its
        ids, so one test can compare two passes over identical fixtures.
        ``cue_times`` and ``stride`` place the two cues of each two-cue block
        and the start of the next one; ``audio`` adds audio settings.
        """
        owner = record or self.record
        cues = []
        if previous:
            cues.append((0, 2000, "An earlier complete sentence."))
        for index in range(groups):
            start = (3000 if previous else 0) + index * stride
            cues.extend(
                [
                    (start + cue_times[0][0], start + cue_times[0][1], self.first),
                    (start + cue_times[1][0], start + cue_times[1][1], self.second),
                ]
            )
        cues.append((cues[-1][1] + 2000, cues[-1][1] + 4000, "The unchanged closing sentence."))
        cues.extend(tail)
        with self.database.session() as session:
            document = Document(session_id=owner.id, stage="translation", language="en")
            session.add(document)
            session.flush()
            revision = DocumentRevision(
                document_id=document.id,
                revision_number=1,
                content_hash="repair-fixture",
            )
            session.add(revision)
            session.flush()
            source_id = revision.id
            for ordinal, (start, end, text) in enumerate(cues):
                session.add(
                    Segment(
                        revision_id=source_id,
                        ordinal=ordinal,
                        start_ms=start,
                        end_ms=end,
                        text=text,
                    )
                )
            document.active_revision_id = source_id
        records = []
        offset = 0
        while offset < len(cues):
            count = 2 if cues[offset][2] == self.first else 1
            selected = cues[offset : offset + count]
            text = " ".join(cue[2] for cue in selected)
            spans = []
            cursor = 0
            for index, (start, end, cue_text) in enumerate(selected):
                spans.append(
                    {
                        "reference": offset + index + 1,
                        "start_ms": start,
                        "end_ms": end,
                        "display_text": cue_text,
                        "speech_text": cue_text,
                        "display_spans": [[cursor, cursor + len(cue_text)]],
                        "speech_spans": [[cursor, cursor + len(cue_text)]],
                    }
                )
                cursor += len(cue_text) + 1
            records.append(
                {
                    "text": text,
                    "node_kind": "subtitle_cue",
                    "source_segment_ids": list(range(offset + 1, offset + count + 1)),
                    "alignment_group": f"a{offset}",
                    "speech_block_provenance": {
                        "source_cues": spans,
                        "source_reference_namespace": "subtitle_ordinal",
                    },
                }
            )
            offset += count
        revision_id, segment_ids = self.handlers._store_generation_plan(
            owner.id,
            records,
            settings={},
            source_revision_id=source_id,
        )
        with self.database.session() as session:
            run = GenerationRun(
                session_id=owner.id,
                sequence_number=int(
                    session.scalar(
                        select(func.max(GenerationRun.sequence_number)).where(
                            GenerationRun.session_id == owner.id
                        )
                    )
                    or 0
                )
                + 1,
                plan_revision_id=revision_id,
                status="queued",
                settings_snapshot_json={
                    "tts": {
                        "service": "XTTS",
                        "speech_block_generation_mode": "legacy",
                        "speech_block_early_repair_enabled": enabled,
                    },
                    "audio": {
                        "synchronization_speed": 1.2,
                        "synchronization_delay_ms": 0,
                        **(audio or {}),
                    },
                    "text": {"llm_tts_optimization": False},
                },
            )
            session.add(run)
            session.flush()
            run_id = run.id
        if record is not None:
            return revision_id, segment_ids, run_id
        self.revision_id, self.segment_ids = revision_id, segment_ids
        self.run_id = run_id

    def ordinary_synth(self):
        """Deterministic takes: the two-cue block is longer than one cue."""

        def ordinary(text, *_args, **_kwargs):
            return Sine(440).to_audio_segment(
                duration=2000 if text.startswith(self.first) and self.second in text else 1000
            )

        return ordinary

    def generate(self, synth=None, event=None, segment_ids=None, run_id=None, lease=None):
        from pandrator.web.plans.generation_performance_snapshot import (
            performance_runtime_settings,
        )
        from pandrator.web.plans.speech_plan_workspace import freeze_speech_snapshot

        run_id = run_id or self.run_id
        # Real generation admission freezes the complete semantic window
        # before TTS starts. These tests invoke run_generation directly, so
        # reproduce that admission step for contextual runs. Tests for
        # intentionally legacy/unfrozen runs may still create one with
        # tts_context_mode=off and mutate it after generation.
        with self.database.session() as session:
            run = session.get(GenerationRun, run_id)
            snapshot = dict(run.settings_snapshot_json or {})
            settings = performance_runtime_settings(snapshot)
            if settings.get("tts_context_mode", "off") != "off" and not snapshot.get(
                "semantic_context_snapshot"
            ):
                freeze_speech_snapshot(session, run.plan_revision_id, snapshot, preserve_words=True)
                run.settings_snapshot_json = snapshot

        with patch(
            "pandrator.logic.tts_handler.text_to_audio",
            side_effect=synth or self.ordinary_synth(),
        ) as mocked:
            payload = {"generation_run_id": run_id, "operation": "generate"}
            if segment_ids is not None:
                payload["segment_ids"] = list(segment_ids)
            if lease is not None:
                # The queue injects the lease pair into a leased job's payload.
                payload["_job_id"] = lease["job_id"]
                payload["_lease_generation"] = lease["lease_generation"]
            result = self.handlers.run_generation(
                payload,
                lambda *_args: None,
                event or threading.Event(),
            )
        return result, mocked.call_count

    def active(self, session_id=None):
        with self.database.session() as session:
            return session.scalar(
                select(GenerationPlan.active_revision_id).where(
                    GenerationPlan.session_id == (session_id or self.record.id)
                )
            )

    def repairs(self):
        return [
            item
            for item in revision_history(self.database, self.record.id)["items"]
            if item["reason"] == "early_timing_repair"
        ]

    def select_alternate_closing_take(self):
        segment_id = self.segment_ids[-1]
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, segment_id)
            expected_revision = segment.revision
            original = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_segment_id == segment_id,
                    AudioTake.is_active.is_(True),
                )
            )
            alternate = AudioTake(
                generation_segment_id=segment_id,
                artifact_id=original.artifact_id,
                settings_hash=original.settings_hash,
                duration_ms=original.duration_ms,
                status="completed",
            )
            session.add(alternate)
            session.flush()
            alternate_id = alternate.id
        service = GenerationService(
            self.database, self.handlers.jobs, WorkspaceSettingsService(self.database)
        )
        service.select_take(segment_id, alternate_id, expected_revision)
        return alternate_id

    def assert_closing_take_selected(self, take_id):
        with self.database.session() as session:
            selected = list(
                session.scalars(
                    select(AudioTake.id).where(
                        AudioTake.generation_segment_id == self.segment_ids[-1],
                        AudioTake.is_active.is_(True),
                    )
                )
            )
        self.assertEqual([take_id], selected)

    def repair_service(self):
        return GenerationService(
            self.database,
            self.handlers.jobs,
            WorkspaceSettingsService(self.database),
            self.handlers.artifacts,
        )

    def second_fixture(self):
        """A second voiceover session, so one test can compare two passes."""

        record = SessionService(self.database).create("Baseline repair", workflow_kind="voiceover")
        (self.paths.sessions / record.storage_key).mkdir()
        return record

    def pass_revisions(self, session_id=None):
        """The early-timing-repair revisions of one fixture, in order."""

        with self.database.session() as session:
            rows = list(
                session.scalars(
                    select(GenerationPlanRevision)
                    .join(
                        GenerationPlan,
                        GenerationPlan.id == GenerationPlanRevision.plan_id,
                    )
                    .where(GenerationPlan.session_id == (session_id or self.record.id))
                    .order_by(GenerationPlanRevision.revision_number)
                )
            )
        return [
            dict(row.operation_json or {})
            for row in rows
            if (row.operation_json or {}).get("reason") == "early_timing_repair"
        ]

    def active_state(self, revision_id):
        """Each active block's text and its selected take's measured length."""

        with self.database.session() as session:
            rows = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == revision_id)
                    .order_by(GenerationSegment.ordinal)
                )
            )
            state = []
            for row in rows:
                take = session.scalar(
                    select(AudioTake).where(
                        AudioTake.generation_segment_id == row.id,
                        AudioTake.is_active.is_(True),
                        AudioTake.status == "completed",
                    )
                )
                state.append((row.text, take.duration_ms if take is not None else None))
        return state

    def claim_repair_job(self, worker="explicit-repair-worker"):
        job = self.handlers.jobs.claim(
            worker, lease_seconds=300, kinds=("generation.repair-existing",)
        )
        self.assertIsNotNone(job)
        assert job is not None
        return job

    def fail_as_lost_lease(self, job: Job, worker="explicit-repair-worker"):
        """Fail a job as the queue does when its worker's lease is lost."""

        self.assertTrue(
            self.handlers.jobs.fail(
                job.id,
                worker,
                "worker_lease_lost",
                "The worker stopped before this job completed.",
                lease_generation=job.lease_generation,
            )
        )

    def run_queued_repair_job(self, *, event=None, synth=None):
        """Claim the queued repair job and run it under its own lease."""

        from pandrator.web.db.job_execution import current_job_lease

        job = self.claim_repair_job()
        lease_token = current_job_lease.set(
            {
                "job_id": job.id,
                "owner_id": job.lease_owner,
                "lease_generation": job.lease_generation,
            }
        )
        try:
            with patch(
                "pandrator.logic.tts_handler.text_to_audio",
                side_effect=synth or self.ordinary_synth(),
            ):
                result = self.handlers.run_repair_existing_generation(
                    {
                        **dict(job.payload_json),
                        "_job_id": job.id,
                        "_lease_generation": job.lease_generation,
                    },
                    lambda *_args: None,
                    event or threading.Event(),
                )
        finally:
            current_job_lease.reset(lease_token)
        return job, result

    def complete_repair_job(self, job, result):
        self.handlers.jobs.complete(
            job.id,
            "explicit-repair-worker",
            result,
            lease_generation=job.lease_generation,
        )

    def give_root_a_workflow_job(self, *, status="succeeded"):
        """Link the fixture's run to a workflow continuation job, as a real one is."""

        with self.database.immediate_session() as session:
            project = session.get(Project, self.record.project_id)
            job = Job(
                workspace_id=project.workspace_id,
                project_id=self.record.project_id,
                session_id=self.record.id,
                kind="workflow.continue",
                status=status,
                payload_json={"session_id": self.record.id, "target_stage": "export"},
                result_json={
                    "artifacts": [
                        {
                            "stage": "generate_audio",
                            "generation_run_id": self.run_id,
                        }
                    ],
                    "target_stage": "export",
                },
                progress=1.0,
                attempts=1,
            )
            session.add(job)
            session.flush()
            session.get(GenerationRun, self.run_id).job_id = job.id
            return job.id

    def stage_repair_child(self, job_id, *, status="queued"):
        """Stage one child of an explicit repair job, as its worker would."""

        with self.database.immediate_session() as session:
            root = session.get(GenerationRun, self.run_id)
            sequence = (
                int(
                    session.scalar(
                        select(func.max(GenerationRun.sequence_number)).where(
                            GenerationRun.session_id == root.session_id
                        )
                    )
                    or 0
                )
                + 1
            )
            child = GenerationRun(
                session_id=root.session_id,
                plan_revision_id=root.plan_revision_id,
                source_generation_run_id=root.id,
                job_id=job_id,
                sequence_number=sequence,
                operation="generate",
                status=status,
                settings_snapshot_json={"early_repair_parent_run_id": root.id},
            )
            session.add(child)
            session.flush()
            return child.id

    def after_next_acceptance(self, callback):
        """Call ``callback`` in the acceptance path, once one has committed."""

        import pandrator.web.repair.voiceover_repair as repair_module

        adopt = repair_module._adopt_refreshed_takes

        def accepting(groups, staged_neighbours):
            adopt(groups, staged_neighbours)
            callback()

        return patch.object(repair_module, "_adopt_refreshed_takes", side_effect=accepting)

    def stop_after_next_acceptance(self, event, *, on_accept=None):
        """Stop the pass where a lost lease does, right after an acceptance."""

        def stop():
            if on_accept is not None:
                on_accept()
            event.set()

        return self.after_next_acceptance(stop)

    def uninterrupted_explicit_pass(self, *, groups=2, plan_options=None, synth=None):
        """One completed explicit pass over a fixture of its own.

        ``synth`` is a factory, called once for generation and once for the
        repair, so a counting synthesiser starts afresh in each.
        """

        record = self.second_fixture()
        _revision, _segments, run_id = self.plan(
            enabled=False, groups=groups, record=record, **(plan_options or {})
        )
        self.generate(run_id=run_id, synth=synth() if synth else None)
        timing_repairs_of(self.repair_service()).request(run_id)
        job, result = self.run_queued_repair_job(synth=synth() if synth else None)
        self.complete_repair_job(job, result)
        return record, run_id, result

    def interrupted_explicit_pass(self, *, groups=2, plan_options=None, synth=None):
        """Generate a fixture and stop its explicit pass after one acceptance."""

        self.plan(enabled=False, groups=groups, **(plan_options or {}))
        self.generate(synth=synth() if synth else None)
        event = threading.Event()
        timing_repairs_of(self.repair_service()).request(self.run_id)
        with self.stop_after_next_acceptance(event):
            job, result = self.run_queued_repair_job(event=event, synth=synth() if synth else None)
        self.fail_as_lost_lease(job)
        return job, result

    def test_completing_an_interrupted_voiceover_repairs_the_takes_it_kept(self):
        # The first run was to voice the whole plan and stopped after a block;
        # that block is the one that needs a split.
        self.plan()
        with self.database.session() as session:
            first = session.get(GenerationRun, self.run_id)
            first.settings_snapshot_json = {
                **first.settings_snapshot_json,
                "generation_selection_scope": "plan",
            }
        self.generate(segment_ids=[self.segment_ids[0]])
        interrupted_id = self.run_id
        with self.database.session() as session:
            first = session.get(GenerationRun, interrupted_id)
            self.assertEqual("partial", first.status)
            kept = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_run_id == interrupted_id,
                    AudioTake.is_active.is_(True),
                )
            )
            run = GenerationRun(
                session_id=first.session_id,
                plan_revision_id=first.plan_revision_id,
                sequence_number=first.sequence_number + 1,
                status="queued",
                settings_snapshot_json={
                    **first.settings_snapshot_json,
                    "missing_only": True,
                    "generation_request_segment_ids": [self.segment_ids[-1]],
                    "generation_selection_scope": "completion",
                    "completes_generation_run_id": interrupted_id,
                },
            )
            session.add(run)
            session.flush()
            session.execute(
                insert(generation_run_takes_table).values(
                    run_id=run.id,
                    block_id=kept.generation_segment_id,
                    take_id=kept.id,
                )
            )
            self.run_id = run.id

        result, calls = self.generate(segment_ids=[self.segment_ids[-1]])

        # One missing block, then the two halves of the block that was kept.
        self.assertEqual(3, calls)
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertNotEqual(self.revision_id, self.active())
        self.assertEqual("applied", self.repairs()[0]["repair_status"])
        listed = self.history_run(self.run_id)
        self.assertEqual(interrupted_id, listed["completes_generation_run_id"])
        self.assertIsNone(listed["second_pass_skip_reason"])
        self.assertEqual(1, listed["timing_repair"]["applied_count"])

    def history_run(self, run_id):
        from pandrator.web.generation.generation_history_reads import GenerationHistoryReader

        return next(
            item
            for item in GenerationHistoryReader(self.database).list_runs(self.record.id)
            if item["id"] == run_id
        )

    def _check_native_repair_pause(self, stage):
        self.plan()
        service = GenerationService(
            self.database, self.handlers.jobs, WorkspaceSettingsService(self.database)
        )
        job = self.handlers.jobs.enqueue(
            "generation.run", {"generation_run_id": self.run_id}, session_id=self.record.id
        )
        with self.database.session() as session:
            session.get(GenerationRun, self.run_id).job_id = job.id
        claimed = self.handlers.jobs.claim("repair-pause-fixture")
        self.assertEqual(job.id, claimed.id)
        observed = {}
        calls = 0

        def request_pause():
            self.assertEqual("pausing", service.request_pause(self.run_id)["status"])
            with self.database.session() as session:
                takes = list(
                    session.scalars(
                        select(AudioTake).where(AudioTake.generation_run_id == self.run_id)
                    )
                )
                observed["takes"] = [(take.id, take.artifact_id, take.created_at) for take in takes]
                observed["files"] = {
                    take.artifact_id: self.paths.managed_path(
                        session.get(Artifact, take.artifact_id).relative_path
                    ).read_bytes()
                    for take in takes
                }
            self.assertEqual(2, len(observed["takes"]))

        def synth(text, *_args, **_kwargs):
            nonlocal calls
            calls += 1
            if stage == "child" and calls == 3:
                request_pause()
            return Sine(440).to_audio_segment(
                duration=(2000 if text.startswith(self.first) and self.second in text else 1000)
            )

        def progress(_value, detail=None):
            if stage == "inspection" and detail == "Repairing timing: 1 of 2 blocks":
                request_pause()

        from pandrator.web.repair import voiceover_repair

        # The stop check may still remember its last answer when the next
        # request is due: no request may start on that memory.
        with (
            patch.object(voiceover_repair, "_STOP_ANSWER_SECONDS", 3600),
            patch("pandrator.logic.tts_handler.text_to_audio", side_effect=synth),
        ):
            result = self.handlers.run_generation(
                {"generation_run_id": self.run_id}, progress, threading.Event()
            )
        self.assertEqual("paused", result["status"])
        self.assertEqual(0, result["repaired_blocks"])
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual(2 if stage == "inspection" else 3, calls)
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            self.assertEqual("paused", run.status)
            self.assertTrue(run.pause_requested)
        self.handlers.jobs.complete(
            job.id, "repair-pause-fixture", result, lease_generation=claimed.lease_generation
        )
        with self.database.session() as session:
            self.assertEqual("paused", session.get(GenerationRun, self.run_id).status)
        resumed = service.resume(self.run_id)
        self.assertEqual("queued", resumed["status"])
        resumed_job = self.handlers.jobs.claim("repair-resume-fixture")
        self.assertEqual(resumed["job_id"], resumed_job.id)
        with patch(
            "pandrator.logic.tts_handler.text_to_audio",
            return_value=(Sine(440).to_audio_segment(duration=1000)),
        ) as synthesize:
            result = self.handlers.run_generation(
                resumed_job.payload_json, lambda *_args: None, threading.Event()
            )
        resume_calls = synthesize.call_count
        self.handlers.jobs.complete(
            resumed_job.id,
            "repair-resume-fixture",
            result,
            lease_generation=resumed_job.lease_generation,
        )
        self.assertEqual("completed", result["status"])
        self.assertEqual((0, 2), (result["generated"], result["skipped"]))
        self.assertEqual(2, resume_calls)
        self.assertEqual(1, result["repaired_blocks"])
        with self.database.session() as session:
            for take_id, artifact_id, created_at in observed["takes"]:
                take = session.get(AudioTake, take_id)
                self.assertEqual(artifact_id, take.artifact_id)
                self.assertEqual(created_at, take.created_at)
                self.assertTrue(take.is_active)
                self.assertEqual("completed", take.status)
                path = self.paths.managed_path(session.get(Artifact, artifact_id).relative_path)
                self.assertEqual(observed["files"][artifact_id], path.read_bytes())

    def test_native_pause_during_repair_inspection_preserves_checkpoint_and_resume(self):
        self._check_native_repair_pause("inspection")

    def test_native_pause_during_repair_child_preserves_checkpoint_and_resume(self):
        self._check_native_repair_pause("child")

    def test_disabled_keeps_original_plan_and_number_of_generations(self):
        self.plan(enabled=False)
        result, calls = self.generate()
        self.assertEqual(2, calls)
        self.assertEqual(self.revision_id, self.active())
        self.assertNotIn("repaired_blocks", result)

    def test_repairs_once_reuses_unchanged_takes_and_preserves_original(self):
        self.plan()
        result, calls = self.generate()
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertEqual(4, calls)
        self.assertNotEqual(self.revision_id, self.active())
        self.assertNotEqual(self.run_id, result["generation_run_id"])
        self.assertEqual("automatic", self.repairs()[0]["origin"])
        self.assertEqual("applied", self.repairs()[0]["repair_status"])
        with self.database.session() as session:
            original = list(
                session.scalars(select(AudioTake).where(AudioTake.generation_run_id == self.run_id))
            )
            self.assertEqual(2, len(original))
            self.assertTrue(all(take.is_active for take in original))
            new = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == self.active())
                    .order_by(GenerationSegment.ordinal)
                )
            )
            self.assertEqual(
                [self.first, self.second, "The unchanged closing sentence."],
                [item.text for item in new],
            )
            clone = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_segment_id == new[-1].id,
                    AudioTake.generation_run_id == result["generation_run_id"],
                )
            )
            self.assertIn(clone.parent_take_id, [take.id for take in original])
            self.assertEqual(
                self.revision_id,
                session.get(GenerationPlanRevision, self.active()).parent_revision_id,
            )
            from pandrator.web.repair.repair_batches import GUARD_KEY, repair_state_hash

            accepted = session.get(GenerationPlanRevision, self.active())
            guard = accepted.operation_json[GUARD_KEY]
            self.assertEqual(guard["base_state_hash"], repair_state_hash(session, self.revision_id))
            self.assertEqual(guard["result_state_hash"], repair_state_hash(session, self.active()))
        # The staged run reads back only the takes it made itself: the clones
        # of unchanged takes and the ones it synthesised.
        staged_id = result["generation_run_id"]
        _staged_groups, staged_takes = _load_groups(self.handlers, staged_id, own_takes=True)
        with self.database.session() as session:
            staged_segments = int(
                session.scalar(
                    select(func.count())
                    .select_from(GenerationSegment)
                    .where(
                        GenerationSegment.plan_revision_id == self.active(),
                        GenerationSegment.removed.is_(False),
                    )
                )
                or 0
            )
            owners = {
                session.get(AudioTake, take_id).generation_run_id
                for take_id in staged_takes.values()
            }
        self.assertEqual(staged_segments, len(staged_takes))
        self.assertEqual({staged_id}, owners)

    def test_an_accepted_repair_takes_the_sounds_along(self):
        self.plan()
        divided, closing = self.segment_ids
        cues = place_test_sounds(
            self.database,
            self.record.id,
            self.revision_id,
            [
                {"kind": "before_segment", "segment_id": divided},
                {"kind": "after_segment", "segment_id": divided},
                {"kind": "after_segment", "segment_id": closing},
            ],
        )
        result, _calls = self.generate()
        self.assertEqual(1, result["repaired_blocks"])
        left, right, kept = self.active_block_ids()
        self.assertEqual(
            [("ready", left), ("ready", right), ("ready", kept)],
            placed_test_sounds(self.database, self.record.id, cues),
        )

    def active_block_ids(self):
        with self.database.session() as session:
            return list(
                session.scalars(
                    select(GenerationSegment.id)
                    .where(GenerationSegment.plan_revision_id == self.active())
                    .order_by(GenerationSegment.ordinal)
                )
            )

    def _lease_this_run(self, worker_id):
        job = self.handlers.jobs.enqueue(
            "generation.run",
            {"generation_run_id": self.run_id, "operation": "generate"},
            session_id=self.record.id,
        )
        claimed = self.handlers.jobs.claim(worker_id)
        self.assertEqual(job.id, claimed.id)
        with self.database.immediate_session() as session:
            session.get(GenerationRun, self.run_id).job_id = job.id
        return {
            "job_id": job.id,
            "owner_id": worker_id,
            "lease_generation": claimed.lease_generation,
        }

    def test_a_worker_that_lost_its_lease_does_not_activate_its_repair(self):
        # The old worker finished synthesis, but recovery handed its job to a
        # successor just before activation: the active revision stays put.
        import pandrator.web.repair.voiceover_repair as repair_module
        from pandrator.web.db.job_execution import current_job_lease

        self.plan()
        lease = self._lease_this_run("old-worker")
        real_check = repair_module.job_lease_held

        def hand_over_then_check(session, **kwargs):
            job = session.get(Job, lease["job_id"])
            job.lease_owner = "successor"
            job.lease_generation = lease["lease_generation"] + 1
            session.flush()
            return real_check(session, **kwargs)

        token = current_job_lease.set(lease)
        try:
            with patch.object(repair_module, "job_lease_held", side_effect=hand_over_then_check):
                result, _calls = self.generate(lease=lease)
        finally:
            current_job_lease.reset(token)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual(
            [("stopped", "generation_stopped")],
            [(item["repair_status"], item["repair_reason"]) for item in self.repairs()],
        )

    def test_a_worker_that_lost_its_lease_leaves_its_rejection_open(self):
        # The replacement overran (a decision on its merits), but the job had
        # been handed on before the outcome was written: a successor must try
        # the block again, so the attempt is recorded stopped.
        import pandrator.web.repair.voiceover_repair as repair_module
        from pandrator.web.db.job_execution import current_job_lease

        self.plan()
        lease = self._lease_this_run("old-worker")
        real_check = repair_module.job_lease_held

        def hand_over_then_check(session, **kwargs):
            job = session.get(Job, lease["job_id"])
            job.lease_owner = "successor"
            session.flush()
            return real_check(session, **kwargs)

        def synth(text, *_args, **_kwargs):
            is_child = text in (self.first, self.second)
            return Sine(440).to_audio_segment(duration=16000 if is_child else 2000)

        token = current_job_lease.set(lease)
        try:
            with patch.object(repair_module, "job_lease_held", side_effect=hand_over_then_check):
                result, _calls = self.generate(synth, lease=lease)
        finally:
            current_job_lease.reset(token)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual(
            [("stopped", "generation_stopped")],
            [(item["repair_status"], item["repair_reason"]) for item in self.repairs()],
        )

    def test_a_rejection_judged_against_replaced_audio_leaves_the_block_open(self):
        # The editor replaced a take on the plan after the attempt was staged;
        # the attempt's own audio then overran. Its rejection judged audio the
        # plan no longer holds, so it is recorded as interrupted, not decided.
        state = {"changed": False}

        def synth(text, *_args, **_kwargs):
            is_child = text in (self.first, self.second)
            if is_child and not state["changed"]:
                state["changed"] = True
                with self.database.immediate_session() as session:
                    take = session.scalar(
                        select(AudioTake)
                        .join(
                            GenerationSegment,
                            GenerationSegment.id == AudioTake.generation_segment_id,
                        )
                        .where(
                            GenerationSegment.plan_revision_id == self.revision_id,
                            AudioTake.is_active.is_(True),
                        )
                    )
                    take.revision += 1
            return Sine(440).to_audio_segment(duration=16000 if is_child else 2000)

        self.plan()
        result, _calls = self.generate(synth)
        self.assertTrue(state["changed"])
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(
            [("not_applied", "selection_changed")],
            [(item["repair_status"], item["repair_reason"]) for item in self.repairs()],
        )
        # The receipt agrees with the stored attempt, and the pass stops
        # instead of reporting itself complete over an open block.
        self.assertEqual({"selection_changed": 1}, result["repair_rejection_reasons"])
        self.assertFalse(result["repair_completed"])

    def test_status_restoration_is_fenced_to_the_worker_that_began_the_pass(self):
        # A reaped worker unwinding after a successor set the run running must
        # not restore its first-pass status over the successor's.
        from pandrator.web.db.job_execution import current_job_lease
        from pandrator.web.generation.workflow_generation_finalization import (
            restore_optional_pass_status,
        )

        self.plan()
        lease = self._lease_this_run("old-worker")
        for holder, expected in (("successor", "running"), ("old-worker", "completed")):
            with self.subTest(holder=holder):
                with self.database.immediate_session() as session:
                    session.get(GenerationRun, self.run_id).status = "running"
                    session.get(Job, lease["job_id"]).lease_owner = holder
                token = current_job_lease.set(lease)
                try:
                    status = restore_optional_pass_status(self.database, self.run_id, "completed")
                finally:
                    current_job_lease.reset(token)
                self.assertEqual(expected, status)
                with self.database.session() as session:
                    self.assertEqual(expected, session.get(GenerationRun, self.run_id).status)

    def test_a_worker_that_holds_its_lease_activates_its_repair(self):
        from pandrator.web.db.job_execution import current_job_lease

        self.plan()
        lease = self._lease_this_run("only-worker")
        token = current_job_lease.set(lease)
        try:
            result, _calls = self.generate(lease=lease)
        finally:
            current_job_lease.reset(token)
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertNotEqual(self.revision_id, self.active())

    def test_a_missing_only_start_covering_the_whole_plan_runs_the_repair_pass(
        self,
    ):
        self.plan()
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "missing_only": True,
                # A missing-only start lists every block it will render, and
                # records that it still covers the whole plan.
                "generation_request_segment_ids": list(self.segment_ids),
                "generation_selection_scope": "plan",
            }

        result, calls = self.generate(segment_ids=self.segment_ids)

        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertEqual(4, calls)
        self.assertNotEqual(self.revision_id, self.active())
        self.assertEqual("applied", self.repairs()[0]["repair_status"])

    def test_a_missing_only_start_that_keeps_takes_runs_no_repair_pass(self):
        self.plan(enabled=False)
        # The first block already has a take, so a missing-only start renders
        # only the rest of the plan.
        self.generate(segment_ids=[self.segment_ids[0]])
        with self.database.session() as session:
            previous = session.get(GenerationRun, self.run_id)
            snapshot = {
                **previous.settings_snapshot_json,
                "missing_only": True,
                "generation_request_segment_ids": [self.segment_ids[-1]],
                "generation_selection_scope": "blocks",
            }
            snapshot["tts"] = {
                **snapshot["tts"],
                "speech_block_early_repair_enabled": True,
            }
            run = GenerationRun(
                session_id=previous.session_id,
                plan_revision_id=previous.plan_revision_id,
                sequence_number=previous.sequence_number + 1,
                status="queued",
                settings_snapshot_json=snapshot,
            )
            session.add(run)
            session.flush()
            self.run_id = run.id

        result, calls = self.generate(segment_ids=[self.segment_ids[-1]])

        self.assertEqual(1, calls)
        self.assertEqual(0, result.get("repaired_blocks", 0))
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual([], self.repairs())
        from pandrator.web.generation.generation_history_reads import GenerationHistoryReader

        listed = next(
            item
            for item in GenerationHistoryReader(self.database).list_runs(self.record.id)
            if item["id"] == self.run_id
        )
        self.assertNotIn("timing_repair", listed)
        self.assertEqual("partial_selection", listed["second_pass_skip_reason"])

    def _generate_with_identity_probe(self, probe):
        """Generate, calling ``probe`` while a staged split's audio identities are computed."""
        from pandrator.web.repair import voiceover_repair

        original = voiceover_repair.plan_audio_identities

        def plan_audio_identities(session, revision_id, *args, **kwargs):
            probe(revision_id)
            return original(session, revision_id, *args, **kwargs)

        self.plan()
        with patch.object(
            voiceover_repair, "plan_audio_identities", side_effect=plan_audio_identities
        ):
            return self.generate()

    def test_staged_split_computes_audio_identities_outside_the_writer(self):
        probes = []

        def take_the_writer(_revision_id):
            # A held writer would make this fail at once with "database is locked".
            with self.database.immediate_session(busy_timeout_ms=0):
                probes.append("writer free")

        result, calls = self._generate_with_identity_probe(take_the_writer)

        self.assertEqual(["writer free"], probes)
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertEqual(4, calls)

    def test_inputs_changed_while_staged_identities_are_computed_are_not_applied(self):
        from pandrator.web.db.models import SessionRecord

        def change_the_session(_revision_id):
            with self.database.immediate_session() as session:
                session.get(SessionRecord, self.record.id).revision += 1

        result, calls = self._generate_with_identity_probe(change_the_session)

        self.assertEqual(0, result.get("repaired_blocks"))
        # The two first-pass takes only: the staged split is never generated.
        self.assertEqual(2, calls)
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual(1, result.get("repair_rejection_reasons", {}).get("selection_changed"))
        self.assertEqual(
            [("not_applied", "selection_changed")],
            [(item["repair_status"], item["repair_reason"]) for item in self.repairs()],
        )

    def test_active_revision_changed_while_staged_identities_are_computed_is_not_generated(self):
        def activate_another_revision(revision_id):
            with self.database.immediate_session() as session:
                plan = session.scalar(
                    select(GenerationPlan).where(GenerationPlan.session_id == self.record.id)
                )
                plan.active_revision_id = revision_id

        result, calls = self._generate_with_identity_probe(activate_another_revision)

        self.assertEqual(0, result.get("repaired_blocks"))
        # The two first-pass takes only: the staged split is never generated.
        self.assertEqual(2, calls)
        self.assertEqual(1, result.get("repair_rejection_reasons", {}).get("selection_changed"))
        self.assertEqual(
            [("not_applied", "selection_changed")],
            [(item["repair_status"], item["repair_reason"]) for item in self.repairs()],
        )

    def test_partial_timing_inspection_is_not_reused_as_completed(self):
        self.plan()
        import pandrator.web.repair.voiceover_repair as repair_module

        real_advance = repair_module.advance_timing
        inspected = []

        def inspect(group, cursor, slot_end, settings, work, cancel_event, **kwargs):
            inspected.append(group.start_ms)
            if group.start_ms == 10000:
                raise RuntimeError("synthetic timing inspection failure")
            return real_advance(group, cursor, slot_end, settings, work, cancel_event, **kwargs)

        with (
            patch.object(repair_module, "advance_timing", side_effect=inspect),
            patch.object(repair_module, "find_repair_boundary", return_value=None),
        ):
            result, _calls = self.generate()
        self.assertEqual(1, result["repair_checked_blocks"])
        self.assertEqual(0, result["repaired_blocks"])
        self.assertFalse(result["repair_completed"])
        self.assertTrue(result["repair_inspection_failed"])
        self.assertEqual({"timing_inspection_failed": 1}, result["repair_rejection_reasons"])
        self.assertEqual(self.revision_id, self.active())

        job = self.handlers.jobs.enqueue(
            "generation.repair-existing",
            {
                "session_id": self.record.id,
                "generation_run_id": self.run_id,
            },
            session_id=self.record.id,
        )
        claimed = self.handlers.jobs.claim("partial-inspection-fixture")
        self.assertEqual(job.id, claimed.id)
        self.handlers.jobs.complete(
            job.id,
            "partial-inspection-fixture",
            result,
            lease_generation=claimed.lease_generation,
        )
        service = GenerationService(
            self.database, self.handlers.jobs, WorkspaceSettingsService(self.database)
        )
        retry = timing_repairs_of(service).request(self.run_id)
        self.assertFalse(retry["reused_job"])
        self.assertNotEqual(job.id, retry["job_id"])
        repeat = timing_repairs_of(service).request(self.run_id)
        self.assertTrue(repeat["reused_job"])
        self.assertEqual(retry["job_id"], repeat["job_id"])

    def test_partial_repair_keeps_applied_child_and_offers_one_continuation(self):
        self.plan(groups=2)
        import pandrator.web.repair.voiceover_repair as repair_module

        job = self.handlers.jobs.enqueue(
            "generation.run",
            {"generation_run_id": self.run_id, "operation": "generate"},
            session_id=self.record.id,
        )
        with self.database.session() as session:
            session.get(GenerationRun, self.run_id).job_id = job.id
        claimed = self.handlers.jobs.claim("partial-applied-generation")
        self.assertEqual(job.id, claimed.id)
        real_advance = repair_module.advance_timing

        def inspect(group, cursor, slot_end, settings, work, cancel_event, **kwargs):
            if group.start_ms == 10000:
                raise RuntimeError("synthetic timing inspection failure")
            return real_advance(group, cursor, slot_end, settings, work, cancel_event, **kwargs)

        with patch.object(repair_module, "advance_timing", side_effect=inspect):
            result, _calls = self.generate()
        self.handlers.jobs.complete(
            job.id,
            "partial-applied-generation",
            result,
            lease_generation=claimed.lease_generation,
        )
        self.assertEqual(1, result["repaired_blocks"])
        self.assertFalse(result["repair_completed"])
        self.assertEqual(1, result["repair_checked_blocks"])
        applied_revision = result["repaired_plan_revision_id"]
        applied_run = result["repaired_generation_run_id"]
        self.assertNotEqual(self.revision_id, applied_revision)
        self.assertEqual(applied_revision, self.active())
        with self.database.session() as session:
            original = list(
                session.scalars(select(AudioTake).where(AudioTake.generation_run_id == self.run_id))
            )
            self.assertEqual(3, len(original))
            self.assertTrue(all(take.is_active for take in original))
            child = session.get(GenerationRun, applied_run)
            self.assertEqual("completed", child.status)
        from pandrator.web.generation.generation_history_reads import GenerationHistoryReader

        listed = next(
            item
            for item in GenerationHistoryReader(self.database).list_runs(self.record.id)
            if item["id"] == self.run_id
        )
        self.assertEqual("partial", listed["timing_repair"]["status"])
        self.assertFalse(listed["timing_repair"]["pass_completed"])
        service = self.repair_service()
        # The pass stopped after an acceptance, so it is picked up rather than
        # refused: the root and its active child name the same pass and job.
        continued = timing_repairs_of(service).request(self.run_id)
        self.assertFalse(continued["reused_job"])
        repeated = timing_repairs_of(service).request(applied_run)
        self.assertTrue(repeated["reused_job"])
        self.assertEqual(continued["job_id"], repeated["job_id"])
        with self.database.session() as session:
            jobs = list(
                session.scalars(
                    select(Job).where(
                        Job.session_id == self.record.id,
                        Job.kind == "generation.repair-existing",
                    )
                )
            )
            self.assertEqual(1, len(jobs))
            self.assertEqual(self.run_id, jobs[0].payload_json["generation_run_id"])

    def test_interrupted_explicit_pass_continues_to_the_uninterrupted_result(self):
        baseline, _baseline_run, baseline_result = self.uninterrupted_explicit_pass()
        self.assertEqual(2, baseline_result["repaired_blocks"])
        self.assertTrue(baseline_result["repair_completed"])

        job, stopped = self.interrupted_explicit_pass()
        self.assertEqual(1, stopped["repaired_blocks"])
        self.assertFalse(stopped["repair_completed"])

        service = self.repair_service()
        continued = timing_repairs_of(service).request(self.run_id)
        self.assertFalse(continued["reused_job"])
        self.assertNotEqual(job.id, continued["job_id"])
        second_job, continued_result = self.run_queued_repair_job()
        self.complete_repair_job(second_job, continued_result)

        self.assertTrue(continued_result["repair_completed"])
        self.assertEqual(1, continued_result["repaired_blocks"])
        self.assertEqual(self.segment_ids[0], continued_result["repair_continued_after"])
        # One pass in two parts, so the same accepted blocks in the same order,
        # each original block attempted once, and the same final takes.
        self.assertEqual(
            [
                (operation.get("source_block_ordinal"), operation.get("repair_status"))
                for operation in self.pass_revisions(baseline.id)
            ],
            [
                (operation.get("source_block_ordinal"), operation.get("repair_status"))
                for operation in self.pass_revisions()
            ],
        )
        ordinals = [operation.get("source_block_ordinal") for operation in self.pass_revisions()]
        self.assertEqual(len(ordinals), len(set(ordinals)))
        self.assertEqual(
            self.active_state(self.active(baseline.id)),
            self.active_state(self.active()),
        )
        # One pass, so one batch: both parts are its attempts.
        from pandrator.web.repair.repair_batches import grouped_revision_history

        grouped = grouped_revision_history(self.database, self.record.id)
        batches = [item for item in grouped["items"] if item.get("repair_batch")]
        self.assertEqual(1, len(batches))
        self.assertEqual(2, batches[0]["repair_batch"]["attempt_count"])
        self.assertEqual(2, batches[0]["repair_batch"]["applied_count"])
        self.assertEqual("completed", batches[0]["repair_batch"]["status"])

    def overrunning_split_synth(self):
        """Takes for a block whose original audio ends after its slot does.

        The first two-cue block's take is 9.5 s, the second's 7 s, and a
        single-cue take (a split child) is 0.2 s.  Used with
        ``OVERRUNNING_SPLIT_PLAN``, the 3 s block gap makes the first block's
        original take end after the next block starts, while its two children
        end exactly where that block starts.
        """

        two_cue_takes = iter([9500, 7000])

        def synth(text, *_args, **_kwargs):
            if self.first in text and self.second in text:
                duration = next(two_cue_takes, 7000)
            elif self.first in text or self.second in text:
                duration = 200
            else:
                duration = 1000
            return Sine(440).to_audio_segment(duration=duration)

        return synth

    OVERRUNNING_SPLIT_PLAN = {
        "cue_times": ((0, 3000), (7000, 10000)),
        "stride": 10200,
        "audio": {"synchronization_min_block_gap_ms": 3000},
    }

    def test_continuation_after_a_split_that_ended_a_slot_early_repairs_the_next_block(
        self,
    ):
        # The first block's original take overruns its slot, so placing it as
        # the original would push the next block in 0.7 s late and leave it too
        # little to gain.  The accepted split placed the first block as its two
        # short children, so the continuation must too.
        #
        # Such a split is no longer proposed: evenly spread, the second half
        # would run into the next block.  A pass begun by an earlier version
        # can hold one, so the limit is left out here.
        from pandrator.logic.dubbing.early_repair import find_repair_boundary

        def without_limit(*args, fastest_audio_ms, latest_end_ms, **kwargs):
            return find_repair_boundary(*args, **kwargs)

        limit = patch("pandrator.web.repair.voiceover_repair.find_repair_boundary", without_limit)
        limit.start()
        self.addCleanup(limit.stop)
        options = {
            "plan_options": self.OVERRUNNING_SPLIT_PLAN,
            "synth": self.overrunning_split_synth,
        }
        baseline, _run, baseline_result = self.uninterrupted_explicit_pass(**options)
        self.assertEqual(2, baseline_result["repaired_blocks"])

        job, stopped = self.interrupted_explicit_pass(**options)
        self.assertEqual(1, stopped["repaired_blocks"])
        self.assertFalse(stopped["repair_completed"])
        timing_repairs_of(self.repair_service()).request(self.run_id)
        second_job, continued_result = self.run_queued_repair_job(
            synth=self.overrunning_split_synth()
        )
        self.complete_repair_job(second_job, continued_result)

        self.assertTrue(continued_result["repair_completed"])
        self.assertEqual(1, continued_result["repaired_blocks"])
        self.assertEqual(
            [
                (operation.get("source_block_ordinal"), operation.get("repair_status"))
                for operation in self.pass_revisions(baseline.id)
            ],
            [
                (operation.get("source_block_ordinal"), operation.get("repair_status"))
                for operation in self.pass_revisions()
            ],
        )
        self.assertEqual(
            self.active_state(self.active(baseline.id)),
            self.active_state(self.active()),
        )

    def test_continuation_requested_on_the_active_child_continues_the_same_pass(self):
        job, stopped = self.interrupted_explicit_pass()
        active_child = stopped["repaired_generation_run_id"]
        self.assertNotEqual(self.run_id, active_child)

        continued = timing_repairs_of(self.repair_service()).request(active_child)
        self.assertFalse(continued["reused_job"])
        second_job, continued_result = self.run_queued_repair_job()
        self.complete_repair_job(second_job, continued_result)

        with self.database.session() as session:
            self.assertEqual(
                self.run_id,
                session.get(Job, second_job.id).payload_json["generation_run_id"],
            )
        self.assertTrue(continued_result["repair_completed"])
        self.assertEqual(2, len(self.pass_revisions()))
        self.assertEqual(
            ["applied", "applied"],
            [operation["repair_status"] for operation in self.pass_revisions()],
        )

    def test_continuation_walks_the_split_children_without_repairing_them_again(self):
        self.interrupted_explicit_pass()
        self.assertEqual(1, len(self.pass_revisions()))

        continued = timing_repairs_of(self.repair_service()).request(self.run_id)
        self.assertFalse(continued["reused_job"])
        second_job, continued_result = self.run_queued_repair_job()

        # Blocks after the stop only: the split children are placed, not
        # inspected.
        self.assertEqual(2, continued_result["repair_checked_blocks"])
        self.assertEqual(1, continued_result["repair_attempted_blocks"])
        self.assertTrue(continued_result["repair_completed"])
        self.assertEqual(
            [0, 1],
            [operation["source_block_ordinal"] for operation in self.pass_revisions()],
        )
        self.assertEqual(
            [
                self.first,
                self.second,
                self.first,
                self.second,
                "The unchanged closing sentence.",
            ],
            [text for text, _duration in self.active_state(self.active())],
        )

    def test_an_explicit_repair_runs_under_a_finished_workflow_root(self):
        self.plan(enabled=False, groups=2)
        workflow_job_id = self.give_root_a_workflow_job()
        self.generate()

        requested = timing_repairs_of(self.repair_service()).request(self.run_id)
        self.assertFalse(requested["reused_job"])
        job, result = self.run_queued_repair_job()
        self.complete_repair_job(job, result)

        self.assertTrue(result["repair_completed"])
        self.assertEqual(2, result["repaired_blocks"])
        child_id = result["repaired_generation_run_id"]
        self.assertEqual("applied", self.pass_revisions()[0]["repair_status"])
        with self.database.session() as session:
            child = session.get(GenerationRun, child_id)
            self.assertEqual("completed", child.status)
            self.assertEqual(child.plan_revision_id, self.active())
            # The workflow keeps its link and its outcome; the repair child
            # belongs to the repair job alone.
            root = session.get(GenerationRun, self.run_id)
            self.assertEqual("completed", root.status)
            self.assertEqual(workflow_job_id, root.job_id)
            workflow_job = session.get(Job, workflow_job_id)
            self.assertEqual("succeeded", workflow_job.status)
            self.assertIsNone(workflow_job.lease_owner)

        # The workflow view still describes the repaired voiceover: the child
        # is on the active plan, and the generation card keeps naming the
        # finished workflow job it named before the repair. No later stage
        # reports a broken chain.
        from pandrator.web.workflow.workflows import WorkflowService

        snapshot = WorkflowService(self.database, self.handlers.jobs).snapshot(self.record.id)
        stages = {stage["key"]: stage for stage in snapshot["stages"]}
        self.assertEqual("completed", stages["generate_audio"]["status"])
        self.assertEqual(workflow_job_id, stages["generate_audio"]["job_id"])
        self.assertNotIn(stages["export"]["status"], {"failed", "stale"})

    def test_pause_stops_an_explicit_repair_under_a_finished_workflow_root(self):
        self.plan(enabled=False, groups=1)
        workflow_job_id = self.give_root_a_workflow_job()
        self.generate()
        service = self.repair_service()
        created = timing_repairs_of(service).request(self.run_id)
        child_id = self.stage_repair_child(created["job_id"])

        paused = service.request_pause(child_id)
        self.assertEqual("paused", paused["status"])
        self.assertEqual(created["job_id"], paused["job_id"])
        with self.database.session() as session:
            root = session.get(GenerationRun, self.run_id)
            self.assertEqual("paused", root.status)
            self.assertTrue(root.pause_requested)
            self.assertEqual(workflow_job_id, root.job_id)
            self.assertEqual("canceled", session.get(Job, created["job_id"]).status)
            self.assertEqual("canceled", session.get(GenerationRun, child_id).status)
            self.assertEqual("succeeded", session.get(Job, workflow_job_id).status)

    def test_cancel_stops_an_explicit_repair_under_a_finished_workflow_root(self):
        self.plan(enabled=False, groups=1)
        workflow_job_id = self.give_root_a_workflow_job()
        self.generate()
        service = self.repair_service()
        created = timing_repairs_of(service).request(self.run_id)
        child_id = self.stage_repair_child(created["job_id"])

        canceled = service.cancel(child_id)
        self.assertEqual("canceled", canceled["status"])
        self.assertEqual(created["job_id"], canceled["job_id"])
        with self.database.session() as session:
            root = session.get(GenerationRun, self.run_id)
            self.assertEqual("completed", root.status)
            self.assertFalse(root.cancel_requested)
            self.assertEqual(workflow_job_id, root.job_id)
            self.assertEqual("canceled", session.get(Job, created["job_id"]).status)
            self.assertEqual("canceled", session.get(GenerationRun, child_id).status)
            self.assertEqual("succeeded", session.get(Job, workflow_job_id).status)

    def test_continuation_inspects_a_refreshed_neighbour_with_its_new_take(self):
        self._contextual_plan(groups=2, enabled=False)
        block_text = f"{self.first} {self.second}"
        durations = {}

        def synth(text, *_args, **_kwargs):
            seen = durations.setdefault(text, [])
            # First part: the block split and the longer neighbour that is not
            # a candidate. The refresh shortens that neighbour into one.
            lengths = [2000, 7000, 5000] if text == block_text else []
            duration = lengths[len(seen)] if len(seen) < len(lengths) else 1000
            seen.append(duration)
            return Sine(440).to_audio_segment(duration=duration)

        self.generate(synth)
        event = threading.Event()
        timing_repairs_of(self.repair_service()).request(self.run_id)
        with self.stop_after_next_acceptance(event):
            job, stopped = self.run_queued_repair_job(event=event, synth=synth)
        self.assertEqual(1, stopped["repaired_blocks"])
        self.assertFalse(stopped["repair_completed"])
        self.fail_as_lost_lease(job)

        queued = timing_repairs_of(self.repair_service()).request(self.run_id)
        self.assertFalse(queued["reused_job"])
        second_job, continued = self.run_queued_repair_job(synth=synth)
        self.complete_repair_job(second_job, continued)

        # The neighbour was refreshed by the first acceptance. Its new, shorter
        # take is what makes it overrun its cue window, so only the take the
        # plan now holds can produce this second repair.
        self.assertEqual(1, continued["repaired_blocks"])
        self.assertEqual(2, continued["repair_checked_blocks"])
        self.assertEqual(
            [0, 1],
            [operation["source_block_ordinal"] for operation in self.pass_revisions()],
        )
        self.assertEqual(5, len(self.active_state(self.active())))

    def test_completed_pass_refuses_requests_on_root_and_child(self):
        record, run_id, result = self.uninterrupted_explicit_pass(groups=1)
        self.assertTrue(result["repair_completed"])
        service = self.repair_service()
        with self.assertRaisesRegex(ValueError, "active speech plan"):
            timing_repairs_of(service).request(run_id)
        with self.assertRaisesRegex(ValueError, "already has its second pass"):
            timing_repairs_of(service).request(result["repaired_generation_run_id"])
        with self.database.session() as session:
            self.assertEqual(
                1,
                session.scalar(
                    select(func.count())
                    .select_from(Job)
                    .where(
                        Job.session_id == record.id,
                        Job.kind == "generation.repair-existing",
                    )
                ),
            )

    def test_stop_before_any_acceptance_still_runs_the_full_pass(self):
        baseline, _run_id, baseline_result = self.uninterrupted_explicit_pass(groups=1)
        self.assertEqual(1, baseline_result["repaired_blocks"])

        self.plan(enabled=False)
        self.generate()
        event = threading.Event()

        def stop_before_acceptance(text, *_args, **_kwargs):
            event.set()
            return Sine(440).to_audio_segment(duration=1000)

        timing_repairs_of(self.repair_service()).request(self.run_id)
        job, stopped = self.run_queued_repair_job(event=event, synth=stop_before_acceptance)
        self.assertEqual(0, stopped["repaired_blocks"])
        self.assertEqual(self.revision_id, self.active())
        self.fail_as_lost_lease(job)

        # Nothing was accepted, so the active plan never moved and the ordinary
        # pass runs again from the start.
        retried = timing_repairs_of(self.repair_service()).request(self.run_id)
        self.assertFalse(retried["reused_job"])
        second_job, result = self.run_queued_repair_job()
        self.complete_repair_job(second_job, result)
        self.assertEqual(1, result["repaired_blocks"])
        self.assertTrue(result["repair_completed"])
        self.assertNotIn("repair_continued_after", result)
        self.assertEqual(
            self.active_state(self.active(baseline.id)),
            self.active_state(self.active()),
        )

    def test_paused_automatic_pass_resumes_and_continues_from_the_stop(self):
        self.plan(groups=2)
        job = self.handlers.jobs.enqueue(
            "generation.run",
            {"generation_run_id": self.run_id, "operation": "generate"},
            session_id=self.record.id,
        )
        with self.database.session() as session:
            session.get(GenerationRun, self.run_id).job_id = job.id
        claimed = self.handlers.jobs.claim("auto-repair-worker", lease_seconds=300)
        self.assertEqual(job.id, claimed.id)

        def pause():
            with self.database.immediate_session() as session:
                run = session.get(GenerationRun, self.run_id)
                run.pause_requested = True
                run.status = "pausing"

        with self.after_next_acceptance(pause):
            paused, _calls = self.generate()
        self.assertEqual("paused", paused["status"])
        self.assertEqual(1, paused["repaired_blocks"])
        self.handlers.jobs.complete(
            job.id, "auto-repair-worker", paused, lease_generation=claimed.lease_generation
        )

        service = self.repair_service()
        resumed = service.resume(self.run_id)
        self.assertEqual("queued", resumed["status"])
        resumed_job = self.handlers.jobs.claim("auto-repair-resume", lease_seconds=300)
        self.assertEqual(resumed["job_id"], resumed_job.id)
        with patch(
            "pandrator.logic.tts_handler.text_to_audio",
            side_effect=self.ordinary_synth(),
        ):
            result = self.handlers.run_generation(
                resumed_job.payload_json, lambda *_args: None, threading.Event()
            )
        self.handlers.jobs.complete(
            resumed_job.id,
            "auto-repair-resume",
            result,
            lease_generation=resumed_job.lease_generation,
        )

        # The resumed run picks the pass up instead of finding nothing to do.
        self.assertEqual("completed", result["status"])
        self.assertEqual(1, result["repaired_blocks"])
        self.assertEqual(2, result["repair_checked_blocks"])
        self.assertTrue(result["repair_completed"])
        self.assertEqual(self.segment_ids[0], result["repair_continued_after"])
        self.assertNotIn("active_plan_changed", result["repair_rejection_reasons"])
        listed = self.history_run(self.run_id)
        self.assertEqual("completed", listed["timing_repair"]["status"])
        self.assertTrue(listed["timing_repair"]["pass_completed"])
        self.assertFalse(listed["timing_repair"]["continuable"])

    def test_automatic_pass_lease_loss_keeps_root_completed_and_can_be_continued(self):
        self.plan(groups=2)
        job = self.handlers.jobs.enqueue(
            "generation.run",
            {"generation_run_id": self.run_id, "operation": "generate"},
            session_id=self.record.id,
        )
        with self.database.session() as session:
            session.get(GenerationRun, self.run_id).job_id = job.id
        claimed = self.handlers.jobs.claim("auto-repair-worker", lease_seconds=300)
        self.assertEqual(job.id, claimed.id)
        event = threading.Event()
        observed = {}

        def lose_lease():
            self.handlers.jobs.fail(
                job.id,
                "auto-repair-worker",
                "worker_lease_lost",
                "The worker stopped before this job completed.",
                lease_generation=claimed.lease_generation,
            )
            with self.database.session() as session:
                observed["root"] = session.get(GenerationRun, self.run_id).status
            event.set()

        with self.after_next_acceptance(lose_lease):
            self.generate(event=event)

        # The first pass finished; only the optional second pass was lost.
        self.assertEqual("completed", observed["root"])
        with self.database.session() as session:
            self.assertEqual("completed", session.get(GenerationRun, self.run_id).status)
            from pandrator.web.generation.repair_continuation import interrupted_repair_pass

            continuation = interrupted_repair_pass(session, self.run_id)
            self.assertIsNotNone(continuation)
            assert continuation is not None
            self.assertEqual(self.segment_ids[0], continuation.resume_after_source_id)

        service = self.repair_service()
        continued = timing_repairs_of(service).request(self.run_id)
        self.assertFalse(continued["reused_job"])
        second_job, result = self.run_queued_repair_job()
        self.complete_repair_job(second_job, result)
        self.assertTrue(result["repair_completed"])
        self.assertEqual(1, result["repaired_blocks"])
        self.assertEqual(2, len(self.pass_revisions()))
        self.assertEqual(
            ["applied", "applied"],
            [operation["repair_status"] for operation in self.pass_revisions()],
        )

    def test_automatic_pass_lease_loss_under_a_workflow_job_keeps_root_completed(self):
        self.plan(groups=2)
        job = self.handlers.jobs.enqueue(
            "workflow.continue",
            {"session_id": self.record.id, "target_stage": "export"},
            session_id=self.record.id,
        )
        claimed = self.handlers.jobs.claim("workflow-repair-worker", lease_seconds=300)
        self.assertEqual(job.id, claimed.id)
        with self.database.session() as session:
            session.get(GenerationRun, self.run_id).job_id = job.id
        event = threading.Event()
        observed = {}

        def lose_lease():
            self.handlers.jobs.fail(
                job.id,
                "workflow-repair-worker",
                "worker_lease_lost",
                "The worker stopped before this job completed.",
                lease_generation=claimed.lease_generation,
            )
            with self.database.session() as session:
                observed["root"] = session.get(GenerationRun, self.run_id).status
            event.set()

        with self.after_next_acceptance(lose_lease):
            self.generate(event=event)

        self.assertEqual("completed", observed["root"])
        with self.database.session() as session:
            self.assertEqual("completed", session.get(GenerationRun, self.run_id).status)

    def test_plan_edited_after_the_stop_refuses_and_skips(self):
        self.interrupted_explicit_pass()
        other_revision, _ = self.handlers._store_generation_plan(
            self.record.id,
            [{"text": "Another plan selected after the stop."}],
            settings={},
            force_new=True,
        )
        self.assertEqual(other_revision, self.active())

        with self.assertRaisesRegex(ValueError, "active speech plan"):
            timing_repairs_of(self.repair_service()).request(self.run_id)

        # A job queued before the edit still skips: the active revision is
        # outside the pass's chain.
        result = self.handlers._repair_early_generation_blocks(
            self.run_id, lambda *_args: None, threading.Event()
        )
        self.assertEqual({"active_plan_changed": 1}, result["repair_rejection_reasons"])
        self.assertEqual(0, result["repair_checked_blocks"])
        self.assertEqual(other_revision, self.active())

    def test_paused_root_refuses_with_the_resume_message(self):
        self.plan(groups=2)
        event = threading.Event()

        def pause():
            with self.database.immediate_session() as session:
                run = session.get(GenerationRun, self.run_id)
                run.pause_requested = True
                run.status = "paused"

        with self.after_next_acceptance(pause):
            self.generate(event=event)
        with self.database.session() as session:
            self.assertEqual("paused", session.get(GenerationRun, self.run_id).status)

        with self.assertRaisesRegex(
            ValueError, "This voiceover is paused. Resume it to continue its timing repair."
        ):
            timing_repairs_of(self.repair_service()).request(self.run_id)

    def test_preview_of_an_interrupted_pass_quotes_the_remaining_blocks(self):
        self.interrupted_explicit_pass()
        service = self.repair_service()
        created = timing_repairs_of(service).request(self.run_id, preview=True)
        self.assertFalse(created["reused_job"])
        job = self.handlers.jobs.claim(
            "repair-preview-worker",
            lease_seconds=300,
            kinds=("generation.repair-preview",),
        )
        assert job is not None
        self.assertEqual(created["job_id"], job.id)

        preview = self.handlers.run_repair_preview(
            dict(job.payload_json), lambda *_args: None, threading.Event()
        )

        self.assertIsNone(preview["skipped_reason"])
        self.assertEqual(3, preview["planned_blocks"])
        # The blocks after the stop only: the split children are not candidates.
        self.assertEqual(2, preview["checked_count"])
        self.assertEqual([1], [item["ordinal"] for item in preview["candidates"]])

    def test_passage_repair_rebinds_one_before_one_after_semantic_context(self):
        from pandrator.web.plans.generation_performance_snapshot import (
            frozen_semantic_contexts,
        )

        self.plan()
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    "speech_block_generation_mode": "passage",
                    "tts_context_mode": "both",
                    "performance_context_before": 1,
                    "performance_context_after": 1,
                },
            }
            first = plan_blocks.block_by_id(session, self.segment_ids[0])
            first.speech_block_provenance_json = {
                **dict(first.speech_block_provenance_json or {}),
                "section_id": "religious-history",
            }
            closing = plan_blocks.block_by_id(session, self.segment_ids[-1])
            closing.speech_block_provenance_json = {
                **dict(closing.speech_block_provenance_json or {}),
                "section_id": "discussion",
            }

        result, calls = self.generate()
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertNotEqual(self.revision_id, self.active())
        self.assertGreaterEqual(calls, 4)

        with self.database.session() as session:
            accepted = session.get(GenerationRun, result["generation_run_id"])
            snapshot = accepted.settings_snapshot_json
            frozen = snapshot["semantic_context_snapshot"]
            self.assertEqual(self.active(), frozen["plan_revision_id"])
            rows = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == self.active())
                    .order_by(GenerationSegment.ordinal)
                )
            )
            self.assertEqual(
                [self.first, self.second, "The unchanged closing sentence."],
                [row.text for row in rows],
            )
            self.assertEqual(
                ["religious-history", "religious-history"],
                [row.speech_block_provenance_json.get("section_id") for row in rows[:2]],
            )
            contexts = frozen_semantic_contexts(snapshot)
            left, right, closing = rows
            self.assertEqual(self.second, contexts[left.id]["after"])
            self.assertEqual(self.first, contexts[right.id]["before"])
            self.assertEqual("", contexts[closing.id]["before"])
            self.assertTrue(all(row.id in contexts for row in rows))
            self.assertTrue(all(row.id in {unit["id"] for unit in frozen["units"]} for row in rows))
            original = session.get(GenerationRun, self.run_id)
            self.assertEqual(
                original.settings_snapshot_json["tts"]["tts_context_mode"],
                snapshot["tts"]["tts_context_mode"],
            )

    def test_audio_section_context_mode_refreshes_neighbours_as_tts_mode(self):
        from pandrator.web.plans.generation_performance_snapshot import (
            frozen_semantic_contexts,
        )

        self.plan()
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    "speech_block_generation_mode": "passage",
                },
                "audio": {
                    **run.settings_snapshot_json["audio"],
                    "tts_context_mode": "both",
                    "performance_context_before": 1,
                    "performance_context_after": 1,
                },
            }

        result, calls = self.generate()
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertEqual(5, calls)
        with self.database.session() as session:
            child = session.get(GenerationRun, result["generation_run_id"])
            contexts = frozen_semantic_contexts(child.settings_snapshot_json)
            self.assertEqual(3, len(contexts))
            self.assertEqual(
                self.active(),
                child.settings_snapshot_json["semantic_context_snapshot"]["plan_revision_id"],
            )

    def test_passage_repair_replaces_neighbour_with_changed_semantic_context(self):
        from pandrator.web.plans.generation_performance_snapshot import (
            frozen_semantic_contexts,
        )

        self.plan()
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    "speech_block_generation_mode": "passage",
                    "tts_context_mode": "both",
                    "performance_context_before": 1,
                    "performance_context_after": 1,
                },
            }

        result, calls = self.generate()
        self.assertEqual(1, result.get("repaired_blocks"))
        # Two original takes, two split children, and the immediately
        # following block whose frozen preceding context has changed.
        self.assertEqual(5, calls)
        with self.database.session() as session:
            accepted = session.get(GenerationRun, result["generation_run_id"])
            rows = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == self.active())
                    .order_by(GenerationSegment.ordinal)
                )
            )
            contexts = frozen_semantic_contexts(accepted.settings_snapshot_json)
            self.assertEqual(self.second, contexts[rows[-1].id]["before"])
            take = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_segment_id == rows[-1].id,
                    AudioTake.generation_run_id == accepted.id,
                    AudioTake.status == "completed",
                )
            )
            self.assertIsNotNone(take)
            self.assertIsNone(take.parent_take_id)
            self.assertTrue(take.is_active)
            active_takes = list(
                session.scalars(
                    select(AudioTake).where(
                        AudioTake.generation_segment_id == rows[-1].id,
                        AudioTake.status == "completed",
                        AudioTake.is_active.is_(True),
                    )
                )
            )
            self.assertEqual([take.id], [item.id for item in active_takes])

    def _contextual_plan(
        self,
        *,
        previous: bool = False,
        groups: int = 1,
        enabled: bool = True,
        after: int = 1,
    ) -> None:
        """Frozen semantic context, so a split refreshes its neighbours."""

        self.plan(previous=previous, groups=groups, enabled=enabled)
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    "speech_block_generation_mode": "passage",
                    "tts_context_mode": "both",
                    "performance_context_before": 1,
                    "performance_context_after": after,
                },
            }

    def _neighbour_durations(self, calls: dict[str, int], target: str, lengths):
        """Return a synth that changes one neighbour's take on regeneration."""

        def synth(text, *_args, **_kwargs):
            if text == target:
                calls["seen"] = calls.get("seen", 0) + 1
                duration = lengths[0] if calls["seen"] == 1 else lengths[1]
            else:
                duration = 2000 if text.startswith(self.first) and self.second in text else 1000
            return Sine(440).to_audio_segment(duration=duration)

        return synth

    def test_following_neighbour_growth_within_its_window_is_applied(self):
        """A longer refreshed follower that still fits its cue is adopted."""

        self._contextual_plan()
        result, calls = self.generate(
            synth=self._neighbour_durations({}, "The unchanged closing sentence.", (1000, 1500))
        )
        self.assertEqual(5, calls)
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertNotEqual(self.revision_id, self.active())
        self.assertEqual("applied", self.repairs()[0]["repair_status"])

    def test_following_neighbour_growth_that_pushes_later_speech_is_rejected(self):
        self._contextual_plan()
        result, calls = self.generate(
            synth=self._neighbour_durations({}, "The unchanged closing sentence.", (1000, 3000))
        )
        self.assertEqual(5, calls)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(self.revision_id, self.active())
        history = self.repairs()
        self.assertEqual("not_applied", history[0]["repair_status"])
        self.assertEqual("context_neighbour_added_delay", history[0]["repair_reason"])

    def test_preceding_neighbour_growth_within_its_window_is_applied(self):
        """A longer refreshed predecessor that keeps the cue anchor is adopted."""

        self._contextual_plan(previous=True)
        result, calls = self.generate(
            synth=self._neighbour_durations({}, "An earlier complete sentence.", (1000, 2500))
        )
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertEqual("applied", self.repairs()[0]["repair_status"])

    def test_a_neighbour_voiced_again_counts_with_its_new_audio(self):
        """The first passage reached its second cue; its new take does not."""

        self._contextual_plan(groups=2)
        passages = []

        def synth(text, *_args, **_kwargs):
            if not (text.startswith(self.first) and self.second in text):
                return Sine(440).to_audio_segment(duration=1000)
            passages.append(text)
            # Long enough at first to need no split, and to cover the cue
            # that starts at 5000 ms.
            return Sine(440).to_audio_segment(duration=6700 if len(passages) == 1 else 2000)

        result, _calls = self.generate(synth=synth)
        self.assertEqual(1, result.get("repaired_blocks"), result)
        self.assertEqual(3, len(passages))
        effect = result["repair_effect"]
        self.assertEqual(1, effect["remaining_late_cues"], effect)
        # 5000 ms, less the new take, about 2220 ms with the audio settings.
        self.assertEqual(2800, round(effect["remaining_worst_lag_ms"], -2))

    def test_a_neighbour_is_measured_where_the_new_audio_before_it_puts_it(self):
        """The first passage ran into the second; its new take ends in time."""

        self._contextual_plan(groups=3, after=2)
        passages = []

        def synth(text, *_args, **_kwargs):
            if not (text.startswith(self.first) and self.second in text):
                return Sine(440).to_audio_segment(duration=1000)
            passages.append(text)
            # At first the second passage starts late enough to reach its cue
            # at 15000 ms. The same length no longer does from its own start.
            durations = (14400, 4300, 2000, 6700, 4300)
            return Sine(440).to_audio_segment(duration=durations[len(passages) - 1])

        result, _calls = self.generate(synth=synth)
        self.assertEqual(1, result.get("repaired_blocks"), result)
        self.assertEqual(5, len(passages))
        effect = result["repair_effect"]
        self.assertEqual(1, effect["remaining_late_cues"], effect)
        # It starts at 10000 ms and lasts about 4780 with the audio settings.
        self.assertEqual(200, round(effect["remaining_worst_lag_ms"], -2))

    def test_a_split_starts_where_the_shorter_speech_before_it_ends(self):
        """The old take before it left no room for the first half."""

        self._contextual_plan(groups=2)
        passages = []

        def synth(text, *_args, **_kwargs):
            if text.startswith(self.first) and self.second in text:
                passages.append(text)
                # The first passage ran two seconds into the second, and no
                # longer does.
                duration = (14400, 2000, 6700)[len(passages) - 1]
            else:
                duration = 3800 if text == self.first else 1000
            return Sine(440).to_audio_segment(duration=duration)

        result, _calls = self.generate(synth=synth)
        self.assertEqual(1, result.get("repaired_blocks"), result)
        self.assertEqual(3, len(passages))
        effect = result["repair_effect"]
        self.assertEqual(0, effect["remaining_late_cues"], effect)

    def test_preceding_neighbour_growth_that_pushes_the_candidate_is_rejected(self):
        self._contextual_plan(previous=True)
        result, calls = self.generate(
            synth=self._neighbour_durations({}, "An earlier complete sentence.", (1000, 4000))
        )
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(self.revision_id, self.active())
        history = self.repairs()
        self.assertEqual("not_applied", history[0]["repair_status"])
        self.assertEqual("context_neighbour_added_delay", history[0]["repair_reason"])

    def test_unchanged_neighbour_growth_path_takes_no_extra_calls(self):
        """Without neighbour growth the pass keeps its unchanged measurement."""

        self._contextual_plan()
        result, calls = self.generate()
        self.assertEqual(5, calls)
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertEqual("applied", self.repairs()[0]["repair_status"])

    def test_take_speech_spans_removes_its_measurement_files(self):
        from pandrator.web.repair.voiceover_repair import _take_speech_spans

        work = Path(self.temporary.name) / "repair-work"
        work.mkdir()
        source = Path(self.temporary.name) / "take.wav"
        Sine(440).to_audio_segment(duration=250).export(source, format="wav")

        duration, lead, tail = _take_speech_spans(source, work, threading.Event())

        self.assertGreater(duration, 0)
        self.assertGreaterEqual(lead, 0)
        self.assertGreaterEqual(tail, 0)
        # The decoded and trimmed copies belong to the measurement alone, so
        # nothing named after a neighbour survives it.
        self.assertEqual([], list(work.iterdir()))

    def test_german_clause_conjunction_regenerates_children_in_target_language(self):
        self.first = "Wir lassen den ganzen Gedanken zunächst zusammen"
        self.second = "weil natürliche Sprache hier wichtiger ist."
        self.plan()
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {**run.settings_snapshot_json["tts"], "language": "de"},
            }
        result, calls = self.generate()
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertEqual(4, calls)
        self.assertNotEqual(self.revision_id, self.active())
        self.assertEqual("applied", self.repairs()[0]["repair_status"])

    def test_segment_language_overrides_generic_tts_language_during_repair(self):
        self.first = "Wir lassen den ganzen Gedanken zunächst zusammen"
        self.second = "weil natürliche Sprache hier wichtiger ist."
        self.plan()
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, self.segment_ids[0])
            segment.language = "de"
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {**run.settings_snapshot_json["tts"], "language": "en"},
            }
        result, calls = self.generate()
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertEqual(4, calls)

    def test_bare_german_noun_coordination_does_not_trigger_timing_repair(self):
        self.first = "Die Sammlung enthält eine große Zahl gedruckter Bücher"
        self.second = "und handgeschriebene Briefe aus mehreren Jahrhunderten."
        self.plan()
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {**run.settings_snapshot_json["tts"], "language": "de"},
            }
        result, calls = self.generate()
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(2, calls)
        self.assertEqual(self.revision_id, self.active())

    def test_carried_delay_preserves_short_block_for_catchup(self):
        self.plan(previous=True)

        def synth(text, *_args, **_kwargs):
            return Sine(440).to_audio_segment(
                duration=8000 if text.startswith("An earlier") else 2000
            )

        result, calls = self.generate(synth)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(3, calls)
        self.assertEqual(self.revision_id, self.active())

    def test_slowdown_can_resolve_shortfall_without_splitting(self):
        self.plan()

        def synth(text, *_args, **_kwargs):
            return Sine(440).to_audio_segment(
                duration=6000 if self.first in text and self.second in text else 1000
            )

        result, calls = self.generate(synth)
        # 6 s in an 8 s cue exceeds the raw 20% shortfall threshold, but
        # gentle slowdown leaves less than 20%: do not regenerate good speech.
        self.assertEqual(2, calls)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(self.revision_id, self.active())

    def test_replacement_must_reach_its_new_internal_anchor(self):
        self.plan()

        def synth(text, *_args, **_kwargs):
            return Sine(440).to_audio_segment(
                duration=7000
                if text == self.first
                else 2000
                if self.first in text and self.second in text
                else 1000
            )

        result, calls = self.generate(synth)
        # Both children finish before the next original block, but the first
        # overruns the new second-child anchor even at the speed cap.
        self.assertEqual(4, calls)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual("missed_repair_anchor", self.repairs()[0]["repair_reason"])

    def test_estimated_internal_timing_is_not_a_trusted_repair_anchor(self):
        self.plan()
        with self.database.session() as session:
            segment = plan_blocks.block_by_id(session, self.segment_ids[0])
            segment.speech_block_provenance_json = {
                **segment.speech_block_provenance_json,
                "risk_flags": ["estimated_internal_timing"],
            }
        result, calls = self.generate()
        self.assertEqual(2, calls)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(self.revision_id, self.active())

    def test_replacement_overrun_does_not_activate_new_plan(self):
        self.plan()

        def synth(text, *_args, **_kwargs):
            is_child = text in (self.first, self.second)
            return Sine(440).to_audio_segment(duration=16000 if is_child else 2000)

        result, calls = self.generate(synth)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(4, calls)
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual("not_applied", self.repairs()[0]["repair_status"])
        self.assertEqual("added_delay", self.repairs()[0]["repair_reason"])

    def test_what_a_rejected_repair_made_goes_when_history_does(self):
        """Its passages, recordings and settings go; its outcome and the voiceover stay."""
        self.plan()

        def synth(text, *_args, **_kwargs):
            is_child = text in (self.first, self.second)
            return Sine(440).to_audio_segment(duration=16000 if is_child else 2000)

        self.generate(synth)
        attempt = self.repairs()[0]
        self.assertEqual("not_applied", attempt["repair_status"])

        def held():
            with self.database.session() as session:
                files = {
                    self.paths.managed_path(path).is_file()
                    for path in session.scalars(
                        select(Artifact.relative_path).where(
                            Artifact.state != "deleted",
                            Artifact.id.in_(select(AudioTake.artifact_id)),
                        )
                    )
                }
                return {
                    "blocks": session.scalar(
                        select(func.count()).select_from(generation_blocks_table)
                    ),
                    "takes": session.scalar(select(func.count()).select_from(AudioTake)),
                    "of the plan": [
                        (block.id, block.text)
                        for block in session.scalars(
                            select(GenerationSegment)
                            .where(GenerationSegment.plan_revision_id == self.revision_id)
                            .order_by(GenerationSegment.ordinal)
                        )
                    ],
                    "every file is there": files,
                }

        def audio_files():
            return set((self.paths.sessions / self.record.storage_key).rglob("*.wav"))

        before, files = held(), audio_files()
        self.assertEqual(0, clear_rejected_attempts(self.database, self.paths, 30))
        self.assertEqual(before, held())
        with self.database.session() as session:
            revision = session.get(GenerationPlanRevision, attempt["id"])
            revision.created_at = utcnow() - timedelta(days=31)
            run = session.scalar(
                select(GenerationRun).where(GenerationRun.plan_revision_id == attempt["id"])
            )
            run_id, run.settings_snapshot_json = (
                run.id,
                {**run.settings_snapshot_json, "generation_audio_identities": {"a": "b" * 900}},
            )
        self.assertEqual(1, clear_rejected_attempts(self.database, self.paths, 30))
        after = held()
        self.assertEqual(before["of the plan"], after["of the plan"])
        self.assertEqual({True}, after["every file is there"])
        self.assertGreater(before["blocks"], len(before["of the plan"]))
        self.assertEqual(len(after["of the plan"]), after["blocks"])
        self.assertLess(after["takes"], before["takes"])
        self.assertEqual(2, len(files - audio_files()))
        with self.database.session() as session:
            snapshot = session.get(GenerationRun, run_id).settings_snapshot_json
            self.assertNotIn("generation_audio_identities", snapshot)
            self.assertIn("tts", snapshot)
        # The outcome is still in the history of repairs, and there is nothing left to do.
        self.assertEqual(
            [("not_applied", "added_delay")],
            [(item["repair_status"], item["repair_reason"]) for item in self.repairs()],
        )
        version = self.history_run(self.run_id)["timing_repair"]["versions"][0]
        self.assertTrue(version["audio_cleared"])
        self.assertEqual(0, clear_rejected_attempts(self.database, self.paths, 30))

    def test_an_accepted_repair_is_history_and_stays(self):
        self.plan()
        result, _calls = self.generate()
        self.assertEqual(1, result.get("repaired_blocks"))
        with self.database.session() as session:
            session.execute(
                update(GenerationPlanRevision).values(created_at=utcnow() - timedelta(days=99))
            )
        self.assertEqual(0, clear_rejected_attempts(self.database, self.paths, 30))

    def synth_without_first_half(self, calls, *, times=1):
        """The service returns no audio for the first half of a split, ``times`` times."""

        left = [times]

        def synth(text, *_args, **_kwargs):
            calls.append(text)
            if text == self.first and left[0]:
                left[0] -= 1
                return None
            return Sine(440).to_audio_segment(
                duration=2000 if text.startswith(self.first) and self.second in text else 1000
            )

        return synth

    def test_a_passage_without_audio_does_not_end_the_repair(self):
        self.plan(enabled=False, groups=3)
        self.generate()
        calls: list[str] = []
        timing_repairs_of(self.repair_service()).request(self.run_id)
        job, result = self.run_queued_repair_job(synth=self.synth_without_first_half(calls))
        self.complete_repair_job(job, result)

        self.assertEqual(4, result["repair_checked_blocks"])
        self.assertTrue(result["repair_completed"])
        self.assertEqual(2, result["repaired_blocks"])
        self.assertEqual({"generation_failed": 1}, result["repair_rejection_reasons"])
        self.assertEqual(
            [("not_applied", "generation_failed"), ("applied", None), ("applied", None)],
            [(item["repair_status"], item["repair_reason"]) for item in self.pass_revisions()],
        )
        # A second request neither voices that passage again nor queues a pass.
        with self.assertRaisesRegex(ValueError, "active speech plan"):
            timing_repairs_of(self.repair_service()).request(self.run_id)
        with self.database.session() as session:
            child_id = session.scalar(
                select(GenerationRun.id).where(GenerationRun.plan_revision_id == self.active())
            )
        with self.assertRaisesRegex(ValueError, f"run 1 \\(ID {self.run_id}\\)"):
            timing_repairs_of(self.repair_service()).request(child_id)

    def test_a_continuation_starts_after_a_passage_that_could_not_be_voiced(self):
        self.plan(enabled=False, groups=3)
        self.generate()
        event = threading.Event()
        calls: list[str] = []
        synth = self.synth_without_first_half(calls)

        def stop_at_third(text, *args, **kwargs):
            # The third split's first half arrives after a failure and one acceptance.
            if text == self.first and calls.count(self.first) == 2:
                event.set()
            return synth(text, *args, **kwargs)

        timing_repairs_of(self.repair_service()).request(self.run_id)
        job, result = self.run_queued_repair_job(event=event, synth=stop_at_third)
        self.fail_as_lost_lease(job)
        self.assertEqual(1, result["repaired_blocks"])

        calls.clear()
        timing_repairs_of(self.repair_service()).request(self.run_id)
        job, continued = self.run_queued_repair_job(synth=synth)
        self.complete_repair_job(job, continued)
        self.assertEqual([self.first, self.second], calls)
        self.assertEqual(1, continued["repaired_blocks"])
        self.assertTrue(continued["repair_completed"])

    def test_a_silent_service_ends_the_repair_and_leaves_the_passages_open(self):
        from pandrator.logic.tts_handler import TtsGenerationError

        self.plan(enabled=False, groups=4)
        self.generate()
        calls: list[str] = []

        def down(text, *_args, **_kwargs):
            calls.append(text)
            raise TtsGenerationError("No answer.", retryable=True, reason="unreachable")

        timing_repairs_of(self.repair_service()).request(self.run_id)
        job, result = self.run_queued_repair_job(synth=down)
        self.complete_repair_job(job, result)

        self.assertEqual(3, result["repair_checked_blocks"])
        self.assertFalse(result["repair_completed"])
        self.assertIn("speech service did not answer", result["repair_message"])
        self.assertIn("kept", result["repair_message"])
        self.assertEqual(["failed"] * 3, [item["repair_status"] for item in self.pass_revisions()])
        self.assertEqual(self.revision_id, self.active())

        timing_repairs_of(self.repair_service()).request(self.run_id)
        job, again = self.run_queued_repair_job()
        self.complete_repair_job(job, again)
        self.assertEqual(4, again["repaired_blocks"])

    def test_a_refusal_before_a_silence_stays_a_decision(self):
        from pandrator.logic.tts_handler import TtsGenerationError

        self.plan(enabled=False, groups=4)
        self.generate()

        def refuse_one_then_down(text, *_args, **_kwargs):
            # The first block is refused, then the service is gone.
            reason = "content_refused" if len(self.pass_revisions()) == 1 else "unreachable"
            raise TtsGenerationError("No.", retryable=reason == "unreachable", reason=reason)

        timing_repairs_of(self.repair_service()).request(self.run_id)
        job, result = self.run_queued_repair_job(synth=refuse_one_then_down)
        self.complete_repair_job(job, result)

        self.assertEqual(
            ["not_applied", "failed", "failed"],
            [item["repair_status"] for item in self.pass_revisions()],
        )

    def test_a_completed_repair_without_a_voiced_passage_can_be_asked_for_again(self):
        self.plan(enabled=False)
        self.generate()
        calls: list[str] = []
        first = timing_repairs_of(self.repair_service()).request(self.run_id)
        job, result = self.run_queued_repair_job(synth=self.synth_without_first_half(calls))
        self.complete_repair_job(job, result)
        self.assertTrue(result["repair_completed"])
        self.assertEqual(0, result["repaired_blocks"])

        again = timing_repairs_of(self.repair_service()).request(self.run_id)
        self.assertFalse(again["reused_job"])
        self.assertNotEqual(first["job_id"], again["job_id"])

    def test_the_stop_check_and_the_chain_read_no_settings_snapshot(self):
        from sqlalchemy import event

        from pandrator.web.generation.repair_continuation import on_active_chain
        from pandrator.web.repair.voiceover_repair import RepairCancellation, _lineage_descendants

        self.plan()
        result, _calls = self.generate()
        child_id = result["generation_run_id"]
        whole = "generation_runs.settings_snapshot_json AS"
        statements: list[str] = []

        def log(_connection, _cursor, statement, *_args):
            statements.append(statement)

        stop = RepairCancellation(self.handlers, self.run_id, threading.Event())
        event.listen(self.database.engine, "before_cursor_execute", log)
        try:
            # A clock that stands still: a loaded machine does not age the answer.
            with patch(
                "pandrator.web.repair.voiceover_repair.time",
                SimpleNamespace(monotonic=lambda: 100.0),
            ):
                self.assertFalse(stop.is_set())
                self.assertFalse(stop.is_set())
            self.assertEqual(1, len(statements))
            with self.database.session() as session:
                root = session.get(GenerationRun, self.run_id)
                statements.clear()
                self.assertTrue(on_active_chain(session, root, child_id))
                _lineage_descendants(session, self.run_id, child_id, self.segment_ids)
        finally:
            event.remove(self.database.engine, "before_cursor_execute", log)
        self.assertEqual([], [item for item in statements if whole in item])

    def test_failure_keeps_original_plan_and_successful_original_run(self):
        self.plan()

        def synth(text, *_args, **_kwargs):
            if text == self.first:
                raise RuntimeError("simulated repair synthesis failure")
            return Sine(440).to_audio_segment(duration=2000)

        result, _ = self.generate(synth)
        self.assertEqual("completed", result["status"])
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual(
            ("not_applied", "generation_failed"),
            (self.repairs()[0]["repair_status"], self.repairs()[0]["repair_reason"]),
        )

    def test_cancel_during_repair_keeps_original_selected(self):
        self.plan()
        event = threading.Event()

        def synth(text, *_args, **_kwargs):
            if text == self.first:
                event.set()
            return Sine(440).to_audio_segment(duration=2000)

        result, _ = self.generate(synth, event)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual("stopped", self.repairs()[0]["repair_status"])

    def test_multiple_original_blocks_are_repaired_without_recursing_on_children(self):
        self.plan(groups=2)
        result, calls = self.generate()
        self.assertEqual(2, result.get("repaired_blocks"))
        self.assertEqual(7, calls)
        self.assertEqual(["applied", "applied"], [item["repair_status"] for item in self.repairs()])

    def test_multiple_repaired_blocks_keep_unique_contextual_active_takes(self):
        from pandrator.web.plans.generation_performance_snapshot import (
            frozen_semantic_contexts,
        )

        self.plan(groups=2)
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    "speech_block_generation_mode": "passage",
                    "tts_context_mode": "both",
                    "performance_context_before": 1,
                    "performance_context_after": 1,
                },
            }
        result, calls = self.generate()
        self.assertEqual(2, result.get("repaired_blocks"))
        self.assertGreaterEqual(calls, 7)
        self.assertEqual(["applied", "applied"], [row["repair_status"] for row in self.repairs()])
        with self.database.session() as session:
            active_revision = self.active()
            final_run = session.get(GenerationRun, result["generation_run_id"])
            self.assertEqual(active_revision, final_run.plan_revision_id)
            contexts = frozen_semantic_contexts(final_run.settings_snapshot_json)
            segments = list(
                session.scalars(
                    select(GenerationSegment).where(
                        GenerationSegment.plan_revision_id == active_revision
                    )
                )
            )
            self.assertEqual(5, len(segments))
            self.assertEqual({item.id for item in segments}, set(contexts))
            for segment in segments:
                takes = list(
                    session.scalars(
                        select(AudioTake).where(
                            AudioTake.generation_segment_id == segment.id,
                            AudioTake.is_active.is_(True),
                            AudioTake.status == "completed",
                        )
                    )
                )
                self.assertEqual(1, len(takes), segment.text)

    def test_timing_preview_matches_real_forward_assembly_with_slowdown(self):
        self.plan(enabled=False, previous=True, groups=2)

        def synth(text, *_args, **_kwargs):
            return Sine(440).to_audio_segment(
                duration=8000 if text.startswith("An earlier") else 2000
            )

        self.generate(synth)
        groups, _ = _load_groups(self.handlers, self.run_id)
        for slowdown in (False, True):
            with (
                self.subTest(slowdown=slowdown),
                tempfile.TemporaryDirectory() as temporary,
            ):
                root = Path(temporary)
                settings = {
                    "synchronization_speed": 1.2,
                    "synchronization_delay_ms": 800,
                    "synchronization_slowdown_enabled": slowdown,
                }
                diagnostics = {}
                align_audio_blocks(
                    [
                        AudioAlignmentBlock(
                            number=str(index),
                            text="fixture",
                            start_ms=group.start_ms,
                            end_ms=group.end_ms,
                            audio_files=group.paths,
                            subtitles=group.references,
                        )
                        for index, group in enumerate(groups)
                    ],
                    root,
                    delay_start_ms=800,
                    speed_up_percent=120,
                    allow_slowdown=slowdown,
                    diagnostics=diagnostics,
                )
                cursor = 0
                for index, group in enumerate(groups):
                    end = groups[index + 1].start_ms if index + 1 < len(groups) else group.end_ms
                    cursor, duration, delay = advance_timing(
                        group,
                        cursor,
                        end,
                        settings,
                        root,
                        threading.Event(),
                        has_next_block=index + 1 < len(groups),
                    )
                    actual = diagnostics["blocks"][index]
                    self.assertEqual(actual["original_audio_ms"], duration)
                    self.assertEqual(actual["start_delay_ms"], delay)
                    self.assertEqual(end + actual["drift_after_ms"], cursor)

    def test_measuring_a_run_that_lists_takes_sees_every_block(self):
        self.plan(enabled=False)
        self.generate()
        with self.database.session() as session:
            produced = list(
                session.scalars(select(AudioTake).where(AudioTake.generation_run_id == self.run_id))
            )
            self.assertEqual(len(self.segment_ids), len(produced))
            keeping = GenerationRun(
                session_id=self.record.id,
                sequence_number=int(
                    session.scalar(
                        select(func.max(GenerationRun.sequence_number)).where(
                            GenerationRun.session_id == self.record.id
                        )
                    )
                    or 0
                )
                + 1,
                plan_revision_id=self.revision_id,
                status="completed",
            )
            session.add(keeping)
            session.flush()
            session.execute(
                insert(generation_run_takes_table),
                [
                    {
                        "run_id": keeping.id,
                        "block_id": take.generation_segment_id,
                        "take_id": take.id,
                    }
                    for take in produced
                ],
            )
            keeping_id = keeping.id

        groups, takes = _load_groups(self.handlers, keeping_id)

        # A run that keeps the first pass without rendering it measures every
        # block; a run that only counted its own takes would measure none and
        # refuse.
        self.assertEqual(set(self.segment_ids), set(takes))
        self.assertEqual(len(self.segment_ids), len(groups))
        for group in groups:
            self.assertTrue(all(path.is_file() for path in group.paths))

    def _regenerate_one_block_into_the_full_run(self, segment_id: str) -> str:
        """Write a regenerate of one block into the full run, as a person would."""
        with self.database.session() as session:
            full = session.get(GenerationRun, self.run_id)
            writer = GenerationRun(
                session_id=self.record.id,
                sequence_number=int(
                    session.scalar(
                        select(func.max(GenerationRun.sequence_number)).where(
                            GenerationRun.session_id == self.record.id
                        )
                    )
                    or 0
                )
                + 1,
                plan_revision_id=self.revision_id,
                source_generation_run_id=self.run_id,
                output_generation_run_id=self.run_id,
                operation="regenerate",
                status="queued",
                settings_snapshot_json=dict(full.settings_snapshot_json or {}),
            )
            session.add(writer)
            session.flush()
            writer_id = writer.id
        with patch(
            "pandrator.logic.tts_handler.text_to_audio",
            side_effect=lambda *_args, **_kwargs: Sine(440).to_audio_segment(duration=1000),
        ):
            regenerated = self.handlers.run_generation(
                {
                    "generation_run_id": writer_id,
                    "operation": "regenerate",
                    "segment_ids": [segment_id],
                },
                lambda *_args: None,
                threading.Event(),
            )
        self.assertEqual("completed", regenerated["status"])
        return writer_id

    def test_repair_reads_a_regenerate_written_into_a_full_run_as_that_run(self):
        self.plan(enabled=False)
        result, _calls = self.generate()
        self.assertEqual("completed", result["status"])
        writer_id = self._regenerate_one_block_into_the_full_run(self.segment_ids[-1])

        full_groups, full_takes = _load_groups(self.handlers, self.run_id)
        writer_groups, writer_takes = _load_groups(self.handlers, writer_id)
        self.assertEqual(full_takes, writer_takes)
        self.assertEqual(len(self.segment_ids), len(writer_takes))
        self.assertEqual(
            [
                (group.start_ms, group.end_ms, [item.id for item in group.segments])
                for group in full_groups
            ],
            [
                (group.start_ms, group.end_ms, [item.id for item in group.segments])
                for group in writer_groups
            ],
        )

        full_preview = preview_early_blocks(self.database, self.paths, self.run_id)
        writer_preview = preview_early_blocks(self.database, self.paths, writer_id)
        self.assertIsNone(writer_preview["skipped_reason"])
        self.assertEqual(len(full_groups), full_preview["checked_count"])
        self.assertEqual(
            (
                full_preview["checked_count"],
                full_preview["candidate_count"],
                full_preview["estimated_synthesis_calls"],
            ),
            (
                writer_preview["checked_count"],
                writer_preview["candidate_count"],
                writer_preview["estimated_synthesis_calls"],
            ),
        )

    def test_timing_preview_measures_the_trimmed_block(self):
        self.plan(enabled=False)

        def synth(text, *_args, **_kwargs):
            return (
                AudioSegment.silent(duration=300, frame_rate=24_000)
                + Sine(440, sample_rate=24_000).to_audio_segment(duration=270)
                + AudioSegment.silent(duration=400, frame_rate=24_000)
            )

        self.generate(synth)
        groups, _ = _load_groups(self.handlers, self.run_id)
        group = groups[0]
        for trim, expected in ((True, 390), (False, 970)):
            with (
                self.subTest(trim=trim),
                tempfile.TemporaryDirectory() as temporary,
            ):
                settings = {
                    "synchronization_speed": 1.0,
                    "synchronization_delay_ms": 0,
                    "synchronization_slowdown_enabled": False,
                    "synchronization_trim_silence": trim,
                }
                diagnostics = {}
                _cursor, duration, _delay = advance_timing(
                    group,
                    0,
                    group.end_ms,
                    settings,
                    Path(temporary),
                    threading.Event(),
                    diagnostics=diagnostics,
                )
                self.assertEqual(expected, duration)
                self.assertEqual(expected, diagnostics["original_audio_ms"])

    def test_plan_change_during_repair_is_not_overwritten(self):
        self.plan()
        other_revision = None

        def synth(text, *_args, **_kwargs):
            nonlocal other_revision
            if text == self.second:
                other_revision, _ = self.handlers._store_generation_plan(
                    self.record.id,
                    [{"text": "Another plan selected while generation runs."}],
                    settings={},
                    force_new=True,
                )
            return Sine(440).to_audio_segment(duration=2000)

        result, _ = self.generate(synth)
        self.assertIsNotNone(other_revision)
        self.assertEqual(other_revision, self.active())
        self.assertEqual(0, result.get("repaired_blocks"))

    def test_queued_explicit_repair_is_visible_without_an_enabling_snapshot(self):
        from pandrator.web.generation.generation_history_reads import GenerationHistoryReader

        self.plan(enabled=False)
        initial, _ = self.generate()
        self.assertEqual("completed", initial["status"])
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            self.assertFalse(run.settings_snapshot_json["tts"]["speech_block_early_repair_enabled"])
            # A root receipt that reports an inline repair must not stand in
            # for the queued explicit pass, which has staged nothing yet.
            ownership = job_creation_ownership(session, session_id=self.record.id)
            root_job = Job(
                session_id=self.record.id,
                kind="generation.run",
                status="succeeded",
                payload_json={"generation_run_id": self.run_id},
                result_json={
                    "repair_checked_blocks": 7,
                    "repair_candidate_blocks": 3,
                    "repair_attempted_blocks": 1,
                    "repaired_blocks": 1,
                    "repair_completed": True,
                },
            )
            root_job.workspace_id = ownership.workspace_id
            root_job.project_id = ownership.project_id
            session.add(root_job)
            session.flush()
            run.job_id = root_job.id

        service = GenerationService(
            self.database, self.handlers.jobs, WorkspaceSettingsService(self.database)
        )
        queued = timing_repairs_of(service).request(self.run_id)
        listed = next(
            item
            for item in GenerationHistoryReader(self.database).list_runs(self.record.id)
            if item["id"] == self.run_id
        )
        self.assertEqual("queued", queued["status"])
        self.assertEqual("running", listed["status"])
        self.assertEqual("repairing_timing", listed["phase"])
        self.assertEqual("running", listed["timing_repair"]["status"])
        self.assertIsNone(listed["timing_repair"]["checked_count"])
        self.assertIsNone(listed["timing_repair"]["candidate_count"])
        self.assertIsNone(listed["timing_repair"]["attempted_count"])
        self.assertEqual(0, listed["timing_repair"]["attempt_count"])

    def test_completed_root_can_queue_and_execute_timing_only_job(self):
        from unittest.mock import patch

        from pandrator.web.db.models import Job

        # Simulate a root completed by an older engine: repair was configured
        # in its frozen settings but not invoked during original generation.
        # The original synthesis must never be invoked again for this job.
        self.plan(enabled=False)
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    "speech_block_generation_mode": "passage",
                    "tts_context_mode": "both",
                    "performance_context_before": 1,
                    "performance_context_after": 1,
                },
            }
        initial, calls = self.generate()
        self.assertEqual(2, calls)
        self.assertEqual("completed", initial["status"])
        self.assertEqual(self.revision_id, self.active())
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    "speech_block_early_repair_enabled": True,
                },
            }

        service = GenerationService(
            self.database, self.handlers.jobs, WorkspaceSettingsService(self.database)
        )
        first = timing_repairs_of(service).request(self.run_id)
        repeat = timing_repairs_of(service).request(self.run_id)
        self.assertFalse(first["reused_job"])
        self.assertTrue(repeat["reused_job"])
        self.assertEqual(first["job_id"], repeat["job_id"])
        with self.database.session() as session:
            job = session.get(Job, first["job_id"])
            self.assertEqual("generation.repair-existing", job.kind)
            self.assertEqual(self.record.id, job.payload_json["session_id"])
            self.assertEqual(self.run_id, job.payload_json["generation_run_id"])

        def synth(text, *_args, **_kwargs):
            return Sine(440).to_audio_segment(duration=1000)

        from pandrator.web.db.job_execution import current_job_lease

        claimed = self.handlers.jobs.claim("repair-only-fixture", lease_seconds=300)
        self.assertIsNotNone(claimed)
        self.assertEqual(first["job_id"], claimed.id)
        lease_token = current_job_lease.set(
            {
                "job_id": claimed.id,
                "owner_id": claimed.lease_owner,
                "lease_generation": claimed.lease_generation,
            }
        )
        try:
            with patch("pandrator.logic.tts_handler.text_to_audio", side_effect=synth) as mocked:
                result = self.handlers.run_repair_existing_generation(
                    {
                        "generation_run_id": self.run_id,
                        "session_id": self.record.id,
                        "_job_id": claimed.id,
                        "_lease_generation": claimed.lease_generation,
                    },
                    lambda *_args: None,
                    threading.Event(),
                )
        finally:
            current_job_lease.reset(lease_token)
        self.assertEqual(1, result["repaired_blocks"])
        self.assertEqual(3, mocked.call_count)
        self.assertNotEqual(self.revision_id, self.active())
        with self.database.session() as session:
            root = session.get(GenerationRun, self.run_id)
            self.assertEqual("completed", root.status)
            original_count = session.scalar(
                select(func.count(AudioTake.id)).where(
                    AudioTake.generation_run_id == self.run_id,
                    AudioTake.status == "completed",
                )
            )
            self.assertEqual(2, original_count)
            children = list(
                session.scalars(
                    select(GenerationRun).where(
                        GenerationRun.session_id == self.record.id,
                        GenerationRun.id != self.run_id,
                    )
                )
            )
            self.assertTrue(children)
            self.assertTrue(all(child.job_id == first["job_id"] for child in children))

    def test_contextual_legacy_run_without_frozen_context_fails_closed(self):
        from pandrator.web.repair.voiceover_repair import repair_early_blocks

        # A previous engine version may have generated a complete lecture
        # without recording the neighbours that accompanied each take.
        self.plan(enabled=False)
        result, calls = self.generate()
        self.assertEqual(2, calls)
        self.assertEqual(self.revision_id, self.active())
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    "speech_block_generation_mode": "passage",
                    "speech_block_early_repair_enabled": True,
                    "tts_context_mode": "both",
                    "performance_context_before": 1,
                    "performance_context_after": 1,
                },
            }
            self.assertFalse(run.settings_snapshot_json.get("semantic_context_snapshot"))

        checked = repair_early_blocks(
            self.handlers, self.run_id, lambda *_args: None, threading.Event()
        )
        self.assertEqual(0, checked["repaired_blocks"])
        self.assertEqual(0, checked["repair_checked_blocks"])
        self.assertEqual(
            {"missing_source_semantic_context": 1},
            checked["repair_rejection_reasons"],
        )
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual([], self.repairs())

    def test_unsupported_context_snapshot_schema_declines_repair_without_crashing(self):
        from pandrator.web.repair.voiceover_repair import repair_early_blocks

        self.plan(enabled=False)
        result, calls = self.generate()
        self.assertEqual(2, calls)
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    "speech_block_generation_mode": "passage",
                    "speech_block_early_repair_enabled": True,
                    "tts_context_mode": "both",
                    "performance_context_before": 1,
                    "performance_context_after": 1,
                },
                "semantic_context_snapshot": {
                    "schema_version": 2,
                    "plan_revision_id": self.revision_id,
                    "units": [{"id": self.segment_ids[0], "text": "stale"}],
                },
            }
        checked = repair_early_blocks(
            self.handlers, self.run_id, lambda *_args: None, threading.Event()
        )
        self.assertEqual(0, checked["repaired_blocks"])
        self.assertEqual(0, checked["repair_checked_blocks"])
        self.assertEqual(
            {"missing_source_semantic_context": 1},
            checked["repair_rejection_reasons"],
        )
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual([], self.repairs())

    def test_take_selection_before_staging_preserves_choice_without_regeneration(self):
        self.plan()
        alternate_id = None

        def preview(*args, **kwargs):
            nonlocal alternate_id
            result = advance_timing(*args, **kwargs)
            if alternate_id is None:
                alternate_id = self.select_alternate_closing_take()
            return result

        with patch("pandrator.web.repair.voiceover_repair.advance_timing", side_effect=preview):
            result, calls = self.generate()
        self.assertEqual(2, calls)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertGreater(
            result.get("repair_rejection_reasons", {}).get("selection_changed", 0), 0
        )
        self.assertEqual(self.revision_id, self.active())
        self.assert_closing_take_selected(alternate_id)

    def test_take_selection_during_child_generation_is_not_overwritten(self):
        self.plan()
        alternate_id = None

        def synth(text, *_args, **_kwargs):
            nonlocal alternate_id
            if text == self.first:
                alternate_id = self.select_alternate_closing_take()
            return Sine(440).to_audio_segment(duration=2000)

        result, calls = self.generate(synth)
        self.assertEqual(4, calls)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(self.revision_id, self.active())
        self.assert_closing_take_selected(alternate_id)
        self.assertEqual("not_applied", self.repairs()[0]["repair_status"])
        self.assertEqual("selection_changed", self.repairs()[0]["repair_reason"])

    def test_thresholds_from_generation_snapshot_control_the_pass(self):
        for suffix, value in (
            ("min_shortfall_ms", 7000),
            ("min_shortfall_percent", 80),
            ("min_advance_ms", 5000),
            ("min_child_span_ms", 4000),
        ):
            with self.subTest(threshold=suffix):
                self.plan()
                with self.database.session() as session:
                    run = session.get(GenerationRun, self.run_id)
                    run.settings_snapshot_json = {
                        **run.settings_snapshot_json,
                        "tts": {
                            **run.settings_snapshot_json["tts"],
                            f"speech_block_early_repair_{suffix}": value,
                        },
                    }
                result, calls = self.generate()
                self.assertEqual(2, calls)
                self.assertEqual(0, result["repaired_blocks"])
                self.assertEqual(self.revision_id, self.active())

    def test_legacy_repair_history_does_not_invent_an_outcome(self):
        self.plan()
        self.generate()
        with self.database.session() as session:
            revision = session.get(GenerationPlanRevision, self.active())
            operation = dict(revision.operation_json)
            operation.pop("repair_status")
            revision.operation_json = operation
        self.assertEqual("automatic", self.repairs()[0]["origin"])
        self.assertEqual("unknown", self.repairs()[0]["repair_status"])

    def run_repair_job(self, job_id: str, synth=None):
        from pandrator.web.db.job_execution import current_job_lease

        claimed = self.handlers.jobs.claim("explicit-repair-fixture", lease_seconds=300)
        self.assertIsNotNone(claimed)
        self.assertEqual(job_id, claimed.id)
        lease_token = current_job_lease.set(
            {
                "job_id": claimed.id,
                "owner_id": claimed.lease_owner,
                "lease_generation": claimed.lease_generation,
            }
        )
        try:
            with patch(
                "pandrator.logic.tts_handler.text_to_audio",
                side_effect=synth
                or (lambda _text, *_args, **_kwargs: Sine(440).to_audio_segment(duration=1000)),
            ) as mocked:
                result = self.handlers.run_repair_existing_generation(
                    {
                        **dict(claimed.payload_json),
                        "_job_id": claimed.id,
                        "_lease_generation": claimed.lease_generation,
                    },
                    lambda *_args: None,
                    threading.Event(),
                )
        finally:
            current_job_lease.reset(lease_token)
        return result, mocked.call_count

    def test_automatic_pass_stays_off_when_the_frozen_flag_is_off(self):
        self.plan(enabled=False)
        result, calls = self.generate()
        self.assertEqual(2, calls)
        self.assertEqual(0, result.get("repaired_blocks", 0))
        self.assertNotIn("repair_checked_blocks", result)
        self.assertEqual(self.revision_id, self.active())
        self.assertEqual([], self.repairs())

    def test_explicit_repair_uses_current_thresholds_and_frozen_identity(self):
        self.plan(enabled=False)
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    # The frozen thresholds would never select this block.
                    "speech_block_early_repair_min_shortfall_ms": 7000,
                },
            }
        initial, calls = self.generate()
        self.assertEqual(2, calls)
        self.assertEqual(self.revision_id, self.active())
        with self.database.session() as session:
            original_hashes = {
                take.id: take.settings_hash
                for take in session.scalars(
                    select(AudioTake).where(
                        AudioTake.generation_run_id == self.run_id,
                        AudioTake.status == "completed",
                    )
                )
            }
        self.assertTrue(original_hashes)

        settings = WorkspaceSettingsService(self.database)
        current = settings.get(self.record.id, "tts")
        settings.patch(
            self.record.id,
            "tts",
            current["revision"],
            {"speech_block_early_repair_min_shortfall_ms": 1200},
        )
        service = GenerationService(self.database, self.handlers.jobs, settings)
        queued = timing_repairs_of(service).request(self.run_id)
        with self.database.session() as session:
            job = session.get(Job, queued["job_id"])
            self.assertEqual(1200, job.payload_json["repair_thresholds"]["min_shortfall_ms"])
            self.assertEqual(
                {
                    "min_shortfall_ms",
                    "min_shortfall_percent",
                    "min_advance_ms",
                    "min_child_span_ms",
                },
                set(job.payload_json["repair_thresholds"]),
            )

        result, repair_calls = self.run_repair_job(queued["job_id"])
        self.assertEqual(1, result["repaired_blocks"])
        self.assertGreaterEqual(repair_calls, 2)
        self.assertNotEqual(self.revision_id, self.active())
        with self.database.session() as session:
            child_takes = list(
                session.scalars(
                    select(AudioTake).where(
                        AudioTake.generation_run_id == result["repaired_generation_run_id"],
                        AudioTake.status == "completed",
                    )
                )
            )
        self.assertTrue(child_takes)
        # Synthesis still uses the run's frozen TTS settings, so a new take's
        # audio identity matches the original ones.
        self.assertEqual(
            set(original_hashes.values()),
            {take.settings_hash for take in child_takes},
        )

    def test_preview_lists_candidates_and_call_estimate_without_queueing(self):
        from pandrator.web.repair.voiceover_repair import preview_early_blocks

        self.plan(enabled=False)
        self.generate()
        thresholds = {
            "min_shortfall_ms": 1000,
            "min_shortfall_percent": 20,
            "min_advance_ms": 1000,
            "min_child_span_ms": 1000,
        }
        preview = preview_early_blocks(
            self.database, self.paths, self.run_id, thresholds=thresholds
        )
        self.assertTrue(preview["preview"])
        self.assertEqual(2, preview["planned_blocks"])
        self.assertEqual(2, preview["checked_count"])
        self.assertEqual(1, preview["candidate_count"])
        candidate = preview["candidates"][0]
        self.assertEqual(0, candidate["ordinal"])
        self.assertEqual(self.segment_ids[0], candidate["segment_id"])
        # The fixture's 2000 ms take renders as 2218 ms at its 1.2 sync speed,
        # so the 8000 ms cue span leaves 5782 ms of shortfall.
        self.assertEqual(8000 - 2218, candidate["shortfall_ms"])
        self.assertEqual(5000, candidate["proposed_split"]["boundary_ms"])
        # Two halves; no neighbours are regenerated with context off.
        self.assertEqual(2, candidate["estimated_synthesis_calls"])
        self.assertEqual(2, preview["estimated_synthesis_calls"])
        self.assertIsNone(candidate["skipped_reason"])

        with self.database.session() as session:
            self.assertEqual(
                0,
                int(
                    session.scalar(
                        select(func.count())
                        .select_from(Job)
                        .where(
                            Job.session_id == self.record.id,
                            Job.kind == "generation.repair-existing",
                        )
                    )
                    or 0
                ),
            )
        self.assertEqual(self.revision_id, self.active())

        # A threshold the current settings exceed hides the candidate.
        self.assertEqual(
            0,
            preview_early_blocks(
                self.database,
                self.paths,
                self.run_id,
                thresholds={**thresholds, "min_shortfall_ms": 7000},
            )["candidate_count"],
        )

    def test_preview_counts_the_neighbour_it_would_regenerate(self):
        from pandrator.web.repair.voiceover_repair import preview_early_blocks

        self.plan(enabled=False)
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    "speech_block_generation_mode": "passage",
                    "tts_context_mode": "both",
                    "performance_context_before": 1,
                    "performance_context_after": 1,
                },
            }
        self.generate()
        preview = preview_early_blocks(self.database, self.paths, self.run_id)
        self.assertEqual(1, preview["candidate_count"])
        # Two halves plus the following block whose frozen context changes.
        self.assertEqual(3, preview["candidates"][0]["estimated_synthesis_calls"])
        self.assertEqual(3, preview["estimated_synthesis_calls"])
        self.assertIsNone(preview["candidates"][0]["skipped_reason"])

    def test_neighbour_growth_precheck_skips_a_split_that_cannot_gain(self):
        """Only the split's own pause makes a candidate a certain loser."""

        self.plan(enabled=False)
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "audio": {
                    **dict(run.settings_snapshot_json.get("audio") or {}),
                    # The halves are placed as separate blocks, so the pause
                    # between them is the block gap. The modelled advance
                    # (about 3.9 s) cannot cover it, so the second half could
                    # never start earlier.
                    "synchronization_min_block_gap_ms": 4000,
                },
            }

        initial, calls = self.generate()
        self.assertEqual(2, calls)
        service = GenerationService(
            self.database, self.handlers.jobs, WorkspaceSettingsService(self.database)
        )
        queued = timing_repairs_of(service).request(self.run_id)
        result, repair_calls = self.run_repair_job(queued["job_id"])
        self.assertEqual(0, repair_calls)
        self.assertEqual(0, result["repaired_blocks"])
        self.assertEqual(1, result["repair_candidate_blocks"])
        self.assertEqual(0, result["repair_attempted_blocks"])
        self.assertEqual({"neighbour_growth_precheck": 1}, result["repair_rejection_reasons"])
        self.assertEqual(self.revision_id, self.active())

    def test_neighbour_growth_precheck_ignores_cue_window_slack(self):
        from pandrator.web.repair.voiceover_repair import neighbour_growth_precheck

        self.assertIsNone(neighbour_growth_precheck(estimated_advance_ms=3000, pause_ms=250))
        # Growth is verified by placement now, so window slack never skips;
        # only an advance at or below the pause does.
        self.assertIsNone(neighbour_growth_precheck(estimated_advance_ms=1000, pause_ms=999))
        self.assertEqual(
            "neighbour_growth_precheck",
            neighbour_growth_precheck(estimated_advance_ms=249, pause_ms=250),
        )

    def test_repair_effect_reports_late_cues_before_and_after(self):
        self.plan()
        result, _calls = self.generate()
        self.assertEqual(1, result["repaired_blocks"])
        effect = result["repair_effect"]
        self.assertEqual(1, effect["blocks"])
        # Before the split the second cue starts after the single take ended.
        self.assertGreater(effect["late_cues_before"], 0)
        self.assertEqual(0, effect["late_cues_after"])
        self.assertGreater(effect["worst_lag_ms_before"], 0)
        self.assertEqual(0, effect["worst_lag_ms_after"])
        # And the whole voiceover, as the pass leaves it.
        self.assertEqual(0, effect["remaining_late_cues"])
        self.assertEqual(0, effect["remaining_worst_lag_ms"])

    def test_a_passage_that_starts_a_little_late_is_still_repaired(self):
        self.plan(previous=True)

        def synth(text, *_args, **_kwargs):
            # The earlier sentence runs 200 ms into the passage after it, which
            # is over long before its second cue.
            if text.startswith("An earlier"):
                return Sine(440).to_audio_segment(duration=3900)
            return self.ordinary_synth()(text)

        result, _calls = self.generate(synth=synth)
        self.assertEqual(1, result["repaired_blocks"], result)
        self.assertEqual(0, result["repair_effect"]["remaining_late_cues"])

    def test_a_repair_that_cannot_help_reports_what_is_left(self):
        self.plan()

        def synth(text, *_args, **_kwargs):
            # Halves far longer than the take they replace add delay.
            both = text.startswith(self.first) and self.second in text
            return Sine(440).to_audio_segment(duration=2000 if both else 9000)

        result, _calls = self.generate(synth=synth)
        self.assertEqual(0, result["repaired_blocks"], result)
        effect = result["repair_effect"]
        self.assertEqual(0, effect["blocks"])
        self.assertEqual(1, effect["remaining_late_cues"])
        self.assertGreater(effect["remaining_worst_lag_ms"], 1000)

    def test_accepted_repair_adopts_the_refreshed_take_for_later_measurement(self):
        from pandrator.web.repair.voiceover_repair import TimingGroup, _adopt_refreshed_takes

        groups = [
            TimingGroup([], [Path("a.wav")], 0, 1000, [1]),
            TimingGroup([], [Path("b.wav")], 2000, 3000, [2]),
        ]
        # A segment-count mismatch cannot be aligned safely and is ignored.
        _adopt_refreshed_takes(
            groups,
            {1: TimingGroup([], [Path("new.wav"), Path("x.wav")], 2000, 3000, [2])},
        )
        self.assertEqual([Path("a.wav")], groups[0].paths)
        self.assertEqual([Path("b.wav")], groups[1].paths)
        _adopt_refreshed_takes(groups, {1: TimingGroup([], [Path("new.wav")], 2000, 3000, [2])})
        self.assertEqual([Path("a.wav")], groups[0].paths)
        self.assertEqual([Path("new.wav")], groups[1].paths)

    def test_preview_refuses_when_the_selection_moved_off_the_run(self):
        from pandrator.web.repair.voiceover_repair import preview_early_blocks

        self.plan(enabled=False)
        self.generate()
        with self.database.session() as session:
            take = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_run_id == self.run_id,
                    AudioTake.generation_segment_id == self.segment_ids[0],
                )
            )
            take.is_active = False
        preview = preview_early_blocks(self.database, self.paths, self.run_id)
        # The pass would stop with selection_changed before staging, so the
        # preview quotes no candidates and no synthesis calls.
        self.assertEqual("selection_changed", preview["skipped_reason"])
        self.assertEqual(0, preview["candidate_count"])
        self.assertEqual(0, preview["estimated_synthesis_calls"])

    def test_context_neighbour_count_counts_segments_of_multi_segment_blocks(self):
        from types import SimpleNamespace

        from pandrator.web.repair.voiceover_repair import TimingGroup, _context_neighbour_count

        def block(*ids: str) -> TimingGroup:
            return TimingGroup(
                [SimpleNamespace(id=item) for item in ids],  # pyright: ignore[reportArgumentType]
                [Path(f"{item}.wav") for item in ids],
                0,
                1000,
                [1],
            )

        groups = [block("a"), block("b"), block("c1", "c2"), block("d")]
        settings = {"performance_context_before": 2, "performance_context_after": 1}
        # Splitting block 1 can refresh block 0 and blocks 2 and 3; block 2
        # holds two segments, and the pass re-synthesises each changed one.
        self.assertEqual(4, _context_neighbour_count(groups, 1, settings))

    def test_a_split_block_is_never_located_as_a_single_slot(self):
        from types import SimpleNamespace

        from pandrator.web.repair.voiceover_repair import TimingGroup, _refreshed_neighbour_groups

        def block(ids: list[str], start: int) -> TimingGroup:
            return TimingGroup(
                [SimpleNamespace(id=item) for item in ids],  # pyright: ignore[reportArgumentType]
                [Path(f"{item}.wav") for item in ids],
                start,
                start + 1000,
                [1],
            )

        groups = [block(["orig-a"], 0), block(["orig-b"], 2000)]
        # orig-a was split earlier; its first child "a1" carries the mapping.
        current_ids = {"orig-a": "a1", "orig-b": "b"}
        staged = [block(["new-a1"], 0), block(["new-b"], 2000)]
        refreshed = {"new-a1": "a1", "new-b": "b"}
        located = _refreshed_neighbour_groups(groups, current_ids, refreshed, staged, {"orig-a"})
        self.assertNotIn("a1", located)
        self.assertEqual(1, located["b"][0])
        # Without the split record the first child would stand in for both.
        self.assertIn("a1", _refreshed_neighbour_groups(groups, current_ids, refreshed, staged))

    def test_a_block_pushed_late_mid_run_counts_as_added_delay(self):
        from pandrator.web.repair.voiceover_repair import TimingGroup, _starts_later

        groups = [
            TimingGroup([], [Path("a.wav")], 0, 1000, [1]),
            TimingGroup([], [Path("b.wav")], 1000, 2000, [2]),
            TimingGroup([], [Path("c.wav")], 3000, 4000, [3]),
        ]
        baseline = {1: 1000, 2: 2800}
        # Block 1 now enters 200 ms late, although block 2 still enters on time.
        self.assertTrue(_starts_later(groups, {1: 1200, 2: 2800}, baseline))
        # Entering earlier than a block's own start never counts as late.
        self.assertFalse(_starts_later(groups, {1: 900, 2: 2900}, baseline))

    def test_a_shorter_take_with_more_speech_counts_as_grown(self):
        from pandrator.web.repair.voiceover_repair import _may_have_grown

        # (duration, leading silence, trailing silence) in ms. The original
        # 970 ms take holds 390 ms of speech; the refreshed one is shorter
        # overall but holds 850 ms, so trimmed placement can push later blocks.
        self.assertTrue(_may_have_grown((970, 300, 280), (850, 0, 0)))
        # Shorter and no more speech at either edge cannot outgrow its slot.
        self.assertFalse(_may_have_grown((970, 300, 280), (900, 300, 280)))
        # Speech that only grows once one edge is trimmed still counts.
        self.assertTrue(_may_have_grown((900, 500, 100), (850, 0, 600)))

    def _following_overrun_plan(self, *, overrun: bool) -> dict:
        """Candidate, a non-grown follower, then a follower that grows a little."""

        self.plan(tail=((13000, 15000, "A final single sentence."),))
        with self.database.session() as session:
            run = session.get(GenerationRun, self.run_id)
            run.settings_snapshot_json = {
                **run.settings_snapshot_json,
                "tts": {
                    **run.settings_snapshot_json["tts"],
                    "speech_block_generation_mode": "passage",
                    "tts_context_mode": "both",
                    # Two units back reaches the split, so both followers are
                    # refreshed even though only the second one grows.
                    "performance_context_before": 2,
                    "performance_context_after": 1,
                },
            }
        seen: dict[str, int] = {}

        def synth(text, *_args, **_kwargs):
            if text == "The unchanged closing sentence.":
                # Same length before and after: not grown. Long enough to
                # overrun its slot and push the next block when entered early.
                return Sine(440).to_audio_segment(duration=4800 if overrun else 1000)
            if text == "A final single sentence.":
                seen["final"] = seen.get("final", 0) + 1
                # Grows by 800 ms inside a 2000 ms window: below its nominal
                # 1000 ms slack, but enough to overflow once the follower has
                # pushed the cursor.
                return Sine(440).to_audio_segment(duration=1000 if seen["final"] == 1 else 1800)
            return Sine(440).to_audio_segment(
                duration=2000 if text.startswith(self.first) and self.second in text else 1000
            )

        return self.generate(synth=synth)

    def test_grown_follower_is_measured_after_a_non_grown_overrunning_block(self):
        result, _calls = self._following_overrun_plan(overrun=True)
        self.assertEqual(0, result.get("repaired_blocks"))
        self.assertEqual(self.revision_id, self.active())
        history = self.repairs()
        self.assertEqual("not_applied", history[0]["repair_status"])
        self.assertEqual("context_neighbour_added_delay", history[0]["repair_reason"])

    def test_same_followers_without_the_overrun_are_applied(self):
        result, _calls = self._following_overrun_plan(overrun=False)
        self.assertEqual(1, result.get("repaired_blocks"))
        self.assertNotEqual(self.revision_id, self.active())
        self.assertEqual("applied", self.repairs()[0]["repair_status"])

    def test_repair_usage_counts_rejected_attempts(self):
        from pandrator.web.db.models import UsageEvent
        from pandrator.web.ownership.usage_identity import bind_usage_ownership

        self._contextual_plan()
        result, _calls = self.generate(
            synth=self._neighbour_durations({}, "The unchanged closing sentence.", (1000, 3000))
        )
        self.assertEqual(0, result["repaired_blocks"])
        service = GenerationService(
            self.database, self.handlers.jobs, WorkspaceSettingsService(self.database)
        )
        root = next(item for item in service.list_runs(self.record.id) if item["id"] == self.run_id)
        rejected_id = root["timing_repair"]["versions"][0]["generation_run_id"]
        with self.database.session() as session:
            for run_id, cost in ((self.run_id, 0.73), (rejected_id, 0.14)):
                event = UsageEvent(
                    session_id=self.record.id,
                    generation_run_id=run_id,
                    provider_key="fixture",
                    model_id="fixture-model",
                    input_tokens=1,
                    cost_usd=cost,
                )
                bind_usage_ownership(session, event)
                session.add(event)
        root = next(item for item in service.list_runs(self.record.id) if item["id"] == self.run_id)
        # A rejected attempt's calls belong to the repair pass, not the run.
        self.assertEqual(1, root["timing_repair"]["usage"]["event_count"])
        self.assertAlmostEqual(0.14, root["timing_repair"]["usage"]["total_cost_usd"])
        self.assertEqual(2, root["timing_repair"]["usage_total"]["event_count"])

    def test_progress_detail_names_each_pass(self):
        self.plan()
        details: list[str] = []

        def progress(value, detail=None):
            details.append(str(detail))

        with patch(
            "pandrator.logic.tts_handler.text_to_audio",
            side_effect=lambda *_args, **_kwargs: Sine(440).to_audio_segment(duration=1000),
        ):
            self.handlers.run_generation(
                {"generation_run_id": self.run_id, "operation": "generate"},
                progress,
                threading.Event(),
            )
        self.assertTrue(any(item.startswith("Generating speech: ") for item in details), details)
        self.assertTrue(any(item.startswith("Repairing timing: ") for item in details), details)


if __name__ == "__main__":
    unittest.main()


def test_continuation_adopts_each_blocks_refreshed_take_in_a_shared_group(monkeypatch):
    # Two blocks of one timing group map to two descendants that also share
    # an active group: each block takes its own refreshed path.
    from contextlib import nullcontext
    from pathlib import Path
    from types import SimpleNamespace

    from pandrator.web.repair import voiceover_repair as vr

    def block(identifier):
        return SimpleNamespace(id=identifier)

    root_group = vr.TimingGroup(
        [block("s1"), block("s2")], [Path("old-1.wav"), Path("old-2.wav")], 0, 4000, [0, 1]
    )
    active_group = vr.TimingGroup(
        [block("d1"), block("d2")], [Path("new-1.wav"), Path("new-2.wav")], 0, 4000, [0, 1]
    )
    monkeypatch.setattr(vr, "_lineage_descendants", lambda *_args: {"s1": ["d1"], "s2": ["d2"]})
    monkeypatch.setattr(vr, "_load_groups", lambda *_args, **_kwargs: ([active_group], {}))
    monkeypatch.setattr(vr, "_resume_index", lambda *_args: 1)
    monkeypatch.setattr(vr, "_place_group_run", lambda *_args, **_kwargs: 0)
    handler = SimpleNamespace(database=SimpleNamespace(session=nullcontext))
    state = vr._continuation_state(
        handler,
        SimpleNamespace(active_run_id="active", resume_after_source_id="s1"),
        "root",
        [root_group],
        {},
        Path("."),
        None,
    )
    assert state is not None
    assert root_group.paths == [Path("new-1.wav"), Path("new-2.wav")]


def _split_continuation(monkeypatch, *, shared_child_group):
    """``_continuation_state`` over one accepted split, with placement faked.

    The first root block (``s0``) was split into ``c0a`` and ``c0b``; the
    continuation resumes after it.  A take lasts the number of milliseconds
    its file name says, and each placement adds a 100 ms gap before another
    block, as placement does.  Returns the state and the placements made.
    """

    from contextlib import nullcontext
    from pathlib import Path
    from types import SimpleNamespace

    from pandrator.web.repair import voiceover_repair as vr

    def block(identifier):
        return SimpleNamespace(id=identifier)

    original = vr.TimingGroup([block("s0")], [Path("take-10500.wav")], 0, 10000, [0, 1])
    following = vr.TimingGroup([block("s1")], [Path("take-1000.wav")], 10200, 12000, [2])
    left = vr.TimingGroup([block("c0a")], [Path("take-200.wav")], 0, 3000, [0])
    right_blocks = [block("c0b")] + ([block("other")] if shared_child_group else [])
    right = vr.TimingGroup(
        right_blocks,
        [Path("take-200.wav")] * len(right_blocks),
        7000,
        10000,
        [1],
    )
    placements = []

    def advance(group, cursor, slot_end, _settings, _work, _cancel, **kwargs):
        has_next = kwargs["has_next_block"]
        placed = cursor + sum(int(path.stem.split("-")[1]) for path in group.paths)
        placed += 100 if has_next else 0
        placements.append((group.segments[0].id, slot_end, has_next))
        return max(slot_end, max(cursor, group.start_ms) + (placed - cursor)), 0, 0

    monkeypatch.setattr(vr, "advance_timing", advance)
    monkeypatch.setattr(
        vr,
        "_lineage_descendants",
        lambda *_args: {"s0": ["c0a", "c0b"], "s1": ["s1"]},
    )
    active = [left, right, following]
    monkeypatch.setattr(vr, "_load_groups", lambda *_args, **_kwargs: (active, {}))
    handler = SimpleNamespace(database=SimpleNamespace(session=nullcontext))
    state = vr._continuation_state(
        handler,
        SimpleNamespace(active_run_id="active", resume_after_source_id="s0"),
        "root",
        [original, following],
        {},
        Path("."),
        None,
    )
    return state, placements


def test_continuation_places_an_accepted_split_as_its_children(monkeypatch):
    state, placements = _split_continuation(monkeypatch, shared_child_group=False)

    # Left child against the right child's start, the right against the next
    # root block's start, as the acceptance placed them.
    assert placements == [("c0a", 7000, True), ("c0b", 10200, True)]
    # The original's 10.5 s take would end at 10600; the children end at the
    # next block's start.
    assert state is not None
    assert state.cursor == 10200
    assert state.entry_cursors == {0: 0}


def test_continuation_keeps_the_original_take_when_a_child_shares_a_group(monkeypatch):
    state, placements = _split_continuation(monkeypatch, shared_child_group=True)

    # A child that shares an active group with a block of another original
    # cannot be placed apart from it, so the original take stays in place.
    assert placements == [("s0", 10200, True)]
    assert state is not None
    assert state.cursor == 10600
