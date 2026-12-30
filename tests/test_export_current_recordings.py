"""An export of the recordings somebody chose, whichever runs made them."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydub import AudioSegment
from sqlalchemy import select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.artifacts.artifacts import ArtifactService
from pandrator.web.db import models as m
from pandrator.web.jobs.jobs import Worker


class ExportCurrentRecordingsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        bootstrap = BootstrapTokenStore()
        app = create_app(data_root=self.temporary.name, testing=True, bootstrap_tokens=bootstrap)
        self.services = app.extensions["pandrator"]
        self.database = self.services["database"]
        self.addCleanup(self.database.dispose)
        self.client = app.test_client()
        csrf = self.client.post(
            "/api/v1/auth/bootstrap", json={"token": bootstrap.issue()}
        ).get_json()
        self.headers = {"X-CSRF-Token": csrf["csrf_token"]}
        self.counter = 0
        created = self._post("sessions", {"name": "Chosen", "workflow_kind": "audiobook"}, 201)
        self.session_id = created["id"]
        for section, value in {
            "tts": {"service": "XTTS", "voice": "fixture"},
            "text": {"llm_tts_optimization": False},
            "audio": {
                "tts_service": "XTTS",
                "sentence_silence_ms": 0,
                "paragraph_silence_ms": 0,
                "trim_silence": False,
            },
            "output": {"format": "wav"},
        }.items():
            path = f"/api/v1/sessions/{self.session_id}/settings/{section}"
            revision = self.client.get(path).get_json().get("revision", 0)
            saved = self.client.patch(
                path,
                json={"value": value},
                headers={**self.headers, "If-Match": f'"{revision}"'},
            )
            self.assertEqual(200, saved.status_code, saved.get_json())
        self._post(
            f"sessions/{self.session_id}/generation-plan",
            {
                "segments": [
                    {"text": "First passage.", "language": "en"},
                    {"text": "Second passage.", "language": "en"},
                ]
            },
            201,
        )

    def _post(self, path: str, payload: dict, expected: int, **headers: str) -> dict:
        self.counter += 1
        response = self.client.post(
            f"/api/v1/{path}",
            json=payload,
            headers={
                **self.headers,
                **headers,
                "Idempotency-Key": f"chosen-key-{self.counter:04d}",
            },
        )
        self.assertEqual(expected, response.status_code, response.get_json())
        return response.get_json()

    def _work(self, duration_ms: int = 0, during=None) -> None:
        handlers = self.services["workflow_handlers"]
        worker = Worker(self.services["jobs"], "chosen-worker", handlers.handlers())
        with patch.object(
            handlers.tts_providers,
            "synthesize",
            side_effect=lambda *_a, **_k: AudioSegment.silent(duration=duration_ms),
        ):
            while worker.run_once():
                if during is not None:
                    during()

    def _speak(self, duration_ms: int) -> None:
        self._post(f"sessions/{self.session_id}/generation-runs", {"operation": "generate"}, 202)
        self._work(duration_ms)

    def _choose_older_first_passage(self, *, newest: bool = False) -> None:
        with self.database.session() as session:
            segment = session.scalar(
                select(m.GenerationSegment).where(m.GenerationSegment.ordinal == 0)
            )
            takes = session.scalars(
                select(m.AudioTake)
                .where(m.AudioTake.generation_segment_id == segment.id)
                .order_by(m.AudioTake.created_at)
            ).all()
            chosen = takes[-1 if newest else 0]
            path = f"generation-segments/{segment.id}/takes/{chosen.id}/select"
            revision = segment.revision
        self._post(path, {}, 200, **{"If-Match": f'"{revision}"'})

    def _export(self, settings: dict, expected: int = 202) -> dict:
        return self._post(f"sessions/{self.session_id}/stages/export/run", settings, expected)

    def _exports(self) -> list[int]:
        with self.database.session() as session:
            failed = [
                (job.kind, job.error_message)
                for job in session.scalars(select(m.Job).where(m.Job.status == "failed"))
            ]
            self.assertEqual([], failed)
            paths = [
                self.services["paths"].managed_path(item.relative_path)
                for item in session.scalars(
                    select(m.Artifact)
                    .where(m.Artifact.kind == "export")
                    .order_by(m.Artifact.created_at)
                )
            ]
        return [round(len(AudioSegment.from_wav(path)), -1) for path in paths]

    def _state(self) -> dict:
        return self.client.get(f"/api/v1/sessions/{self.session_id}/export-audio").get_json()[
            "current_recordings"
        ]

    def test_the_file_holds_the_recordings_that_were_chosen(self):
        self.assertEqual({"passages": 2, "without_recording": 2}, self._state())
        self._speak(300)
        self._speak(700)
        self.assertEqual({"passages": 2, "without_recording": 0}, self._state())
        self._choose_older_first_passage()

        self._export({"current_recordings": True})
        self._work()
        self.assertEqual([1000], self._exports())

        # The same choice again uses the audio that is there.
        self._export({"current_recordings": True})
        self._work()
        self.assertEqual([1000, 1000], self._exports())
        with self.database.session() as session:
            assemblies = session.scalars(select(m.OutputAssembly)).all()
            self.assertEqual(
                [(None, "completed")],
                [(item.generation_run_id, item.status) for item in assemblies],
            )

        # A run is still exported as it was recorded.
        with self.database.session() as session:
            newest = session.scalars(
                select(m.GenerationRun.id).order_by(m.GenerationRun.sequence_number.desc())
            ).first()
        self._export({"generation_run_id": newest})
        self._work()
        self.assertEqual([1000, 1000, 1400], self._exports())

    def test_a_choice_made_while_the_file_is_put_together_is_not_lost(self):
        self._speak(300)
        self._speak(700)
        self._post(f"sessions/{self.session_id}/output-assemblies", {}, 202)
        from pandrator.web.exports import workflow_output_assembly

        read = workflow_output_assembly._validate_loaded_takes

        def choose_meanwhile(**kwargs):
            loaded = read(**kwargs)
            self._choose_older_first_passage()
            return loaded

        with patch.object(workflow_output_assembly, "_validate_loaded_takes", choose_meanwhile):
            self._work()
        with self.database.session() as session:
            assembly = session.scalar(select(m.OutputAssembly))
            artifact = session.get(m.Artifact, assembly.artifact_id)
            self.assertEqual(("stale", "stale"), (assembly.status, artifact.state))

        self._export({"current_recordings": True})
        self._work()
        self.assertEqual([1000], self._exports())

    def test_an_assistant_plans_and_exports_the_same_choice(self):
        self._speak(300)
        self._speak(700)
        self._choose_older_first_passage()
        for decision in ("run", "reuse_if_unchanged"):
            plan = self._post(
                f"sessions/{self.session_id}/workflow-plans",
                {
                    "target_stage": "export",
                    "continuation": False,
                    "overrides": {"output": {"current_recordings": True, "export_mode": "media"}},
                },
                201,
            )
            step = next(item for item in plan["ordered_steps"] if item["stage"] == "assemble_audio")
            self.assertEqual(decision, step["decision"])
            self._post(
                f"workflow-plans/{plan['plan_id']}/execute",
                {
                    "plan_digest": plan["plan_digest"],
                    "accepted_confirmations": plan["required_confirmations"],
                },
                202,
            )
            self._work()
        self.assertEqual([1000, 1000], self._exports())

    def test_a_missing_recording_is_named_before_anything_is_queued(self):
        refused = self._export({"current_recordings": True}, 409)
        self.assertIn("2 passages have no recording yet", str(refused))

    def _media_edit(self) -> None:
        """A media edit with a rendered cut of a 2 s recording and two passages."""

        services = self.services
        self.session_id = self._post(
            "sessions", {"name": "Cut", "workflow_kind": "media_edit"}, 201
        )["id"]
        for section, value in {
            "tts": {"service": "XTTS", "voice": "fixture"},
            "text": {"llm_tts_optimization": False},
            "audio": {
                "tts_service": "XTTS",
                "sentence_silence_ms": 0,
                "paragraph_silence_ms": 0,
                "trim_silence": False,
            },
        }.items():
            path = f"/api/v1/sessions/{self.session_id}/settings/{section}"
            revision = self.client.get(path).get_json().get("revision", 0)
            saved = self.client.patch(
                path,
                json={"value": value},
                headers={**self.headers, "If-Match": f'"{revision}"'},
            )
            self.assertEqual(200, saved.status_code, saved.get_json())

        def register(name: str, role: str, kind: str, parents=None, metadata=None):
            path = Path(self.temporary.name) / name
            if kind == "wav":
                AudioSegment.silent(duration=2000).export(path, format="wav")
            else:
                path.write_text("1\n00:00:00,000 --> 00:00:01,000\nCut.\n", encoding="utf-8")
            return ArtifactService(self.database, services["paths"]).register(
                path,
                kind=kind,
                role=role,
                session_id=self.session_id,
                parent_ids=parents,
                metadata=metadata or {"original_filename": name},
            )

        upload = register("recording.wav", "upload", "wav")
        asset = services["source_library"].ensure_for_artifact(
            upload.id, display_name="recording.wav", kind="wav"
        )
        services["source_library"].attach(self.session_id, asset.id)
        captions = register("captions.srt", "captions", "srt", [upload.id])
        with self.database.session() as session:
            plan = m.MediaEditPlan(session_id=self.session_id)
            session.add(plan)
            session.flush()
            revision = m.MediaEditPlanRevision(
                plan_id=plan.id,
                revision_number=1,
                source_media_artifact_id=upload.id,
                editorial_transcript_artifact_id=captions.id,
                duration_ms=2000,
                content_hash="cut-hash",
            )
            session.add(revision)
            session.flush()
            plan.active_revision_id = revision.id
            made = {
                "revision_id": revision.id,
                "media_edit_revision_id": revision.id,
                "content_hash": "cut-hash",
                "media_edit_plan_id": plan.id,
                "revision_number": 1,
            }
        register("cut.wav", "media_edit_media", "wav", [upload.id], made)
        register(
            "cut.srt",
            "media_edit_subtitles",
            "srt",
            [captions.id],
            {key: value for key, value in made.items() if key != "revision_id"},
        )
        self._post(
            f"sessions/{self.session_id}/generation-plan",
            {
                "segments": [
                    {"text": "First passage.", "language": "en"},
                    {"text": "Second passage.", "language": "en"},
                ]
            },
            201,
        )

    def test_a_media_edit_is_exported_with_the_current_recordings(self):
        self._media_edit()
        self._speak(300)
        for mode in ("dubbing_only", "mixed"):
            with self.subTest(mode):
                self._export(
                    {
                        "current_recordings": True,
                        "export_mode": "audio",
                        "audio_mode": mode,
                        "format": "wav",
                    }
                )
                self._work()
        self.assertEqual(2, len(self._exports()))
        with self.database.session() as session:
            assembly = session.scalar(
                select(m.OutputAssembly).where(m.OutputAssembly.generation_run_id.is_(None))
            )
            exports = session.scalars(
                select(m.Artifact)
                .where(m.Artifact.kind == "export")
                .order_by(m.Artifact.created_at)
            ).all()
            self.assertEqual(
                ["export_dubbed_audio", "export_mixed_audio"], [item.role for item in exports]
            )
            # Both are made from the recordings chosen now.
            self.assertEqual(
                [assembly.artifact_id] * 2,
                [item.metadata_json["soundtrack"]["speech_id"] for item in exports],
            )

    def test_a_plan_describes_the_audio_of_the_current_recordings(self):
        self._speak(300)
        with self.database.session() as session:
            run_id = session.scalar(select(m.GenerationRun.id))
        # An assembly of the run is there, then another take is chosen.
        self._export({"generation_run_id": run_id})
        self._work()
        self._speak(700)
        self._choose_older_first_passage()
        body = {
            "target_stage": "export",
            "continuation": False,
            "overrides": {"output": {"current_recordings": True, "export_mode": "media"}},
        }
        path = f"sessions/{self.session_id}/workflow-plans"
        plan = self._post(path, body, 201)
        self.assertEqual("will_be_made", plan["export_audio"]["status"])
        self.assertIsNone(plan["export_audio"]["version"])
        self.assertIsNone(plan.get("speech_timing"))
        self.assertTrue(any("will be made" in item for item in plan["warnings"]))

        self._export({"current_recordings": True})
        self._work()
        plan = self._post(path, body, 201)
        step = next(item for item in plan["ordered_steps"] if item["stage"] == "assemble_audio")
        self.assertEqual("named", plan["export_audio"]["status"])
        self.assertEqual(step["artifact_id"], plan["export_audio"]["version"]["artifact_id"])
        self.assertIsNone(plan["export_audio"]["version"]["generation_run_id"])
        self._post(
            f"workflow-plans/{plan['plan_id']}/execute",
            {
                "plan_digest": plan["plan_digest"],
                "accepted_confirmations": plan["required_confirmations"],
            },
            202,
        )
        self._work()
        self.assertEqual(3, len(self._exports()))

        # The plan described this audio; after another choice it is asked for again.
        plan = self._post(path, body, 201)
        self._choose_older_first_passage(newest=True)
        refused = self._post(
            f"workflow-plans/{plan['plan_id']}/execute",
            {
                "plan_digest": plan["plan_digest"],
                "accepted_confirmations": plan["required_confirmations"],
            },
            409,
        )
        self.assertEqual("plan_stale", refused["error"]["code"])


if __name__ == "__main__":
    unittest.main()
