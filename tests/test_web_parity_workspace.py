import hashlib
import io
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import select

from pandrator.logic import tts_handler
from pandrator.web import plan_blocks
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.api import create_app
from pandrator.web.artifacts import ArtifactService
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.models import (
    Artifact,
    ArtifactEdge,
    AudioTake,
    GenerationRun,
    GenerationSegment,
    Job,
    MediaEditPlan,
    MediaEditPlanRevision,
    OutputAssembly,
    SessionRecord,
    SessionSource,
    SourceAsset,
    UploadSessionRecord,
    UsageEvent,
    WorkspaceSetting,
    utcnow,
)
from pandrator.web.projects.artifact_identity import resolve_artifact_ownership
from pandrator.web.settings_policy import (
    BUILTIN_DEFAULTS,
    RUNTIME_SETTING_ALIASES,
    adapt_runtime_settings,
)
from pandrator.web.tts_providers import KoboldQwenAdapter, TtsBatchItem
from pandrator.web.usage_identity import bind_usage_ownership
from pandrator.web.workspace_settings import WorkspaceSettingsService
from tests.web_test_support import prepare_web_test_data_root


class WebParityWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        prepare_web_test_data_root(self.temporary.name)
        bootstrap = BootstrapTokenStore()
        token = bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name, testing=True, bootstrap_tokens=bootstrap
        )
        self.client = self.app.test_client()
        self.csrf = self.client.post(
            "/api/v1/auth/bootstrap", json={"token": token}
        ).get_json()["csrf_token"]
        self.headers = {"X-CSRF-Token": self.csrf}

    def tearDown(self):
        self.app.extensions["pandrator"]["database"].dispose()
        self.temporary.cleanup()

    def create_session(self, kind="voiceover", name="Parity"):
        response = self.client.post(
            "/api/v1/sessions",
            json={"name": name, "workflow_kind": kind},
            headers=self.headers,
        )
        self.assertEqual(201, response.status_code, response.get_json())
        return response.get_json()

    def _stored_preview_settings(self, response):
        job_id = response.get_json()["id"]
        database = self.app.extensions["pandrator"]["database"]
        with database.snapshot_session() as session:
            job = session.get(Job, job_id)
            self.assertIsNotNone(job)
            return dict((job.payload_json or {}).get("settings") or {})

    def test_session_setting_precedence_and_secret_free_snapshot(self):
        record = self.create_session()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="defaults.tts",
                    value_json={
                        "service": "Kokoro",
                        "speed": 0.9,
                        "api_key": "not-a-snapshot",
                    },
                )
            )
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="services.tts",
                    value_json={
                        "provider_configs": [
                            {"id": "local", "api_base": "http://127.0.0.1:9000"}
                        ],
                        "kokoro_base_url": "http://127.0.0.1:8880",
                    },
                )
            )
        response = self.client.put(
            f"/api/v1/sessions/{record['id']}/settings/tts",
            json={"value": {"speed": 1.1, "voice": "Ada"}},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())
        resolved = self.client.post(
            f"/api/v1/sessions/{record['id']}/settings/resolve",
            json={
                "sections": ["tts"],
                "overrides": {"tts": {"speed": 1.2, "max_tokens": 2048}},
            },
            headers=self.headers,
        ).get_json()
        self.assertEqual("Kokoro", resolved["value"]["tts"]["service"])
        self.assertEqual(1.2, resolved["value"]["tts"]["speed"])
        self.assertEqual("Ada", resolved["value"]["tts"]["voice"])
        self.assertNotIn("api_key", resolved["value"]["tts"])
        self.assertNotIn("kokoro_base_url", resolved["value"]["tts"])
        self.assertNotIn("provider_configs", resolved["value"]["tts"])
        self.assertEqual(2048, resolved["value"]["tts"]["max_tokens"])
        internal, _internal_hash = WorkspaceSettingsService(database).resolve(
            record["id"],
            sections=["tts"],
            run_override={"tts": {"speed": 1.2, "max_tokens": 2048}},
        )
        self.assertEqual("http://127.0.0.1:8880", internal["tts"]["kokoro_base_url"])
        self.assertEqual("local", internal["tts"]["provider_configs"][0]["id"])
        self.assertEqual(64, len(resolved["settings_hash"]))

    def test_qwen_voice_cloning_selection_survives_the_run_snapshot_resolution(self):
        record = self.create_session()
        saved = self.client.put(
            f"/api/v1/sessions/{record['id']}/settings/tts",
            json={
                "value": {
                    "service": "kobold_qwen",
                    "model": "Voice Cloning",
                    "xtts_model": "Prebuilt Voices",
                    "voice": "cloned-voice",
                }
            },
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        resolved = self.client.post(
            f"/api/v1/sessions/{record['id']}/settings/resolve",
            json={"sections": ["tts"]},
            headers=self.headers,
        ).get_json()["value"]["tts"]

        self.assertEqual("Voice Cloning", resolved["model"])
        self.assertEqual("cloned-voice", resolved["voice"])

    def test_global_defaults_endpoint_exposes_builtins_and_revisioned_values(self):
        services = self.client.get("/api/v1/services/tts").get_json()
        self.assertEqual("audio_cpp", services["default_service"])
        self.assertEqual(10, services["builtin_defaults"]["max_attempts"])
        fish = next(
            service for service in services["services"] if service["id"] == "fishs2"
        )
        self.assertEqual(["fishaudio/s2-pro"], fish["models"])
        defaults = self.client.get("/api/v1/defaults/subtitles")
        self.assertEqual(200, defaults.status_code, defaults.get_json())
        self.assertEqual(2, defaults.get_json()["builtin"]["max_lines"])
        saved = self.client.put(
            "/api/v1/settings/defaults.subtitles",
            json={"value": {"max_chars_per_line": 52}},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        effective = self.client.get("/api/v1/defaults/subtitles").get_json()
        self.assertEqual(52, effective["effective"]["max_chars_per_line"])
        self.assertEqual(2, effective["effective"]["max_lines"])

    def test_fish_discovery_projects_one_canonical_model(self):
        endpoint = "http://127.0.0.1:8020"
        with patch(
            "pandrator.logic.tts_endpoint_discovery.discover_tts_endpoint",
            return_value={
                "success": True,
                "models": [
                    "fishs2",
                    "fish-s2",
                    "s2-pro",
                    "fishaudio/s2-pro",
                ],
                "voices": ["default"],
            },
        ) as discover:
            response = self.client.post(
                "/api/v1/services/tts/discover",
                json={
                    "base_url": endpoint,
                    "service_id": "fishs2",
                },
                headers=self.headers,
            )

        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual(
            ["fishaudio/s2-pro"],
            response.get_json()["models"],
        )
        discover.assert_called_once()
        self.assertEqual(endpoint, discover.call_args.args[0])

    def test_subtitle_workspace_inherits_document_export_defaults(self):
        subtitle = self.create_session(kind="subtitles")
        output = self.client.get(
            f"/api/v1/sessions/{subtitle['id']}/settings/output"
        ).get_json()
        self.assertEqual("subtitles", output["effective"]["export_mode"])
        self.assertEqual("source", output["effective"]["subtitle_selection"])
        self.assertEqual("none", output["effective"]["subtitle_mode"])

        saved = self.client.put(
            f"/api/v1/sessions/{subtitle['id']}/settings/output",
            json={"value": {"export_mode": "text"}},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        self.assertEqual("text", saved.get_json()["effective"]["export_mode"])
        coerced = self.client.put(
            f"/api/v1/sessions/{subtitle['id']}/settings/output",
            json={
                "value": {
                    "export_mode": "media",
                    "audio_mode": "mixed",
                    "subtitle_mode": "burned",
                }
            },
            headers={**self.headers, "If-Match": '"1"'},
        )
        self.assertEqual("subtitles", coerced.get_json()["effective"]["export_mode"])
        self.assertEqual("preserve", coerced.get_json()["effective"]["audio_mode"])
        self.assertEqual("none", coerced.get_json()["effective"]["subtitle_mode"])

        voiceover = self.create_session(kind="voiceover", name="Voiceover defaults")
        voiceover_output = self.client.get(
            f"/api/v1/sessions/{voiceover['id']}/settings/output"
        ).get_json()
        self.assertEqual("media", voiceover_output["effective"]["export_mode"])

    def test_voiceover_output_profile_tracks_source_capabilities_and_excludes_audiobook_groups(
        self,
    ):
        voiceover = self.create_session(kind="voiceover", name="Source-aware voiceover")
        empty_output = self.client.get(
            f"/api/v1/sessions/{voiceover['id']}/settings/output"
        ).get_json()
        self.assertEqual("none", empty_output["context"]["source_profile"])
        self.assertEqual("dubbing_only", empty_output["effective"]["audio_mode"])
        self.assertNotIn(
            "audiobook_metadata", empty_output["context"]["applicable_groups"]
        )
        self.assertNotIn("cover", empty_output["context"]["applicable_groups"])

        extension = self.app.extensions["pandrator"]
        source_path = Path(self.temporary.name) / "voiceover-source.mp4"
        source_path.write_bytes(b"source fixture")
        artifact = ArtifactService(extension["database"], extension["paths"]).register(
            source_path,
            kind="source",
            role="upload",
            session_id=voiceover["id"],
            metadata={"original_filename": source_path.name},
        )
        asset = extension["source_library"].ensure_for_artifact(
            artifact.id,
            display_name=source_path.name,
            kind="mp4",
        )
        extension["source_library"].attach(voiceover["id"], asset.id)

        cleaning = self.client.post(
            f"/api/v1/sessions/{voiceover['id']}/agent-runs",
            json={"source_artifact_id": artifact.id, "settings": {}},
            headers=self.headers,
        )
        self.assertEqual(422, cleaning.status_code, cleaning.get_json())
        self.assertEqual("unsupported_source", cleaning.get_json()["error"]["code"])

        video_output = self.client.get(
            f"/api/v1/sessions/{voiceover['id']}/settings/output"
        ).get_json()
        self.assertEqual("video", video_output["context"]["source_profile"])
        self.assertTrue(video_output["context"]["has_source_video"])
        self.assertEqual("mixed", video_output["effective"]["audio_mode"])
        self.assertEqual("strong", video_output["effective"]["mix_ducking"])
        self.assertEqual("wav", video_output["effective"]["format"])
        self.assertIn("mix", video_output["context"]["applicable_groups"])
        self.assertNotIn(
            "audiobook_metadata", video_output["context"]["applicable_groups"]
        )

        transcript_path = Path(self.temporary.name) / "voiceover-transcript.srt"
        transcript_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello\n",
            encoding="utf-8",
        )
        ArtifactService(extension["database"], extension["paths"]).register(
            transcript_path,
            kind="srt",
            role="transcription",
            session_id=voiceover["id"],
        )
        subtitle_first = self.client.get(
            f"/api/v1/sessions/{voiceover['id']}/settings/output"
        ).get_json()
        self.assertFalse(subtitle_first["context"]["has_generated_voiceover"])
        self.assertEqual("preserve", subtitle_first["effective"]["audio_mode"])
        self.assertEqual("soft", subtitle_first["effective"]["subtitle_mode"])
        self.assertEqual("source", subtitle_first["effective"]["subtitle_selection"])

        corrected_path = Path(self.temporary.name) / "voiceover-corrected.srt"
        corrected_path.write_text(
            "1\n00:00:00,000 --> 00:00:01,000\nHello there\n",
            encoding="utf-8",
        )
        ArtifactService(extension["database"], extension["paths"]).register(
            corrected_path,
            kind="srt",
            role="correction",
            session_id=voiceover["id"],
        )
        corrected_first = self.client.get(
            f"/api/v1/sessions/{voiceover['id']}/settings/output"
        ).get_json()
        self.assertEqual("source", corrected_first["context"]["subtitle_selection"])
        self.assertEqual("source", corrected_first["effective"]["subtitle_selection"])

        generated_path = Path(self.temporary.name) / "voiceover-assembly.wav"
        generated_path.write_bytes(b"generated voice fixture")
        ArtifactService(extension["database"], extension["paths"]).register(
            generated_path,
            kind="audio",
            role="dubbing_audio",
            session_id=voiceover["id"],
        )
        generated_profile = self.client.get(
            f"/api/v1/sessions/{voiceover['id']}/settings/output"
        ).get_json()
        self.assertTrue(generated_profile["context"]["has_generated_voiceover"])
        self.assertEqual("mixed", generated_profile["effective"]["audio_mode"])

        coerced = self.client.put(
            f"/api/v1/sessions/{voiceover['id']}/settings/output",
            json={
                "value": {
                    "format": "m4b",
                    "album": "Not applicable",
                    "genre": "Audiobook",
                }
            },
            headers={
                **self.headers,
                "If-Match": '"0"',
                "Idempotency-Key": "video-output-profile",
            },
        ).get_json()
        self.assertEqual("wav", coerced["effective"]["format"])
        self.assertEqual("video", coerced["context"]["source_profile"])
        self.assertTrue(coerced["context"]["has_source_video"])
        self.assertNotIn("album", coerced["override"])
        self.assertNotIn("genre", coerced["override"])
        # Kept for an export of the sound alone, and without a use in the video.
        self.assertEqual("m4b", coerced["override"]["format"])

        audio = self.client.get(
            f"/api/v1/sessions/{voiceover['id']}/settings/audio"
        ).get_json()
        self.assertEqual(800, audio["effective"]["synchronization_delay_ms"])
        self.assertEqual(1.15, audio["effective"]["synchronization_speed"])

    def test_output_choices_made_before_the_recording_arrives_are_kept(self):
        extension = self.app.extensions["pandrator"]
        for kind, chosen in (
            ("voiceover", {"subtitle_mode": "burned"}),
            ("media_edit", {"subtitle_mode": "soft", "audio_mode": "mixed", "format": "mp3"}),
        ):
            with self.subTest(kind=kind):
                project = self.create_session(kind, f"Early choices {kind}")
                url = f"/api/v1/sessions/{project['id']}/settings/output"
                saved = self.client.put(
                    url,
                    json={"value": {"export_mode": "media", **chosen}},
                    headers={**self.headers, "If-Match": '"0"'},
                )
                self.assertEqual(200, saved.status_code, saved.get_json())
                waiting = self.client.get(url).get_json()
                self.assertEqual("none", waiting["effective"]["subtitle_mode"])

                recording = Path(self.temporary.name) / f"{kind}.mp4"
                recording.write_bytes(b"video fixture")
                artifact = ArtifactService(
                    extension["database"], extension["paths"]
                ).register(
                    recording,
                    kind="video",
                    role="upload",
                    session_id=project["id"],
                    metadata={"original_filename": recording.name},
                )
                with extension["database"].session() as session:
                    source = SourceAsset(
                        display_name=recording.name,
                        kind="mp4",
                        mime_type="video/mp4",
                        artifact_id=artifact.id,
                        workspace_id=resolve_artifact_ownership(
                            session, session_id=project["id"]
                        ).workspace_id,
                    )
                    session.add(source)
                    session.flush()
                    session.add(
                        SessionSource(
                            session_id=project["id"], source_asset_id=source.id, is_current=True
                        )
                    )
                ready = self.client.get(url).get_json()
                self.assertTrue(ready["context"]["has_source_video"])
                for key, value in chosen.items():
                    self.assertEqual(value, ready["override"][key])
                    if key != "format":
                        self.assertEqual(value, ready["effective"][key])
                self.assertEqual("wav", ready["effective"]["format"])

                # Looking at another target does not lose what was chosen.
                current = self.client.patch(
                    url,
                    json={"value": {"export_mode": "audio"}},
                    headers={**self.headers, "If-Match": f'"{ready["revision"]}"'},
                )
                self.assertEqual(200, current.status_code, current.get_json())
                sound_alone = self.client.get(url).get_json()
                self.assertEqual(chosen["subtitle_mode"], sound_alone["override"]["subtitle_mode"])

    def test_export_contract_does_not_resurrect_a_detached_managed_source(self):
        voiceover = self.create_session(
            kind="voiceover",
            name="Detached source contract",
        )
        uploaded = self.client.post(
            "/api/v1/uploads",
            data={
                "session_id": voiceover["id"],
                "purpose": "source",
                "file": (io.BytesIO(b"managed video fixture"), "managed.mp4"),
            },
            headers=self.headers,
            content_type="multipart/form-data",
        )
        self.assertEqual(201, uploaded.status_code, uploaded.get_json())
        attachment = uploaded.get_json()["attachment"]

        detached = self.client.delete(
            f"/api/v1/sessions/{voiceover['id']}/sources/{attachment['id']}",
            headers={
                **self.headers,
                "If-Match": f'"{attachment["revision"]}"',
            },
        )
        self.assertEqual(204, detached.status_code, detached.get_json())

        extension = self.app.extensions["pandrator"]
        assembly_path = Path(self.temporary.name) / "detached-assembly.wav"
        assembly_path.write_bytes(b"generated audio fixture")
        ArtifactService(extension["database"], extension["paths"]).register(
            assembly_path,
            kind="audio",
            role="assembled_audio",
            session_id=voiceover["id"],
        )

        output = self.client.get(
            f"/api/v1/sessions/{voiceover['id']}/settings/output"
        ).get_json()
        self.assertEqual("none", output["context"]["source_profile"])
        self.assertEqual("none", output["context"]["source_resolution"])

        rejected = self.client.post(
            f"/api/v1/sessions/{voiceover['id']}/stages/export/run",
            json={
                "output": {
                    "export_mode": "media",
                    "audio_mode": "mixed",
                }
            },
            headers=self.headers,
        )
        self.assertEqual(409, rejected.status_code, rejected.get_json())
        self.assertIn(
            "requires an attached audio or video source",
            rejected.get_json()["error"]["message"],
        )

        queued = self.client.post(
            f"/api/v1/sessions/{voiceover['id']}/stages/export/run",
            json={
                "output": {
                    "export_mode": "media",
                    "audio_mode": "dubbing_only",
                }
            },
            headers=self.headers,
        )
        self.assertEqual(202, queued.status_code, queued.get_json())
        payload = queued.get_json()["payload_json"]
        self.assertEqual("dubbing_only", payload["settings"]["audio_mode"])
        self.assertEqual(
            {
                "version": 1,
                "workflow_kind": "voiceover",
                "export_mode": "media",
                "audio_mode": "dubbing_only",
                "source_artifact_id": None,
                "source_content_hash": None,
                "source_profile": "none",
                "source_resolution": "none",
            },
            payload["export_contract"],
        )

    def test_output_mix_preview_freezes_the_selected_assembly_and_mix_controls(self):
        record = self.create_session(kind="voiceover", name="Mix preview")
        extension = self.app.extensions["pandrator"]
        paths = extension["paths"]
        artifacts = ArtifactService(extension["database"], paths)
        source_path = paths.uploads / "mix-preview-source.wav"
        source_path.write_bytes(b"source audio fixture")
        source = artifacts.register(
            source_path,
            kind="audio",
            role="upload",
            session_id=record["id"],
            metadata={"original_filename": "mix-preview-source.wav"},
        )
        plan = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={"segments": [{"text": "Preview this voiceover."}]},
            headers=self.headers,
        ).get_json()
        assembly_path = (
            paths.sessions / record["storage_key"] / "mix-preview-assembly.wav"
        )
        assembly_path.parent.mkdir(parents=True, exist_ok=True)
        assembly_path.write_bytes(b"assembled voice fixture")
        assembled = artifacts.register(
            assembly_path,
            kind="audio",
            role="output_assembly",
            session_id=record["id"],
        )
        with extension["database"].session() as session:
            run = GenerationRun(
                session_id=record["id"],
                plan_revision_id=plan["active_revision_id"],
                sequence_number=1,
                status="completed",
            )
            session.add(run)
            session.flush()
            run_id = run.id
            session.add(
                OutputAssembly(
                    session_id=record["id"],
                    generation_run_id=run.id,
                    artifact_id=assembled.id,
                    status="completed",
                )
            )

        before_path = assembly_path.parent / "mix-preview-before.wav"
        before_path.write_bytes(b"before-side voice fixture")
        before_assembly = artifacts.register(
            before_path, kind="audio", role="output_assembly", session_id=record["id"],
        )
        with extension["database"].session() as session:
            session.add(OutputAssembly(
                session_id=record["id"], generation_run_id=run_id,
                artifact_id=before_assembly.id, status="completed",
                settings_json={"audio_version_side": "before"},
            ))

        response = self.client.post(
            f"/api/v1/sessions/{record['id']}/output-mix-preview",
            json={
                "generation_run_id": run_id,
                "start_seconds": 15,
                "duration_seconds": 12,
                "mix_source_gain_db": -3,
                "mix_voice_gain_db": 1.5,
                "mix_ducking": "very_strong",
            },
            headers=self.headers,
        )

        self.assertEqual(202, response.status_code, response.get_json())
        queued = response.get_json()
        self.assertEqual("output.mix_preview", queued["kind"])
        self.assertEqual(source.id, queued["payload_json"]["source_artifact_id"])
        self.assertEqual(
            assembled.id,
            queued["payload_json"]["dubbing_artifact_id"],
        )
        self.assertEqual(
            "very_strong",
            queued["payload_json"]["settings"]["mix_ducking"],
        )
        self.assertEqual(15, queued["payload_json"]["start_seconds"])

        self.assertEqual(source.content_hash, queued["payload_json"]["source_content_hash"])
        self.assertEqual(assembled.content_hash, queued["payload_json"]["dubbing_content_hash"])
        self.assertIsNone(queued["payload_json"]["source_edit_revision_id"])
        self.assertIsNone(queued["payload_json"]["source_edit_content_hash"])

        with extension["database"].session() as session:
            edit_plan = MediaEditPlan(session_id=record["id"])
            session.add(edit_plan)
            session.flush()
            revision = MediaEditPlanRevision(
                plan_id=edit_plan.id,
                revision_number=1,
                source_media_artifact_id=source.id,
                editorial_transcript_artifact_id=source.id,
                duration_ms=5000,
                content_hash="reviewed-edit",
            )
            session.add(revision)
            session.flush()
            edit_plan.active_revision_id = revision.id
            edit_revision_id = revision.id
        edited_path = assembly_path.parent / "edited-source.wav"
        edited_path.write_bytes(b"edited source fixture")
        edited = artifacts.register(
            edited_path, kind="audio", role="media_edit_media", session_id=record["id"],
            metadata={"media_edit_revision_id": edit_revision_id, "content_hash": "reviewed-edit"},
        )
        edited_response = self.client.post(
            f"/api/v1/sessions/{record['id']}/output-mix-preview",
            json={"generation_run_id": run_id, "mix_source_gain_db": -7},
            headers=self.headers,
        )
        self.assertEqual(202, edited_response.status_code, edited_response.get_json())
        edited_payload = edited_response.get_json()["payload_json"]
        self.assertEqual(edited.id, edited_payload["source_artifact_id"])
        self.assertEqual(edited.content_hash, edited_payload["source_content_hash"])
        self.assertEqual(assembled.content_hash, edited_payload["dubbing_content_hash"])
        self.assertEqual(edit_revision_id, edited_payload["source_edit_revision_id"])
        self.assertEqual("reviewed-edit", edited_payload["source_edit_content_hash"])
        self.assertEqual(-7, edited_payload["settings"]["mix_source_gain_db"])

        selected_before = self.client.post(
            f"/api/v1/sessions/{record['id']}/output-mix-preview",
            json={"generation_run_id": run_id, "audio_version_side": "before", "mix_voice_gain_db": 4},
            headers=self.headers,
        )
        self.assertEqual(202, selected_before.status_code, selected_before.get_json())
        before_payload = selected_before.get_json()["payload_json"]
        self.assertEqual(edited.id, before_payload["source_artifact_id"])
        self.assertEqual(before_assembly.id, before_payload["dubbing_artifact_id"])
        self.assertEqual(before_assembly.content_hash, before_payload["dubbing_content_hash"])
        self.assertEqual(4, before_payload["settings"]["mix_voice_gain_db"])

        # A newer unmatched render must never send the preview back to the upload.
        with extension["database"].session() as session:
            row = session.get_one(Artifact, edited.id)
            row.metadata_json = {"media_edit_revision_id": edit_revision_id, "content_hash": "wrong"}
        rejected = self.client.post(
            f"/api/v1/sessions/{record['id']}/output-mix-preview",
            json={"generation_run_id": run_id}, headers=self.headers,
        )
        self.assertEqual(409, rejected.status_code, rejected.get_json())
        self.assertEqual("mix_preview_unavailable", rejected.get_json()["error"]["code"])
        self.assertIn("current media edit", rejected.get_json()["error"]["message"])
        with extension["database"].session() as session:
            session.get_one(Artifact, edited.id).metadata_json = {
                "media_edit_revision_id": edit_revision_id, "content_hash": "reviewed-edit",
            }
        unavailable = self.client.post(
            f"/api/v1/sessions/{record['id']}/output-mix-preview",
            json={"generation_run_id": "another-run"},
            headers=self.headers,
        )
        self.assertEqual(409, unavailable.status_code, unavailable.get_json())
        self.assertIn("Assemble", unavailable.get_json()["error"]["message"])

    def test_unpromoted_legacy_upload_uses_the_shared_source_resolution(self):
        voiceover = self.create_session(
            kind="voiceover",
            name="Legacy source contract",
        )
        extension = self.app.extensions["pandrator"]
        source_path = Path(self.temporary.name) / "legacy-source.mp4"
        source_path.write_bytes(b"legacy video fixture")
        artifact = ArtifactService(
            extension["database"],
            extension["paths"],
        ).register(
            source_path,
            kind="source",
            role="upload",
            session_id=voiceover["id"],
            metadata={"original_filename": source_path.name},
        )

        output = self.client.get(
            f"/api/v1/sessions/{voiceover['id']}/settings/output"
        ).get_json()

        self.assertEqual("video", output["context"]["source_profile"])
        self.assertEqual("legacy", output["context"]["source_resolution"])
        self.assertEqual(artifact.id, output["context"]["source_artifact_id"])

        queued = self.client.post(
            f"/api/v1/sessions/{voiceover['id']}/stages/export/run",
            json={
                "output": {
                    "export_mode": "media",
                    "audio_mode": "preserve",
                }
            },
            headers=self.headers,
        )
        self.assertEqual(202, queued.status_code, queued.get_json())
        contract = queued.get_json()["payload_json"]["export_contract"]
        self.assertEqual(artifact.id, contract["source_artifact_id"])
        self.assertEqual(artifact.content_hash, contract["source_content_hash"])
        self.assertEqual("legacy", contract["source_resolution"])

    def test_tts_provider_defaults_fit_between_global_and_session_overrides(self):
        record = self.create_session()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="defaults.tts", value_json={"service": "Kokoro", "speed": 0.9}
                )
            )
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="services.tts",
                    value_json={
                        "provider_configs": [
                            {
                                "id": "kokoro",
                                "name": "Kokoro",
                                "api_base": "http://127.0.0.1:8880",
                                "default_model": "kokoro",
                                "default_voice": "af_bella",
                                "default_voices": {"kokoro": "af_bella"},
                                "settings": {"speed": 0.8, "max_attempts": 4},
                            }
                        ]
                    },
                )
            )
        inherited = self.client.post(
            f"/api/v1/sessions/{record['id']}/settings/resolve",
            json={"sections": ["tts"]},
            headers=self.headers,
        ).get_json()["value"]["tts"]
        self.assertEqual(0.8, inherited["speed"])
        self.assertEqual(4, inherited["max_attempts"])
        self.assertEqual("af_bella", inherited["voice"])
        saved = self.client.put(
            f"/api/v1/sessions/{record['id']}/settings/tts",
            json={"value": {"speed": 1.1}},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        resolved = self.client.post(
            f"/api/v1/sessions/{record['id']}/settings/resolve",
            json={"sections": ["tts"], "overrides": {"tts": {"speed": 1.2}}},
            headers=self.headers,
        ).get_json()["value"]["tts"]
        self.assertEqual(1.2, resolved["speed"])

    def test_tts_language_default_voice_is_resolved_before_generic_default(self):
        record = self.create_session()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="defaults.tts",
                    value_json={"service": "Kokoro", "language": "en-gb"},
                )
            )
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="services.tts",
                    value_json={
                        "provider_configs": [
                            {
                                "id": "kokoro",
                                "name": "Kokoro",
                                "api_base": "http://127.0.0.1:8880",
                                "default_model": "kokoro",
                                "default_voice": "af_heart",
                                "default_voices": {"kokoro": "af_heart"},
                                "default_voices_by_language": {
                                    "kokoro": {"en-gb": "bf_alice"}
                                },
                            }
                        ]
                    },
                )
            )
        resolved = self.client.post(
            f"/api/v1/sessions/{record['id']}/settings/resolve",
            json={"sections": ["tts"]},
            headers=self.headers,
        ).get_json()["value"]["tts"]
        self.assertEqual("bf_alice", resolved["voice"])

    def test_tts_voice_preview_is_a_durable_job_with_selected_catalogue_values(self):
        response = self.client.post(
            "/api/v1/services/tts/kokoro/preview",
            json={
                "text": "A short preview.",
                "model": "kokoro",
                "voice": "af_heart",
                "language": "en",
            },
            headers=self.headers,
        )
        self.assertEqual(202, response.status_code, response.get_json())
        payload = response.get_json()["payload_json"]
        self.assertEqual("A short preview.", payload["text"])
        self.assertEqual("Kokoro", payload["settings"]["service"])
        self.assertEqual("kokoro", payload["settings"]["model"])
        self.assertEqual("af_heart", payload["settings"]["voice"])
        self.assertEqual("en", payload["settings"]["language"])

    def test_breeze_voice_preview_carries_design_prompt_seed_and_blank_voice(self):
        response = self.client.post(
            "/api/v1/services/tts/audio_cpp/preview",
            json={
                "text": "A designed preview.",
                "model": "breeze_tts_2_q8_0",
                "voice": "",
                "language": "en",
                "generation_prompt": "  Warm, intimate delivery.  ",
                "seed": 17,
            },
            headers=self.headers,
        )
        self.assertEqual(202, response.status_code, response.get_json())
        settings = response.get_json()["payload_json"]["settings"]
        self.assertEqual("audio_cpp", settings["preview_service_id"])
        self.assertEqual("Warm, intimate delivery.", settings["generation_prompt"])
        self.assertEqual(17, settings["seed"])
        self.assertEqual(17, settings["audio_cpp_seed"])
        self.assertEqual("", settings["voice"])
        self.assertEqual("", settings["speaker"])
        for key in ("preview_adapter", "openai_audio_endpoint", "provider_configs"):
            self.assertNotIn(key, settings)
        stored = self._stored_preview_settings(response)
        self.assertEqual("audio_cpp", stored["preview_adapter"])

    def test_external_audio_cpp_breeze_preview_preserves_blank_design_voice(self):
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="services.tts",
                    value_json={
                        "provider_configs": [
                            {
                                "id": "audio-cpp-experimental",
                                "name": "External audio.cpp",
                                "provider": "openai",
                                "adapter": "audio_cpp",
                                "api_base": "http://127.0.0.1:8080",
                                "default_model": "breeze_tts_2_q8_0",
                                "default_voice": "must-not-leak-into-design",
                                "models": ["breeze_tts_2_q8_0"],
                            }
                        ]
                    },
                )
            )

        response = self.client.post(
            "/api/v1/services/tts/audio-cpp-experimental/preview",
            json={
                "text": "An externally designed preview.",
                "model": "breeze_tts_2_q8_0",
                "voice": "",
                "language": "en",
                "generation_prompt": "Measured delivery.",
                "seed": 21,
            },
            headers=self.headers,
        )

        self.assertEqual(202, response.status_code, response.get_json())
        settings = response.get_json()["payload_json"]["settings"]
        self.assertEqual("audio_cpp_experimental", settings["preview_service_id"])
        self.assertEqual("Measured delivery.", settings["generation_prompt"])
        self.assertEqual(21, settings["seed"])
        self.assertEqual("", settings["voice"])
        self.assertEqual("", settings["speaker"])
        self.assertEqual(21, settings["audio_cpp_seed"])
        for key in ("preview_adapter", "openai_audio_endpoint", "provider_configs"):
            self.assertNotIn(key, settings)
        stored = self._stored_preview_settings(response)
        self.assertEqual("audio_cpp", stored["preview_adapter"])

    def test_custom_openai_compatible_previews_use_canonical_runtime_service(self):
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="services.tts",
                    value_json={
                        "provider_configs": [
                            {
                                "id": "azure-speech-mai-test",
                                "name": "MAI preview test",
                                "provider": "azure",
                                "adapter": "azure_speech",
                                "api_base": "https://example.invalid",
                                "default_model": "MAI-Voice-2",
                                "default_voice": "en-US-AvaMultilingualNeural",
                                "models": ["MAI-Voice-2"],
                                "voices": ["en-US-AvaMultilingualNeural"],
                            },
                            {
                                "id": "openai-gpt-tts-test",
                                "name": "GPT TTS preview test",
                                "provider": "openai",
                                "api_base": "https://api.openai.com/v1",
                                "default_model": "gpt-4o-mini-tts",
                                "default_voice": "onyx",
                                "models": ["gpt-4o-mini-tts"],
                                "voices": ["onyx"],
                            },
                        ]
                    },
                )
            )

        cases = (
            (
                "azure-speech-mai-test",
                "MAI-Voice-2",
                "en-US-AvaMultilingualNeural",
                "azure_speech",
            ),
            ("openai-gpt-tts-test", "gpt-4o-mini-tts", "onyx", "openai_compatible"),
        )
        for service_id, model, voice, adapter in cases:
            with self.subTest(service_id=service_id):
                response = self.client.post(
                    f"/api/v1/services/tts/{service_id}/preview",
                    json={
                        "text": "A short custom preview.",
                        "model": model,
                        "voice": voice,
                        "language": "en",
                    },
                    headers=self.headers,
                )
                self.assertEqual(202, response.status_code, response.get_json())
                settings = response.get_json()["payload_json"]["settings"]
                self.assertEqual("Custom", settings["service"])
                self.assertEqual(service_id.replace("-", "_"), settings["preview_service_id"])
                self.assertEqual(model, settings["model"])
                self.assertEqual(voice, settings["voice"])
                for key in (
                    "preview_adapter",
                    "openai_audio_endpoint",
                    "provider_configs",
                ):
                    self.assertNotIn(key, settings)
                stored = self._stored_preview_settings(response)
                self.assertEqual(service_id, stored["openai_audio_endpoint"])
                endpoint, error = tts_handler.resolve_openai_audio_endpoint(stored)
                self.assertEqual("", error)
                self.assertIsNotNone(endpoint)
                self.assertEqual(service_id, endpoint["name"])
                self.assertEqual(adapter, stored["preview_adapter"])
                self.assertEqual(model, stored["model"])
                self.assertEqual(voice, stored["voice"])

    def test_qwen_preview_preserves_the_selected_voice_cloning_model(self):
        response = self.client.post(
            "/api/v1/services/tts/kobold_qwen/preview",
            json={
                "text": "A Qwen preview.",
                "model": "Voice Cloning",
                "voice": "cloned-voice",
                "language": "en",
            },
            headers=self.headers,
        )
        self.assertEqual(202, response.status_code, response.get_json())
        settings = response.get_json()["payload_json"]["settings"]
        self.assertEqual("Voice Cloning", settings["model"])
        self.assertEqual("Voice Cloning", settings["xtts_model"])
        self.assertEqual("cloned-voice", settings["voice"])
        catalogue = self.client.get("/api/v1/services/tts").get_json()
        qwen = next(
            item for item in catalogue["services"] if item["id"] == "kobold_qwen"
        )
        self.assertEqual(
            {
                "Aiden",
                "Dylan",
                "Eric",
                "Ono_Anna",
                "Ryan",
                "Serena",
                "Sohee",
                "Uncle_Fu",
                "Vivian",
            },
            set(qwen["voice_catalogues"]["Prebuilt Voices"]),
        )
        self.assertEqual(["kobo"], qwen["voice_catalogues"]["Voice Cloning"])
        self.assertEqual("kobo", qwen["default_voices"]["Voice Cloning"])
        self.assertIn("Prebuilt Voices", qwen["generation_prompt_models"])
        self.assertNotIn("Voice Cloning", qwen["generation_prompt_models"])

    def test_qwen_catalogue_refresh_preserves_an_available_saved_default_model(self):
        adapter = KoboldQwenAdapter("kobold_qwen")
        service = {
            "api_base": "http://localhost:8042",
            "default_model": "Voice Cloning",
        }
        with patch(
            "pandrator.logic.tts_handler.get_kobold_qwen_voice_catalog",
            return_value=[
                {"id": "Aiden", "type": "preset", "model": "Prebuilt Voices"},
                {"id": "cloned-voice", "type": "cloned", "model": "Voice Cloning"},
            ],
        ):
            refreshed = adapter.enrich_catalog(service)

        self.assertEqual("Voice Cloning", service["default_model"])
        self.assertEqual(["cloned-voice"], refreshed["voices"])
        self.assertEqual(
            "cloned",
            refreshed["voice_metadata"]["Voice Cloning:cloned-voice"]["type"],
        )

    def test_qwen_adapter_negotiates_and_chunks_streaming_batches(self):
        adapter = KoboldQwenAdapter("kobold_qwen")
        service = {"api_base": "http://localhost:8042"}
        settings = {
            "service": "kobold_qwen",
            "model": "Prebuilt Voices",
            "voice": "Ryan",
        }
        items = [
            TtsBatchItem(id=f"segment-{index}", text=f"Text {index}", settings=settings)
            for index in range(5)
        ]
        audio_by_id = {item.id: object() for item in items}

        def stream(chunk, **_options):
            yield from (
                {"id": item["id"], "audio": audio_by_id[item["id"]], "error": None}
                for item in chunk
            )

        with (
            patch(
                "pandrator.logic.tts_handler.get_kobold_qwen_batch_capabilities",
                return_value={
                    "supported": True,
                    "streaming": True,
                    "protocol": "ndjson-v1",
                    "default_batch_size": 10,
                    "max_batch_size": 32,
                },
            ),
            patch(
                "pandrator.logic.tts_handler.iter_kobold_qwen_batch_audio",
                side_effect=stream,
            ) as generate,
        ):
            capabilities = adapter.capabilities(service)
            results = list(adapter.synthesize_batch(items, batch_size=2))

        self.assertTrue(capabilities.batch_synthesis)
        self.assertTrue(capabilities.streaming_batch)
        self.assertEqual(32, capabilities.max_batch_size)
        self.assertEqual(
            [2, 2, 1], [len(call.args[0]) for call in generate.call_args_list]
        )
        self.assertEqual([item.id for item in items], [item.id for item in results])
        self.assertTrue(
            all(result.audio is audio_by_id[result.id] for result in results)
        )

    def test_tts_catalogue_restores_managed_previews_and_marks_unavailable_services(
        self,
    ):
        extension = self.app.extensions["pandrator"]
        preview_path = extension["paths"].artifacts / "tts-previews" / "persisted.wav"
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        preview_path.write_bytes(b"RIFFpreview")
        preview = extension["artifacts"].register(
            preview_path,
            kind="audio",
            role="tts_voice_preview",
            metadata={
                "service_id": "kokoro",
                "model": "kokoro",
                "voice": "af_heart",
                "language": "en-us",
                "preview_text": "Persist me.",
            },
        )
        with (
            patch.dict(
                "os.environ",
                {"OPENAI_API_KEY": "", "GEMINI_API_KEY": ""},
                clear=False,
            ),
            patch("socket.create_connection", side_effect=OSError("offline")),
        ):
            response = self.client.post(
                "/api/v1/services/tts/refresh", headers=self.headers
            )
        self.assertEqual(200, response.status_code, response.get_json())
        payload = response.get_json()
        restored = next(
            item for item in payload["previews"] if item["artifact_id"] == preview.id
        )
        self.assertEqual("af_heart", restored["voice"])
        self.assertEqual("Persist me.", restored["preview_text"])
        kokoro = next(item for item in payload["services"] if item["id"] == "kokoro")
        self.assertFalse(kokoro["available"])
        self.assertEqual("Service is not running", kokoro["availability_reason"])
        openai = next(item for item in payload["services"] if item["id"] == "openai")
        self.assertFalse(openai["available"])
        self.assertEqual("API key not configured", openai["availability_reason"])

    def test_silero_refresh_exposes_installed_models_and_language_voice_metadata(self):
        model_catalog = [
            {
                "id": "v5_cis_base_nostress",
                "status": {"installed": True},
                "license": {"id": "MIT", "commercial_use_allowed": True},
            },
            {
                "id": "v5_cis_ext",
                "status": {"installed": False},
                "license": {"id": "CC-BY-NC-SA-4.0", "commercial_use_allowed": False},
            },
        ]
        voices = [
            {
                "id": "ukr_igor",
                "display_name": "Igor",
                "language": "ukr",
                "language_name": "Ukrainian",
                "model": "v5_cis_base_nostress",
                "available": True,
            }
        ]

        def connect_only_to_silero(address, **_kwargs):
            if address == ("127.0.0.1", 8001):
                return nullcontext()
            raise OSError("service is offline in this test")

        with (
            patch("socket.create_connection", side_effect=connect_only_to_silero),
            patch(
                "pandrator.logic.tts_handler.get_silero_model_catalog",
                return_value=model_catalog,
            ),
            patch(
                "pandrator.logic.tts_handler.get_silero_voice_catalog",
                return_value=voices,
            ),
        ):
            response = self.client.post(
                "/api/v1/services/tts/refresh", headers=self.headers
            )

        self.assertEqual(200, response.status_code, response.get_json())
        silero = next(
            item for item in response.get_json()["services"] if item["id"] == "silero"
        )
        self.assertEqual(["v5_cis_base_nostress"], silero["models"])
        self.assertEqual(
            ["ukr_igor"],
            silero["voice_catalogues"]["v5_cis_base_nostress"],
        )
        self.assertEqual(
            "ukr_igor",
            silero["default_voices_by_language"]["v5_cis_base_nostress"]["ukr"],
        )
        self.assertEqual(
            "Igor",
            silero["voice_metadata"]["v5_cis_base_nostress:ukr_igor"]["display_name"],
        )

    def test_generate_run_adapts_flat_web_service_ids_after_stage_overrides(self):
        record = self.create_session("audiobook")
        uploaded = self.client.post(
            "/api/v1/uploads",
            data={
                "session_id": record["id"],
                "file": (io.BytesIO(b"A short chapter."), "book.txt"),
            },
            headers=self.headers,
            content_type="multipart/form-data",
        )
        self.assertEqual(201, uploaded.status_code, uploaded.get_json())
        queued = self.client.post(
            f"/api/v1/sessions/{record['id']}/stages/generate_audio/run",
            json={
                "service": "kokoro",
                "tts_service": "kokoro",
                "stage_settings": {
                    "generate_audio": {"service": "kokoro", "tts_service": "kokoro"}
                },
            },
            headers=self.headers,
        )
        self.assertEqual(202, queued.status_code, queued.get_json())
        payload = queued.get_json()["payload_json"]
        self.assertEqual("Kokoro", payload["settings"]["service"])
        self.assertEqual("Kokoro", payload["settings"]["tts_service"])
        self.assertEqual(
            "Kokoro", payload["stage_settings"]["generate_audio"]["service"]
        )
        self.assertEqual(
            "Kokoro", payload["stage_settings"]["generate_audio"]["tts_service"]
        )

        # The queued continuation is a run of Generate audio, not of the
        # stages that it may prepare on the way.
        for stage, expected in (("generate_audio", 409), ("clean_source", 202)):
            response = self.client.post(
                f"/api/v1/sessions/{record['id']}/stages/{stage}/run",
                json={},
                headers=self.headers,
            )
            self.assertEqual(expected, response.status_code, response.get_json())
            if expected == 409:
                error = response.get_json()["error"]
                self.assertEqual("stage_already_running", error["code"])
                self.assertEqual(queued.get_json()["id"], error["details"]["job_id"])

        # Audio generated without a continuation, for example after a resume,
        # is a run of Generate audio too.
        with self.app.extensions["pandrator"]["database"].session() as session:
            session.get_one(Job, queued.get_json()["id"]).kind = "generation.run"
        response = self.client.post(
            f"/api/v1/sessions/{record['id']}/stages/generate_audio/run",
            json={},
            headers=self.headers,
        )
        self.assertEqual(409, response.status_code, response.get_json())

    def test_web_setting_names_are_adapted_to_runtime_handler_contracts(self):
        tts = adapt_runtime_settings(
            "tts",
            {
                "service": "kokoro",
                "model": "model-a",
                "voice": "speaker-a",
                "speed": 1.1,
            },
        )
        self.assertEqual("Kokoro", tts["service"])
        self.assertEqual("Kokoro", tts["tts_service"])
        self.assertEqual("http://127.0.0.1:8880", tts["kokoro_base_url"])
        self.assertEqual("model-a", tts["xtts_model"])
        self.assertEqual("speaker-a", tts["speaker"])
        self.assertEqual(1.1, tts["speed"])

        subtitles = adapt_runtime_settings(
            "subtitles",
            {
                "max_chars_per_line": 52,
                "max_lines": 2,
                "min_duration_ms": 800,
                "sentence_boundary_threshold": 0.3,
            },
        )
        self.assertEqual(52, subtitles["subtitle_max_chars_per_line"])
        self.assertEqual(2, subtitles["subtitle_max_lines"])
        self.assertEqual(800, subtitles["subtitle_min_duration_ms"])
        self.assertEqual(0.3, subtitles["subtitle_sentence_boundary_threshold"])
        self.assertNotIn("subtitle_merge_threshold", subtitles)
        self.assertNotIn("merge_threshold_ms", RUNTIME_SETTING_ALIASES["subtitles"])
        self.assertNotIn("merge_threshold_ms", BUILTIN_DEFAULTS["subtitles"])

        rvc = adapt_runtime_settings("rvc", {"enabled": True, "model": "narrator"})
        self.assertTrue(rvc["enable_rvc"])
        self.assertEqual("narrator", rvc["rvc_model"])

    def test_runtime_aliases_do_not_override_explicit_expert_values(self):
        adapted = adapt_runtime_settings(
            "tts", {"model": "web-model", "xtts_model": "explicit-model"}
        )
        self.assertEqual("explicit-model", adapted["xtts_model"])

    def test_web_defaults_match_the_supported_subtitle_and_vad_contract(self):
        self.assertEqual(60, BUILTIN_DEFAULTS["subtitles"]["max_chars_per_line"])
        self.assertEqual(833, BUILTIN_DEFAULTS["subtitles"]["min_duration_ms"])
        self.assertEqual(800, BUILTIN_DEFAULTS["stt"]["crispasr_vad_min_silence_ms"])
        self.assertEqual(
            300, BUILTIN_DEFAULTS["stt"]["crispasr_vad_max_speech_seconds"]
        )
        self.assertEqual("libx264", BUILTIN_DEFAULTS["output"]["burn_video_encoder"])
        self.assertEqual("source", BUILTIN_DEFAULTS["output"]["burn_video_resolution"])
        self.assertEqual(18, BUILTIN_DEFAULTS["output"]["burn_video_quality"])
        self.assertEqual("", BUILTIN_DEFAULTS["correction"]["reasoning_effort"])
        self.assertEqual("", BUILTIN_DEFAULTS["translation"]["reasoning_effort"])
        self.assertEqual(1, BUILTIN_DEFAULTS["correction"]["llm_concurrent_calls"])
        self.assertEqual(1, BUILTIN_DEFAULTS["translation"]["llm_concurrent_calls"])
        self.assertEqual(0.0, BUILTIN_DEFAULTS["stt"]["moss_chunk_overlap_seconds"])
        self.assertEqual(
            3000,
            BUILTIN_DEFAULTS["tts"]["speech_block_continuation_threshold_ms"],
        )

    def test_outcome_plan_supports_translation_without_correction(self):
        record = self.create_session()
        current = self.client.get(
            f"/api/v1/sessions/{record['id']}/outcome-plan"
        ).get_json()
        plan = current["value"]
        plan["transformations"].update(
            {
                "transcribe": False,
                "correct": False,
                "translate": True,
                "generate_audio": True,
            }
        )
        plan["inputs"].update({"translation": "source", "generation": "translation"})
        response = self.client.put(
            f"/api/v1/sessions/{record['id']}/outcome-plan",
            json={"value": plan},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())
        keys = [item["key"] for item in response.get_json()["pipeline"]]
        self.assertIn("translate", keys)
        self.assertNotIn("correct", keys)

    def test_translation_parent_selection_is_honored_even_when_correction_exists(self):
        record = self.create_session()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            artifact_ownership = resolve_artifact_ownership(
                session, session_id=record["id"]
            )
            source = Artifact(
                session_id=record["id"],
                workspace_id=artifact_ownership.workspace_id,
                project_id=artifact_ownership.project_id,
                kind="srt",
                role="upload",
                relative_path="artifacts/source.srt",
                metadata_json={"original_filename": "source.srt"},
            )
            correction = Artifact(
                session_id=record["id"],
                workspace_id=artifact_ownership.workspace_id,
                project_id=artifact_ownership.project_id,
                kind="srt",
                role="correction",
                relative_path="artifacts/correction.srt",
            )
            session.add_all([source, correction])
            session.flush()
            source_id = source.id
            correction_id = correction.id
        current = self.client.get(
            f"/api/v1/sessions/{record['id']}/outcome-plan"
        ).get_json()
        current["value"]["inputs"]["translation"] = "source"
        current["value"]["transformations"]["translate"] = True
        saved = self.client.put(
            f"/api/v1/sessions/{record['id']}/outcome-plan",
            json={"value": current["value"]},
            headers={**self.headers, "If-Match": f'"{current["revision"]}"'},
        )
        self.assertEqual(200, saved.status_code, saved.get_json())
        queued = self.client.post(
            f"/api/v1/sessions/{record['id']}/stages/translate/run",
            json={},
            headers=self.headers,
        )
        self.assertEqual(202, queued.status_code, queued.get_json())
        self.assertEqual(
            source_id, queued.get_json()["payload_json"]["source_artifact_id"]
        )
        self.assertNotEqual(
            correction_id, queued.get_json()["payload_json"]["source_artifact_id"]
        )

    def test_translation_snapshot_uses_its_exact_recorded_parent(self):
        record = self.create_session()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            artifact_ownership = resolve_artifact_ownership(
                session, session_id=record["id"]
            )
            transcription = Artifact(
                session_id=record["id"],
                workspace_id=artifact_ownership.workspace_id,
                project_id=artifact_ownership.project_id,
                kind="srt",
                role="transcription",
                relative_path="artifacts/transcription.srt",
            )
            correction = Artifact(
                session_id=record["id"],
                workspace_id=artifact_ownership.workspace_id,
                project_id=artifact_ownership.project_id,
                kind="srt",
                role="correction",
                relative_path="artifacts/correction.srt",
            )
            session.add_all([transcription, correction])
            session.flush()
            translation = Artifact(
                session_id=record["id"],
                workspace_id=artifact_ownership.workspace_id,
                project_id=artifact_ownership.project_id,
                kind="srt",
                role="translation",
                relative_path="artifacts/translation.srt",
                metadata_json={"source_artifact_id": transcription.id},
            )
            session.add(translation)
            session.flush()
            session.add(
                ArtifactEdge(
                    parent_artifact_id=transcription.id,
                    child_artifact_id=translation.id,
                    relation="derived",
                )
            )

        snapshot = self.client.get(f"/api/v1/sessions/{record['id']}/workflow")
        self.assertEqual(200, snapshot.status_code, snapshot.get_json())
        translation_stage = next(
            item for item in snapshot.get_json()["stages"] if item["key"] == "translate"
        )
        self.assertEqual("completed", translation_stage["status"])

    def test_chunk_upload_is_resumable_and_creates_global_source(self):
        record = self.create_session()
        content = b"1\n00:00:00,000 --> 00:00:01,000\nMeeting transcript.\n"
        initialized = self.client.post(
            "/api/v1/uploads/init",
            json={
                "filename": "meeting.srt",
                "size_bytes": len(content),
                "session_id": record["id"],
                "sha256": hashlib.sha256(content).hexdigest(),
                "chunk_size": 1024 * 1024,
            },
            headers={
                **self.headers,
                "Idempotency-Key": "upload:meeting:1",
            },
        )
        self.assertEqual(201, initialized.status_code, initialized.get_json())
        replayed = self.client.post(
            "/api/v1/uploads/init",
            json={
                "filename": "meeting.srt",
                "size_bytes": len(content),
                "session_id": record["id"],
                "sha256": hashlib.sha256(content).hexdigest(),
                "chunk_size": 1024 * 1024,
            },
            headers={
                **self.headers,
                "Idempotency-Key": "upload:meeting:1",
            },
        )
        self.assertEqual(initialized.get_json()["id"], replayed.get_json()["id"])
        self.assertEqual("true", replayed.headers["Idempotency-Replayed"])
        upload_id = initialized.get_json()["id"]
        response = self.client.put(
            f"/api/v1/uploads/{upload_id}/chunks/0",
            data=content,
            headers={
                **self.headers,
                "Content-Type": "application/octet-stream",
                "X-Chunk-SHA256": hashlib.sha256(content).hexdigest(),
            },
        )
        self.assertEqual(200, response.status_code, response.get_json())
        status = self.client.get(f"/api/v1/uploads/{upload_id}").get_json()
        self.assertEqual([0], status["received"])
        completed = self.client.post(
            f"/api/v1/uploads/{upload_id}/complete", headers=self.headers
        )
        self.assertEqual(201, completed.status_code, completed.get_json())
        completed_again = self.client.post(
            f"/api/v1/uploads/{upload_id}/complete", headers=self.headers
        )
        self.assertEqual(201, completed_again.status_code, completed_again.get_json())
        self.assertEqual(completed.get_json(), completed_again.get_json())
        completed_status = self.client.get(f"/api/v1/uploads/{upload_id}").get_json()
        self.assertEqual("completed", completed_status["state"])
        self.assertEqual(completed.get_json(), completed_status["result"])
        sources = self.client.get("/api/v1/sources").get_json()["items"]
        attached = self.client.get(
            f"/api/v1/sessions/{record['id']}/sources"
        ).get_json()["items"]
        self.assertEqual(completed.get_json()["source_asset_id"], sources[0]["id"])
        self.assertTrue(attached[0]["attachment"]["is_current"])

    def test_chunk_upload_http_mutations_reject_trashed_or_purging_owner(self):
        database = self.app.extensions["pandrator"]["database"]
        for owner_status in ("trashed", "purging"):
            with self.subTest(owner_status=owner_status):
                record = self.create_session()
                payload = {"filename": "pending.txt", "size_bytes": 10, "session_id": record["id"]}
                initialized = self.client.post("/api/v1/uploads/init", json=payload, headers=self.headers)
                self.assertEqual(201, initialized.status_code)
                upload_id = initialized.get_json()["id"]
                response = self.client.put(
                    f"/api/v1/uploads/{upload_id}/chunks/0", data=b"1234567890", headers=self.headers
                )
                self.assertEqual(200, response.status_code)
                with database.immediate_session() as session:
                    owner = session.get(SessionRecord, record["id"])
                    owner.status = owner_status
                    owner.trashed_at = utcnow()
                    relative = session.get(UploadSessionRecord, upload_id).temporary_relative_path
                root = Path(self.temporary.name)
                files_before = sorted(path.relative_to(root).as_posix() for path in (root / "tmp/uploads").rglob("*"))
                self.assertEqual(422, self.client.post("/api/v1/uploads/init", json=payload, headers=self.headers).status_code)
                self.assertNotEqual(201, self.client.post(
                    "/api/v1/uploads/init", json=payload,
                    headers={**self.headers, "Idempotency-Key": f"blocked-upload:{owner_status}"},
                ).status_code)
                self.assertEqual(422, self.client.put(
                    f"/api/v1/uploads/{upload_id}/chunks/0", data=b"abcdefghij", headers=self.headers,
                ).status_code)
                self.assertEqual(409, self.client.post(f"/api/v1/uploads/{upload_id}/complete", headers=self.headers).status_code)
                self.assertEqual(409, self.client.delete(f"/api/v1/uploads/{upload_id}", headers=self.headers).status_code)
                self.assertEqual(b"1234567890", (root / relative / "00000000.part").read_bytes())
                self.assertEqual(files_before, sorted(path.relative_to(root).as_posix() for path in (root / "tmp/uploads").rglob("*")))

    def test_generation_segment_edits_stale_existing_takes_and_pause_is_safe(self):
        record = self.create_session("audiobook")
        plan = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={
                "segments": [
                    {
                        "text": "First segment.",
                        "source_segment_ids": ["source-paragraph-1"],
                    },
                    {"text": "Second segment.", "paragraph_break_after": True},
                ]
            },
            headers=self.headers,
        )
        self.assertEqual(201, plan.status_code, plan.get_json())
        listed = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-segments"
        ).get_json()
        first = listed["items"][0]
        self.assertEqual(["source-paragraph-1"], first["source_segment_ids"])
        self.assertFalse(first["paragraph_break_after"])
        self.assertTrue(listed["items"][1]["paragraph_break_after"])
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            session.add(
                AudioTake(
                    generation_segment_id=first["id"],
                    kind="tts",
                    status="completed",
                    is_active=True,
                )
            )
        edited = self.client.patch(
            f"/api/v1/generation-segments/{first['id']}",
            json={"text": "Edited first segment."},
            headers={**self.headers, "If-Match": f'"{first["revision"]}"'},
        )
        self.assertEqual("stale", edited.get_json()["status"])
        overridden = self.client.patch(
            f"/api/v1/generation-segments/{first['id']}",
            json={"language": "pl", "voice": "alice"},
            headers={**self.headers, "If-Match": f'"{edited.get_json()["revision"]}"'},
        )
        self.assertEqual(200, overridden.status_code, overridden.get_json())
        self.assertEqual("pl", overridden.get_json()["language"])
        self.assertEqual("alice", overridden.get_json()["voice"])
        inherited = self.client.patch(
            f"/api/v1/generation-segments/{first['id']}",
            json={"language": None, "voice": None},
            headers={
                **self.headers,
                "If-Match": f'"{overridden.get_json()["revision"]}"',
            },
        )
        self.assertIsNone(inherited.get_json()["language"])
        self.assertIsNone(inherited.get_json()["voice"])
        with database.session() as session:
            take = session.query(AudioTake).one()
            self.assertEqual("stale", take.status)
        started = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={},
            headers=self.headers,
        )
        self.assertEqual(202, started.status_code, started.get_json())
        paused = self.client.post(
            f"/api/v1/generation-runs/{started.get_json()['id']}/pause",
            headers=self.headers,
        )
        self.assertEqual("pausing", paused.get_json()["status"])

    def test_generation_segment_filter_includes_active_verification_issues(self):
        record = self.create_session("audiobook")
        created = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={
                "segments": [
                    {"text": "Warning take."},
                    {"text": "Failed take."},
                    {"text": "Passing take."},
                ]
            },
            headers=self.headers,
        )
        self.assertEqual(201, created.status_code, created.get_json())
        listed = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-segments"
        ).get_json()["items"]
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            artifact_ownership = resolve_artifact_ownership(
                session, session_id=record["id"]
            )
            for index, verification_status in enumerate(
                ("warning", "failed", "passed")
            ):
                artifact = Artifact(
                    session_id=record["id"],
                    workspace_id=artifact_ownership.workspace_id,
                    project_id=artifact_ownership.project_id,
                    kind="audio",
                    role="generation_take",
                    relative_path=f"verification-{index}.wav",
                    metadata_json={
                        "audio_verification": {"status": verification_status}
                    },
                )
                session.add(artifact)
                session.flush()
                session.add(
                    AudioTake(
                        generation_segment_id=listed[index]["id"],
                        artifact_id=artifact.id,
                        kind="tts",
                        status="completed",
                        is_active=True,
                    )
                )
            older_artifact = Artifact(
                session_id=record["id"],
                workspace_id=artifact_ownership.workspace_id,
                project_id=artifact_ownership.project_id,
                kind="audio",
                role="generation_take",
                relative_path="older-failed.wav",
                metadata_json={"audio_verification": {"status": "failed"}},
            )
            session.add(older_artifact)
            session.flush()
            session.add(
                AudioTake(
                    generation_segment_id=listed[2]["id"],
                    artifact_id=older_artifact.id,
                    kind="tts",
                    status="completed",
                    is_active=False,
                )
            )

        first_page = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-segments"
            "?verification=issues&limit=1"
        )
        self.assertEqual(200, first_page.status_code, first_page.get_json())
        self.assertEqual(2, first_page.get_json()["total"])
        self.assertEqual(
            ["Warning take."], [item["text"] for item in first_page.get_json()["items"]]
        )
        self.assertEqual(1, first_page.get_json()["next_cursor"])

        second_page = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-segments"
            "?verification=issues&limit=1&cursor=1"
        )
        self.assertEqual(
            ["Failed take."], [item["text"] for item in second_page.get_json()["items"]]
        )
        self.assertIsNone(second_page.get_json()["next_cursor"])

        invalid = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-segments?verification=passed"
        )
        self.assertEqual(422, invalid.status_code, invalid.get_json())

    def test_artifact_context_exposes_textual_parent_for_comparison(self):
        record = self.create_session("audiobook")
        extension = self.app.extensions["pandrator"]
        paths = extension["paths"]
        artifacts = extension["artifacts"]
        source_path = paths.uploads / "raw-source.txt"
        source_path.write_text("Raw source text", encoding="utf-8")
        source = artifacts.register(
            source_path, kind="text", role="extracted_text", session_id=record["id"]
        )
        cleaned_path = paths.sessions / "cleaned-preview.txt"
        cleaned_path.write_text("Cleaned source text", encoding="utf-8")
        cleaned = artifacts.register(
            cleaned_path,
            kind="text",
            role="clean_text",
            session_id=record["id"],
            parent_ids=[source.id],
        )
        polished_path = paths.sessions / "polished-preview.txt"
        polished_path.write_text("Polished source text", encoding="utf-8")
        polished = artifacts.register(
            polished_path,
            kind="text",
            role="correction",
            session_id=record["id"],
            parent_ids=[cleaned.id],
        )
        with extension["database"].session() as session:
            usage_event = UsageEvent(
                session_id=record["id"],
                artifact_id=cleaned.id,
                stage="correction",
                provider_key="openai",
                model_id="demo",
                input_tokens=10,
                output_tokens=5,
                cost_usd=0.0012,
                cost_source="fixture",
                raw_usage_json={"commercial": True},
            )
            bind_usage_ownership(session, usage_event)
            session.add(usage_event)

        response = self.client.get(f"/api/v1/artifacts/{cleaned.id}/context")

        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual(cleaned.id, response.get_json()["artifact"]["id"])
        self.assertEqual(source.id, response.get_json()["parents"][0]["id"])
        self.assertEqual(polished.id, response.get_json()["children"][0]["id"])
        self.assertEqual(0.0012, response.get_json()["usage"]["total_cost_usd"])
        self.assertTrue(response.get_json()["usage"]["commercial"])

    def test_latest_generation_run_includes_its_worker_error(self):
        record = self.create_session("audiobook")
        self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={"segments": [{"text": "A failed synthesis."}]},
            headers=self.headers,
        )
        started = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={},
            headers=self.headers,
        ).get_json()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            run = session.get(GenerationRun, started["id"])
            job = session.get(Job, started["job_id"])
            run.status = "failed"
            job.status = "failed"
            job.progress = 0.42
            job.error_message = "The speech endpoint rejected the request."
        latest = self.client.get(
            f"/api/v1/generation-runs/{started['id']}"
        ).get_json()
        self.assertEqual("failed", latest["status"])
        self.assertEqual(0.42, latest["progress"])
        self.assertEqual(
            "The speech endpoint rejected the request.", latest["error_message"]
        )

    def test_segment_regeneration_creates_a_new_run_from_the_latest_failed_run(self):
        record = self.create_session("audiobook")
        self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={"segments": [{"text": "First."}, {"text": "Second."}]},
            headers=self.headers,
        )
        segments = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-segments"
        ).get_json()["items"]
        first = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={},
            headers=self.headers,
        ).get_json()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            session.get(GenerationRun, first["id"]).status = "failed"
            session.get(Job, first["job_id"]).status = "failed"

        retry = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={"operation": "regenerate", "segment_ids": [segments[1]["id"]]},
            headers=self.headers,
        )

        self.assertEqual(202, retry.status_code, retry.get_json())
        self.assertNotEqual(first["id"], retry.get_json()["id"])
        self.assertEqual(first["id"], retry.get_json()["source_generation_run_id"])
        self.assertFalse(retry.get_json()["reused_run"])
        self.assertNotEqual(first["job_id"], retry.get_json()["job_id"])
        self.assertEqual(
            2,
            len(
                self.client.get(
                    f"/api/v1/sessions/{record['id']}/generation-runs"
                ).get_json()["items"]
            ),
        )

    def test_regeneration_temporarily_pauses_then_requeues_active_source(self):
        record = self.create_session("audiobook")
        self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={"segments": [{"text": "First."}, {"text": "Second."}]},
            headers=self.headers,
        )
        segments = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-segments"
        ).get_json()["items"]
        source = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={},
            headers=self.headers,
        ).get_json()
        child = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={
                "operation": "regenerate",
                "segment_ids": [segments[0]["id"]],
                "generation_run_id": source["id"],
            },
            headers=self.headers,
        ).get_json()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            source_run = session.get(GenerationRun, source["id"])
            child_run = session.get(GenerationRun, child["id"])
            child_job = session.get(Job, child["job_id"])
            self.assertEqual("pausing", source_run.status)
            self.assertTrue(source_run.pause_requested)
            self.assertTrue(child_run.resume_source_on_completion)
            self.assertEqual(
                source["id"],
                child_job.payload_json["auto_resume_source_generation_run_id"],
            )
            source_run.status = "paused"

        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        resume_job_id = handlers._resume_generation_after_regeneration(
            child["id"],
            source["id"],
        )

        self.assertIsNotNone(resume_job_id)
        with database.session() as session:
            source_run = session.get(GenerationRun, source["id"])
            resume_job = session.get(Job, resume_job_id)
            self.assertEqual("queued", source_run.status)
            self.assertFalse(source_run.pause_requested)
            self.assertEqual(resume_job_id, source_run.job_id)
            self.assertEqual("resume", resume_job.payload_json["operation"])

    def test_explicit_pause_clears_pending_regeneration_auto_resume(self):
        record = self.create_session("audiobook")
        self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={"segments": [{"text": "First."}]},
            headers=self.headers,
        )
        segment = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-segments"
        ).get_json()["items"][0]
        source = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={},
            headers=self.headers,
        ).get_json()
        child = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={
                "operation": "regenerate",
                "segment_ids": [segment["id"]],
                "generation_run_id": source["id"],
            },
            headers=self.headers,
        ).get_json()

        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            # Exercise the boundary race: the source has acknowledged its
            # temporary pause while the one-segment child is itself pausing.
            # An explicit source pause must still revoke the child's ownership.
            session.get(GenerationRun, source["id"]).status = "paused"
            session.get(GenerationRun, child["id"]).status = "pausing"

        generation = self.app.extensions["pandrator"]["generation"]
        generation.request_pause(source["id"])

        with database.session() as session:
            source_run = session.get(GenerationRun, source["id"])
            child_run = session.get(GenerationRun, child["id"])
            child_job = session.get(Job, child["job_id"])
            self.assertEqual("paused", source_run.status)
            self.assertFalse(child_run.resume_source_on_completion)
            self.assertNotIn(
                "auto_resume_source_generation_run_id",
                child_job.payload_json,
            )

        handlers = self.app.extensions["pandrator"]["workflow_handlers"]
        self.assertIsNone(
            handlers._resume_generation_after_regeneration(
                child["id"],
                source["id"],
            )
        )
        with database.session() as session:
            self.assertEqual("paused", session.get(GenerationRun, source["id"]).status)

    def test_selected_alternate_settings_are_immutable_and_do_not_mutate_segments(
        self,
    ):
        record = self.create_session("audiobook")
        self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={
                "segments": [
                    {"text": "First.", "voice": "stored-first", "language": "de"},
                    {"text": "Second.", "voice": "stored-second", "language": "it"},
                    {
                        "text": "Keep this take.",
                        "voice": "stored-third",
                        "language": "es",
                    },
                ]
            },
            headers=self.headers,
        )
        segments = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-segments"
        ).get_json()["items"]
        source = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={
                "run_override": {
                    "tts": {"service": "XTTS", "model": "base", "casting_enabled": True},
                    "text": {"llm_tts_optimization": True},
                    "audio": {"sentence_silence_ms": 999},
                    "output": {"format": "mp3"},
                }
            },
            headers=self.headers,
        ).get_json()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            session.get(GenerationRun, source["id"]).status = "failed"
            session.get(Job, source["job_id"]).status = "failed"
            untouched = plan_blocks.block_by_id(session, segments[2]["id"])
            session.add(
                AudioTake(
                    generation_segment_id=untouched.id,
                    generation_run_id=source["id"],
                    kind="tts",
                    status="completed",
                    is_active=True,
                )
            )

        alternate = {
            "tts": {
                "service": "Chatterbox",
                "model": "chatterbox-alt",
                "voice": "alternate-reference",
                "language": "fr",
                "generation_prompt": "Warm, quiet delivery.",
                "chatterbox_exaggeration": 0.75,
            },
            "rvc": {"enabled": True, "model": "alternate-rvc", "pitch": 2},
        }
        retry = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={
                "operation": "regenerate",
                "segment_ids": [segments[0]["id"], segments[1]["id"]],
                "generation_run_id": source["id"],
                "selected_segment_override": alternate,
            },
            headers=self.headers,
        )

        self.assertEqual(202, retry.status_code, retry.get_json())
        self.assertEqual(source["id"], retry.get_json()["source_generation_run_id"])
        self.assertEqual(
            alternate,
            retry.get_json()["settings_snapshot"]["selected_segment_override"],
        )
        self.assertNotIn("text", retry.get_json()["settings_snapshot"])
        self.assertNotIn("audio", retry.get_json()["settings_snapshot"])
        self.assertNotIn("output", retry.get_json()["settings_snapshot"])
        with database.session() as session:
            run = session.get(GenerationRun, retry.get_json()["id"])
            self.assertEqual("Chatterbox", run.settings_snapshot_json["tts"]["service"])
            self.assertEqual(
                "chatterbox-alt", run.settings_snapshot_json["tts"]["model"]
            )
            self.assertEqual(
                "alternate-reference", run.settings_snapshot_json["tts"]["voice"]
            )
            self.assertEqual("fr", run.settings_snapshot_json["tts"]["language"])
            self.assertTrue(run.settings_snapshot_json["rvc"]["enabled"])
            persisted = list(
                session.scalars(
                    select(GenerationSegment)
                    .where(GenerationSegment.id.in_([item["id"] for item in segments]))
                    .order_by(GenerationSegment.ordinal)
                ).all()
            )
            self.assertEqual("stored-first", persisted[0].voice)
            self.assertEqual("de", persisted[0].language)
            self.assertEqual("stored-second", persisted[1].voice)
            self.assertEqual("it", persisted[1].language)
            untouched_take = session.scalar(
                select(AudioTake).where(
                    AudioTake.generation_segment_id == persisted[2].id
                )
            )
            self.assertIsNotNone(untouched_take)
            self.assertTrue(untouched_take.is_active)

    def test_full_generation_resolves_current_settings_after_an_earlier_run(self):
        record = self.create_session("audiobook")
        plan = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={"segments": [{"text": "Use the current preset."}]},
            headers=self.headers,
        )
        self.assertEqual(201, plan.status_code, plan.get_json())

        first_settings = self.client.put(
            f"/api/v1/sessions/{record['id']}/settings/tts",
            json={"value": {"service": "XTTS", "model": "first-preset"}},
            headers={**self.headers, "If-Match": '"0"'},
        )
        self.assertEqual(200, first_settings.status_code, first_settings.get_json())
        first = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={},
            headers=self.headers,
        )
        self.assertEqual(202, first.status_code, first.get_json())

        second_settings = self.client.put(
            f"/api/v1/sessions/{record['id']}/settings/tts",
            json={"value": {"service": "XTTS", "model": "second-preset"}},
            headers={**self.headers, "If-Match": '"1"'},
        )
        self.assertEqual(200, second_settings.status_code, second_settings.get_json())
        second = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={},
            headers=self.headers,
        )
        self.assertEqual(202, second.status_code, second.get_json())

        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            first_run = session.get(GenerationRun, first.get_json()["id"])
            second_run = session.get(GenerationRun, second.get_json()["id"])
            self.assertEqual(
                "first-preset", first_run.settings_snapshot_json["tts"]["model"]
            )
            self.assertEqual(
                "second-preset", second_run.settings_snapshot_json["tts"]["model"]
            )
            self.assertIsNone(first_run.source_generation_run_id)
            self.assertIsNone(second_run.source_generation_run_id)

    def test_generation_segments_are_scoped_to_the_selected_run_revision(self):
        record = self.create_session("audiobook")
        first_plan = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={
                "segments": [
                    {
                        "text": "Older plan text.",
                        "speaker": "Narrator A",
                    }
                ]
            },
            headers=self.headers,
        ).get_json()
        database = self.app.extensions["pandrator"]["database"]
        with database.session() as session:
            first_run = GenerationRun(
                session_id=record["id"],
                plan_revision_id=first_plan["active_revision_id"],
                sequence_number=1,
                operation="generate",
                status="failed",
            )
            session.add(first_run)
            session.flush()
            first_run_id = first_run.id
        second_plan = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={"segments": [{"text": "Current plan text."}]},
            headers=self.headers,
        ).get_json()
        with database.session() as session:
            second_run = GenerationRun(
                session_id=record["id"],
                plan_revision_id=second_plan["active_revision_id"],
                sequence_number=2,
                operation="generate",
                status="completed",
            )
            session.add(second_run)
            session.add(
                GenerationRun(
                    session_id=record["id"],
                    plan_revision_id=first_plan["active_revision_id"],
                    sequence_number=3,
                    operation="generate",
                    status="completed",
                )
            )
            session.flush()
            second_run_id = second_run.id

        old_payload = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-segments"
            f"?generation_run_id={first_run_id}"
        ).get_json()
        current_payload = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-segments"
            f"?generation_run_id={second_run_id}"
        ).get_json()

        self.assertEqual(
            first_plan["active_revision_id"], old_payload["plan_revision_id"]
        )
        self.assertEqual(
            ["Older plan text."], [item["text"] for item in old_payload["items"]]
        )
        self.assertEqual("Narrator A", old_payload["items"][0]["speaker"])
        self.assertEqual(
            second_plan["active_revision_id"], current_payload["plan_revision_id"]
        )
        self.assertEqual(
            ["Current plan text."], [item["text"] for item in current_payload["items"]]
        )

        retry = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={
                "operation": "regenerate",
                "segment_ids": [old_payload["items"][0]["id"]],
                "generation_run_id": first_run_id,
                "run_override": {"tts": {"model": "preset-two"}},
            },
            headers=self.headers,
        )
        self.assertEqual(202, retry.status_code, retry.get_json())
        self.assertNotEqual(first_run_id, retry.get_json()["id"])
        self.assertEqual(first_run_id, retry.get_json()["source_generation_run_id"])
        self.assertFalse(retry.get_json()["reused_run"])
        with database.session() as session:
            new_run = session.get(GenerationRun, retry.get_json()["id"])
            self.assertEqual(
                "preset-two", new_run.settings_snapshot_json["tts"]["model"]
            )

    def test_generation_runs_have_readable_labels_and_can_be_deleted_with_their_takes(
        self,
    ):
        record = self.create_session("audiobook")
        self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-plan",
            json={"segments": [{"text": "One narrated sentence."}]},
            headers=self.headers,
        )
        first = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={
                "run_override": {
                    "tts": {"service": "Kokoro", "model": "v1", "voice": "Ada"}
                }
            },
            headers=self.headers,
        ).get_json()
        second = self.client.post(
            f"/api/v1/sessions/{record['id']}/generation-runs",
            json={
                "operation": "rvc",
                "run_override": {"rvc": {"model": "narrator-v2"}},
            },
            headers=self.headers,
        ).get_json()
        database = self.app.extensions["pandrator"]["database"]
        paths = self.app.extensions["pandrator"]["paths"]
        take_path = paths.sessions / record["storage_key"] / "generation" / "first.wav"
        take_path.parent.mkdir(parents=True, exist_ok=True)
        take_path.write_bytes(b"test audio")
        artifact = self.app.extensions["pandrator"]["artifacts"].register(
            take_path,
            kind="audio",
            role="generation_take",
            session_id=record["id"],
        )
        with database.session() as session:
            session.get(GenerationRun, first["id"]).status = "completed"
            session.get(GenerationRun, second["id"]).status = "completed"
            session.get(Job, first["job_id"]).status = "succeeded"
            session.get(Job, second["job_id"]).status = "succeeded"
            segment = session.query(GenerationSegment).one()
            session.add(
                AudioTake(
                    generation_segment_id=segment.id,
                    generation_run_id=first["id"],
                    artifact_id=artifact.id,
                    kind="tts",
                    status="completed",
                    is_active=True,
                )
            )

        runs = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-runs"
        ).get_json()["items"]
        self.assertEqual([2, 1], [item["sequence_number"] for item in runs])
        self.assertEqual("Run 1: Kokoro · v1 · Ada", runs[1]["label"])
        self.assertIn("RVC narrator-v2", runs[0]["label"])
        self.assertEqual(1, runs[1]["take_count"])

        deleted = self.client.delete(
            f"/api/v1/generation-runs/{first['id']}", headers=self.headers
        )
        self.assertEqual(204, deleted.status_code)
        self.assertFalse(take_path.exists())
        remaining = self.client.get(
            f"/api/v1/sessions/{record['id']}/generation-runs"
        ).get_json()["items"]
        self.assertEqual([second["id"]], [item["id"] for item in remaining])
        with database.session() as session:
            self.assertEqual(0, session.query(AudioTake).count())
            self.assertIsNone(session.get(Artifact, artifact.id))

    def test_multiple_generation_take_artifacts_remain_current(self):
        record = self.create_session("audiobook")
        paths = self.app.extensions["pandrator"]["paths"]
        service = ArtifactService(self.app.extensions["pandrator"]["database"], paths)
        directory = paths.sessions / record["storage_key"] / "generation"
        directory.mkdir(parents=True, exist_ok=True)
        first = directory / "first.wav"
        second = directory / "second.wav"
        first.write_bytes(b"first")
        second.write_bytes(b"second")
        service.register(
            first, kind="audio", role="generation_take", session_id=record["id"]
        )
        service.register(
            second, kind="audio", role="generation_take", session_id=record["id"]
        )
        with self.app.extensions["pandrator"]["database"].session() as session:
            states = [
                item.state
                for item in session.query(Artifact)
                .filter(Artifact.role == "generation_take")
                .all()
            ]
        self.assertEqual(["current", "current"], states)


if __name__ == "__main__":
    unittest.main()
