import base64
import hashlib
import io
import json
import tempfile
import threading
import unittest
import warnings
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sqlalchemy import select
from sqlalchemy.exc import SAWarning

from pandrator.logic import tts_handler
from pandrator.web.accounts.execution_actor import HostActor, execution_actor_scope
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.api import create_app
from pandrator.web.artifacts import ArtifactService, sha256_file
from pandrator.web.auth import BootstrapTokenStore
from pandrator.web.database import Database
from pandrator.web.models import (
    Artifact,
    ArtifactEdge,
    Job,
    Voice,
    VoiceSample,
    WorkspaceSetting,
)
from pandrator.web.voice_library import BUNDLED_VOICE_KEY
from pandrator.web.workflow_handlers import WorkflowHandlers
from tests.web_test_support import prepare_web_test_data_root


def silent_wav() -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(b"\0\0" * 160)
    return output.getvalue()


def wav_of_seconds(seconds: int, sample_rate: int = 16000) -> bytes:
    output = io.BytesIO()
    with wave.open(output, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        handle.writeframes(b"\0\0" * seconds * sample_rate)
    return output.getvalue()


class VoiceLibraryApiTests(unittest.TestCase):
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

    def tearDown(self):
        self.app.extensions["pandrator"]["database"].dispose()
        self.temporary.cleanup()

    def test_recording_upload_queues_normalization_without_overwriting_input(self):
        voice = self.client.post(
            "/api/v1/voices",
            json={"name": "Narrator", "language": "en"},
            headers={"X-CSRF-Token": self.csrf},
        ).get_json()
        response = self.client.post(
            f"/api/v1/voices/{voice['id']}/samples",
            data={
                "file": (io.BytesIO(silent_wav()), "capture.wav"),
                "expected_revision": str(voice["revision"]),
            },
            content_type="multipart/form-data",
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json()["kind"], "voice.normalize_recording")

    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_long_voice_sample_is_refused_for_audio_cpp_in_seconds(self):
        from pandrator.web.voice_catalog import catalog_entries
        from pandrator.web.voice_library import voice_payload

        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                handler = WorkflowHandlers(database, paths)

                def normalized_sample(seconds: int, name: str) -> tuple[str, dict]:
                    with database.session() as session:
                        voice = Voice(
                            workspace_id=initial_personal_workspace(session).id,
                            name=name,
                            language="en",
                        )
                        session.add(voice)
                        session.flush()
                        voice_id = voice.id
                    source = paths.uploads / f"{name}.wav"
                    source.write_bytes(wav_of_seconds(seconds))
                    artifacts = ArtifactService(database, paths)
                    upload = artifacts.register(
                        source, kind="audio", role="recording_upload"
                    )
                    result = handler.normalize_voice_recording(
                        {
                            "voice_id": voice_id,
                            "source_artifact_id": upload.id,
                            "ffmpeg_executable": "ffmpeg",
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )
                    return voice_id, result

                good_id, _good_sample = normalized_sample(100, "Hundred seconds")
                linked = handler.publish_voice(
                    {
                        "voice_id": good_id,
                        "service_id": "audio_cpp",
                        "service": "audio.cpp",
                    },
                    lambda *_args: None,
                    threading.Event(),
                )
                self.assertTrue(linked["linked"])
                prepared = handler.prepare_audio_cpp_voice_reference(
                    {
                        "service": "audio_cpp",
                        "xtts_model": "qwen3_tts_1_7b_base_q8_0",
                        "speaker": linked["provider_voice_id"],
                    }
                )
                self.assertEqual("base64", prepared["audio_cpp_voice_ref"]["type"])

                long_id, long_sample = normalized_sample(120, "Long sample")
                service = {
                    "id": "audio_cpp",
                    "adapter": "audio_cpp",
                    "available": True,
                    "models": ["qwen3_tts_1_7b_base_q8_0"],
                    "model_catalog": [
                        {
                            "id": "qwen3_tts_1_7b_base_q8_0",
                            "voice_mode": "cloning",
                        }
                    ],
                }
                with database.session() as session:
                    voice = session.get(Voice, long_id)
                    payload = voice_payload(
                        session, paths, voice, workspace_id=voice.workspace_id
                    )
                entry = catalog_entries([payload], {"services": [service]}, [])[0]
                compatibility = entry["compatibility"][0]
                self.assertEqual("too_long", compatibility["status"])
                self.assertFalse(compatibility["prepared"])
                self.assertFalse(compatibility["ready"])

                with self.assertRaises(ValueError) as refused:
                    handler.publish_voice(
                        {
                            "voice_id": long_id,
                            "service_id": "audio_cpp",
                            "service": "audio.cpp",
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )
                message = str(refused.exception)
                self.assertIn("120", message)
                self.assertIn("109", message)
                self.assertNotIn("MiB", message)
                with database.session() as session:
                    voice = session.get(Voice, long_id)
                    self.assertNotIn(
                        "audio_cpp",
                        (voice.metadata_json or {}).get("providers", {}),
                    )

                # A sample linked before this check still shows its state and
                # is refused at use from the file itself.
                with database.session() as session:
                    voice = session.get(Voice, long_id)
                    metadata = dict(voice.metadata_json or {})
                    providers = dict(metadata.get("providers") or {})
                    providers["audio_cpp"] = {
                        "voice_id": "long-linked",
                        "provider_voice_id": "long-linked",
                        "status": "ready",
                        "resource_kind": "linked_reference",
                        "sample_id": long_sample["sample_id"],
                    }
                    metadata["providers"] = providers
                    voice.metadata_json = metadata
                    voice.revision += 1
                with database.session() as session:
                    voice = session.get(Voice, long_id)
                    payload = voice_payload(
                        session, paths, voice, workspace_id=voice.workspace_id
                    )
                entry = catalog_entries([payload], {"services": [service]}, [])[0]
                self.assertEqual("too_long", entry["compatibility"][0]["status"])
                with self.assertRaises(ValueError) as legacy:
                    handler.prepare_audio_cpp_voice_reference(
                        {
                            "service": "audio_cpp",
                            "xtts_model": "qwen3_tts_1_7b_base_q8_0",
                            "speaker": "long-linked",
                        }
                    )
                self.assertIn("120", str(legacy.exception))
                self.assertIn("109", str(legacy.exception))
            finally:
                database.dispose()

    def test_blank_transcript_review_is_refused(self):
        voice = self.client.post(
            "/api/v1/voices",
            json={"name": "Blank transcript", "language": "en"},
            headers={"X-CSRF-Token": self.csrf},
        ).get_json()
        extension = self.app.extensions["pandrator"]
        database = extension["database"]
        paths = extension["paths"]
        sample_path = paths.voices / voice["id"] / "sample.wav"
        sample_path.parent.mkdir(parents=True, exist_ok=True)
        sample_path.write_bytes(silent_wav())
        artifact = extension["artifacts"].register(
            sample_path, kind="audio", role="voice_sample"
        )
        with database.session() as session:
            sample = VoiceSample(
                workspace_id=initial_personal_workspace(session).id,
                voice_id=voice["id"],
                artifact_id=artifact.id,
            )
            session.add(sample)
            session.flush()
            sample_id = sample.id
        response = self.client.patch(
            f"/api/v1/voices/{voice['id']}/samples/{sample_id}/transcript",
            json={
                "transcript": "   ",
                "expected_voice_revision": voice["revision"],
            },
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(422, response.status_code)
        with database.session() as session:
            stored = session.get(VoiceSample, sample_id)
            self.assertFalse(stored.transcript_reviewed)
            self.assertIsNone(stored.transcript)

    def test_breeze_preview_promotion_queues_reviewed_design_payload(self):
        voice = self.client.post(
            "/api/v1/voices",
            json={"name": "Designed narrator", "language": "en"},
            headers={"X-CSRF-Token": self.csrf},
        ).get_json()
        extension = self.app.extensions["pandrator"]
        preview_path = extension["paths"].artifacts / "tts-previews" / "design.wav"
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        preview_path.write_bytes(silent_wav())
        preview = extension["artifacts"].register(
            preview_path,
            kind="audio",
            role="tts_voice_preview",
            metadata={
                "service_id": "audio.cpp",
                "model": "breeze_tts_2_q8_0",
                "voice": "",
                "language": "en",
                "generation_prompt": "Warm delivery.",
                "seed": 17,
                "preview_text": "Reviewed design words.",
                "generation_settings": {
                    "model": "breeze_tts_2_q8_0",
                    "api_key": "must not leave provenance",
                },
            },
        )
        response = self.client.post(
            f"/api/v1/voices/{voice['id']}/samples/from-preview",
            json={
                "artifact_id": preview.id,
                "transcript": "  Reviewed design words.  ",
                "language": " en ",
                "expected_voice_revision": voice["revision"],
            },
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(202, response.status_code, response.get_json())
        queued = response.get_json()
        self.assertEqual("voice.normalize_recording", queued["kind"])
        self.assertEqual(preview.id, queued["payload_json"]["source_artifact_id"])
        self.assertEqual(
            sha256_file(preview_path),
            queued["payload_json"]["source_artifact_sha256"],
        )
        self.assertEqual(
            "tts_voice_preview", queued["payload_json"]["source_artifact_role"]
        )
        self.assertEqual(
            "Reviewed design words.", queued["payload_json"]["reviewed_transcript"]
        )
        self.assertEqual("en", queued["payload_json"]["transcript_language"])
        provenance = queued["payload_json"]["sample_provenance"]
        self.assertEqual("generated_voice_design", provenance["source_kind"])
        self.assertEqual(17, provenance["seed"])
        self.assertNotIn("api_key", provenance["generation_settings"])
        with extension["database"].session() as session:
            job = session.get(Job, queued["id"])
            artifact = session.get(Artifact, preview.id)
            self.assertEqual([f"voice:{voice['id']}"], job.resource_keys_json)
            self.assertEqual("current", artifact.state)

    def test_qwen_voicedesign_preview_promotion_retains_reviewed_transcript_digest_and_provenance(
        self,
    ):
        voice = self.client.post(
            "/api/v1/voices",
            json={"name": "Qwen designed narrator", "language": "fr"},
            headers={"X-CSRF-Token": self.csrf},
        ).get_json()
        extension = self.app.extensions["pandrator"]
        preview_path = extension["paths"].artifacts / "tts-previews" / "qwen-design.wav"
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        preview_path.write_bytes(silent_wav())
        preview = extension["artifacts"].register(
            preview_path,
            kind="audio",
            role="tts_voice_preview",
            metadata={
                "service_id": "audio_cpp",
                "model": "qwen3_tts_1_7b_voicedesign_q8_0",
                "voice": "",
                "language": "fr",
                "generation_prompt": "Warm, intimate delivery.",
                "seed": 2**32 - 1,
                "preview_text": "Bonjour, voix conçue.",
                "generation_settings": {"model": "qwen3_tts_1_7b_voicedesign_q8_0"},
            },
        )

        response = self.client.post(
            f"/api/v1/voices/{voice['id']}/samples/from-preview",
            json={
                "artifact_id": preview.id,
                "transcript": "Bonjour, voix conçue.",
                "language": " fr ",
                "expected_voice_revision": voice["revision"],
            },
            headers={"X-CSRF-Token": self.csrf},
        )

        self.assertEqual(202, response.status_code, response.get_json())
        queued = response.get_json()["payload_json"]
        self.assertEqual("Bonjour, voix conçue.", queued["reviewed_transcript"])
        self.assertEqual("fr", queued["transcript_language"])
        self.assertEqual(sha256_file(preview_path), queued["source_artifact_sha256"])
        provenance = queued["sample_provenance"]
        self.assertEqual("qwen3_tts", provenance["model_family"])
        self.assertEqual("generated_voice_design", provenance["source_kind"])
        self.assertEqual(2**32 - 1, provenance["seed"])
        self.assertEqual("Bonjour, voix conçue.", provenance["transcript"])

    def test_qwen_voicedesign_preview_accepts_blank_voice_and_rejects_missing_prompt_before_job(
        self,
    ):
        extension = self.app.extensions["pandrator"]
        with extension["database"].session() as session:
            before = len(session.scalars(select(Job)).all())

        accepted = self.client.post(
            "/api/v1/services/tts/audio_cpp/preview",
            json={
                "text": "A Qwen design preview.",
                "model": "qwen3_tts_1_7b_voicedesign_q8_0",
                "voice": "",
                "language": "fr",
                "generation_prompt": "Warm, intimate delivery.",
                "seed": 2**32 - 1,
            },
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(202, accepted.status_code, accepted.get_json())
        accepted_settings = accepted.get_json()["payload_json"]["settings"]
        self.assertEqual("", accepted_settings["voice"])
        self.assertEqual("", accepted_settings["speaker"])
        self.assertEqual(2**32 - 1, accepted_settings["audio_cpp_seed"])

        rejected = self.client.post(
            "/api/v1/services/tts/audio_cpp/preview",
            json={
                "text": "A Qwen design preview.",
                "model": "qwen3_tts_1_7b_voicedesign_q8_0",
                "voice": "",
                "language": "fr",
            },
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(422, rejected.status_code, rejected.get_json())
        self.assertEqual("validation_error", rejected.get_json()["error"]["code"])
        with extension["database"].session() as session:
            after = len(session.scalars(select(Job)).all())
        self.assertEqual(before + 1, after)

    def test_breeze_preview_promotion_rejects_unapproved_artifacts_and_stale_revision(
        self,
    ):
        voice = self.client.post(
            "/api/v1/voices",
            json={"name": "Guarded design narrator"},
            headers={"X-CSRF-Token": self.csrf},
        ).get_json()
        extension = self.app.extensions["pandrator"]

        def register_preview(name, **metadata):
            path = extension["paths"].artifacts / "tts-previews" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(silent_wav())
            metadata.setdefault("preview_text", "Reviewed words.")
            return extension["artifacts"].register(
                path,
                kind="audio",
                role=metadata.pop("role", "tts_voice_preview"),
                metadata=metadata,
            )

        cases = (
            (
                {
                    "role": "voice_sample",
                    "service_id": "audio_cpp",
                    "model": "breeze_tts_2_q8_0",
                },
                "invalid_preview_artifact",
            ),
            (
                {"service_id": "kokoro", "model": "breeze_tts_2_q8_0"},
                "unsupported_preview_provider",
            ),
            (
                {"service_id": "audio_cpp", "model": "kokoro"},
                "unsupported_preview_model",
            ),
            (
                {
                    "service_id": "audio_cpp",
                    "model": "qwen3_tts_1_7b_base_q8_0",
                },
                "unsupported_preview_model",
            ),
        )
        for index, (metadata, code) in enumerate(cases):
            preview = register_preview(f"guard-{index}.wav", **metadata)
            response = self.client.post(
                f"/api/v1/voices/{voice['id']}/samples/from-preview",
                json={
                    "artifact_id": preview.id,
                    "transcript": "Reviewed words.",
                    "expected_voice_revision": voice["revision"],
                },
                headers={"X-CSRF-Token": self.csrf},
            )
            self.assertEqual(422, response.status_code, response.get_json())
            self.assertEqual(code, response.get_json()["error"]["code"])

        missing = self.client.post(
            f"/api/v1/voices/{voice['id']}/samples/from-preview",
            json={
                "artifact_id": "missing-preview",
                "transcript": "Reviewed words.",
                "expected_voice_revision": voice["revision"],
            },
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(404, missing.status_code)

        mismatch = register_preview(
            "mismatch.wav",
            service_id="audio_cpp",
            model="breeze_tts_2_q8_0",
            preview_text="The words Breeze actually read.",
        )
        mismatched_transcript = self.client.post(
            f"/api/v1/voices/{voice['id']}/samples/from-preview",
            json={
                "artifact_id": mismatch.id,
                "transcript": "Different words.",
                "expected_voice_revision": voice["revision"],
            },
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(422, mismatched_transcript.status_code)
        self.assertEqual(
            "preview_transcript_mismatch",
            mismatched_transcript.get_json()["error"]["code"],
        )

        good = register_preview(
            "unsafe.wav",
            service_id="audio_cpp",
            model="breeze_tts_2_q8_0",
            preview_text="Reviewed words.",
        )
        with extension["database"].session() as session:
            session.get(Artifact, good.id).relative_path = "../outside.wav"
        unsafe = self.client.post(
            f"/api/v1/voices/{voice['id']}/samples/from-preview",
            json={
                "artifact_id": good.id,
                "transcript": "Reviewed words.",
                "expected_voice_revision": voice["revision"],
            },
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(422, unsafe.status_code)
        self.assertEqual("unsafe_preview_artifact", unsafe.get_json()["error"]["code"])

        stale = self.client.post(
            f"/api/v1/voices/{voice['id']}/samples/from-preview",
            json={
                "artifact_id": good.id,
                "transcript": "Reviewed words.",
                "expected_voice_revision": voice["revision"] + 1,
            },
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(409, stale.status_code)
        self.assertEqual("revision_conflict", stale.get_json()["error"]["code"])

    def test_breeze_preview_promotion_accepts_external_audio_cpp_profile(self):
        voice = self.client.post(
            "/api/v1/voices",
            json={"name": "Externally designed narrator", "language": "en"},
            headers={"X-CSRF-Token": self.csrf},
        ).get_json()
        extension = self.app.extensions["pandrator"]
        preview_path = extension["paths"].artifacts / "tts-previews" / "external.wav"
        preview_path.parent.mkdir(parents=True, exist_ok=True)
        preview_path.write_bytes(silent_wav())
        preview = extension["artifacts"].register(
            preview_path,
            kind="audio",
            role="tts_voice_preview",
            metadata={
                "service_id": "audio-cpp-experimental",
                "service_adapter": "audio_cpp",
                "model": "breeze_tts_2_q8_0",
                "preview_text": "The external Breeze sample.",
            },
        )

        response = self.client.post(
            f"/api/v1/voices/{voice['id']}/samples/from-preview",
            json={
                "artifact_id": preview.id,
                "transcript": "The external Breeze sample.",
                "expected_voice_revision": voice["revision"],
            },
            headers={"X-CSRF-Token": self.csrf},
        )

        self.assertEqual(202, response.status_code, response.get_json())
        self.assertEqual(
            "audio_cpp_experimental",
            response.get_json()["payload_json"]["sample_provenance"]["service_id"],
        )

    def test_voice_list_seeds_bundled_reference_sample(self):
        voices = self.client.get("/api/v1/voices").get_json()["items"]
        bundled = next(
            item for item in voices if item["metadata_json"].get("bundled_voice")
        )
        samples = self.client.get(f"/api/v1/voices/{bundled['id']}/samples").get_json()[
            "items"
        ]
        self.assertEqual(bundled["name"], "Pandrator sample voice")
        self.assertEqual(len(samples), 1)
        self.assertTrue(samples[0]["transcript_reviewed"])

    def test_repeated_voice_list_does_not_reregister_an_unchanged_bundled_sample(self):
        self.assertEqual(200, self.client.get("/api/v1/voices").status_code)
        extension = self.app.extensions["pandrator"]
        database = extension["database"]
        with database.session() as session:
            voice = session.get(Voice, BUNDLED_VOICE_KEY)
            sample = session.scalar(
                select(VoiceSample).where(VoiceSample.voice_id == BUNDLED_VOICE_KEY)
            )
            artifact = session.get(Artifact, sample.artifact_id)
            before = (
                artifact.id,
                artifact.updated_at,
                artifact.state,
                artifact.content_hash,
                artifact.relative_path,
                dict(artifact.metadata_json),
                voice.updated_at,
                sample.id,
            )

        with mock.patch.object(
            extension["artifacts"],
            "register_in_session",
            wraps=extension["artifacts"].register_in_session,
        ) as register:
            response = self.client.get("/api/v1/voices")
        self.assertEqual(200, response.status_code)
        register.assert_not_called()

        with database.session() as session:
            voice = session.get(Voice, BUNDLED_VOICE_KEY)
            sample = session.get(VoiceSample, before[-1])
            artifact = session.get(Artifact, before[0])
            after = (
                artifact.id,
                artifact.updated_at,
                artifact.state,
                artifact.content_hash,
                artifact.relative_path,
                dict(artifact.metadata_json),
                voice.updated_at,
                sample.id,
            )
        self.assertEqual(before, after)

    def test_bundled_voice_recreates_a_missing_target_without_losing_its_sample(self):
        self.assertEqual(200, self.client.get("/api/v1/voices").status_code)
        extension = self.app.extensions["pandrator"]
        target = extension["paths"].voices / BUNDLED_VOICE_KEY / "sample.wav"
        source = (
            Path(__file__).resolve().parents[1]
            / "pandrator"
            / "web"
            / "sample_male_new.wav"
        )
        with extension["database"].session() as session:
            sample = session.scalar(
                select(VoiceSample).where(VoiceSample.voice_id == BUNDLED_VOICE_KEY)
            )
            sample_id = sample.id
            artifact_id = sample.artifact_id
        target.unlink()

        with mock.patch.object(
            extension["artifacts"],
            "register_in_session",
            wraps=extension["artifacts"].register_in_session,
        ) as register:
            response = self.client.get("/api/v1/voices")
        self.assertEqual(200, response.status_code)
        register.assert_not_called()
        self.assertEqual(source.read_bytes(), target.read_bytes())
        with extension["database"].session() as session:
            self.assertIsNotNone(session.get(VoiceSample, sample_id))
            self.assertIsNotNone(session.get(Artifact, artifact_id))

    def test_bundled_voice_repairs_a_missing_artifact_registration(self):
        self.assertEqual(200, self.client.get("/api/v1/voices").status_code)
        extension = self.app.extensions["pandrator"]
        database = extension["database"]
        with database.session() as session:
            sample = session.scalar(
                select(VoiceSample).where(VoiceSample.voice_id == BUNDLED_VOICE_KEY)
            )
            old_artifact_id = sample.artifact_id
            session.delete(sample)
            session.delete(session.get(Artifact, old_artifact_id))

        with mock.patch.object(
            extension["artifacts"],
            "register_in_session",
            wraps=extension["artifacts"].register_in_session,
        ) as register:
            response = self.client.get("/api/v1/voices")
        self.assertEqual(200, response.status_code)
        register.assert_called_once()
        with database.session() as session:
            sample = session.scalar(
                select(VoiceSample).where(VoiceSample.voice_id == BUNDLED_VOICE_KEY)
            )
            self.assertIsNotNone(sample)
            self.assertNotEqual(old_artifact_id, sample.artifact_id)
            artifact = session.get(Artifact, sample.artifact_id)
            self.assertEqual("current", artifact.state)
            self.assertEqual("audio", artifact.kind)
            self.assertEqual("voice_sample", artifact.role)
            self.assertTrue(sample.transcript_reviewed)

    def test_bundled_voice_reregisters_an_externally_changed_target(self):
        self.assertEqual(200, self.client.get("/api/v1/voices").status_code)
        extension = self.app.extensions["pandrator"]
        target = extension["paths"].voices / BUNDLED_VOICE_KEY / "sample.wav"
        target.write_bytes(silent_wav() + b"external change")

        with mock.patch.object(
            extension["artifacts"],
            "register_in_session",
            wraps=extension["artifacts"].register_in_session,
        ) as register:
            response = self.client.get("/api/v1/voices")
        self.assertEqual(200, response.status_code)
        register.assert_called_once()
        with extension["database"].session() as session:
            sample = session.scalar(
                select(VoiceSample).where(VoiceSample.voice_id == BUNDLED_VOICE_KEY)
            )
            artifact = session.get(Artifact, sample.artifact_id)
            self.assertEqual(sha256_file(target), artifact.content_hash)
            self.assertEqual("current", artifact.state)

    def test_provider_publish_requires_sample_then_queues_exact_service(self):
        voice = self.client.post(
            "/api/v1/voices",
            json={"name": "Qwen narrator", "language": "en"},
            headers={"X-CSRF-Token": self.csrf},
        ).get_json()
        missing = self.client.post(
            f"/api/v1/voices/{voice['id']}/providers/kobold_qwen",
            headers={
                "X-CSRF-Token": self.csrf,
                "If-Match": f'"{voice["revision"]}"',
            },
        )
        self.assertEqual(missing.status_code, 422)

        extension = self.app.extensions["pandrator"]
        sample_path = extension["paths"].voices / voice["id"] / "sample.wav"
        sample_path.parent.mkdir(parents=True, exist_ok=True)
        sample_path.write_bytes(silent_wav())
        artifact = extension["artifacts"].register(
            sample_path, kind="audio", role="voice_sample"
        )
        with extension["database"].session() as session:
            session.add(
                VoiceSample(
                    workspace_id=initial_personal_workspace(session).id,
                    voice_id=voice["id"],
                    artifact_id=artifact.id,
                )
            )

        response = self.client.post(
            f"/api/v1/voices/{voice['id']}/providers/kobold_qwen",
            headers={
                "X-CSRF-Token": self.csrf,
                "If-Match": f'"{voice["revision"]}"',
            },
        )
        self.assertEqual(response.status_code, 202, response.get_json())
        job = response.get_json()
        self.assertEqual(job["kind"], "voice.publish")
        self.assertEqual(job["payload_json"]["service_id"], "kobold_qwen")
        self.assertEqual(job["payload_json"]["service"], "Qwen3 TTS")
        self.assertNotIn("base_url", job["payload_json"])

    def test_fish_publish_requires_a_reviewed_transcript(self):
        voice = self.client.post(
            "/api/v1/voices",
            json={"name": "Fish narrator", "language": "en"},
            headers={"X-CSRF-Token": self.csrf},
        ).get_json()
        extension = self.app.extensions["pandrator"]
        sample_path = extension["paths"].voices / voice["id"] / "sample.wav"
        sample_path.parent.mkdir(parents=True, exist_ok=True)
        sample_path.write_bytes(silent_wav())
        artifact = extension["artifacts"].register(
            sample_path, kind="audio", role="voice_sample"
        )
        with extension["database"].session() as session:
            sample = VoiceSample(
                workspace_id=initial_personal_workspace(session).id,
                voice_id=voice["id"],
                artifact_id=artifact.id,
            )
            session.add(sample)
            session.flush()
            sample_id = sample.id

        missing_review = self.client.post(
            f"/api/v1/voices/{voice['id']}/providers/fishs2",
            headers={
                "X-CSRF-Token": self.csrf,
                "If-Match": f'"{voice["revision"]}"',
            },
        )
        self.assertEqual(422, missing_review.status_code)
        self.assertEqual(
            "reviewed_transcript_required",
            missing_review.get_json()["error"]["code"],
        )

        reviewed = self.client.patch(
            f"/api/v1/voices/{voice['id']}/samples/{sample_id}/transcript",
            json={
                "transcript": "A reviewed Fish reference.",
                "language": "en",
                "expected_voice_revision": voice["revision"],
            },
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(200, reviewed.status_code, reviewed.get_json())
        queued = self.client.post(
            f"/api/v1/voices/{voice['id']}/providers/fishs2",
            headers={
                "X-CSRF-Token": self.csrf,
                "If-Match": f'"{reviewed.get_json()["voice_revision"]}"',
            },
        )
        self.assertEqual(202, queued.status_code, queued.get_json())

    def test_owned_provider_copy_can_be_queued_for_removal(self):
        extension = self.app.extensions["pandrator"]
        with extension["database"].session() as session:
            voice = Voice(
                workspace_id=initial_personal_workspace(session).id,
                name="Managed narrator",
                metadata_json={
                    "providers": {
                        "kobold_qwen": {
                            "voice_id": "pandrator-managed-123",
                            "status": "ready",
                            "managed_by": "pandrator",
                            "endpoint_fingerprint": "recorded-by-upload",
                        }
                    }
                },
            )
            session.add(voice)
            session.flush()
            voice_id = voice.id
            revision = voice.revision

        queued = self.client.delete(
            f"/api/v1/voices/{voice_id}/providers/kobold_qwen",
            headers={
                "X-CSRF-Token": self.csrf,
                "If-Match": f'"{revision}"',
            },
        )
        self.assertEqual(202, queued.status_code, queued.get_json())
        job = queued.get_json()
        self.assertEqual("voice.unpublish", job["kind"])
        self.assertEqual(revision, job["payload_json"]["expected_voice_revision"])
        blocked_local_delete = self.client.delete(
            f"/api/v1/voices/{voice_id}",
            headers={
                "X-CSRF-Token": self.csrf,
                "If-Match": f'"{revision}"',
            },
        )
        self.assertEqual(409, blocked_local_delete.status_code)
        self.assertEqual("voice_busy", blocked_local_delete.get_json()["error"]["code"])

    def test_legacy_provider_copy_is_not_deleted_without_ownership_proof(self):
        extension = self.app.extensions["pandrator"]
        with extension["database"].session() as session:
            voice = Voice(
                workspace_id=initial_personal_workspace(session).id,
                name="Legacy narrator",
                metadata_json={
                    "providers": {
                        "kobold_qwen": {
                            "voice_id": "Legacy narrator",
                            "status": "ready",
                        }
                    }
                },
            )
            session.add(voice)
            session.flush()
            voice_id = voice.id
            revision = voice.revision

        response = self.client.delete(
            f"/api/v1/voices/{voice_id}/providers/kobold_qwen",
            headers={
                "X-CSRF-Token": self.csrf,
                "If-Match": f'"{revision}"',
            },
        )
        self.assertEqual(409, response.status_code)
        self.assertEqual("legacy_registration", response.get_json()["error"]["code"])

    def _historical_shared_voice_samples(self):
        # Repeated promotion before UUID output paths created distinct sample
        # rows for the same managed artifact. Preserve that historical shape.
        extension = self.app.extensions["pandrator"]
        with extension["database"].session() as session:
            voice = Voice(
                workspace_id=initial_personal_workspace(session).id,
                name="Historical shared samples",
                language="en",
            )
            session.add(voice)
            session.flush()
            voice_id = voice.id
        path = extension["paths"].voices / voice_id / "sample-historical.wav"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(silent_wav())
        artifact = extension["artifacts"].register(
            path, kind="audio", role="voice_sample", metadata={"historical": True}
        )
        transcript_path = path.with_suffix(".txt")
        transcript_path.write_text("Shared reference transcript", encoding="utf-8")
        descendant = extension["artifacts"].register(
            transcript_path, kind="text", role="voice_transcription",
            parent_ids=[artifact.id],
        )
        with extension["database"].session() as session:
            samples = [
                VoiceSample(
                    workspace_id=initial_personal_workspace(session).id,
                    voice_id=voice_id,
                    artifact_id=artifact.id,
                )
                for _ in range(2)
            ]
            session.add_all(samples)
            session.flush()
            sample_ids = [sample.id for sample in samples]
        return voice_id, sample_ids, artifact, descendant, path

    def test_retiring_one_historical_shared_sample_preserves_remaining_reference(self):
        voice_id, sample_ids, artifact, descendant, path = self._historical_shared_voice_samples()
        original = path.read_bytes()
        response = self.client.delete(
            f"/api/v1/voices/{voice_id}/samples/{sample_ids[0]}",
            headers={"X-CSRF-Token": self.csrf, "If-Match": '"1"'},
        )
        self.assertEqual(200, response.status_code, response.get_json())
        remaining = self.client.get(f"/api/v1/voices/{voice_id}/samples").get_json()["items"]
        self.assertEqual([sample_ids[1]], [sample["id"] for sample in remaining])
        self.assertTrue(remaining[0]["available"])
        extension = self.app.extensions["pandrator"]
        with extension["database"].session() as session:
            shared = session.get(Artifact, artifact.id)
            self.assertEqual("current", shared.state)
            self.assertEqual(artifact.metadata_json, shared.metadata_json)
            self.assertEqual("current", session.get(Artifact, descendant.id).state)
        self.assertEqual(original, path.read_bytes())

        final = self.client.delete(
            f"/api/v1/voices/{voice_id}/samples/{sample_ids[1]}",
            headers={"X-CSRF-Token": self.csrf, "If-Match": '"2"'},
        )
        self.assertEqual(200, final.status_code, final.get_json())
        with extension["database"].session() as session:
            self.assertEqual("deleted", session.get(Artifact, artifact.id).state)
            self.assertEqual("stale", session.get(Artifact, descendant.id).state)
        self.assertFalse(path.exists())

    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_replacing_one_historical_shared_sample_preserves_other_sample(self):
        voice_id, sample_ids, artifact, descendant, path = self._historical_shared_voice_samples()
        original = path.read_bytes()
        extension = self.app.extensions["pandrator"]
        source_path = extension["paths"].uploads / "replacement.wav"
        source_path.write_bytes(silent_wav())
        source = extension["artifacts"].register(source_path, kind="audio", role="recording_upload")

        def normalize(command, **_kwargs):
            Path(command[-1]).write_bytes(source_path.read_bytes())

        with mock.patch("pandrator.web.workflow_handlers.subprocess.run", side_effect=normalize):
            result = extension["workflow_handlers"].normalize_voice_recording(
                {"voice_id": voice_id, "source_artifact_id": source.id,
                 "replace_sample_id": sample_ids[0], "expected_voice_revision": 1},
                lambda *_: None, threading.Event(),
            )
        self.assertEqual(sample_ids[0], result["sample_id"])
        self.assertNotEqual(artifact.id, result["artifact_id"])
        remaining = self.client.get(f"/api/v1/voices/{voice_id}/samples").get_json()["items"]
        self.assertEqual(2, len(remaining))
        self.assertTrue(all(sample["available"] for sample in remaining))
        with extension["database"].session() as session:
            self.assertEqual(artifact.id, session.get(VoiceSample, sample_ids[1]).artifact_id)
            self.assertEqual("current", session.get(Artifact, artifact.id).state)
            self.assertEqual("current", session.get(Artifact, descendant.id).state)
        self.assertEqual(original, path.read_bytes())

    def test_deleting_voice_retires_final_historical_shared_sample(self):
        voice_id, _sample_ids, artifact, descendant, path = self._historical_shared_voice_samples()
        with warnings.catch_warnings():
            warnings.simplefilter("error", SAWarning)
            response = self.client.delete(
                f"/api/v1/voices/{voice_id}",
                headers={"X-CSRF-Token": self.csrf, "If-Match": '"1"'},
            )
        self.assertEqual(204, response.status_code)
        with self.app.extensions["pandrator"]["database"].session() as session:
            self.assertIsNone(session.get(Voice, voice_id))
            self.assertEqual("deleted", session.get(Artifact, artifact.id).state)
            self.assertEqual("stale", session.get(Artifact, descendant.id).state)
        self.assertFalse(path.exists())

    def test_voice_and_sample_lifecycle_is_revisioned_and_cleans_managed_files(self):
        voice = self.client.post(
            "/api/v1/voices",
            json={"name": "Editable narrator", "language": "en"},
            headers={"X-CSRF-Token": self.csrf},
        ).get_json()
        missing_precondition = self.client.patch(
            f"/api/v1/voices/{voice['id']}",
            json={"description": "Updated"},
            headers={"X-CSRF-Token": self.csrf},
        )
        self.assertEqual(428, missing_precondition.status_code)

        extension = self.app.extensions["pandrator"]
        sample_path = extension["paths"].voices / voice["id"] / "sample.wav"
        sample_path.parent.mkdir(parents=True, exist_ok=True)
        sample_path.write_bytes(silent_wav())
        artifact = extension["artifacts"].register(
            sample_path,
            kind="audio",
            role="voice_sample",
        )
        with extension["database"].session() as session:
            sample = VoiceSample(
                workspace_id=initial_personal_workspace(session).id,
                voice_id=voice["id"],
                artifact_id=artifact.id,
            )
            session.add(sample)
            session.flush()
            sample_id = sample.id

        listed = self.client.get(f"/api/v1/voices/{voice['id']}/samples").get_json()[
            "items"
        ]
        self.assertTrue(listed[0]["available"])
        sample_path.unlink()
        missing = self.client.get(f"/api/v1/voices/{voice['id']}/samples").get_json()[
            "items"
        ]
        self.assertEqual("missing", missing[0]["file_status"])

        replacement = self.client.post(
            f"/api/v1/voices/{voice['id']}/samples/{sample_id}/replace",
            data={"file": (io.BytesIO(silent_wav()), "replacement.wav")},
            content_type="multipart/form-data",
            headers={"X-CSRF-Token": self.csrf, "If-Match": '"1"'},
        )
        self.assertEqual(202, replacement.status_code, replacement.get_json())
        self.assertEqual(
            sample_id,
            replacement.get_json()["payload_json"]["replace_sample_id"],
        )

        deleted = self.client.delete(
            f"/api/v1/voices/{voice['id']}/samples/{sample_id}",
            headers={"X-CSRF-Token": self.csrf, "If-Match": '"1"'},
        )
        self.assertEqual(200, deleted.status_code, deleted.get_json())
        self.assertEqual(2, deleted.get_json()["voice_revision"])
        with extension["database"].session() as session:
            self.assertIsNone(session.get(VoiceSample, sample_id))
            self.assertEqual("deleted", session.get(Artifact, artifact.id).state)

        updated = self.client.patch(
            f"/api/v1/voices/{voice['id']}",
            json={"name": "Renamed narrator", "description": "Updated"},
            headers={"X-CSRF-Token": self.csrf, "If-Match": '"2"'},
        )
        self.assertEqual(200, updated.status_code, updated.get_json())
        self.assertEqual(3, updated.get_json()["revision"])
        self.assertEqual("Renamed narrator", updated.get_json()["name"])

        busy_delete = self.client.delete(
            f"/api/v1/voices/{voice['id']}",
            headers={"X-CSRF-Token": self.csrf, "If-Match": '"3"'},
        )
        self.assertEqual(409, busy_delete.status_code)
        self.assertEqual("voice_busy", busy_delete.get_json()["error"]["code"])

        replacement_job = extension["jobs"].request_cancel(replacement.get_json()["id"])
        self.assertEqual("canceled", replacement_job.status)

        removed = self.client.delete(
            f"/api/v1/voices/{voice['id']}",
            headers={"X-CSRF-Token": self.csrf, "If-Match": '"3"'},
        )
        self.assertEqual(204, removed.status_code)

    def test_bundled_voice_and_sample_are_protected(self):
        bundled = next(
            item
            for item in self.client.get("/api/v1/voices").get_json()["items"]
            if item["bundled"]
        )
        sample = self.client.get(f"/api/v1/voices/{bundled['id']}/samples").get_json()[
            "items"
        ][0]

        voice_delete = self.client.delete(
            f"/api/v1/voices/{bundled['id']}",
            headers={
                "X-CSRF-Token": self.csrf,
                "If-Match": f'"{bundled["revision"]}"',
            },
        )
        sample_delete = self.client.delete(
            f"/api/v1/voices/{bundled['id']}/samples/{sample['id']}",
            headers={
                "X-CSRF-Token": self.csrf,
                "If-Match": f'"{bundled["revision"]}"',
            },
        )
        self.assertEqual(409, voice_delete.status_code)
        self.assertEqual(409, sample_delete.status_code)


class VoiceNormalizationTests(unittest.TestCase):
    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_ffmpeg_normalization_registers_a_new_pcm_sample(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                with database.session() as session:
                    voice = Voice(
                        workspace_id=initial_personal_workspace(session).id,
                        name="Reference",
                        language="en",
                    )
                    session.add(voice)
                    session.flush()
                    voice_id = voice.id
                source = paths.uploads / "reference.wav"
                source.write_bytes(silent_wav())
                artifacts = ArtifactService(database, paths)
                upload = artifacts.register(
                    source, kind="audio", role="recording_upload"
                )
                result = WorkflowHandlers(database, paths).normalize_voice_recording(
                    {
                        "voice_id": voice_id,
                        "source_artifact_id": upload.id,
                        "ffmpeg_executable": "ffmpeg",
                    },
                    lambda *_args: None,
                    threading.Event(),
                )
                artifact, output = artifacts.resolve(result["artifact_id"])
                self.assertEqual(artifact.role, "voice_sample")
                self.assertTrue(output.is_file())
                self.assertNotEqual(output, source)
                with database.session() as session:
                    sample = session.scalar(
                        select(VoiceSample).where(VoiceSample.id == result["sample_id"])
                    )
                    self.assertEqual(sample.voice_id, voice_id)
            finally:
                database.dispose()

    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_design_normalization_stores_reviewed_transcript_and_provenance(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                with database.session() as session:
                    voice = Voice(
                        workspace_id=initial_personal_workspace(session).id,
                        name="Designed reference",
                        language="en",
                    )
                    session.add(voice)
                    session.flush()
                    voice_id = voice.id
                source = paths.artifacts / "tts-previews" / "breeze.wav"
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(silent_wav())
                artifacts = ArtifactService(database, paths)
                preview = artifacts.register(
                    source,
                    kind="audio",
                    role="tts_voice_preview",
                    metadata={
                        "service_id": "audio_cpp",
                        "model": "breeze_tts_2_q8_0",
                    },
                )
                result = WorkflowHandlers(database, paths).normalize_voice_recording(
                    {
                        "voice_id": voice_id,
                        "source_artifact_id": preview.id,
                        "expected_voice_revision": 1,
                        "source_artifact_sha256": preview.content_hash,
                        "source_artifact_role": "tts_voice_preview",
                        "reviewed_transcript": "  Designed words.  ",
                        "transcript_language": " en ",
                        "sample_provenance": {
                            "source_kind": "generated_voice_design",
                            "source_preview_artifact_id": preview.id,
                            "generation_prompt": "Warm delivery.",
                            "seed": 17,
                            "api_key": "must not persist",
                        },
                        "ffmpeg_executable": "ffmpeg",
                    },
                    lambda *_args: None,
                    threading.Event(),
                )
                with database.session() as session:
                    sample = session.get(VoiceSample, result["sample_id"])
                    artifact = session.get(Artifact, result["artifact_id"])
                    voice = session.get(Voice, voice_id)
                    parent = session.scalar(
                        select(ArtifactEdge).where(
                            ArtifactEdge.child_artifact_id == artifact.id,
                            ArtifactEdge.parent_artifact_id == preview.id,
                        )
                    )
                    self.assertEqual("Designed words.", sample.transcript)
                    self.assertEqual("en", sample.transcript_language)
                    self.assertTrue(sample.transcript_reviewed)
                    self.assertEqual(2, voice.revision)
                    self.assertIsNotNone(parent)
                    self.assertEqual(
                        "generated_voice_design",
                        artifact.metadata_json["sample_provenance"]["source_kind"],
                    )
                    self.assertNotIn(
                        "api_key", artifact.metadata_json["sample_provenance"]
                    )
            finally:
                database.dispose()

    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_design_normalization_rejects_audio_changed_after_review(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                with database.session() as session:
                    voice = Voice(
                        workspace_id=initial_personal_workspace(session).id,
                        name="Changed design",
                        language="en",
                    )
                    session.add(voice)
                    session.flush()
                    voice_id = voice.id
                source = paths.artifacts / "tts-previews" / "changed.wav"
                source.parent.mkdir(parents=True, exist_ok=True)
                source.write_bytes(silent_wav())
                preview = ArtifactService(database, paths).register(
                    source,
                    kind="audio",
                    role="tts_voice_preview",
                )
                reviewed_hash = preview.content_hash
                source.write_bytes(silent_wav() + b"changed")

                with self.assertRaisesRegex(ValueError, "changed before"):
                    WorkflowHandlers(database, paths).normalize_voice_recording(
                        {
                            "voice_id": voice_id,
                            "source_artifact_id": preview.id,
                            "source_artifact_sha256": reviewed_hash,
                            "source_artifact_role": "tts_voice_preview",
                            "expected_voice_revision": 1,
                            "reviewed_transcript": "Reviewed words.",
                            "ffmpeg_executable": "ffmpeg",
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )
                with database.session() as session:
                    self.assertEqual(
                        [],
                        list(
                            session.scalars(
                                select(VoiceSample).where(
                                    VoiceSample.voice_id == voice_id
                                )
                            )
                        ),
                    )
            finally:
                database.dispose()

    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_replacement_is_atomic_stales_provider_and_removes_old_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                with database.session() as session:
                    voice = Voice(
                        workspace_id=initial_personal_workspace(session).id,
                        name="Replaceable",
                        language="en",
                        metadata_json={
                            "providers": {
                                "kobold_qwen": {
                                    "voice_id": "Replaceable",
                                    "status": "ready",
                                }
                            }
                        },
                    )
                    session.add(voice)
                    session.flush()
                    voice_id = voice.id
                artifacts = ArtifactService(database, paths)
                old_path = paths.voices / voice_id / "old.wav"
                old_path.parent.mkdir(parents=True)
                old_path.write_bytes(silent_wav())
                old_artifact = artifacts.register(
                    old_path,
                    kind="audio",
                    role="voice_sample",
                )
                with database.session() as session:
                    sample = VoiceSample(
                        workspace_id=initial_personal_workspace(session).id,
                        voice_id=voice_id,
                        artifact_id=old_artifact.id,
                        transcript="Old words.",
                        transcript_reviewed=True,
                    )
                    session.add(sample)
                    session.flush()
                    sample_id = sample.id
                source_path = paths.uploads / "replacement.wav"
                source_path.write_bytes(silent_wav())
                source = artifacts.register(
                    source_path,
                    kind="audio",
                    role="recording_upload",
                )

                result = WorkflowHandlers(database, paths).normalize_voice_recording(
                    {
                        "voice_id": voice_id,
                        "replace_sample_id": sample_id,
                        "source_artifact_id": source.id,
                        "expected_voice_revision": 1,
                        "ffmpeg_executable": "ffmpeg",
                    },
                    lambda *_args: None,
                    threading.Event(),
                )

                self.assertTrue(result["replaced"])
                self.assertEqual(sample_id, result["sample_id"])
                self.assertFalse(old_path.exists())
                with database.session() as session:
                    sample = session.get(VoiceSample, sample_id)
                    voice = session.get(Voice, voice_id)
                    self.assertNotEqual(old_artifact.id, sample.artifact_id)
                    self.assertFalse(sample.transcript_reviewed)
                    self.assertIsNone(sample.transcript)
                    self.assertEqual(2, voice.revision)
                    self.assertEqual(
                        "stale",
                        voice.metadata_json["providers"]["kobold_qwen"]["status"],
                    )
            finally:
                database.dispose()


class InstallerAsrPreferenceTests(unittest.TestCase):
    def test_existing_explicit_stt_default_survives_installer_preferences(self):
        with tempfile.TemporaryDirectory() as directory:
            prepare_web_test_data_root(directory)
            Path(directory, "config.json").write_text(json.dumps({"crispasr_engine": "parakeet-tdt-0.6b-v3", "crispasr_model_quantization": "q4_k"}), encoding="utf-8")
            existing = {"stt_engine": "whisper", "stt_model_quantization": "q5_0"}
            first_app = create_app(data_root=directory, testing=True)
            database = first_app.extensions["pandrator"]["database"]
            with database.session() as session:
                workspace_id = initial_personal_workspace(session).id
                session.get(WorkspaceSetting, (workspace_id, "defaults.stt")).value_json = existing
            database.dispose()
            app = create_app(data_root=directory, testing=True)
            database = app.extensions["pandrator"]["database"]
            try:
                with database.session() as session:
                    workspace_id = initial_personal_workspace(session).id
                    self.assertEqual(
                        existing,
                        session.get(WorkspaceSetting, (workspace_id, "defaults.stt")).value_json,
                    )
            finally:
                database.dispose()

    def test_installer_preference_is_reported_separately_from_auto_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "config.json").write_text(
                json.dumps(
                    {
                        "crispasr_engine": "parakeet-tdt-0.6b-v3",
                        "crispasr_model_quantization": "q4_k",
                    }
                ),
                encoding="utf-8",
            )
            prepare_web_test_data_root(directory)
            bootstrap = BootstrapTokenStore()
            token = bootstrap.issue()
            app = create_app(
                data_root=directory, testing=True, bootstrap_tokens=bootstrap
            )
            database = app.extensions["pandrator"]["database"]
            try:
                with database.session() as session:
                    workspace_id = initial_personal_workspace(session).id
                    defaults = session.get(WorkspaceSetting, (workspace_id, "defaults.stt"))
                    self.assertEqual(defaults.value_json["stt_engine"], "auto")
                    self.assertEqual(
                        defaults.value_json["stt_model_quantization"], "q4_k"
                    )

                client = app.test_client()
                client.post("/api/v1/auth/bootstrap", json={"token": token})
                runtime = SimpleNamespace(
                    installed=True,
                    version="test",
                    executable="crispasr",
                    compute_backends=("cpu",),
                )
                with mock.patch(
                    "pandrator.web.capabilities.probe_crispasr_runtime",
                    return_value=runtime,
                ):
                    capabilities = client.get("/api/v1/capabilities").get_json()["stt"]
                self.assertEqual(capabilities["default_engine"], "auto")
                self.assertEqual(capabilities["installer_preferences"]["engine"], "parakeet")
                self.assertFalse(capabilities["models"]["parakeet"]["default"])
                self.assertTrue(capabilities["models"]["parakeet"]["installer_preferred"])
                self.assertFalse(capabilities["models"]["whisper"]["default"])
                self.assertTrue(capabilities["models"]["whisper"]["download_on_demand"])
            finally:
                database.dispose()

    def test_moss_installer_preference_defaults_to_q8_and_is_exposed_to_web(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, "config.json").write_text(
                json.dumps({"crispasr_engine": "moss-transcribe-diarize-0.9b"}),
                encoding="utf-8",
            )
            prepare_web_test_data_root(directory)
            bootstrap = BootstrapTokenStore()
            token = bootstrap.issue()
            app = create_app(
                data_root=directory, testing=True, bootstrap_tokens=bootstrap
            )
            database = app.extensions["pandrator"]["database"]
            try:
                with database.session() as session:
                    workspace_id = initial_personal_workspace(session).id
                    defaults = session.get(WorkspaceSetting, (workspace_id, "defaults.stt"))
                    self.assertEqual(defaults.value_json["stt_engine"], "auto")
                    self.assertEqual(
                        defaults.value_json["stt_model_quantization"], "q8_0"
                    )

                client = app.test_client()
                client.post("/api/v1/auth/bootstrap", json={"token": token})
                runtime = SimpleNamespace(
                    installed=True,
                    version="test",
                    executable="crispasr",
                    compute_backends=("vulkan", "cpu"),
                )
                with mock.patch(
                    "pandrator.web.capabilities.probe_crispasr_runtime",
                    return_value=runtime,
                ):
                    payload = client.get("/api/v1/capabilities").get_json()
                    capabilities = payload["stt"]
                self.assertEqual(capabilities["default_engine"], "auto")
                self.assertEqual(capabilities["installer_preferences"]["engine"], "moss")
                self.assertEqual(capabilities["default_model_quantization"], "q8_0")
                self.assertEqual(
                    capabilities["models"]["moss"]["diarization"], "native"
                )
                self.assertEqual(capabilities["models"]["moss"]["word_timing"], "ctc")
                for engine in ("whisper", "parakeet", "qwen3"):
                    self.assertEqual(
                        capabilities["models"][engine]["diarization"],
                        "optional-external",
                    )
                from pandrator.logic.source_media import (
                    AUDIO_SOURCE_EXTENSIONS,
                    VIDEO_SOURCE_EXTENSIONS,
                )

                self.assertEqual(
                    set(payload["source_types"]["video"]),
                    set(VIDEO_SOURCE_EXTENSIONS),
                )
                self.assertEqual(
                    set(payload["source_types"]["audio"]),
                    set(AUDIO_SOURCE_EXTENSIONS),
                )
                self.assertEqual(
                    payload["stt_language_aliases"]["azure"],
                    {"no": "nb", "tl": "fil"},
                )
            finally:
                database.dispose()


class VoiceProviderPublishTests(unittest.TestCase):
    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_audio_cpp_publish_links_local_sample_and_unpublish_never_calls_remote(
        self,
    ):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                with database.session() as session:
                    voice = Voice(
                        workspace_id=initial_personal_workspace(session).id,
                        name="Linked narrator",
                        language="en",
                    )
                    session.add(voice)
                    session.flush()
                    voice_id = voice.id
                sample_path = paths.voices / voice_id / "sample.wav"
                sample_path.parent.mkdir(parents=True)
                sample_path.write_bytes(silent_wav())
                artifact = ArtifactService(database, paths).register(
                    sample_path,
                    kind="audio",
                    role="voice_sample",
                )
                with database.session() as session:
                    session.add(
                        VoiceSample(
                            workspace_id=initial_personal_workspace(session).id,
                            voice_id=voice_id,
                            artifact_id=artifact.id,
                            transcript="Reviewed audio.cpp reference.",
                            transcript_reviewed=True,
                        )
                    )

                handler = WorkflowHandlers(database, paths)
                with mock.patch.object(handler.tts_providers, "upload_voice") as upload:
                    linked = handler.publish_voice(
                        {
                            "voice_id": voice_id,
                            "service_id": "audio_cpp",
                            "service": "audio.cpp",
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )
                upload.assert_not_called()
                self.assertTrue(linked["linked"])

                prepared = handler.prepare_audio_cpp_voice_reference(
                    {
                        "service": "audio_cpp",
                        "xtts_model": "qwen3_tts_1_7b_base_q8_0",
                        "speaker": linked["provider_voice_id"],
                    }
                )
                self.assertEqual(
                    "Reviewed audio.cpp reference.",
                    prepared["audio_cpp_reference_text"],
                )
                self.assertTrue(
                    prepared["audio_cpp_voice_ref"]["data"].startswith(
                        "data:audio/wav;base64,"
                    )
                )
                self.assertEqual(1, len(handler._audio_cpp_voice_ref_cache))

                for model in ("voxcpm2_q8_0", "fireredtts3_base_q8_0"):
                    with self.subTest(model=model):
                        clone_settings = handler.prepare_audio_cpp_voice_reference(
                            {
                                "service": "audio.cpp",
                                "model": model,
                                "voice": linked["provider_voice_id"],
                            }
                        )
                        payload = tts_handler._build_audio_cpp_audio_payload(
                            "Hello.", clone_settings, {}
                        )
                        self.assertNotIn("voice", payload)
                        encoded = payload["voice_ref"]["data"].split(",", 1)[1]
                        self.assertEqual(silent_wav(), base64.b64decode(encoded))
                        self.assertEqual(
                            "Reviewed audio.cpp reference.", payload["reference_text"]
                        )

                with mock.patch.object(handler.tts_providers, "delete_voice") as remove:
                    unlinked = handler.unpublish_voice(
                        {
                            "voice_id": voice_id,
                            "service_id": "audio_cpp",
                            "service": "audio.cpp",
                            "expected_voice_revision": linked["voice_revision"],
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )
                remove.assert_not_called()
                self.assertFalse(unlinked["remote_deleted"])
                with database.session() as session:
                    stored = session.get(Voice, voice_id)
                    self.assertNotIn(
                        "audio_cpp",
                        stored.metadata_json.get("providers", {}),
                    )
            finally:
                database.dispose()

    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_audio_cpp_external_profile_keeps_exact_registration_id(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                with database.session() as session:
                    voice = Voice(
                        workspace_id=initial_personal_workspace(session).id,
                        name="External narrator",
                        language="en",
                    )
                    session.add(voice)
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
                                        "api_base": "http://127.0.0.1:8080",
                                        "adapter": "audio_cpp",
                                        "speech_path": "/v1/audio/speech",
                                        "models": ["qwen3_tts_1_7b_base_q8_0"],
                                        "voices": [],
                                        "supports_voice_cloning": True,
                                        "supports_voice_deletion": False,
                                        "voice_reference_text": "optional",
                                        "auth_mode": "none",
                                    }
                                ]
                            },
                        )
                    )
                    session.flush()
                    voice_id = voice.id
                sample_path = paths.voices / voice_id / "sample.wav"
                sample_path.parent.mkdir(parents=True)
                sample_path.write_bytes(silent_wav())
                artifact = ArtifactService(database, paths).register(
                    sample_path,
                    kind="audio",
                    role="voice_sample",
                )
                with database.session() as session:
                    session.add(
                        VoiceSample(
                            workspace_id=initial_personal_workspace(session).id,
                            voice_id=voice_id,
                            artifact_id=artifact.id,
                            transcript="External profile reference.",
                            transcript_reviewed=True,
                        )
                    )

                handler = WorkflowHandlers(database, paths)
                linked = handler.publish_voice(
                    {
                        "voice_id": voice_id,
                        "service_id": "audio-cpp-experimental",
                        "service": "External audio.cpp",
                    },
                    lambda *_args: None,
                    threading.Event(),
                )
                with database.session() as session:
                    stored = session.get(Voice, voice_id)
                    self.assertIn(
                        "audio-cpp-experimental",
                        stored.metadata_json.get("providers", {}),
                    )

                prepared = handler.prepare_audio_cpp_voice_reference(
                    {
                        "service": tts_handler.OPENAI_COMPAT_SERVICE,
                        "openai_audio_endpoint": "audio-cpp-experimental",
                        "provider_configs": [
                            {
                                "id": "audio-cpp-experimental",
                                "name": "External audio.cpp",
                                "provider": "openai",
                                "api_base": "http://127.0.0.1:8080",
                                "adapter": "audio_cpp",
                                "speech_path": "/v1/audio/speech",
                                "models": ["qwen3_tts_1_7b_base_q8_0"],
                                "voices": [],
                            }
                        ],
                        "xtts_model": "qwen3_tts_1_7b_base_q8_0",
                        "speaker": linked["provider_voice_id"],
                    }
                )
                self.assertEqual(
                    "External profile reference.",
                    prepared["audio_cpp_reference_text"],
                )

                unlinked = handler.unpublish_voice(
                    {
                        "voice_id": voice_id,
                        "service_id": "audio-cpp-experimental",
                        "service": "External audio.cpp",
                        "expected_voice_revision": linked["voice_revision"],
                    },
                    lambda *_args: None,
                    threading.Event(),
                )
                self.assertFalse(unlinked["remote_deleted"])
            finally:
                database.dispose()

    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_managed_fish_publish_resolves_endpoint_when_job_runs(self):
        class FakeManager:
            configured = True

            @staticmethod
            def managed_service(service_id):
                if service_id != "tts.fish_speech":
                    raise AssertionError(service_id)
                return {
                    "id": service_id,
                    "endpoint": "http://127.0.0.1:8022",
                    "health": {"state": "healthy"},
                }

        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                with database.session() as session:
                    voice = Voice(
                        workspace_id=initial_personal_workspace(session).id,
                        name="Fish narrator",
                        language="en",
                    )
                    session.add(voice)
                    session.flush()
                    voice_id = voice.id
                sample_path = paths.voices / voice_id / "sample.wav"
                sample_path.parent.mkdir(parents=True)
                sample_path.write_bytes(silent_wav())
                artifacts = ArtifactService(database, paths)
                artifact = artifacts.register(
                    sample_path,
                    kind="audio",
                    role="voice_sample",
                )
                with database.session() as session:
                    session.add(
                        VoiceSample(
                            workspace_id=initial_personal_workspace(session).id,
                            voice_id=voice_id,
                            artifact_id=artifact.id,
                            transcript="Reviewed Fish reference.",
                            transcript_reviewed=True,
                        )
                    )
                handler = WorkflowHandlers(
                    database,
                    paths,
                    manager_bridge=FakeManager(),
                )
                with mock.patch(
                    "pandrator.logic.tts_handler.upload_speaker_voice",
                    return_value="Fish_narrator",
                ) as upload:
                    result = handler.publish_voice(
                        {
                            "voice_id": voice_id,
                            "service_id": "fishs2",
                            "service": "FishS2",
                            "base_url": "http://127.0.0.1:8020",
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )

                self.assertEqual("Fish_narrator", result["provider_voice_id"])
                self.assertEqual(
                    "http://127.0.0.1:8022",
                    upload.call_args.kwargs["base_url"],
                )
            finally:
                database.dispose()

    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_provider_publish_persists_returned_voice_id(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                with database.session() as session:
                    voice = Voice(
                        workspace_id=initial_personal_workspace(session).id,
                        name="My narrator",
                        language="en",
                    )
                    session.add(voice)
                    session.flush()
                    voice_id = voice.id
                sample_path = paths.voices / voice_id / "sample.wav"
                sample_path.parent.mkdir(parents=True)
                sample_path.write_bytes(silent_wav())
                artifacts = ArtifactService(database, paths)
                artifact = artifacts.register(
                    sample_path, kind="audio", role="voice_sample"
                )
                with database.session() as session:
                    session.add(
                        VoiceSample(
                            workspace_id=initial_personal_workspace(session).id,
                            voice_id=voice_id,
                            artifact_id=artifact.id,
                            transcript="Reviewed words.",
                            transcript_reviewed=True,
                        )
                    )
                handler = WorkflowHandlers(database, paths)
                with mock.patch(
                    "pandrator.logic.tts_handler.upload_speaker_voice",
                    return_value="My_narrator",
                ) as upload:
                    result = handler.publish_voice(
                        {
                            "voice_id": voice_id,
                            "service_id": "kobold_qwen",
                            "service": "Qwen3 TTS",
                            "base_url": "http://127.0.0.1:8042",
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )
                self.assertEqual(result["provider_voice_id"], "My_narrator")
                self.assertRegex(
                    upload.call_args.kwargs["voice_id"],
                    rf"^pandrator-my-narrator-{voice_id.replace('-', '')[:10]}$",
                )
                self.assertIsNone(upload.call_args.kwargs["prompt_text"])
                with database.session() as session:
                    stored = session.get(Voice, voice_id)
                    self.assertEqual(
                        stored.metadata_json["providers"]["kobold_qwen"]["voice_id"],
                        "My_narrator",
                    )
                    registration = stored.metadata_json["providers"]["kobold_qwen"]
                    self.assertEqual("pandrator", registration["managed_by"])
                    self.assertEqual("pandrator-voices-v1", registration["protocol"])
            finally:
                database.dispose()

    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_provider_removal_clears_registration_only_after_remote_success(self):
        from pandrator.logic import tts_handler

        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                service = tts_handler.get_service_config({}, "kobold_qwen") or {}
                base_url = str(service.get("api_base") or "").strip()
                endpoint_fingerprint = hashlib.sha256(
                    base_url.rstrip("/").casefold().encode("utf-8")
                ).hexdigest()
                with database.session() as session:
                    voice = Voice(
                        workspace_id=initial_personal_workspace(session).id,
                        name="Disposable narrator",
                        metadata_json={
                            "providers": {
                                "kobold_qwen": {
                                    "voice_id": "pandrator-disposable-123",
                                    "status": "ready",
                                    "managed_by": "pandrator",
                                    "endpoint_fingerprint": endpoint_fingerprint,
                                }
                            }
                        },
                    )
                    session.add(voice)
                    session.flush()
                    voice_id = voice.id
                    revision = voice.revision
                handler = WorkflowHandlers(database, paths)
                with mock.patch(
                    "pandrator.logic.tts_handler.delete_speaker_voice",
                    return_value=True,
                ) as remove:
                    result = handler.unpublish_voice(
                        {
                            "voice_id": voice_id,
                            "service_id": "kobold_qwen",
                            "service": "Qwen3 TTS",
                            "expected_voice_revision": revision,
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )

                self.assertTrue(result["remote_deleted"])
                self.assertEqual(2, result["voice_revision"])
                remove.assert_called_once_with(
                    "pandrator-disposable-123",
                    base_url=base_url,
                    service="Qwen3 TTS",
                    api_key="",
                    before_io=mock.ANY,
                )
                with database.session() as session:
                    stored = session.get(Voice, voice_id)
                    self.assertNotIn(
                        "kobold_qwen",
                        stored.metadata_json.get("providers", {}),
                    )
            finally:
                database.dispose()

    @execution_actor_scope(HostActor("pandrator-cli"))
    def test_provider_removal_failure_keeps_registration(self):
        from pandrator.logic import tts_handler

        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                service = tts_handler.get_service_config({}, "kobold_qwen") or {}
                base_url = str(service.get("api_base") or "").strip()
                endpoint_fingerprint = hashlib.sha256(
                    base_url.rstrip("/").casefold().encode("utf-8")
                ).hexdigest()
                with database.session() as session:
                    voice = Voice(
                        workspace_id=initial_personal_workspace(session).id,
                        name="Retained narrator",
                        metadata_json={
                            "providers": {
                                "kobold_qwen": {
                                    "voice_id": "pandrator-retained-123",
                                    "status": "ready",
                                    "managed_by": "pandrator",
                                    "endpoint_fingerprint": endpoint_fingerprint,
                                }
                            }
                        },
                    )
                    session.add(voice)
                    session.flush()
                    voice_id = voice.id
                    revision = voice.revision
                handler = WorkflowHandlers(database, paths)
                with (
                    mock.patch(
                        "pandrator.logic.tts_handler.delete_speaker_voice",
                        side_effect=RuntimeError("provider offline"),
                    ),
                    self.assertRaisesRegex(RuntimeError, "provider offline"),
                ):
                    handler.unpublish_voice(
                        {
                            "voice_id": voice_id,
                            "service_id": "kobold_qwen",
                            "service": "Qwen3 TTS",
                            "expected_voice_revision": revision,
                        },
                        lambda *_args: None,
                        threading.Event(),
                    )

                with database.session() as session:
                    stored = session.get(Voice, voice_id)
                    self.assertIn(
                        "kobold_qwen",
                        stored.metadata_json.get("providers", {}),
                    )
                    self.assertEqual(revision, stored.revision)
            finally:
                database.dispose()

    def test_qwen_preflight_republishes_a_stale_managed_voice_once(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                with database.session() as session:
                    voice = Voice(
                        workspace_id=initial_personal_workspace(session).id,
                        name="My narrator",
                        language="en",
                        metadata_json={
                            "providers": {
                                "kobold_qwen": {
                                    "voice_id": "My_narrator",
                                    "status": "ready",
                                }
                            }
                        },
                    )
                    session.add(voice)
                    session.flush()
                    voice_id = voice.id
                handler = WorkflowHandlers(database, paths)
                verified = set()
                with (
                    mock.patch(
                        "pandrator.logic.tts_handler.get_kobold_qwen_voice_catalog",
                        return_value=[
                            {
                                "id": "Aiden",
                                "type": "preset",
                                "model": "Prebuilt Voices",
                            },
                            {"id": "kobo", "type": "cloned", "model": "Voice Cloning"},
                        ],
                    ),
                    mock.patch.object(handler, "publish_voice") as publish,
                ):
                    handler._ensure_qwen_cloned_voice(
                        {
                            "service": "Qwen3 TTS",
                            "model": "Voice Cloning",
                            "voice": "My_narrator",
                        },
                        base_url="http://127.0.0.1:8042",
                        verified=verified,
                        cancel_event=threading.Event(),
                    )
                    handler._ensure_qwen_cloned_voice(
                        {
                            "service": "Qwen3 TTS",
                            "model": "Voice Cloning",
                            "voice": "My_narrator",
                        },
                        base_url="http://127.0.0.1:8042",
                        verified=verified,
                        cancel_event=threading.Event(),
                    )

                publish.assert_called_once()
                self.assertEqual(voice_id, publish.call_args.args[0]["voice_id"])
                self.assertEqual("kobold_qwen", publish.call_args.args[0]["service_id"])
                self.assertEqual(
                    [[publish.call_args.args[0]["workspace_id"], "my_narrator"]],
                    [json.loads(key) for key in verified],
                )
            finally:
                database.dispose()

    def test_qwen_preflight_never_substitutes_an_unknown_voice(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = prepare_web_test_data_root(directory)
            database = Database(paths.database)
            try:
                handler = WorkflowHandlers(database, paths)
                with (
                    mock.patch(
                        "pandrator.logic.tts_handler.get_kobold_qwen_voice_catalog",
                        return_value=[
                            {"id": "kobo", "type": "cloned", "model": "Voice Cloning"}
                        ],
                    ),
                    self.assertRaisesRegex(ValueError, "no managed sample"),
                ):
                    handler._ensure_qwen_cloned_voice(
                        {
                            "service": "Qwen3 TTS",
                            "model": "Voice Cloning",
                            "voice": "missing",
                        },
                        base_url="http://127.0.0.1:8042",
                        verified=set(),
                        cancel_event=threading.Event(),
                    )
            finally:
                database.dispose()


if __name__ == "__main__":
    unittest.main()
