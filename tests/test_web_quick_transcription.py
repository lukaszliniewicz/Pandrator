import hashlib
import io
import json
import logging
import shutil
import tempfile
import threading
import time
import unittest
import wave
from concurrent.futures import Future
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import delete, event, func, select

from pandrator.logic.cancellable_process import ProcessCancelled
from pandrator.web.access.contracts import AccessContext
from pandrator.web.accounts.auth import BootstrapTokenStore
from pandrator.web.accounts.auth_models import UserCredential
from pandrator.web.accounts.execution_actor import actor_from_principal
from pandrator.web.accounts.identity import initial_personal_workspace
from pandrator.web.accounts.models import User, Workspace, WorkspaceMembership
from pandrator.web.accounts.private_work_models import QuickTranscriptionOwner
from pandrator.web.accounts.resource_grant_models import ApiTokenWorkspaceGrant
from pandrator.web.api import create_app
from pandrator.web.db.models import (
    ApiIdempotency,
    ApiToken,
    Artifact,
    BrowserAuthSession,
    DocumentRevision,
    Job,
    JobActorRecord,
    JobEvent,
    QuickTranscription,
    SessionRecord,
    SourceAsset,
    WorkspaceSetting,
    new_id,
    utcnow,
)
from pandrator.web.jobs.jobs import Worker
from pandrator.web.jobs.stt_resources import stt_resource_keys
from pandrator.web.transcription.quick_transcription import (
    TranscriptionError,
    _empty_selection,
    _selection_after_transcription,
)
from pandrator.web.transcription.quick_transcription_schemas import CHUNK_SIZE
from tests.web_test_support import prepare_web_test_data_root


class _FakeQuickTranscriber:
    def __init__(self, *, text="A private test transcript.", block=False, language_check=None):
        self.text = text
        self.block = block
        self.language_check = language_check
        self.asr_calls = 0
        self.last_require_word_timestamps = None
        self.started = threading.Event()

    def normalize(self, command, *, cancel_event, **_kwargs):
        output_path = Path(command[-1])
        self.started.set()
        if self.block:
            while not cancel_event.wait(0.01):
                pass
            raise ProcessCancelled("fake normalizer observed cancellation")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(output_path), "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\0\0" * 160)
        return SimpleNamespace(returncode=0)

    def transcribe(self, scratch, _normalized, settings, **kwargs):
        self.asr_calls += 1
        self.last_require_word_timestamps = kwargs.get("require_word_timestamps")
        logging.getLogger("fake_asr").warning(self.text)
        scratch = Path(scratch)
        word_timestamps = scratch / "fake-word-timestamps.json"
        word_timestamps.write_text(
            json.dumps(
                {
                    "crispasr": {"backend": "fake-asr", "language": "en"},
                    "metadata": {
                        "stt_routing": {
                            "engine": "fake-asr",
                            "require_word_timestamps": self.last_require_word_timestamps,
                        },
                        **(
                            {"language_check": self.language_check}
                            if self.language_check is not None
                            else {}
                        ),
                    },
                    "transcription": [
                        {
                            "id": "fake-1",
                            **(
                                {"offsets": {"from": 0, "to": 1000}}
                                if self.last_require_word_timestamps
                                else {}
                            ),
                            "text": self.text,
                            "words": [
                                {
                                    "text": self.text,
                                    "offsets": {"from": 0, "to": 1000},
                                }
                            ]
                            if self.last_require_word_timestamps
                            else [],
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        srt = scratch / "fake.srt"
        srt.write_text(
            f"1\n00:00:00,000 --> 00:00:01,000\n{self.text}\n",
            encoding="utf-8",
        )
        engine = settings.get("stt_engine") or "whisper"
        if engine == "auto":
            engine = "whisper"
        if engine not in {"whisper", "parakeet", "moss", "qwen3"}:
            engine = "whisper"
        if engine == "qwen3":
            model = settings.get("qwen_asr_model") or "qwen3_asr_0_6b"
            quantization = "q8_0"
        else:
            quantization = settings.get("stt_model_quantization") or "f16"
            quantization = {
                "q5": "q5_0",
                "q4": "q4_k",
                "q8": "q8_0",
            }.get(quantization, quantization)
            model = {
                "whisper": "ggml-large-v3-q5_0.bin"
                if quantization == "q5_0"
                else "ggml-large-v3.bin",
                "parakeet": "parakeet-tdt-0.6b-v3-q5_0.gguf"
                if quantization == "q5_0"
                else "parakeet-tdt-0.6b-v3.gguf",
                "moss": "moss-transcribe-diarize-0.9b-q8_0.gguf",
            }[engine]
        language = settings.get("stt_language") or "en"
        return SimpleNamespace(
            word_timestamps_path=str(word_timestamps),
            srt_path=str(srt),
            engine=engine,
            compute_backend="cpu",
            resolved_language=language,
            routing={
                "engine": engine,
                "model": model,
                "resolved_language": language,
            },
        )


class QuickTranscriptionRouteTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.paths = prepare_web_test_data_root(self.temporary.name)
        self.bootstrap = BootstrapTokenStore()
        token = self.bootstrap.issue()
        self.app = create_app(
            data_root=self.temporary.name,
            testing=True,
            bootstrap_tokens=self.bootstrap,
            background_maintenance=False,
        )
        self.client = self.app.test_client()
        bootstrap = self.client.post("/api/v1/auth/bootstrap", json={"token": token})
        self.assertEqual(200, bootstrap.status_code, bootstrap.get_json())
        self.csrf = bootstrap.get_json()["csrf_token"]
        self.headers = {"X-CSRF-Token": self.csrf}
        self.extension = self.app.extensions["pandrator"]

    def tearDown(self):
        self.extension["quick_transcriptions"].stop_maintenance()
        self.extension["database"].dispose()
        self.temporary.cleanup()

    @contextmanager
    def _fake_backend(self, fake):
        with (
            patch(
                "pandrator.web.transcription.quick_transcription.run_cancellable",
                side_effect=fake.normalize,
            ),
            patch(
                "pandrator.web.transcription.quick_transcription.transcribe_source_file_with_metadata",
                side_effect=fake.transcribe,
            ),
        ):
            yield

    def _payload(self, content=b"fake audio", **overrides):
        payload = {
            "filename": "clip.wav",
            "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "format": "txt",
        }
        payload.update(overrides)
        return payload

    def _create(self, content=b"fake audio", *, key="quick-create-1", **overrides):
        response = self.client.post(
            "/api/v1/transcriptions",
            json=self._payload(content, **overrides),
            headers={**self.headers, "Idempotency-Key": key},
        )
        self.assertEqual(201, response.status_code, response.get_json())
        return response.get_json()

    def _upload(self, identifier, index, content, *, client=None, csrf=None):
        client = client or self.client
        headers = {"X-CSRF-Token": csrf or self.csrf}
        response = client.put(
            f"/api/v1/transcriptions/{identifier}/chunks/{index}",
            data=content,
            headers=headers,
        )
        return response

    def _start(self, identifier, *, client=None, csrf=None):
        client = client or self.client
        response = client.post(
            f"/api/v1/transcriptions/{identifier}/start",
            json={},
            headers={"X-CSRF-Token": csrf or self.csrf},
        )
        return response

    def _create_upload_start(self, content=b"fake audio", **overrides):
        record = self._create(content, **overrides)
        uploaded = self._upload(record["id"], 0, content)
        self.assertEqual(200, uploaded.status_code, uploaded.get_json())
        started = self._start(record["id"])
        self.assertEqual(202, started.status_code, started.get_json())
        return started.get_json()

    def _worker(self, worker_id="quick-test-worker"):
        handlers = self.extension["workflow_handlers"].handlers()
        return Worker(self.extension["jobs"], worker_id, handlers)

    def _record(self, identifier):
        with self.extension["database"].session() as session:
            record = session.get(QuickTranscription, identifier)
            session.expunge(record)
            return record

    def _wait_for_job_status(self, job_id, expected, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.extension["jobs"].get(job_id).status == expected:
                return True
            time.sleep(0.02)
        return False

    def test_stale_worker_cannot_publish_or_remove_replacement_inputs(self):
        started = self._create_upload_start()
        service = self.extension["quick_transcriptions"]
        directory = service.root / started["id"]
        fake = _FakeQuickTranscriber()
        transcribe = fake.transcribe

        def replace_lease(*args, **kwargs):
            result = transcribe(*args, **kwargs)
            with self.extension["database"].immediate_session() as session:
                job = session.get(Job, started["job_id"])
                job.lease_generation += 1
                replacement = directory / f"attempt-{job.lease_generation}"
                replacement.mkdir()
                (replacement / "in-use").write_text("replacement worker")
            return result

        fake.transcribe = replace_lease
        with self._fake_backend(fake):
            self.assertTrue(self._worker().run_once())
        self.assertTrue((directory / "source.wav").is_file())
        self.assertEqual(1, len(list(directory.glob("attempt-*/in-use"))))
        self.assertFalse((directory / "result.txt").exists())
        self.assertEqual("submitted", self._record(started["id"]).state)

    def test_a_mixed_language_check_reaches_the_status_as_a_warning(self):
        message = (
            "Parts of this recording seem to be in English and parts in Polish, "
            "but it was transcribed as one language, so the Polish parts may be wrong. "
            "MAI-Transcribe-2.5 detects the language of each segment."
        )
        mismatch = (
            "Most of this recording seems to be in French, but it was "
            "transcribed as English. Choose French as the source language and "
            "transcribe again."
        )
        checks = (
            ({"mixed": True, "message": message, "languages": {"en": 4, "pl": 2}}, [message]),
            ({"mixed": False, "message": None, "languages": {"en": 6}}, []),
            (
                {"used": "en", "heard": "fr", "share": 0.89, "mixed": False, "message": mismatch},
                [mismatch],
            ),
        )
        for index, (check, expected) in enumerate(checks):
            with self.subTest(mixed=check["mixed"]):
                content = f"audio bytes {index}".encode()
                record = self._create(
                    content, language="en_US", format="txt", key=f"quick-warning-{index}"
                )
                self.assertEqual([], record["warnings"])
                self.assertEqual(200, self._upload(record["id"], 0, content).status_code)
                self.assertEqual(202, self._start(record["id"]).status_code)
                fake = _FakeQuickTranscriber(language_check=check)
                with self._fake_backend(fake):
                    self.assertTrue(self._worker().run_once())
                status = self.client.get(f"/api/v1/transcriptions/{record['id']}?format=txt")
                self.assertEqual(200, status.status_code, status.get_json())
                self.assertEqual("succeeded", status.get_json()["status"])
                # The advisory travels with the default TXT status, not only
                # inside the JSON transcript.
                self.assertEqual(expected, status.get_json()["warnings"])

    def test_metadata_chunks_start_worker_results_and_no_domain_records(self):
        content = b"audio bytes used by the fake normalizer"
        record = self._create(content, language="en_US", format="srt", key="quick-metadata-1")
        self.assertEqual("uploading", record["status"])
        self.assertEqual(0, record["uploaded_bytes"])
        self.assertEqual(0, record["next_chunk_index"])
        self.assertEqual(CHUNK_SIZE, record["chunk_size"])
        self.assertIsNone(record["job_id"])

        uploaded = self._upload(record["id"], 0, content)
        self.assertEqual(200, uploaded.status_code, uploaded.get_json())
        self.assertEqual(len(content), uploaded.get_json()["uploaded_bytes"])

        started = self._start(record["id"])
        self.assertEqual(202, started.status_code, started.get_json())
        job_id = started.get_json()["job_id"]
        self.assertEqual("queued", started.get_json()["status"])
        retry = self._start(record["id"])
        self.assertEqual(202, retry.status_code, retry.get_json())
        self.assertEqual(job_id, retry.get_json()["job_id"])
        replay = self.client.post(
            "/api/v1/transcriptions",
            json=self._payload(content, language="en_US", format="srt"),
            headers={**self.headers, "Idempotency-Key": "quick-metadata-1"},
        )
        self.assertEqual(201, replay.status_code, replay.get_json())
        self.assertEqual(record["id"], replay.get_json()["id"])
        self.assertEqual(job_id, replay.get_json()["job_id"])

        fake = _FakeQuickTranscriber(text="CONFIDENTIAL fake recognition")
        with self._fake_backend(fake):
            self.assertTrue(self._worker().run_once())
        self.assertEqual(1, fake.asr_calls)

        status = self.client.get(f"/api/v1/transcriptions/{record['id']}?format=txt")
        self.assertEqual(200, status.status_code, status.get_json())
        self.assertEqual("succeeded", status.get_json()["status"])
        self.assertTrue(status.get_json()["result_available"])
        self.assertEqual(["txt", "srt", "json"], status.get_json()["available_formats"])
        self.assertTrue(status.get_json()["inline_result"])
        self.assertEqual(
            "CONFIDENTIAL fake recognition",
            status.get_json()["result"]["content"],
        )

        raw_txt = self.client.get(f"/api/v1/transcriptions/{record['id']}/result?format=txt")
        raw_srt = self.client.get(f"/api/v1/transcriptions/{record['id']}/result?format=srt")
        raw_json = self.client.get(f"/api/v1/transcriptions/{record['id']}/result?format=json")
        self.assertEqual(200, raw_txt.status_code)
        self.assertEqual("CONFIDENTIAL fake recognition", raw_txt.get_data(as_text=True))
        self.assertEqual(200, raw_srt.status_code)
        self.assertIn("00:00:00,000 --> 00:00:01,000", raw_srt.get_data(as_text=True))
        self.assertEqual(200, raw_json.status_code)
        self.assertEqual("pandrator.transcript.v1", raw_json.get_json()["schema"])
        self.assertEqual(
            "json",
            self.client.get(f"/api/v1/transcriptions/{record['id']}?format=json").get_json()[
                "format"
            ],
        )
        self.assertEqual(
            "srt",
            self.client.get(f"/api/v1/transcriptions/{record['id']}?format=srt").get_json()[
                "format"
            ],
        )
        self.assertEqual(1, fake.asr_calls, "format selection must not rerun ASR")
        self.assertIs(fake.last_require_word_timestamps, True)

        with self.extension["database"].session() as session:
            job = session.get(Job, job_id)
            events = list(session.scalars(select(JobEvent).where(JobEvent.job_id == job_id)))
            self.assertEqual({"transcription_id": record["id"]}, job.payload_json)
            self.assertEqual({}, job.result_json)
            serialized_events = json.dumps([event.payload_json for event in events])
            self.assertNotIn("CONFIDENTIAL fake recognition", serialized_events)
            for model in (SessionRecord, SourceAsset, Artifact, DocumentRevision):
                self.assertEqual(
                    0,
                    session.scalar(select(func.count()).select_from(model)),
                    model.__name__,
                )

        self.assertEqual(
            sorted(stt_resource_keys(self._record(record["id"]).settings_json)),
            job.resource_keys_json,
        )

    def test_creation_stores_a_connections_defaults_in_a_sessions_order(self):
        # Built-in, then workspace, then the connection, then the request; the
        # job reserves its resources from exactly these settings.
        engine = "azure_mai_transcribe_2_5"
        with self.extension["database"].immediate_session() as session:
            workspace_id = initial_personal_workspace(session).id
            session.add(
                WorkspaceSetting(
                    workspace_id=workspace_id,
                    key="defaults.stt",
                    value_json={"stt_engine": engine, "stt_cloud_max_chunk_seconds": 600},
                    revision=1,
                )
            )
            session.add(
                WorkspaceSetting(
                    workspace_id=workspace_id,
                    key="services.stt",
                    value_json={
                        "provider_configs": [
                            {
                                "id": engine,
                                "enabled": True,
                                "api_base": "https://example.cognitiveservices.azure.com",
                                "settings": {
                                    "stt_transcribe_style": "verbatim",
                                    "stt_language": "de",
                                    "transcription_vocal_isolation": "bs_roformer",
                                    "stt_cloud_max_chunk_seconds": 300,
                                },
                            }
                        ]
                    },
                    revision=1,
                )
            )
        chosen = self._create(
            key="quick-chosen", language="en", transcription_vocal_isolation="off"
        )
        stored = self._record(chosen["id"]).settings_json
        self.assertEqual("verbatim", stored["stt_transcribe_style"])
        self.assertEqual(300, stored["stt_cloud_max_chunk_seconds"])
        self.assertEqual("en", stored["stt_language"])
        self.assertEqual("off", stored["transcription_vocal_isolation"])
        self.assertNotIn("service:tts:audio_cpp", stt_resource_keys(stored))
        inherited = self._create(b"other audio", key="quick-inherited")
        stored = self._record(inherited["id"]).settings_json
        self.assertEqual("de", stored["stt_language"])
        self.assertEqual("bs_roformer", stored["transcription_vocal_isolation"])
        self.assertIn("service:tts:audio_cpp", stt_resource_keys(stored))

    def test_txt_requests_recognizer_only_and_never_publishes_srt(self):
        started = self._create_upload_start()
        fake = _FakeQuickTranscriber(text="Filipino transcript without word timing")
        with self._fake_backend(fake):
            self.assertTrue(self._worker().run_once())

        self.assertIs(fake.last_require_word_timestamps, False)
        directory = self.extension["quick_transcriptions"]._directory(started["id"])
        self.assertTrue((directory / "result.txt").is_file())
        self.assertTrue((directory / "result.json").is_file())
        self.assertFalse((directory / "result.srt").exists())

        status = self.client.get(f"/api/v1/transcriptions/{started['id']}")
        self.assertEqual(200, status.status_code, status.get_json())
        body = status.get_json()
        self.assertEqual(["txt", "json"], body["available_formats"])
        self.assertTrue(body["result_available"])
        self.assertEqual("Filipino transcript without word timing", body["result"]["content"])

        canonical = self.client.get(
            f"/api/v1/transcriptions/{started['id']}/result?format=json"
        ).get_json()
        self.assertEqual("pandrator.transcript.v1", canonical["schema"])
        self.assertEqual("Filipino transcript without word timing", canonical["text"])
        self.assertEqual("fake-asr", canonical["metadata"]["stt_routing"]["engine"])
        self.assertEqual([], canonical["segments"])

        for url in (
            f"/api/v1/transcriptions/{started['id']}?format=srt",
            f"/api/v1/transcriptions/{started['id']}/result?format=srt",
        ):
            unavailable = self.client.get(url)
            self.assertEqual(409, unavailable.status_code, unavailable.get_json())
            self.assertEqual("timing_not_requested", unavailable.get_json()["error"]["code"])

    def test_chunk_size_boundaries_and_out_of_order_or_hash_conflicts(self):
        first = b"a" * CHUNK_SIZE
        final = b"b"
        content = first + final
        record = self._create(content, key="quick-chunk-boundary")
        short_first = self._create(content, key="quick-chunk-short-first")
        short_response = self._upload(short_first["id"], 0, b"a" * (CHUNK_SIZE - 1))
        self.assertEqual(400, short_response.status_code, short_response.get_json())
        self.assertEqual("invalid_chunk_size", short_response.get_json()["error"]["code"])
        accepted = self._upload(record["id"], 0, first)
        self.assertEqual(200, accepted.status_code, accepted.get_json())
        self.assertEqual(CHUNK_SIZE, accepted.get_json()["uploaded_bytes"])
        accepted = self._upload(record["id"], 1, final)
        self.assertEqual(200, accepted.status_code, accepted.get_json())
        self.assertEqual(len(content), accepted.get_json()["uploaded_bytes"])
        self.assertEqual(2, accepted.get_json()["next_chunk_index"])

        started = self._start(record["id"])
        self.assertEqual(202, started.status_code, started.get_json())
        self.assertEqual(
            sorted(stt_resource_keys(self._record(record["id"]).settings_json)),
            self.extension["jobs"].get(started.get_json()["job_id"]).resource_keys_json,
        )

        out_of_order = self._create(b"abcde", key="quick-chunk-order")
        response = self._upload(out_of_order["id"], 1, b"e")
        self.assertEqual(409, response.status_code, response.get_json())
        self.assertEqual("chunk_out_of_order", response.get_json()["error"]["code"])
        self.assertEqual(200, self._upload(out_of_order["id"], 0, b"abcde").status_code)
        replay_conflict = self._upload(out_of_order["id"], 0, b"xxxxx")
        self.assertEqual(409, replay_conflict.status_code, replay_conflict.get_json())
        self.assertEqual("chunk_conflict", replay_conflict.get_json()["error"]["code"])

        wrong_hash = self._create(
            b"hash mismatch",
            key="quick-source-hash",
            sha256="0" * 64,
        )
        self.assertEqual(200, self._upload(wrong_hash["id"], 0, b"hash mismatch").status_code)
        response = self._start(wrong_hash["id"])
        self.assertEqual(409, response.status_code, response.get_json())
        self.assertEqual("source_hash_mismatch", response.get_json()["error"]["code"])

    def test_create_idempotency_replays_resource_and_rejects_argument_mismatch(self):
        content = b"idempotent source"
        payload = self._payload(content, language="en")
        headers = {**self.headers, "Idempotency-Key": "quick-idempotency-1"}
        first = self.client.post("/api/v1/transcriptions", json=payload, headers=headers)
        replay = self.client.post("/api/v1/transcriptions", json=payload, headers=headers)
        self.assertEqual(201, first.status_code, first.get_json())
        self.assertEqual(201, replay.status_code, replay.get_json())
        self.assertEqual(first.get_json()["id"], replay.get_json()["id"])
        self.assertIsNone(replay.get_json()["job_id"])

        mismatch = dict(payload, language="pl")
        conflict = self.client.post("/api/v1/transcriptions", json=mismatch, headers=headers)
        self.assertEqual(409, conflict.status_code, conflict.get_json())
        self.assertEqual("idempotency_conflict", conflict.get_json()["error"]["code"])

    def test_create_replay_uses_original_inherited_engine_before_current_validation(self):
        defaults = {
            "stt_engine": "parakeet",
            "stt_language": "en",
            "stt_model_quantization": "q8_0",
            "stt_compute_backend": "cpu",
        }
        with self.extension["database"].immediate_session() as session:
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="defaults.stt",
                    value_json=dict(defaults),
                    revision=1,
                )
            )

        content = b"inherited Parakeet defaults"
        payload = self._payload(content, model_quantization="q8_0")
        headers = {**self.headers, "Idempotency-Key": "quick-inherited-replay"}
        first = self.client.post("/api/v1/transcriptions", json=payload, headers=headers)
        self.assertEqual(201, first.status_code, first.get_json())
        original = first.get_json()
        self.assertIsNone(original["selection"]["requested"]["engine"])
        self.assertEqual("parakeet", original["selection"]["resolved"]["engine"])
        self.assertEqual("q8_0", original["selection"]["resolved"]["model_quantization"])

        changed_defaults = {**defaults, "stt_engine": "whisper"}
        with self.extension["database"].immediate_session() as session:
            workspace_id = initial_personal_workspace(session).id
            setting = session.get(WorkspaceSetting, (workspace_id, "defaults.stt"))
            setting.value_json = changed_defaults
            setting.revision += 1

        replay = self.client.post("/api/v1/transcriptions", json=payload, headers=headers)
        self.assertEqual(201, replay.status_code, replay.get_json())
        self.assertEqual(original["id"], replay.get_json()["id"])
        self.assertEqual(original["selection"], replay.get_json()["selection"])

        invalid_reuse = self.client.post(
            "/api/v1/transcriptions",
            json={**payload, "engine": "whisper"},
            headers=headers,
        )
        self.assertEqual(409, invalid_reuse.status_code, invalid_reuse.get_json())
        self.assertEqual("idempotency_conflict", invalid_reuse.get_json()["error"]["code"])
        with self.extension["database"].session() as session:
            self.assertEqual(
                1, session.scalar(select(func.count()).select_from(QuickTranscription))
            )
            self.assertEqual(1, session.scalar(select(func.count()).select_from(ApiIdempotency)))
            self.assertEqual(0, session.scalar(select(func.count()).select_from(Job)))
            self.assertEqual(
                changed_defaults,
                session.get(
                    WorkspaceSetting,
                    (initial_personal_workspace(session).id, "defaults.stt"),
                ).value_json,
            )

    def test_create_cleans_expired_uploads_before_quota_check(self):
        first = self._create(b"expired quota seed", key="quick-expired-quota-seed")
        owner = self._record(first["id"]).owner_subject
        expiry = utcnow() - timedelta(seconds=1)
        with self.extension["database"].immediate_session() as session:
            session.get(QuickTranscription, first["id"]).expires_at = expiry
            ownership = session.get(QuickTranscriptionOwner, first["id"])
            for index in range(19):
                record = QuickTranscription(
                    owner_subject=owner,
                    source_suffix=".wav",
                    size_bytes=1,
                    sha256=hashlib.sha256(f"expired-{index}".encode()).hexdigest(),
                    format="txt",
                    settings_json={},
                    state="uploading",
                    expires_at=expiry,
                )
                session.add(record)
                session.flush()
                session.add(
                    QuickTranscriptionOwner(
                        transcription_id=record.id,
                        user_id=ownership.user_id,
                        workspace_id=ownership.workspace_id,
                    )
                )

        with self.extension["database"].session() as session:
            self.assertEqual(
                20,
                session.scalar(
                    select(func.count())
                    .select_from(QuickTranscription)
                    .where(
                        QuickTranscription.owner_subject == owner,
                        QuickTranscription.state.not_in(["deleted", "expired"]),
                    )
                ),
            )

        admitted = self._create(b"fresh after expiry", key="quick-after-expiry")
        self.assertEqual("uploading", admitted["status"])
        with self.extension["database"].session() as session:
            self.assertEqual(
                20,
                session.scalar(
                    select(func.count())
                    .select_from(QuickTranscription)
                    .where(
                        QuickTranscription.owner_subject == owner,
                        QuickTranscription.state == "expired",
                    )
                ),
            )
            self.assertEqual(
                1,
                session.scalar(
                    select(func.count())
                    .select_from(QuickTranscription)
                    .where(
                        QuickTranscription.owner_subject == owner,
                        QuickTranscription.state.not_in(["deleted", "expired"]),
                    )
                ),
            )

    def test_multipart_shortcut_real_ffmpeg_and_raw_replay(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("FFmpeg is not installed")
        audio_bytes = io.BytesIO()
        with wave.open(audio_bytes, "wb") as output:
            output.setnchannels(1)
            output.setsampwidth(2)
            output.setframerate(16000)
            output.writeframes(b"\0\0" * 1600)
        content = audio_bytes.getvalue()
        headers = {**self.headers, "Idempotency-Key": "multipart-real-ffmpeg"}

        def submit(query=""):
            return self.client.post(
                f"/api/v1/transcriptions{query}",
                data={
                    "file": (io.BytesIO(content), "clip.wav"),
                    "options": '{"format":"srt"}',
                },
                headers=headers,
            )

        invalid = submit("?wait_seconds=300")
        self.assertEqual(400, invalid.status_code)
        with self.extension["database"].session() as session:
            self.assertEqual(0, session.scalar(select(func.count()).select_from(Job)))
        pending = submit()
        self.assertEqual(202, pending.status_code, pending.get_json())
        fake = _FakeQuickTranscriber(text="Multipart transcription")
        with patch(
            "pandrator.web.transcription.quick_transcription.transcribe_source_file_with_metadata",
            side_effect=fake.transcribe,
        ):
            self.assertTrue(self._worker().run_once())
        self.assertEqual(1, fake.asr_calls)
        complete = submit("?response=raw&wait_seconds=1")
        self.assertEqual(200, complete.status_code, complete.get_data(as_text=True))
        self.assertEqual("application/x-subrip", complete.mimetype)
        self.assertIn("Multipart transcription", complete.get_data(as_text=True))
        self.assertEqual(1, fake.asr_calls)
        with self.extension["database"].session() as session:
            self.assertEqual(1, session.scalar(select(func.count()).select_from(Job)))

    def test_owner_isolation_covers_quick_and_generic_job_routes(self):
        started = self._create_upload_start(key="quick-owner-isolation")
        identifier = started["id"]
        job_id = started["job_id"]
        with self.extension["database"].immediate_session() as session:
            user = User(
                id=new_id(),
                display_name="Another actual person",
                is_active=True,
                is_instance_admin=True,
            )
            session.add(user)
            session.flush()
            session.add(
                UserCredential(
                    user_id=user.id, login_name=f"private-test-{user.id}", auth_revision=1
                )
            )
            workspace = Workspace(
                id=new_id(),
                kind="personal",
                name="Another personal workspace",
                personal_owner_user_id=user.id,
                state="active",
                revision=1,
            )
            session.add(workspace)
            session.flush()
            session.add(
                WorkspaceMembership(workspace_id=workspace.id, user_id=user.id, role="owner")
            )
            other_user_id = user.id
        real_solo = self.extension["auth"].solo_access_allowed
        solo_patch = patch.object(
            self.extension["auth"],
            "solo_access_allowed",
            side_effect=lambda user_id, revision: (
                (user_id == other_user_id and revision == 1) or real_solo(user_id, revision)
            ),
        )
        solo_patch.start()
        self.addCleanup(solo_patch.stop)
        second = self.bootstrap.issue(
            subject="owner",
            kind="owner_session",
            user_id=other_user_id,
            auth_revision=1,
        )
        second_client = self.app.test_client()
        second_bootstrap = second_client.post("/api/v1/auth/bootstrap", json={"token": second})
        self.assertEqual(200, second_bootstrap.status_code, second_bootstrap.get_json())
        second_csrf = second_bootstrap.get_json()["csrf_token"]
        second_headers = {"X-CSRF-Token": second_csrf}

        self.assertEqual(
            404,
            second_client.get(f"/api/v1/transcriptions/{identifier}").status_code,
        )
        self.assertEqual(
            404,
            second_client.get(f"/api/v1/transcriptions/{identifier}/result?format=txt").status_code,
        )
        self.assertEqual(
            404,
            second_client.post(
                f"/api/v1/transcriptions/{identifier}/cancel",
                headers=second_headers,
            ).status_code,
        )
        self.assertEqual(
            404,
            second_client.delete(
                f"/api/v1/transcriptions/{identifier}",
                headers=second_headers,
            ).status_code,
        )
        for path in (f"/api/v1/jobs/{job_id}", f"/api/v1/work/{job_id}"):
            self.assertEqual(404, second_client.get(path).status_code)
        for path, headers in (
            (
                f"/api/v1/jobs/{job_id}/cancel",
                second_headers,
            ),
            (
                f"/api/v1/work/{job_id}/cancel",
                {**second_headers, "Idempotency-Key": "second-cancel-1"},
            ),
        ):
            self.assertEqual(404, second_client.post(path, headers=headers).status_code)
        self.assertEqual(200, self.client.get(f"/api/v1/jobs/{job_id}").status_code)
        for path in ("/api/v1/jobs", "/api/v1/work", "/api/v1/events/snapshot"):
            response = second_client.get(path)
            self.assertEqual(200, response.status_code)
            self.assertNotIn(job_id, response.get_data(as_text=True))
            self.assertNotIn(identifier, response.get_data(as_text=True))
        # Streaming skips private events but advances the reconnect cursor.
        stream = second_client.get("/api/v1/events?after=0", buffered=False)
        first = next(iter(stream.response)).decode()
        stream.close()
        self.assertNotIn(job_id, first)
        self.assertNotIn("transcription.quick", first)
        self.assertIn("stream.cursor", first)

    def test_admitted_worker_survives_browser_logout(self):
        started = self._create_upload_start(key="quick-worker-after-logout")
        response = self.client.post("/api/v1/auth/logout", headers=self.headers)
        self.assertEqual(200, response.status_code, response.get_json())
        self.assertEqual(
            401, self.client.get(f"/api/v1/transcriptions/{started['id']}").status_code
        )
        fake = _FakeQuickTranscriber()
        with self._fake_backend(fake):
            self.assertTrue(self._worker().run_once())
        self.assertEqual("succeeded", self.extension["jobs"].get(started["job_id"]).status)
        self.assertEqual(1, fake.asr_calls)

    def test_run_only_credential_receives_its_successful_admission_response(self):
        account = self.extension["auth"].initial_account()
        with self.extension["database"].immediate_session() as session:
            session.get(User, account.user_id).is_instance_admin = False
        # Exercise the future User role without opening the production login gate.
        real_solo = self.extension["auth"].solo_access_allowed
        solo_patch = patch.object(
            self.extension["auth"],
            "solo_access_allowed",
            side_effect=lambda user_id, revision: (
                (user_id == account.user_id and revision == account.auth_revision)
                or real_solo(user_id, revision)
            ),
        )
        solo_patch.start()
        self.addCleanup(solo_patch.stop)
        _, raw = self.extension["auth"].create_api_token(
            "Synthetic run-only transcription", scopes=["app.run"]
        )
        client = self.app.test_client()
        headers = {"Authorization": f"Bearer {raw}"}
        created = client.post(
            "/api/v1/transcriptions",
            json=self._payload(),
            headers={**headers, "Idempotency-Key": "run-only-admission"},
        )
        self.assertEqual(201, created.status_code, created.get_json())
        identifier = created.get_json()["id"]
        uploaded = client.put(
            f"/api/v1/transcriptions/{identifier}/chunks/0", data=b"fake audio", headers=headers
        )
        self.assertEqual(200, uploaded.status_code, uploaded.get_json())
        started = client.post(
            f"/api/v1/transcriptions/{identifier}/start", json={}, headers=headers
        )
        self.assertEqual(202, started.status_code, started.get_json())
        self.assertEqual(identifier, started.get_json()["id"])
        self.assertTrue(started.get_json()["job_id"])
        self.assertEqual(
            403, client.get(f"/api/v1/transcriptions/{identifier}", headers=headers).status_code
        )

    def test_run_only_multipart_command_can_replay_its_raw_result(self):
        _, raw = self.extension["auth"].create_api_token(
            "Synthetic run-only multipart", scopes=["app.run"]
        )
        client = self.app.test_client()
        headers = {"Authorization": f"Bearer {raw}", "Idempotency-Key": "run-only-multipart"}

        def submit():
            return client.post(
                "/api/v1/transcriptions?response=raw",
                data={
                    "file": (io.BytesIO(b"fake audio"), "clip.wav"),
                    "options": '{"format":"txt"}',
                },
                headers=headers,
            )

        first = submit()
        self.assertEqual(202, first.status_code, first.get_json())
        fake = _FakeQuickTranscriber(text="Run-only command result.")
        with self._fake_backend(fake):
            self.assertTrue(self._worker().run_once())
        replay = submit()
        self.assertEqual(200, replay.status_code, replay.get_data(as_text=True))
        self.assertIn("Run-only command result.", replay.get_data(as_text=True))

    def test_admitted_worker_survives_natural_browser_expiry(self):
        started = self._create_upload_start(key="quick-worker-after-browser-expiry")
        with self.extension["database"].immediate_session() as session:
            actor = session.get(JobActorRecord, started["job_id"])
            browser = session.get(BrowserAuthSession, actor.context_json["browser_session_id"])
            browser.expires_at = utcnow() - timedelta(seconds=1)
            browser.idle_expires_at = browser.expires_at
        self.assertEqual(
            401, self.client.get(f"/api/v1/transcriptions/{started['id']}").status_code
        )
        fake = _FakeQuickTranscriber()
        with self._fake_backend(fake):
            self.assertTrue(self._worker().run_once())
        self.assertEqual("succeeded", self.extension["jobs"].get(started["job_id"]).status)
        self.assertEqual(1, fake.asr_calls)

    def test_admitted_worker_survives_natural_api_expiry(self):
        created = self._create(key="quick-worker-after-api-expiry")
        self.assertEqual(200, self._upload(created["id"], 0, b"fake audio").status_code)
        token, raw = self.extension["auth"].create_api_token(
            "Synthetic admitted transcription",
            scopes=["app.read", "app.run"],
            expires_at=utcnow() + timedelta(minutes=10),
        )
        api_client = self.app.test_client()
        headers = {"Authorization": f"Bearer {raw}"}
        response = api_client.post(
            f"/api/v1/transcriptions/{created['id']}/start", json={}, headers=headers
        )
        self.assertEqual(202, response.status_code, response.get_json())
        started = response.get_json()
        with self.extension["database"].immediate_session() as session:
            session.get(ApiToken, token.id).expires_at = utcnow() - timedelta(seconds=1)
        self.assertEqual(
            401,
            api_client.get(f"/api/v1/transcriptions/{created['id']}", headers=headers).status_code,
        )
        fake = _FakeQuickTranscriber()
        with self._fake_backend(fake):
            self.assertTrue(self._worker().run_once())
        self.assertEqual("succeeded", self.extension["jobs"].get(started["job_id"]).status)
        self.assertEqual(1, fake.asr_calls)

    def test_waiting_upload_rechecks_credential_grants_after_writer_lock(self):
        created = self._create(key="quick-writer-revocation")
        token, raw = self.extension["auth"].create_api_token(
            "Synthetic waiting upload", scopes=["app.read", "app.run"]
        )
        principal = self.extension["auth"].resolve_api_token(
            raw,
            network_zone="loopback",
            target_instance_id=None,
        )
        context = AccessContext(actor_from_principal(principal))
        database = self.extension["database"]
        service = self.extension["quick_transcriptions"]
        waiting = threading.Event()
        finished = Future()
        request_thread_name = "private-upload-writer-race"

        def before_cursor_execute(
            _connection, _cursor, statement, _parameters, _execution_context, _many
        ):
            if (
                threading.current_thread().name == request_thread_name
                and statement.strip().upper() == "BEGIN IMMEDIATE"
            ):
                waiting.set()

        def upload():
            try:
                finished.set_result(service.upload_chunk(created["id"], context, 0, b"fake audio"))
            except BaseException as error:
                finished.set_exception(error)

        thread = threading.Thread(target=upload, name=request_thread_name)
        event.listen(database.engine, "before_cursor_execute", before_cursor_execute)
        try:
            with database.immediate_session() as session:
                thread.start()
                self.assertTrue(
                    waiting.wait(timeout=30), "Upload did not reach the held writer lock."
                )
                session.execute(
                    delete(ApiTokenWorkspaceGrant).where(
                        ApiTokenWorkspaceGrant.token_id == token.id
                    )
                )
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())
            with self.assertRaises(TranscriptionError) as failure:
                finished.result(timeout=30)
            self.assertEqual(404, failure.exception.status)
            self.assertEqual(0, self._record(created["id"]).uploaded_bytes)
            self.assertIsNone(self._record(created["id"]).job_id)
            self.assertFalse((service.root / created["id"]).exists())
        finally:
            event.remove(database.engine, "before_cursor_execute", before_cursor_execute)
            if thread.is_alive():
                thread.join(timeout=30)
            self.assertFalse(thread.is_alive())

    def test_expiry_queued_cancel_and_delete_remove_temporary_inputs(self):
        expiring = self._create(b"expire me", key="quick-expiring-upload")
        self.assertEqual(200, self._upload(expiring["id"], 0, b"expire me").status_code)
        expiring_path = self.paths.root / "quick-transcriptions" / expiring["id"]
        self.assertTrue((expiring_path / "chunk-0").exists())
        with self.extension["database"].session() as session:
            session.get(QuickTranscription, expiring["id"]).expires_at = utcnow() - timedelta(
                seconds=1
            )
        self.extension["quick_transcriptions"].cleanup()
        expired = self._record(expiring["id"])
        self.assertEqual("expired", expired.state)
        self.assertFalse(expiring_path.exists())
        self.assertEqual({}, expired.settings_json)
        self.assertEqual("", expired.sha256)
        self.assertEqual("", expired.source_suffix)

        queued = self._create_upload_start(b"queued cancel", key="quick-queued-cancel")
        queued_path = self.paths.root / "quick-transcriptions" / queued["id"]
        self.assertTrue((queued_path / "source.wav").exists())
        canceled = self.client.post(
            f"/api/v1/transcriptions/{queued['id']}/cancel",
            headers=self.headers,
        )
        self.assertEqual(200, canceled.status_code, canceled.get_json())
        self.assertEqual("canceled", canceled.get_json()["status"])
        self.assertFalse((queued_path / "source.wav").exists())
        if queued_path.exists():
            self.assertFalse(any(path.name.startswith("chunk-") for path in queued_path.iterdir()))

        deleted = self._create_upload_start(b"explicit delete", key="quick-explicit-delete")
        deleted_path = self.paths.root / "quick-transcriptions" / deleted["id"]
        self.assertTrue(deleted_path.exists())
        removed = self.client.delete(
            f"/api/v1/transcriptions/{deleted['id']}",
            headers=self.headers,
        )
        self.assertEqual(200, removed.status_code, removed.get_json())
        self.assertEqual("deleted", removed.get_json()["status"])
        self.assertFalse(deleted_path.exists())
        erased = self._record(deleted["id"])
        self.assertEqual({}, erased.settings_json)
        self.assertEqual("", erased.sha256)

    def test_running_delete_requests_worker_cancellation_and_preserves_original(self):
        original = self.paths.root.parent / f"{self.paths.root.name}-original-user-file.wav"
        original.write_bytes(b"original user bytes")
        self.addCleanup(original.unlink, missing_ok=True)
        started = self._create_upload_start(original.read_bytes(), key="quick-running-delete")
        identifier = started["id"]
        job_id = started["job_id"]
        source_path = self.paths.root / "quick-transcriptions" / identifier / "source.wav"
        fake = _FakeQuickTranscriber(block=True)
        worker = self._worker("quick-cancel-worker")
        worker_thread = threading.Thread(target=worker.run_once)
        with self._fake_backend(fake):
            worker_thread.start()
            # "running" is stored before the worker has its resources; a
            # cancellation in between is left to the worker's next round.
            self.assertTrue(fake.started.wait(30))
            self.assertEqual("running", self.extension["jobs"].get(job_id).status)
            response = self.client.delete(
                f"/api/v1/transcriptions/{identifier}", headers=self.headers
            )
            self.assertEqual(200, response.status_code, response.get_json())
            self.assertEqual("deleting", response.get_json()["status"])
            worker_thread.join(timeout=30)
        self.assertFalse(worker_thread.is_alive())
        self.assertEqual("canceled", self.extension["jobs"].get(job_id).status)
        self.extension["quick_transcriptions"].cleanup()
        self.assertFalse(source_path.exists())
        self.assertTrue(original.exists(), "the worker must not remove the caller's original")
        self.assertEqual("deleted", self._record(identifier).state)

    def test_large_results_are_paged_without_inline_transcript_storage(self):
        text = "x" * 35_000
        started = self._create_upload_start(b"large result", key="quick-large-result")
        fake = _FakeQuickTranscriber(text=text)
        with self._fake_backend(fake):
            self.assertTrue(self._worker("quick-large-worker").run_once())
        status = self.client.get(f"/api/v1/transcriptions/{started['id']}")
        self.assertEqual(200, status.status_code, status.get_json())
        self.assertFalse(status.get_json()["inline_result"])
        raw = self.client.get(f"/api/v1/transcriptions/{started['id']}/result?format=txt")
        self.assertEqual(text, raw.get_data(as_text=True))

        pages = []
        offset = 0
        while True:
            page = self.client.get(
                f"/api/v1/transcriptions/{started['id']}/result",
                query_string={"format": "txt", "offset": offset, "limit": 8192},
            )
            self.assertEqual(200, page.status_code, page.get_json())
            payload = page.get_json()
            pages.append(payload["content"])
            if payload["next_offset"] is None:
                break
            offset = payload["next_offset"]
        self.assertEqual(text, "".join(pages))

    def test_qwen_options_are_snapshotted_and_claim_native_resources(self):
        content = b"qwen source"
        created = self._create(
            content,
            key="quick-qwen-options",
            engine="qwen3",
            language="pl",
            format="srt",
            compute_backend="cuda",
            qwen_asr_model="qwen3_asr_1_7b",
            transcription_vocal_isolation="bs_roformer",
        )
        with self.extension["database"].session() as session:
            record = session.get(QuickTranscription, created["id"])
            settings = dict(record.settings_json)
        self.assertEqual("pl", settings["stt_language"])
        self.assertEqual("qwen3_asr_1_7b", settings["qwen_asr_model"])
        self.assertEqual("bs_roformer", settings["transcription_vocal_isolation"])
        self.assertEqual("cuda", settings["stt_compute_backend"])
        self.assertEqual("cuda", settings["qwen_asr_backend"])

        self.assertEqual(200, self._upload(created["id"], 0, content).status_code)
        started = self._start(created["id"])
        self.assertEqual(202, started.status_code, started.get_json())
        job = self.extension["jobs"].get(started.get_json()["job_id"])
        self.assertEqual(sorted(stt_resource_keys(settings)), job.resource_keys_json)
        self.assertIn("gpu:default", job.resource_keys_json)
        self.assertIn("service:tts:audio_cpp", job.resource_keys_json)

    def test_qwen_resolved_backend_uses_saved_qwen_backend_precedence(self):
        settings = {
            "stt_engine": "qwen3",
            "stt_language": "en",
            "stt_compute_backend": "auto",
            "qwen_asr_backend": "cuda",
        }
        with self.extension["database"].immediate_session() as session:
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="defaults.stt",
                    value_json=settings,
                    revision=1,
                )
            )

        created = self._create(b"saved Qwen backend", key="quick-qwen-saved-backend")
        self.assertEqual("qwen3", created["selection"]["resolved"]["engine"])
        self.assertEqual("cuda", created["selection"]["resolved"]["compute_backend"])

    def test_cloud_route_engine_sentinel_does_not_become_model(self):
        engine = "azure_mai_transcribe_2"
        initial = _empty_selection()
        initial["resolved"]["engine"] = engine
        output = SimpleNamespace(
            routing={"engine": engine, "model": engine},
            engine=engine,
            resolved_language="en",
            compute_backend="remote",
        )

        selection = _selection_after_transcription(
            initial,
            {
                "stt_engine": engine,
                "stt_language": "en",
                "stt_compute_backend": "auto",
            },
            output,
            {
                "metadata": {
                    "engine": engine,
                    "model": "MAI-Transcribe-2",
                    "remote": True,
                }
            },
        )

        self.assertEqual("MAI-Transcribe-2", selection["resolved"]["model"])
        self.assertIsNone(selection["runtime"]["model"])
        self.assertEqual("remote", selection["resolved"]["compute_backend"])

    def test_qwen_preflight_uses_format_timing_and_defers_auto_language(self):
        accepted = (
            ("auto", "txt"),
            ("automatic", "srt"),
            ("en", "json"),
            ("fil", "txt"),
            ("Arabic", "txt"),
            ("auto", "srt"),
        )
        for index, (language, transcript_format) in enumerate(accepted):
            with self.subTest(language=language, format=transcript_format):
                response = self.client.post(
                    "/api/v1/transcriptions",
                    json=self._payload(
                        b"qwen transcript-only source",
                        engine="qwen3",
                        language=language,
                        format=transcript_format,
                        transcription_vocal_isolation="mel_band_roformer",
                    ),
                    headers={
                        **self.headers,
                        "Idempotency-Key": f"quick-qwen-accepted-{index}",
                    },
                )
                self.assertEqual(201, response.status_code, response.get_json())

        rejected = (
            ("fil", "srt"),
            ("fil", "json"),
            ("Arabic", "srt"),
            ("Arabic", "json"),
        )
        for index, (language, transcript_format) in enumerate(rejected):
            with self.subTest(language=language, format=transcript_format):
                response = self.client.post(
                    "/api/v1/transcriptions",
                    json=self._payload(
                        b"qwen timed source",
                        engine="qwen3",
                        language=language,
                        format=transcript_format,
                    ),
                    headers={
                        **self.headers,
                        "Idempotency-Key": f"quick-qwen-rejected-{index}",
                    },
                )
                self.assertEqual(400, response.status_code, response.get_json())
                self.assertEqual("unsupported_language", response.get_json()["error"]["code"])

        with self.extension["database"].session() as session:
            self.assertEqual(
                len(accepted),
                session.scalar(select(func.count()).select_from(QuickTranscription)),
            )
            self.assertEqual(0, session.scalar(select(func.count()).select_from(Job)))

    def test_invalid_qwen_literals_are_rejected_by_schema(self):
        for index, override in enumerate(
            (
                {"qwen_asr_model": "qwen3_asr_9_9b"},
                {"transcription_vocal_isolation": "demucs"},
            )
        ):
            with self.subTest(override=override):
                response = self.client.post(
                    "/api/v1/transcriptions",
                    json=self._payload(**override),
                    headers={
                        **self.headers,
                        "Idempotency-Key": f"quick-qwen-schema-{index}",
                    },
                )
                self.assertEqual(400, response.status_code, response.get_json())
        with self.extension["database"].session() as session:
            self.assertEqual(
                0,
                session.scalar(select(func.count()).select_from(QuickTranscription)),
            )
        self.assertEqual([], list(self.extension["quick_transcriptions"].root.iterdir()))

    def test_explicit_quantization_validation_and_selection_provenance(self):
        saved_defaults = {
            "stt_engine": "whisper",
            "stt_language": "pl",
            "stt_model_quantization": "q8_0",
            "stt_compute_backend": "cpu",
        }
        with self.extension["database"].immediate_session() as session:
            session.add(
                WorkspaceSetting(
                    workspace_id=initial_personal_workspace(session).id,
                    key="defaults.stt",
                    value_json=dict(saved_defaults),
                    revision=1,
                )
            )

        invalid = self.client.post(
            "/api/v1/transcriptions",
            json=self._payload(
                b"invalid whisper quantization",
                engine="whisper",
                model_quantization="q8_0",
            ),
            headers={**self.headers, "Idempotency-Key": "quick-whisper-q8"},
        )
        self.assertEqual(400, invalid.status_code, invalid.get_json())
        error = invalid.get_json()["error"]
        self.assertEqual("validation_error", error["code"])
        self.assertIn("whisper", error["message"])
        self.assertIn("f16, q5_0", error["message"])
        with self.extension["database"].session() as session:
            self.assertEqual(
                0, session.scalar(select(func.count()).select_from(QuickTranscription))
            )
            self.assertEqual(0, session.scalar(select(func.count()).select_from(Job)))
            self.assertEqual(0, session.scalar(select(func.count()).select_from(ApiIdempotency)))
            self.assertEqual(
                saved_defaults,
                session.get(
                    WorkspaceSetting,
                    (initial_personal_workspace(session).id, "defaults.stt"),
                ).value_json,
            )
        self.assertEqual([], list(self.extension["quick_transcriptions"].root.iterdir()))

        legacy = self._create(b"legacy saved quantization", key="quick-legacy-q")
        self.assertEqual(
            {"model_quantization": {"from": "q8_0", "to": "f16"}},
            legacy["selection"]["normalization"],
        )
        self.assertEqual("pl", legacy["selection"]["resolved"]["language"])
        self.assertIsNone(legacy["selection"]["requested"]["language"])
        with self.extension["database"].session() as session:
            self.assertEqual(
                saved_defaults,
                session.get(
                    WorkspaceSetting,
                    (initial_personal_workspace(session).id, "defaults.stt"),
                ).value_json,
            )

        content = b"valid whisper q5"
        created = self._create(
            content,
            key="quick-whisper-q5",
            model_quantization="q5_0",
            format="json",
        )
        selection = created["selection"]
        self.assertIsNone(selection["requested"]["engine"])
        self.assertIsNone(selection["requested"]["language"])
        self.assertEqual("q5_0", selection["requested"]["model_quantization"])
        self.assertEqual("whisper", selection["resolved"]["engine"])
        self.assertEqual("pl", selection["resolved"]["language"])
        self.assertEqual("q5_0", selection["resolved"]["model_quantization"])
        self.assertEqual("ggml-large-v3-q5_0.bin", selection["resolved"]["model"])
        self.assertEqual({}, selection["normalization"])
        self.assertEqual(
            selection,
            self.client.get(f"/api/v1/transcriptions/{created['id']}").get_json()["selection"],
        )

        self.assertEqual(200, self._upload(created["id"], 0, content).status_code)
        started = self._start(created["id"])
        self.assertEqual(202, started.status_code, started.get_json())
        fake = _FakeQuickTranscriber()
        with self._fake_backend(fake):
            self.assertTrue(self._worker().run_once())

        status = self.client.get(f"/api/v1/transcriptions/{created['id']}?format=json").get_json()
        raw_result = self.client.get(
            f"/api/v1/transcriptions/{created['id']}/result?format=json"
        ).get_json()
        final_selection = status["selection"]
        self.assertEqual(final_selection, raw_result["selection"])
        self.assertEqual(final_selection, status["result"]["content"]["selection"])
        self.assertEqual("q5_0", final_selection["resolved"]["model_quantization"])
        self.assertEqual("whisper", final_selection["runtime"]["engine"])
        self.assertEqual("cpu", final_selection["runtime"]["compute_backend"])
        self.assertEqual("pl", final_selection["runtime"]["language"])
        self.assertIsNone(final_selection["runtime"]["model"])
        self.assertIsNone(final_selection["runtime"]["model_quantization"])
        self.assertEqual(
            "q5_0", self._record(created["id"]).settings_json["stt_model_quantization"]
        )

    def test_auto_quantization_is_checked_after_pure_route_before_provider(self):
        content = b"auto whisper q8"
        fake = _FakeQuickTranscriber()
        with patch(
            "pandrator.logic.dubbing.stt_backends.detect_stt_backend_statuses",
            side_effect=AssertionError("runtime discovery must not happen at admission"),
        ):
            created = self._create(
                content,
                key="quick-auto-q8",
                engine="auto",
                language="en",
                model_quantization="q8_0",
            )
        self.assertEqual("auto", created["selection"]["resolved"]["engine"])
        self.assertIsNone(created["selection"]["resolved"]["model"])
        self.assertEqual(200, self._upload(created["id"], 0, content).status_code)
        started = self._start(created["id"])
        self.assertEqual(202, started.status_code, started.get_json())

        with (
            patch(
                "pandrator.web.transcription.quick_transcription.run_cancellable",
                side_effect=fake.normalize,
            ),
            patch(
                "pandrator.logic.dubbing.stt_backends.detect_stt_backend_statuses",
                return_value={
                    "whisper": {"installed": True, "version": "0.8.40"},
                    "parakeet": {"installed": False},
                    "qwen3": {"installed": False, "version": "0.8.40"},
                },
            ),
            patch("pandrator.logic.dubbing.transcription.transcribe") as provider,
        ):
            self.assertTrue(self._worker().run_once())
        provider.assert_not_called()
        self.assertEqual("failed", self.extension["jobs"].get(started.get_json()["job_id"]).status)

    def test_non_qwen_quick_transcription_skips_qwen_preflight(self):
        with patch(
            "pandrator.logic.dubbing.qwen_asr.validate_transcription_settings",
            side_effect=AssertionError("Qwen preflight must not run"),
        ):
            created = self._create(
                b"whisper source",
                key="quick-whisper-arabic",
                engine="whisper",
                language="Arabic",
            )
        with self.extension["database"].session() as session:
            record = session.get(QuickTranscription, created["id"])
            self.assertEqual("whisper", record.settings_json["stt_engine"])
            self.assertEqual("ar", record.settings_json["stt_language"])

    def test_validation_auth_and_stt_resource_key_contract(self):
        base_headers = {**self.headers, "Idempotency-Key": "quick-invalid-1"}
        invalid_format = self.client.post(
            "/api/v1/transcriptions",
            json=self._payload(format="vtt"),
            headers=base_headers,
        )
        self.assertEqual(400, invalid_format.status_code, invalid_format.get_json())
        invalid_size = self.client.post(
            "/api/v1/transcriptions",
            json=self._payload(size_bytes=0),
            headers={**self.headers, "Idempotency-Key": "quick-invalid-2"},
        )
        self.assertEqual(400, invalid_size.status_code, invalid_size.get_json())
        invalid_extension = self.client.post(
            "/api/v1/transcriptions",
            json=self._payload(filename="clip.txt"),
            headers={**self.headers, "Idempotency-Key": "quick-invalid-3"},
        )
        self.assertEqual(400, invalid_extension.status_code, invalid_extension.get_json())
        missing_key = self.client.post(
            "/api/v1/transcriptions", json=self._payload(), headers=self.headers
        )
        self.assertEqual(400, missing_key.status_code, missing_key.get_json())
        unauthenticated = self.app.test_client().post(
            "/api/v1/transcriptions",
            json=self._payload(),
            headers={"Idempotency-Key": "quick-unauth-1"},
        )
        self.assertEqual(401, unauthenticated.status_code, unauthenticated.get_json())

        account = self.extension["auth"].initial_account()
        limited_token = self.bootstrap.issue(
            subject="limited",
            scopes=["app.read"],
            user_id=account.user_id,
            auth_revision=account.auth_revision,
        )
        limited_client = self.app.test_client()
        limited_bootstrap = limited_client.post(
            "/api/v1/auth/bootstrap", json={"token": limited_token}
        )
        self.assertEqual(200, limited_bootstrap.status_code)
        denied = limited_client.post(
            "/api/v1/transcriptions",
            json=self._payload(),
            headers={"Idempotency-Key": "quick-scope-1"},
        )
        self.assertEqual(403, denied.status_code, denied.get_json())

        self.assertEqual(["service:stt", "gpu:default"], stt_resource_keys({}))
        self.assertEqual(
            ["service:stt", "gpu:default"],
            stt_resource_keys({"compute_backend": "cuda"}),
        )
        cuda = self._create(
            b"cuda resource",
            key="quick-cuda-resource",
            compute_backend="cuda",
        )
        self.assertEqual(200, self._upload(cuda["id"], 0, b"cuda resource").status_code)
        started = self._start(cuda["id"])
        self.assertEqual(202, started.status_code, started.get_json())
        self.assertEqual(
            sorted(stt_resource_keys(self._record(cuda["id"]).settings_json)),
            self.extension["jobs"].get(started.get_json()["job_id"]).resource_keys_json,
        )


if __name__ == "__main__":
    unittest.main()
