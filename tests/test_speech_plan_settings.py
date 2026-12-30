"""Generate refuses outdated blocks with a clear choice of ways on."""

from __future__ import annotations

import re
import tempfile
import threading
import unittest
from unittest.mock import patch

from pydub import AudioSegment
from sqlalchemy import func, select

from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.api import create_app
from pandrator.web.db import models as m
from pandrator.web.jobs.jobs import Worker
from pandrator.web.workflow.workflow_resolution import resolve_workflow_stage_in_session

QWEN = "qwen3_tts_1_7b_base_q8_0"
BREEZE = "breeze_tts_2_q8_0"


class SpeechPlanSettingsTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.patch_split = patch(
            "pandrator.logic.sentence_segmenter.split_text",
            lambda text: re.split(r"(?<=[.!?])\s+", text),
        )
        self.patch_split.start()
        self.addCleanup(self.patch_split.stop)
        bootstrap = BootstrapTokenStore()
        app = create_app(data_root=self.temporary.name, testing=True, bootstrap_tokens=bootstrap)
        self.services = app.extensions["pandrator"]
        self.addCleanup(self.services["database"].dispose)
        self.client = app.test_client()
        token = bootstrap.issue()
        csrf = self.client.post("/api/v1/auth/bootstrap", json={"token": token}).get_json()
        self.headers = {"X-CSRF-Token": csrf["csrf_token"]}
        created = self.client.post(
            "/api/v1/sessions",
            json={"name": "Settings test", "workflow_kind": "audiobook"},
            headers=self.headers,
        )
        self.assertEqual(201, created.status_code, created.get_json())
        self.session_id = created.get_json()["id"]
        self.patch_settings(
            "text",
            {
                "enable_nemo_normalization": False,
                "normalize_all_caps": False,
                "audiobook_chunking": "model",
            },
        )
        self.patch_settings("tts", {"service": "audio_cpp", "model": QWEN})
        directory = self.services["paths"].sessions / "settings-test"
        directory.mkdir(parents=True, exist_ok=True)
        source_path = directory / "clean.txt"
        source_path.write_text(
            "A careful narrator describes the village and the river beyond the old stone bridge. "
            * 12,
            encoding="utf-8",
        )
        source = self.services["artifacts"].register(
            source_path, kind="text", role="clean_text", session_id=self.session_id
        )
        self.services["source_library"].ensure_for_artifact(
            source.id, display_name=source_path.name, kind="text"
        )
        with self.services["database"].session() as session:
            record = session.get(m.SessionRecord, self.session_id)
            from pandrator.web.artifacts.artifact_selection import choose_artifact

            choose_artifact(session, self.session_id, "clean_source", source.id)
            record.source_language = "en"
            session.flush()
        workflows = self.services["workflows"]
        handlers = self.services["workflow_handlers"]
        initial = workflows.resolve_stage(self.session_id, "prepare_text")
        result = handlers.prepare_text(
            initial.payload, lambda *_args, **_kwargs: None, threading.Event()
        )
        self.revision_id = result["generation_plan_revision_id"]
        with self.services["database"].session() as session:
            prepared = session.scalar(select(m.Artifact).where(m.Artifact.role == "prepared_text"))
            self.prepared_id = prepared.id
        self.counter = 0

    def patch_settings(self, section: str, value: dict) -> None:
        current = self.client.get(
            f"/api/v1/sessions/{self.session_id}/settings/{section}",
            headers=self.headers,
        ).get_json()
        response = self.client.patch(
            f"/api/v1/sessions/{self.session_id}/settings/{section}",
            json={"value": value},
            headers={**self.headers, "If-Match": f'"{current.get("revision", 0)}"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())

    def active_revision_id(self) -> str:
        return self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-segments",
            headers=self.headers,
        ).get_json()["active_plan_revision_id"]

    def blocks(self) -> list[dict]:
        return self.client.get(
            f"/api/v1/sessions/{self.session_id}/generation-segments",
            headers=self.headers,
        ).get_json()["items"]

    def edit_first_block(self) -> None:
        block = self.blocks()[0]
        response = self.client.patch(
            f"/api/v1/generation-segments/{block['id']}",
            json={"text": "A careful narrator describes the village."},
            headers={**self.headers, "If-Match": f'"{block["revision"]}"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())

    def switch_length(self) -> None:
        current = self.client.get(
            f"/api/v1/sessions/{self.session_id}/settings/tts",
            headers=self.headers,
        ).get_json()
        response = self.client.patch(
            f"/api/v1/sessions/{self.session_id}/settings/tts",
            json={"value": {"service": "audio_cpp", "model": BREEZE}},
            headers={**self.headers, "If-Match": f'"{current.get("revision", 0)}"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())

    def run_stage(self, **payload):
        self.counter += 1
        return self.client.post(
            f"/api/v1/sessions/{self.session_id}/stages/generate_audio/run",
            json=payload,
            headers={**self.headers, "Idempotency-Key": f"stage-key-{self.counter:04d}"},
        )

    def plan_workflow(self, **payload):
        self.counter += 1
        return self.client.post(
            f"/api/v1/sessions/{self.session_id}/workflow-plans",
            json=payload,
            headers={**self.headers, "Idempotency-Key": f"plan-key-{self.counter:04d}"},
        )

    def drain_jobs(self) -> list[str]:
        handlers = self.services["workflow_handlers"]
        worker = Worker(self.services["jobs"], "settings-test-worker", handlers.handlers())
        spoken: list[str] = []
        with patch.object(
            handlers.tts_providers,
            "synthesize",
            side_effect=lambda text, *_a, **_k: (
                spoken.append(text) or AudioSegment.silent(duration=25)
            ),
        ):
            while worker.run_once():
                pass
        return spoken

    def test_dialogue_preparation_detects_text_normalisation_change(self):
        response = self.client.post(
            f"/api/v1/sessions/{self.session_id}/audiobook-generation-preparation",
            json={"speech_plan_revision_id": self.active_revision_id()},
            headers=self.headers,
        )
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual("current", response.get_json()["status"])
        self.patch_settings("text", {"enable_nemo_normalization": True})
        response = self.client.post(
            f"/api/v1/sessions/{self.session_id}/audiobook-generation-preparation",
            json={"speech_plan_revision_id": self.active_revision_id()},
            headers=self.headers,
        )
        self.assertEqual(200, response.status_code, response.get_json())
        body = response.get_json()
        self.assertEqual("queued", body["status"])
        self.assertIn("enable_nemo_normalization", body["changed_settings"])

    def test_edited_plan_and_changed_length_refuse_start_until_a_choice(self):
        self.edit_first_block()
        edited_revision = self.active_revision_id()
        self.switch_length()
        response = self.run_stage()
        self.assertEqual(409, response.status_code, response.get_json())
        error = response.get_json()["error"]
        self.assertEqual("speech_plan_settings_changed", error["code"])
        self.assertIn("changed", error["message"].lower())
        self.assertTrue(error["details"]["changed_settings"])
        self.assertEqual(["prepare_text"], error["details"]["reuse_stages"])
        self.assertEqual(["prepare_text"], error["details"]["rerun_stages"])
        self.assertEqual(edited_revision, self.active_revision_id())
        with self.services["database"].session() as session:
            self.assertEqual(
                0,
                session.scalar(
                    select(func.count()).select_from(m.Job).where(m.Job.kind == "text.prepare")
                ),
            )

        # The same refusal comes from the workflow plan route (and MCP).
        plan_response = self.plan_workflow(target_stage="generate_audio")
        self.assertEqual(409, plan_response.status_code, plan_response.get_json())
        self.assertEqual("speech_plan_settings_changed", plan_response.get_json()["error"]["code"])

        # Keeping the blocks works and does not rebuild them.
        kept = self.run_stage(reuse_stages=["prepare_text"])
        self.assertEqual(202, kept.status_code, kept.get_json())
        self.drain_jobs()
        self.assertEqual(edited_revision, self.active_revision_id())
        self.assertEqual("A careful narrator describes the village.", self.blocks()[0]["text"])

    def test_a_choice_among_the_overrides_is_planned_like_one_given_alone(self):
        refused = self.plan_workflow(
            target_stage="generate_audio",
            continuation=False,
            overrides={"rerun_stages": ["prepare_text"]},
        )
        self.assertEqual(422, refused.status_code, refused.get_json())
        planned = self.plan_workflow(
            target_stage="generate_audio", overrides={"rerun_stages": ["prepare_text"]}
        )
        self.assertEqual(201, planned.status_code, planned.get_json())
        steps = {step["stage"]: step["decision"] for step in planned.get_json()["ordered_steps"]}
        self.assertEqual("rerun_explicit", steps["prepare_text"])

    def test_the_language_check_reads_in_the_callers_snapshot(self):
        seen = []
        with patch(
            "pandrator.web.workflow.workflow_resolution.validate_generation_language_payload_for_session",
            side_effect=lambda session, _payload: seen.append(session),
        ):
            with self.services["database"].snapshot_session() as session:
                resolve_workflow_stage_in_session(
                    self.services["database"],
                    session,
                    self.session_id,
                    "generate_audio",
                    {},
                    continuation=True,
                )
                self.assertEqual([session], seen)

    def test_an_edit_made_right_after_narration_was_prepared_stops_the_run(self):
        self.edit_first_block()
        self.switch_length()
        handlers = self.services["workflow_handlers"]
        prepare = handlers.prepare_text

        def prepare_then_somebody_edits(*args, **kwargs):
            result = prepare(*args, **kwargs)
            left, right = self.blocks()[:2]
            self.services["generation"].revise_topology(
                self.session_id,
                self.active_revision_id(),
                {
                    "action": "merge",
                    "left_segment_id": left["id"],
                    "right_segment_id": right["id"],
                },
            )
            return result

        with patch.object(handlers, "prepare_text", side_effect=prepare_then_somebody_edits):
            accepted = self.run_stage(rerun_stages=["prepare_text"])
            self.assertEqual(202, accepted.status_code, accepted.get_json())
            spoken = self.drain_jobs()
        self.assertEqual([], spoken)
        with self.services["database"].session() as session:
            failed = session.scalar(
                select(m.Job).where(m.Job.kind == "workflow.continue", m.Job.status == "failed")
            )
            self.assertIn("speech plan", str(failed.error_message).lower())

    def test_rerun_stages_rebuilds_blocks_and_carries_the_new_revision(self):
        self.edit_first_block()
        old_revision = self.active_revision_id()
        self.switch_length()
        accepted = self.run_stage(rerun_stages=["prepare_text"])
        self.assertEqual(202, accepted.status_code, accepted.get_json())
        self.drain_jobs()
        new_revision = self.active_revision_id()
        self.assertNotEqual(old_revision, new_revision)
        with self.services["database"].session() as session:
            run = session.scalar(
                select(m.GenerationRun).order_by(m.GenerationRun.sequence_number.desc())
            )
            self.assertEqual(new_revision, run.plan_revision_id)
            self.assertEqual("completed", run.status)
            failed = session.scalar(
                select(func.count()).select_from(m.Job).where(m.Job.status == "failed")
            )
            self.assertEqual(0, failed)
        self.assertNotEqual("A careful narrator describes the village.", self.blocks()[0]["text"])


if __name__ == "__main__":
    unittest.main()
