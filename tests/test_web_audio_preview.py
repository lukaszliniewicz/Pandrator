import errno
import hashlib
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from pydub.generators import Sine
from sqlalchemy import select

from pandrator.logic.job_failures import explain_job_failure
from pandrator.logic.media.media_process import run_media_process
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db.models import (
    Artifact,
    ArtifactEdge,
    GenerationPlan,
    GenerationPlanRevision,
    GenerationRun,
    GenerationSegment,
    Job,
)
from pandrator.web.ownership.job_identity import job_creation_ownership
from tests.web_test_support import prepare_web_test_data_root


class AudioPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = prepare_web_test_data_root(self.temporary.name)
        self.bootstrap = BootstrapTokenStore()
        token = self.bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=self.bootstrap,
        )
        self.client = self.app.test_client()
        bootstrap_response = self.client.post("/api/v1/auth/bootstrap", json={"token": token})
        self.csrf_token = bootstrap_response.get_json()["csrf_token"]
        extension = self.app.extensions["pandrator"]
        self.database = extension["database"]
        self.artifacts = extension["artifacts"]
        self.sessions = extension["sessions"]
        self.session = self.sessions.create("Audio preview")
        self.session_dir = self.paths.sessions / self.session.storage_key
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.handlers = extension["workflow_handlers"]

    def _prepare(self, path):
        return self.client.post(path, headers={"X-CSRF-Token": self.csrf_token})

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def test_audio_preview_facades_delegate_with_late_bound_callbacks(self):
        payload = {"source_artifact_id": "selected-source"}
        progress = mock.Mock()
        cancel_event = threading.Event()
        with (
            mock.patch(
                "pandrator.web.workflow.workflow_handlers._generate_audio_preview_impl",
                return_value={"source": "delegated"},
            ) as generate,
            mock.patch(
                "pandrator.web.workflow.workflow_handlers._preview_output_mix_impl",
                return_value={"mix": "delegated"},
            ) as mix,
        ):
            self.assertEqual(
                {"source": "delegated"},
                self.handlers.generate_audio_preview(payload, progress, cancel_event),
            )
            self.assertEqual(
                {"mix": "delegated"},
                self.handlers.preview_output_mix(payload, progress, cancel_event),
            )
        generate_context = generate.call_args.args[0]
        mix_context = mix.call_args.args[0]
        self.assertIsNot(generate_context, mix_context)
        for delegate, context in [(generate, generate_context), (mix, mix_context)]:
            delegate.assert_called_once_with(context, payload, progress, cancel_event)
            self.assertIs(self.handlers.paths, context.paths)
            self.assertIs(self.handlers.artifacts, context.artifacts)
        resolved = (object(), self.session_dir / "resolved.wav")
        with (
            mock.patch.object(
                self.handlers.files, "resolve_input", return_value=resolved
            ) as resolve,
            mock.patch.object(
                self.handlers.files, "session_dir", return_value=self.session_dir
            ) as directory,
            mock.patch(
                "pandrator.web.workflow.workflow_handlers.new_id", return_value="late-id"
            ) as identifier,
        ):
            self.assertIs(resolved, generate_context.resolve_input("late-source"))
            self.assertEqual(self.session_dir, mix_context.session_dir("late-session"))
            self.assertEqual("late-id", generate_context.new_id())
        resolve.assert_called_once_with("late-source")
        directory.assert_called_once_with("late-session")
        identifier.assert_called_once_with()

    def _source(self, name: str = "source.wav"):
        path = self.session_dir / name
        path.write_bytes(b"source")
        return self.artifacts.register(
            path,
            kind="audio",
            role="upload",
            session_id=self.session.id,
        )

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_handler_transcodes_and_registers_parent_lineage(self):
        source_path = self.session_dir / "source.wav"
        Sine(440).to_audio_segment(duration=250).export(source_path, format="wav")
        source = self.artifacts.register(
            source_path,
            kind="audio",
            role="upload",
            session_id=self.session.id,
        )

        result = self.handlers.generate_audio_preview(
            {"source_artifact_id": source.id}, lambda *_args: None, threading.Event()
        )

        self.assertEqual(source.id, result["source_artifact_id"])
        with self.database.session() as session:
            preview = session.get(Artifact, result["artifact_id"])
            self.assertEqual("audio", preview.kind)
            self.assertEqual("source_audio_preview", preview.role)
            self.assertEqual("audio/mpeg", preview.mime_type)
            self.assertEqual("v1", preview.metadata_json["preview_version"])
            self.assertEqual(source.id, preview.metadata_json["source_artifact_id"])
            self.assertEqual(
                {source.id},
                set(
                    session.scalars(
                        select(ArtifactEdge.parent_artifact_id).where(
                            ArtifactEdge.child_artifact_id == preview.id
                        )
                    ).all()
                ),
            )
            destination = self.paths.managed_path(preview.relative_path)
            self.assertTrue(destination.is_file())
            self.assertEqual(64, len(preview.settings_hash or ""))
        self.assertFalse(
            any(path.name.startswith(".audio-preview-v1-") for path in self.session_dir.iterdir())
        )

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_audio_preview_reports_ffmpeg_progress(self):
        source_path = self.session_dir / "progress-source.wav"
        Sine(440).to_audio_segment(duration=1000).export(source_path, format="wav")
        source = self.artifacts.register(
            source_path,
            kind="audio",
            role="upload",
            session_id=self.session.id,
        )
        reported: list[tuple[float, str | None]] = []
        seen: dict[str, object] = {}
        original = run_media_process

        def capture(command, **kwargs):
            seen["command"] = [str(part) for part in command]
            callback = kwargs.get("progress_callback")
            self.assertIsNotNone(callback)
            before = len(reported)
            callback({"out_time_us": "1000000"})
            seen["reported"] = reported[before:]
            return original(command, **kwargs)

        with mock.patch(
            "pandrator.logic.media.media_process.run_media_process", side_effect=capture
        ):
            self.handlers.generate_audio_preview(
                {"source_artifact_id": source.id},
                lambda fraction, detail: reported.append((fraction, detail)),
                threading.Event(),
            )
        self.assertIn("-progress", seen["command"])
        # Later steps report more than this too, so only what the call above caused counts.
        self.assertTrue(any(fraction > 0.1 for fraction, _detail in seen["reported"]))

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_cancellation_and_failure_remove_temporary_preview(self):
        source = self._source()
        destination_dir = self.session_dir
        with (
            mock.patch(
                "pandrator.logic.media.media_process.run_media_process",
                side_effect=RuntimeError("bad ffmpeg"),
            ),
            self.assertRaises(RuntimeError),
        ):
            self.handlers.generate_audio_preview(
                {"source_artifact_id": source.id},
                lambda *_args: None,
                threading.Event(),
            )
        self.assertFalse(
            any(path.name.startswith(".audio-preview-v1-") for path in destination_dir.iterdir())
        )

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg qualification requires ffmpeg")
    def test_failed_new_attempt_preserves_existing_preview_destination(self):
        source = self._source("retry.wav")
        destination = self.session_dir / f"audio-preview-v1-{source.id}.mp3"
        destination.write_bytes(b"previous-valid-preview")

        def write_temporary(command, *, cancel_event, **_kwargs):
            del cancel_event
            with open(command[-1], "wb") as output:
                output.write(b"replacement-preview")

        with (
            mock.patch(
                "pandrator.logic.media.media_process.run_media_process",
                side_effect=write_temporary,
            ),
            mock.patch.object(
                self.handlers.artifacts,
                "register_in_session",
                side_effect=RuntimeError("registration failed"),
            ),
            self.assertRaises(RuntimeError),
        ):
            self.handlers.generate_audio_preview(
                {"source_artifact_id": source.id},
                lambda *_args: None,
                threading.Event(),
            )

        self.assertEqual(b"previous-valid-preview", destination.read_bytes())
        self.assertFalse(
            any(path.name.startswith(".audio-preview-v1-") for path in self.session_dir.iterdir())
        )

    def test_postcommit_cleanup_failure_preserves_both_receipts_and_redacts_paths(self):
        source = self._source("cleanup.wav")
        destination = self.session_dir / f"audio-preview-v1-{source.id}.mp3"
        destination.write_bytes(b"previous-valid-preview")
        previous = self.artifacts.register(
            destination,
            kind="audio",
            role="source_audio_preview",
            session_id=self.session.id,
            parent_ids=[source.id],
            metadata={"preview_version": "previous"},
        )
        original_unlink = Path.unlink

        def write_temporary(command, *, cancel_event, **_kwargs):
            del cancel_event
            Path(command[-1]).write_bytes(b"replacement-preview")

        def fail_temporary_cleanup(path, *args, **kwargs):
            if path.name.startswith(".audio-preview-v1-"):
                raise OSError(f"Could not remove private temporary file {path}")
            return original_unlink(path, *args, **kwargs)

        with (
            mock.patch(
                "pandrator.logic.media.media_process.resolve_ffmpeg_executable",
                return_value="ffmpeg",
            ),
            mock.patch(
                "pandrator.logic.media.media_process.run_media_process", side_effect=write_temporary
            ),
            mock.patch.object(Path, "unlink", autospec=True, side_effect=fail_temporary_cleanup),
            self.assertRaises(RuntimeError) as raised,
        ):
            self.handlers.generate_audio_preview(
                {"source_artifact_id": source.id}, lambda *_args: None, threading.Event()
            )
        self.assertEqual("The source audio preview could not be prepared.", str(raised.exception))
        self.assertNotIn(str(self.session_dir), str(raised.exception))
        self.assertEqual(b"previous-valid-preview", destination.read_bytes())
        with self.database.session() as session:
            retained = session.get(Artifact, previous.id)
            self.assertEqual(previous.content_hash, retained.content_hash)
            self.assertEqual("previous", retained.metadata_json["preview_version"])
            published = session.scalar(
                select(Artifact).where(
                    Artifact.role == "source_audio_preview",
                    Artifact.id != previous.id,
                )
            )
            self.assertIsNotNone(published)
            output = self.paths.managed_path(published.relative_path)
            self.assertNotEqual(destination, output)
            self.assertEqual(b"replacement-preview", output.read_bytes())
            self.assertEqual(
                hashlib.sha256(output.read_bytes()).hexdigest(), published.content_hash
            )
            self.assertEqual("v1", published.metadata_json["preview_version"])
            self.assertEqual(source.id, published.metadata_json["source_artifact_id"])
            self.assertEqual(
                {source.id},
                set(
                    session.scalars(
                        select(ArtifactEdge.parent_artifact_id).where(
                            ArtifactEdge.child_artifact_id == published.id
                        )
                    ).all()
                ),
            )
        self.assertFalse(any(self.session_dir.glob(".audio-preview-v1-*.previous")))
        self.assertFalse(any(self.session_dir.glob(".audio-preview-v1-*.mp3")))

    def test_cancel_during_registration_restores_existing_preview(self):
        source = self._source("cancel.wav")
        destination = self.session_dir / f"audio-preview-v1-{source.id}.mp3"
        destination.write_bytes(b"previous-valid-preview")
        cancel_event = threading.Event()

        def write_temporary(command, *, cancel_event, **_kwargs):
            del cancel_event
            with open(command[-1], "wb") as output:
                output.write(b"replacement-preview")

        def cancel_before_registration(value, _detail=None):
            if value >= 0.9:
                cancel_event.set()

        with (
            mock.patch(
                "pandrator.logic.media.media_process.run_media_process",
                side_effect=write_temporary,
            ),
            mock.patch.object(self.handlers.artifacts, "register_in_session") as register,
        ):
            result = self.handlers.generate_audio_preview(
                {"source_artifact_id": source.id},
                cancel_before_registration,
                cancel_event,
            )

        self.assertEqual({}, result)
        register.assert_not_called()
        self.assertEqual(b"previous-valid-preview", destination.read_bytes())
        self.assertFalse(
            any(path.name.startswith(".audio-preview-v1-") for path in self.session_dir.iterdir())
        )

    def test_a_full_disk_is_named(self):
        source = self._source("long-recording.wav")
        with (
            mock.patch(
                "pandrator.logic.media.media_process.run_media_process",
                side_effect=OSError(errno.ENOSPC, "No space left on device"),
            ),
            self.assertRaises(RuntimeError) as raised,
        ):
            self.handlers.generate_audio_preview(
                {"source_artifact_id": source.id}, lambda *_args: None, threading.Event()
            )
        failure = explain_job_failure(raised.exception)
        self.assertIsNotNone(failure)
        self.assertEqual("disk_full", failure.code)

    def test_transcode_error_does_not_expose_managed_paths(self):
        source = self._source("private-source.wav")
        with (
            mock.patch(
                "pandrator.logic.media.media_process.run_media_process",
                side_effect=RuntimeError(
                    f"ffmpeg failed for {self.session_dir}/private-source.wav"
                ),
            ),
            self.assertRaisesRegex(
                RuntimeError,
                "The source audio preview could not be prepared.",
            ) as raised,
        ):
            self.handlers.generate_audio_preview(
                {"source_artifact_id": source.id},
                lambda *_args: None,
                threading.Event(),
            )
        self.assertNotIn(str(self.session_dir), str(raised.exception))

    def test_input_resolution_error_does_not_expose_managed_paths(self):
        source = self._source("input-resolution.wav")
        with (
            mock.patch.object(
                type(self.paths),
                "managed_path",
                side_effect=FileNotFoundError(f"Missing {self.session_dir}/private-source.wav"),
            ),
            self.assertRaisesRegex(
                RuntimeError,
                "The source audio preview could not be prepared.",
            ) as raised,
        ):
            self.handlers.generate_audio_preview(
                {"source_artifact_id": source.id},
                lambda *_args: None,
                threading.Event(),
            )
        self.assertNotIn(str(self.session_dir), str(raised.exception))

    def test_endpoint_deduplicates_jobs_and_uses_parent_based_ready_lookup(self):
        source = self._source("endpoint.wav")
        first = self._prepare(f"/api/v1/artifacts/{source.id}/audio-preview")
        self.assertEqual(202, first.status_code, first.get_json())
        first_payload = first.get_json()
        self.assertEqual("queued", first_payload["status"])
        second = self.client.get(f"/api/v1/artifacts/{source.id}/audio-preview")
        self.assertEqual(first_payload, second.get_json())
        with self.database.session() as session:
            job = session.get(Job, first_payload["job_id"])
            self.assertEqual("audio.preview", job.kind)
            self.assertIsNone(job.session_id)
            self.assertEqual({"source_artifact_id": source.id}, job.payload_json)
            self.assertEqual([f"artifact:audio-preview:{source.id}"], job.resource_keys_json)
            job.status = "running"

        wrong_parent_path = self.session_dir / "wrong-parent.mp3"
        wrong_parent_path.write_bytes(b"wrong")
        wrong_parent = self.artifacts.register(
            wrong_parent_path,
            kind="audio",
            role="source_audio_preview",
            session_id=self.session.id,
        )
        self.assertNotEqual(source.id, wrong_parent.id)
        pending = self.client.get(f"/api/v1/artifacts/{source.id}/audio-preview")
        self.assertEqual(first_payload["job_id"], pending.get_json()["job_id"])
        self.assertEqual("running", pending.get_json()["status"])

        preview_path = self.session_dir / f"ready-{source.id}.mp3"
        preview_path.write_bytes(b"ready")
        preview = self.artifacts.register(
            preview_path,
            kind="audio",
            role="source_audio_preview",
            session_id=self.session.id,
            parent_ids=[source.id],
            metadata={"timeline": 2},
        )
        ready = self.client.get(f"/api/v1/artifacts/{source.id}/audio-preview")
        self.assertEqual(200, ready.status_code, ready.get_json())
        self.assertEqual("ready", ready.get_json()["status"])
        self.assertEqual(preview.id, ready.get_json()["artifact_id"])
        self.assertEqual(
            f"/api/v1/artifacts/{preview.id}/content",
            ready.get_json()["content_url"],
        )

    def test_bounded_waveform_cache_miss_is_generated_inline(self):
        source = self._source("waveform-inline.wav")
        calls = []

        def generate(payload, _progress, _cancel_event):
            calls.append(payload)
            path = self.session_dir / "waveform-inline.json"
            path.write_text(
                '{"duration_ms":1000,"start_ms":0,"end_ms":1000,"channels":1,"points":[0.5]}',
                encoding="utf-8",
            )
            artifact = self.artifacts.register(
                path,
                kind="json",
                role="waveform_peaks_window",
                session_id=self.session.id,
                parent_ids=[source.id],
                settings={"max_points": 1600, "start_ms": 0, "end_ms": 1000, "timeline": 2},
                metadata={"max_points": 1600, "start_ms": 0, "end_ms": 1000, "timeline": 2},
            )
            return {"artifact_id": artifact.id}

        with mock.patch.object(self.handlers, "generate_waveform", side_effect=generate):
            response = self._prepare(
                f"/api/v1/artifacts/{source.id}/waveform?start_ms=0&end_ms=1000"
            )

        self.assertEqual(200, response.status_code)
        self.assertEqual([0.5], response.get_json()["points"])
        self.assertEqual(
            [{"source_artifact_id": source.id, "max_points": 1600, "start_ms": 0, "end_ms": 1000}],
            calls,
        )
        with self.database.session() as session:
            self.assertEqual([], session.scalars(select(Job)).all())

    def test_old_audio_preview_without_timeline_version_is_regenerated(self):
        source = self._source("audio-preview-old.wav")
        old_path = self.session_dir / "audio-preview-old.mp3"
        old_path.write_bytes(b"old")
        self.artifacts.register(
            old_path,
            kind="audio",
            role="source_audio_preview",
            session_id=self.session.id,
            parent_ids=[source.id],
            metadata={"preview_version": "v1"},
        )
        response = self._prepare(f"/api/v1/artifacts/{source.id}/audio-preview")
        self.assertEqual(202, response.status_code, response.get_json())
        self.assertEqual("queued", response.get_json()["status"])

    def test_old_waveform_cache_without_timeline_version_is_regenerated(self):
        source = self._source("waveform-old.wav")
        old_path = self.session_dir / "waveform-old.json"
        old_path.write_text(
            '{"duration_ms":1000,"start_ms":0,"end_ms":1000,"channels":1,"points":[0.1]}',
            encoding="utf-8",
        )
        self.artifacts.register(
            old_path,
            kind="json",
            role="waveform_peaks_window",
            session_id=self.session.id,
            parent_ids=[source.id],
            settings={"max_points": 1600, "start_ms": 0, "end_ms": 1000},
            metadata={"max_points": 1600, "start_ms": 0, "end_ms": 1000},
        )
        calls = []

        def generate(payload, _progress, _cancel_event):
            calls.append(payload)
            path = self.session_dir / "waveform-new.json"
            path.write_text(
                '{"duration_ms":1000,"start_ms":0,"end_ms":1000,"channels":1,"points":[0.5]}',
                encoding="utf-8",
            )
            artifact = self.artifacts.register(
                path,
                kind="json",
                role="waveform_peaks_window",
                session_id=self.session.id,
                parent_ids=[source.id],
                settings={"max_points": 1600, "start_ms": 0, "end_ms": 1000, "timeline": 2},
                metadata={"max_points": 1600, "start_ms": 0, "end_ms": 1000, "timeline": 2},
            )
            return {"artifact_id": artifact.id}

        with mock.patch.object(self.handlers, "generate_waveform", side_effect=generate):
            response = self._prepare(
                f"/api/v1/artifacts/{source.id}/waveform?start_ms=0&end_ms=1000"
            )
        self.assertEqual(200, response.status_code)
        self.assertEqual([0.5], response.get_json()["points"])
        self.assertEqual(1, len(calls))

    def test_unbounded_waveform_cache_miss_remains_queued(self):
        source = self._source("waveform-queued.wav")
        with mock.patch.object(self.handlers, "generate_waveform") as generate:
            response = self._prepare(f"/api/v1/artifacts/{source.id}/waveform")

        self.assertEqual(202, response.status_code)
        generate.assert_not_called()
        with self.database.session() as session:
            job = session.get(Job, response.get_json()["job_id"])
            self.assertEqual("audio.waveform", job.kind)
            self.assertEqual(source.id, job.payload_json["source_artifact_id"])

    def test_bounded_waveform_generation_failure_falls_back_to_queue(self):
        source = self._source("waveform-fallback.wav")
        with mock.patch.object(
            self.handlers,
            "generate_waveform",
            side_effect=RuntimeError("media backend unavailable"),
        ):
            response = self._prepare(
                f"/api/v1/artifacts/{source.id}/waveform?start_ms=0&end_ms=1000"
            )

        self.assertEqual(202, response.status_code)
        with self.database.session() as session:
            job = session.get(Job, response.get_json()["job_id"])
            self.assertEqual("audio.waveform", job.kind)

    def test_bounded_waveform_timeout_falls_back_to_queue(self):
        from pandrator.logic.media.media_process import MediaProcessTimeout

        source = self._source("waveform-timeout.wav")
        with mock.patch.object(
            self.handlers,
            "generate_waveform",
            side_effect=MediaProcessTimeout("Media processing exceeded its 601-second timeout."),
        ):
            response = self._prepare(
                f"/api/v1/artifacts/{source.id}/waveform?start_ms=0&end_ms=1000"
            )

        self.assertEqual(202, response.status_code)
        with self.database.session() as session:
            job = session.get(Job, response.get_json()["job_id"])
            self.assertEqual("audio.waveform", job.kind)

    def test_workflow_snapshot_projects_resumed_generation_job_and_segment_progress(
        self,
    ):
        with self.database.session() as session:
            plan = GenerationPlan(session_id=self.session.id)
            session.add(plan)
            session.flush()
            revision = GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                content_hash="plan-hash",
                settings_json={},
            )
            session.add(revision)
            session.flush()
            plan.active_revision_id = revision.id
            session.add_all(
                [
                    GenerationSegment(
                        plan_revision_id=revision.id,
                        ordinal=0,
                        text="Done",
                        status="completed",
                    ),
                    GenerationSegment(
                        plan_revision_id=revision.id,
                        ordinal=1,
                        text="Still waiting",
                        status="ready",
                    ),
                    GenerationSegment(
                        plan_revision_id=revision.id,
                        ordinal=2,
                        text="Removed",
                        status="completed",
                        removed=True,
                    ),
                ]
            )
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision.id,
                sequence_number=1,
                operation="generate",
                status="running",
            )
            session.add(run)
            session.flush()
            wrapper = Job(
                kind="workflow.continue",
                session_id=self.session.id,
                status="succeeded",
                progress=1.0,
                payload_json={"session_id": self.session.id},
            )
            direct = Job(
                kind="generation.run",
                session_id=self.session.id,
                status="running",
                progress=0.8,
                progress_detail="Generating resumed run",
                payload_json={"generation_run_id": run.id},
            )
            for current_job in (wrapper, direct):
                ownership = job_creation_ownership(session, session_id=current_job.session_id)
                current_job.workspace_id = ownership.workspace_id
                current_job.project_id = ownership.project_id
            session.add_all([wrapper, direct])
            session.flush()
            run.job_id = direct.id

            replacement_revision = GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=2,
                content_hash="replacement-plan-hash",
                settings_json={},
            )
            session.add(replacement_revision)
            session.flush()
            session.add(
                GenerationSegment(
                    plan_revision_id=replacement_revision.id,
                    ordinal=0,
                    text="New plan segment",
                    status="ready",
                )
            )
            plan.active_revision_id = replacement_revision.id

        snapshot = self.app.extensions["pandrator"]["workflows"].snapshot(self.session.id)
        stage = next(item for item in snapshot["stages"] if item["key"] == "generate_audio")
        self.assertEqual(direct.id, stage["job_id"])
        self.assertEqual(0.8, stage["progress"])
        self.assertEqual("job", stage["progress_basis"])
        self.assertEqual("Generating resumed run", stage["detail"])

    def test_workflow_snapshot_returns_idle_segment_progress_after_pause(self):
        with self.database.session() as session:
            plan = GenerationPlan(session_id=self.session.id)
            session.add(plan)
            session.flush()
            revision = GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                content_hash="paused-plan-hash",
                settings_json={},
            )
            session.add(revision)
            session.flush()
            plan.active_revision_id = revision.id
            session.add_all(
                [
                    GenerationSegment(
                        plan_revision_id=revision.id,
                        ordinal=0,
                        text="Done",
                        status="completed",
                    ),
                    GenerationSegment(
                        plan_revision_id=revision.id,
                        ordinal=1,
                        text="Pending",
                        status="ready",
                    ),
                ]
            )
            run = GenerationRun(
                session_id=self.session.id,
                plan_revision_id=revision.id,
                sequence_number=1,
                operation="generate",
                status="queued",
            )
            session.add(run)
            session.flush()
            job = Job(
                kind="generation.run",
                session_id=self.session.id,
                status="queued",
                progress=0.0,
                payload_json={"generation_run_id": run.id},
            )
            ownership = job_creation_ownership(session, session_id=job.session_id)
            job.workspace_id = ownership.workspace_id
            job.project_id = ownership.project_id
            session.add(job)
            session.flush()
            run.job_id = job.id

        queued = self.app.extensions["pandrator"]["workflows"].snapshot(self.session.id)
        queued_stage = next(item for item in queued["stages"] if item["key"] == "generate_audio")
        self.assertEqual(0.0, queued_stage["progress"])
        self.assertEqual("job", queued_stage["progress_basis"])
        self.assertEqual("Waiting for an available worker", queued_stage["detail"])

        with self.database.session() as session:
            run = session.get(GenerationRun, run.id)
            job = session.get(Job, job.id)
            run.status = "pausing"
            job.status = "running"
            job.progress = 0.64
            job.progress_detail = "Pausing after current block"

        active = self.app.extensions["pandrator"]["workflows"].snapshot(self.session.id)
        active_stage = next(item for item in active["stages"] if item["key"] == "generate_audio")
        self.assertEqual(0.64, active_stage["progress"])
        self.assertEqual("job", active_stage["progress_basis"])
        self.assertEqual("Pausing after current block", active_stage["detail"])
        self.assertIs(active_stage["canceling"], False)

        with self.database.session() as session:
            session.get(Job, job.id).status = "cancel_requested"
        canceling = self.app.extensions["pandrator"]["workflows"].snapshot(self.session.id)
        canceling_stage = next(
            item for item in canceling["stages"] if item["key"] == "generate_audio"
        )
        self.assertEqual("running", canceling_stage["status"])
        self.assertIs(canceling_stage["canceling"], True)

        with self.database.session() as session:
            run = session.get(GenerationRun, run.id)
            job = session.get(Job, job.id)
            run.status = "paused"
            job.status = "succeeded"

        paused = self.app.extensions["pandrator"]["workflows"].snapshot(self.session.id)
        paused_stage = next(item for item in paused["stages"] if item["key"] == "generate_audio")
        self.assertEqual(0.5, paused_stage["progress"])
        self.assertEqual("segments", paused_stage["progress_basis"])
        self.assertEqual("Generated 1 of 2 segments", paused_stage["detail"])

    def test_generation_progress_counts_ignore_removed_segments(self):
        with self.database.session() as session:
            plan = GenerationPlan(session_id=self.session.id)
            session.add(plan)
            session.flush()
            revision = GenerationPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                content_hash="mixed-plan-hash",
                settings_json={},
            )
            session.add(revision)
            session.flush()
            plan.active_revision_id = revision.id
            session.add_all(
                [
                    GenerationSegment(
                        plan_revision_id=revision.id,
                        ordinal=0,
                        text="Completed active",
                        status="completed",
                    ),
                    GenerationSegment(
                        plan_revision_id=revision.id,
                        ordinal=1,
                        text="Ready active",
                        status="ready",
                    ),
                    GenerationSegment(
                        plan_revision_id=revision.id,
                        ordinal=2,
                        text="Completed removed",
                        status="completed",
                        removed=True,
                    ),
                    GenerationSegment(
                        plan_revision_id=revision.id,
                        ordinal=3,
                        text="Ready removed",
                        status="ready",
                        removed=True,
                    ),
                ]
            )

        snapshot = self.app.extensions["pandrator"]["workflows"].snapshot(self.session.id)
        stage = next(item for item in snapshot["stages"] if item["key"] == "generate_audio")
        self.assertEqual(0.5, stage["progress"])
        self.assertEqual("segments", stage["progress_basis"])
        self.assertEqual("Generated 1 of 2 segments", stage["detail"])

        with self.database.session() as session:
            rows = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.plan_revision_id == revision.id)
                    .order_by(GenerationSegment.ordinal)
                )
            )
            rows[1].status = "completed"
            rows[3].status = "completed"

        snapshot = self.app.extensions["pandrator"]["workflows"].snapshot(self.session.id)
        stage = next(item for item in snapshot["stages"] if item["key"] == "generate_audio")
        self.assertEqual(1.0, stage["progress"])
        self.assertEqual("Generated 2 of 2 segments", stage["detail"])


if __name__ == "__main__":
    unittest.main()
