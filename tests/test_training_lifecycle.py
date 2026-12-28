"""XTTS training is no longer offered; stored legacy jobs remain visible."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from sqlalchemy import select

from pandrator.web.api import create_app
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.jobs import JobQueue, Worker
from pandrator.web.models import Artifact, Job, TrainingRun
from tests.web_test_support import prepare_web_test_data_root


class TrainingRemovalTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="training-removed-")
        self.paths = prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=bootstrap,
            background_maintenance=False,
        )
        self.database = self.app.extensions["pandrator"]["database"]
        self.queue = JobQueue(self.database)
        self.client = self.app.test_client()
        bootstrap_response = self.client.post(
            "/api/v1/auth/bootstrap", json={"token": token}
        )
        self.assertEqual(200, bootstrap_response.status_code)
        self.csrf = bootstrap_response.get_json()["csrf_token"]
        upload = self.client.post(
            "/api/v1/uploads",
            data={"file": (io.BytesIO(b"training audio fixture"), "training.wav")},
            content_type="multipart/form-data",
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(201, upload.status_code)
        self.source_id = upload.get_json()["artifact_id"]

    def tearDown(self):
        self.database.dispose()
        self.temporary.cleanup()

    def seed_legacy_training(self, *, status="queued"):
        with self.database.immediate_session() as session:
            source = session.get(Artifact, self.source_id)
            assert source is not None
            training = TrainingRun(
                workspace_id=source.workspace_id,
                model_name="narrator",
                source_artifact_id=self.source_id,
                settings_json={"epochs": 3},
                status=status,
            )
            session.add(training)
            session.flush()
            job = self.queue.enqueue_in_session(
                session,
                "training.xtts",
                {"training_id": training.id, "source_artifact_id": self.source_id},
                max_attempts=1,
                workspace_id=source.workspace_id,
            )
            training.job_id = job.id
            session.flush()
            return training.id, job.id

    def test_routes_links_and_job_kind_do_not_lead_to_training(self):
        for suffix in ("", "/synthetic/retry", "/synthetic/cancel"):
            path = f"/api/v1/training{suffix}"
            for method in ("get", "post"):
                response = self.client.open(
                    path,
                    method=method,
                    json={},
                    headers={"X-CSRF-Token": self.csrf},
                )
                self.assertIn(response.status_code, {404, 405}, (method, path))
        with self.database.snapshot_session() as session:
            self.assertEqual(session.scalars(select(TrainingRun)).all(), [])
            self.assertEqual(session.scalars(select(Job)).all(), [])
        registry = self.app.extensions["pandrator"]["workflow_handlers"].handlers()
        self.assertNotIn("training.xtts", registry)
        root = Path(__file__).resolve().parents[1]
        layout = (root / "web/src/routes/+layout.svelte").read_text(encoding="utf-8")
        self.assertNotIn("/training", layout)
        advanced = (root / "web/src/lib/AdvancedTools.svelte").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("XTTS training", advanced)
        self.assertNotIn("trainingAccess", advanced)
        page = (root / "web/src/routes/training/+page.svelte").read_text(
            encoding="utf-8"
        )
        self.assertNotIn("AdvancedTools", page)
        route = (root / "web/src/routes/training/+page.ts").read_text(
            encoding="utf-8"
        )
        self.assertIn("error(404", route)
        readme = (root / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("fine-tuned model imports and training", readme)
        self.assertNotIn("XTTS training benefits", readme)

    def test_stored_training_job_is_shown_and_start_does_not_fail(self):
        training_id, job_id = self.seed_legacy_training()
        shown = self.client.get(f"/api/v1/jobs/{job_id}")
        self.assertEqual(200, shown.status_code, shown.get_json())
        self.assertEqual("training.xtts", shown.get_json()["kind"])
        listed = self.client.get("/api/v1/jobs")
        self.assertEqual(200, listed.status_code, listed.get_json())
        self.assertIn(
            job_id, [item["id"] for item in listed.get_json()["items"]]
        )
        self.database.dispose()
        reopened = create_app(
            data_root=self.temporary.name,
            testing=True,
            background_maintenance=False,
        )
        try:
            database = reopened.extensions["pandrator"]["database"]
            with database.snapshot_session() as session:
                job = session.get(Job, job_id)
                training = session.get(TrainingRun, training_id)
                assert job is not None and job.status == "queued"
                assert training is not None and training.status == "queued"
            queue = JobQueue(database)
            worker = Worker(
                queue,
                "legacy-training-worker",
                {"noop": lambda *_args: {}},
            )
            self.assertTrue(worker.run_once())
            failed = queue.get(job_id)
            self.assertEqual("failed", failed.status)
            self.assertEqual("unknown_job_kind", failed.error_code)
            with database.snapshot_session() as session:
                training = session.get(TrainingRun, training_id)
                assert training is not None
                self.assertEqual("failed", training.status)
        finally:
            reopened.extensions["pandrator"]["database"].dispose()
