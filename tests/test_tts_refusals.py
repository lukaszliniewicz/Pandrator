"""Provider refusals stop retrying, and every retry and failure says why."""

from __future__ import annotations

import base64
import io
import json
import threading
import time
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests
from sqlalchemy import select

from pandrator.logic import elevenlabs_v4_audio, tts_handler
from pandrator.logic.google_tts_audio import TtsNoAudioError, decode_google_wav_response
from pandrator.logic.tts_retry import (
    NO_AUDIO_MAX_ATTEMPTS,
    retry_reason_suffix,
    tts_failure_reason,
)
from pandrator.web.cast import plan_blocks
from pandrator.web.db.models import GenerationRun
from pandrator.web.providers.tts_provider_contracts import TtsBatchResult, TtsProviderError
from pandrator.web.providers.tts_providers import TtsCapabilities
from tests import test_generation_missing_only as missing_only
from tests.test_elevenlabs_v4 import FakeConnection, _frame, _install_fake_connect
from tests.test_google_tts_audio import ENDPOINT, response
from tests.test_tts_retry import audio_response, provider_error, silero_settings


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"candidates": [{"finishReason": "SAFETY"}]}, "SAFETY"),
        ({"promptFeedback": {"blockReason": "PROHIBITED_CONTENT"}}, "PROHIBITED_CONTENT"),
    ],
)
def test_google_refusal_names_its_reason(payload, reason):
    with pytest.raises(TtsNoAudioError) as raised:
        decode_google_wav_response(response(payload), ENDPOINT, "Vertex AI", interactions=False)
    assert raised.value.refusal_reason == reason
    assert str(raised.value) == f"Vertex AI declined to synthesise this text ({reason})."
    assert tts_failure_reason(raised.value) == "content_refused"


def test_google_response_without_audio_or_reason_is_no_audio():
    with pytest.raises(TtsNoAudioError) as raised:
        decode_google_wav_response(
            response({"candidates": [{"finishReason": "STOP", "content": {"parts": []}}]}),
            ENDPOINT,
            "Vertex AI",
            interactions=False,
        )
    assert raised.value.refusal_reason == ""
    assert tts_failure_reason(raised.value) == "no_audio"


def test_google_empty_audio_data_is_no_audio_in_both_decoders():
    empty_wav = {
        "candidates": [
            {"content": {"parts": [{"inlineData": {"mimeType": "audio/wav", "data": ""}}]}}
        ]
    }
    with pytest.raises(TtsNoAudioError) as raised:
        decode_google_wav_response(response(empty_wav), ENDPOINT, "Vertex AI", interactions=False)
    assert tts_failure_reason(raised.value) == "no_audio"

    empty_pcm = {
        "candidates": [
            {
                "content": {
                    "parts": [{"inlineData": {"mimeType": "audio/L16;rate=24000", "data": ""}}]
                }
            }
        ]
    }
    with pytest.raises(TtsNoAudioError) as raised:
        tts_handler._google_tts_pcm_response(response(empty_pcm), ENDPOINT, "Gemini")
    assert tts_failure_reason(raised.value) == "no_audio"

    malformed = {
        "candidates": [
            {"content": {"parts": [{"inlineData": {"mimeType": "audio/wav", "data": 7}}]}}
        ]
    }
    with pytest.raises(RuntimeError):
        decode_google_wav_response(response(malformed), ENDPOINT, "Vertex AI", interactions=False)


def _synthesize(error, *, retry_callback, max_attempts=10):
    post = Mock(return_value=audio_response())
    wait = Mock(return_value=True)
    with (
        patch.object(tts_handler.requests, "post", post),
        patch.object(tts_handler, "wait_for_retry", wait),
        patch.object(tts_handler, "_decode_audio_response", side_effect=error),
        pytest.raises(tts_handler.TtsGenerationError) as raised,
    ):
        tts_handler.text_to_audio(
            "A line the provider will not read",
            silero_settings(),
            max_attempts=max_attempts,
            silero_base_url="https://silero.invalid",
            retry_callback=retry_callback,
        )
    return post, raised.value


def test_stated_refusal_is_not_retried():
    retry_callback = Mock()
    post, error = _synthesize(
        TtsNoAudioError("declined", refusal_reason="SAFETY"),
        retry_callback=retry_callback,
    )

    assert post.call_count == 1
    retry_callback.assert_not_called()
    assert (error.reason, error.retryable) == ("content_refused", False)


def test_empty_audio_is_retried_a_few_times_with_its_reason():
    reasons = []

    def retry(attempt, total, delay, reason=""):
        reasons.append(reason)

    post, error = _synthesize(TtsNoAudioError("empty"), retry_callback=retry)

    assert post.call_count == NO_AUDIO_MAX_ATTEMPTS
    assert reasons == ["no_audio"] * (NO_AUDIO_MAX_ATTEMPTS - 1)
    assert (error.reason, error.retryable) == ("no_audio", False)
    assert f"after {NO_AUDIO_MAX_ATTEMPTS} attempt(s)" in str(error)


def test_three_argument_retry_callbacks_still_work():
    calls = []

    def retry(attempt, total, delay):
        calls.append((attempt, total))

    _post, error = _synthesize(TtsNoAudioError("empty"), retry_callback=retry)

    assert calls == [(2, 10), (3, 10)]
    assert error.reason == "no_audio"


def test_retry_reasons_have_short_labels():
    rate_limited = provider_error({})
    rate_limited.response.status_code = 429  # type: ignore[attr-defined]

    assert tts_failure_reason(rate_limited) == "rate_limited"
    assert retry_reason_suffix("rate_limited") == ": rate limited"
    assert retry_reason_suffix("") == ""


class RefusedSegmentRunTests(unittest.TestCase):
    """A declined segment fails alone; the run finishes partial."""

    # Borrow the generation fixture without collecting its tests again.
    setUp = missing_only.GenerationMissingOnlyTests.setUp
    _override = staticmethod(missing_only.GenerationMissingOnlyTests._override)
    _create_case = missing_only.GenerationMissingOnlyTests._create_case
    _job_payload = missing_only.GenerationMissingOnlyTests._job_payload

    def _run(self, texts, synthesize):
        session_id, _revision, segment_ids = self._create_case(texts=texts)
        started = self.generation.start(session_id, run_override=self._override())
        finished, progress_details = self._execute(started, synthesize)
        return started["id"], segment_ids, finished, progress_details

    def _execute(self, started, synthesize, synthesize_batch=None):
        payload = self._job_payload(started["job_id"])
        progress_details = []
        capabilities = (
            TtsCapabilities(batch_synthesis=True, streaming_batch=True, max_batch_size=2)
            if synthesize_batch is not None
            else TtsCapabilities(batch_synthesis=False, streaming_batch=False)
        )
        with (
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=synthesize),
            patch.object(
                self.handlers.tts_providers, "synthesize_batch", side_effect=synthesize_batch
            ),
            patch.object(
                self.handlers.tts_providers, "synthesis_capabilities", return_value=capabilities
            ),
        ):
            finished = self.handlers.run_generation(
                {
                    "generation_run_id": started["id"],
                    "segment_ids": payload["segment_ids"],
                    "operation": payload["operation"],
                },
                lambda _value, detail=None: progress_details.append(detail),
                threading.Event(),
            )
        return finished, progress_details

    def test_refused_segment_is_skipped_and_reported(self):
        from pydub import AudioSegment

        calls = []

        def synthesize(text, _settings, **_kwargs):
            calls.append(text)
            if text == "Bravo":
                raise tts_handler.TtsGenerationError(
                    "Vertex AI declined to synthesise this text (SAFETY).",
                    retryable=False,
                    reason="content_refused",
                )
            return AudioSegment.silent(duration=20)

        run_id, segment_ids, finished, details = self._run(
            ["Alpha", "Bravo", "Charlie"], synthesize
        )

        self.assertEqual(["Alpha", "Bravo", "Charlie"], calls)
        self.assertEqual("partial", finished["status"])
        self.assertEqual(1, finished["remaining"])
        self.assertEqual(
            [(segment_ids[1], "content_refused")],
            [(item["segment_id"], item["reason"]) for item in finished["failed_segments"]],
        )
        self.assertIn("SAFETY", finished["failed_segments"][0]["message"])
        self.assertIn("Skipped passage 2 of 3: the provider declined the text", details)
        with self.database.session() as session:
            self.assertEqual("partial", session.get(GenerationRun, run_id).status)
            statuses = [
                plan_blocks.block_by_id(session, segment_id).status for segment_id in segment_ids
            ]
        self.assertEqual(["completed", "failed", "completed"], statuses)

    def test_declined_regeneration_keeps_the_earlier_take(self):
        from pydub import AudioSegment

        def succeed(_text, _settings, **_kwargs):
            return AudioSegment.silent(duration=20)

        def decline(_text, _settings, **_kwargs):
            raise tts_handler.TtsGenerationError(
                "Gemini declined to synthesise this text (SAFETY).",
                retryable=False,
                reason="content_refused",
            )

        run_id, segment_ids, first, _details = self._run(["Alpha", "Bravo", "Charlie"], succeed)
        self.assertEqual("completed", first["status"])
        with self.database.session() as session:
            session_id = session.get(GenerationRun, run_id).session_id
        regenerated = self.generation.start(
            session_id,
            run_override=self._override(),
            segment_ids=segment_ids[1:2],
            generation_run_id=run_id,
            operation="regenerate",
        )
        finished, _details = self._execute(regenerated, decline)

        self.assertEqual(
            [(segment_ids[1], "content_refused", True)],
            [
                (item["segment_id"], item["reason"], item["kept_previous_take"])
                for item in finished["failed_segments"]
            ],
        )
        self.assertEqual("partial", finished["status"])
        with self.database.session() as session:
            self.assertEqual("completed", plan_blocks.block_by_id(session, segment_ids[1]).status)
            self.assertEqual("partial", session.get(GenerationRun, regenerated["id"]).status)

    def test_retryable_grouped_batch_error_is_retried_alone_but_never_skipped(self):
        from pydub import AudioSegment

        batched = []

        def batch(items, **_kwargs):
            for item in items:
                batched.append(item.id)
                yield TtsBatchResult(
                    id=item.id,
                    error=TtsProviderError("gemini", "synthesize", "busy", retryable=True),
                )

        def recover(_text, _settings, **_kwargs):
            return AudioSegment.silent(duration=20)

        session_id, _revision, _ids = self._create_case(texts=["One", "Two"])
        started = self.generation.start(session_id, run_override=self._override(tts_batch_size=2))
        finished, _details = self._execute(started, recover, batch)
        self.assertEqual(("completed", 2), (finished["status"], finished["generated"]))
        self.assertEqual(2, len(batched))

        def still_busy(_text, _settings, **_kwargs):
            raise tts_handler.TtsGenerationError(
                "budget expired", retryable=True, reason="no_audio"
            )

        session_id, _revision, _ids = self._create_case(texts=["Three", "Four"])
        started = self.generation.start(session_id, run_override=self._override(tts_batch_size=2))
        finished, _details = self._execute(started, still_busy, batch)
        self.assertEqual("partial", finished["status"])
        self.assertEqual(2, len(finished["failed_segments"]))
        with self.database.session() as session:
            self.assertEqual("partial", session.get(GenerationRun, started["id"]).status)

    def test_lost_ownership_while_skipping_writes_nothing(self):
        from pandrator.web.access.contracts import AccessDenied
        from pandrator.web.generation import workflow_generation_execution as execution

        revoked = threading.Event()
        original = execution.require_generation_execution

        def require(*args, **kwargs):
            if revoked.is_set():
                raise AccessDenied()
            return original(*args, **kwargs)

        def batch(items, **_kwargs):
            refusal = TtsProviderError("gemini", "synthesize", "declined", retryable=False)
            refusal.__cause__ = TtsNoAudioError("declined", refusal_reason="SAFETY")
            for item in items:
                revoked.set()  # another worker takes over before the skip is saved
                yield TtsBatchResult(id=item.id, error=refusal)

        def unused(_text, _settings, **_kwargs):
            raise AssertionError("a refused grouped segment is not retried alone")

        # The grouped path skips inside the segment's try block, so a denial
        # there reaches the generic failure handler.
        session_id, _revision, segment_ids = self._create_case(texts=["One", "Two"])
        started = self.generation.start(session_id, run_override=self._override(tts_batch_size=2))
        with (
            patch.object(execution, "require_generation_execution", side_effect=require),
            self.assertRaises(AccessDenied),
        ):
            self._execute(started, unused, batch)
        with self.database.session() as session:
            self.assertNotEqual("failed", session.get(GenerationRun, started["id"]).status)
            self.assertNotEqual("failed", plan_blocks.block_by_id(session, segment_ids[0]).status)

    def test_a_refusal_breaks_a_run_of_empty_responses(self):
        sequence = iter(["no_audio", "content_refused", "no_audio", "no_audio"])

        def synthesize(_text, _settings, **_kwargs):
            raise tts_handler.TtsGenerationError(
                "declined or empty", retryable=False, reason=next(sequence)
            )

        _run_id, _segment_ids, finished, _details = self._run(
            ["One", "Two", "Three", "Four"], synthesize
        )

        self.assertEqual("partial", finished["status"])
        self.assertEqual(4, len(finished["failed_segments"]))

    def test_retryable_empty_audio_marks_each_passage_failed_and_ends_partial(self):
        def synthesize(_text, _settings, **_kwargs):
            raise tts_handler.TtsGenerationError(
                "budget expired", retryable=True, reason="no_audio"
            )

        _run_id, segment_ids, finished, _details = self._run(["One", "Two"], synthesize)
        self.assertEqual("partial", finished["status"])
        self.assertEqual(
            sorted(segment_ids),
            sorted(item["segment_id"] for item in finished["failed_segments"]),
        )
        with self.database.session() as session:
            self.assertEqual(
                ["failed", "failed"],
                [plan_blocks.block_by_id(session, segment_id).status for segment_id in segment_ids],
            )

    def test_run_fails_when_several_segments_in_a_row_return_no_audio(self):
        def synthesize(_text, _settings, **_kwargs):
            raise tts_handler.TtsGenerationError(
                "Vertex AI returned no decodable WAV audio payload.",
                retryable=False,
                reason="no_audio",
            )

        with self.assertRaises(tts_handler.TtsGenerationError):
            self._run(["One", "Two", "Three", "Four"], synthesize)

    def test_regenerating_good_block_when_service_is_down_keeps_it_completed(self):
        from pydub import AudioSegment

        from pandrator.web.db.models import AudioTake, Job
        from pandrator.web.jobs import jobs as job_module

        def succeed(_text, _settings, **_kwargs):
            return AudioSegment.silent(duration=20)

        run_id, segment_ids, first, _details = self._run(["Alpha", "Bravo", "Charlie"], succeed)
        self.assertEqual("completed", first["status"])
        with self.database.session() as session:
            session_id = session.get(GenerationRun, run_id).session_id
            session.get(Job, session.get(GenerationRun, run_id).job_id).status = "succeeded"
            original_take = session.scalar(
                select(AudioTake.id).where(
                    AudioTake.generation_segment_id == segment_ids[1],
                    AudioTake.is_active.is_(True),
                )
            )
        regenerated = self.generation.start(
            session_id,
            run_override=self._override(),
            segment_ids=segment_ids[1:2],
            generation_run_id=run_id,
            operation="regenerate",
        )
        worker = job_module.Worker(
            self.services["jobs"],
            "regen-worker",
            {"generation.run": self.handlers.handlers()["generation.run"]},
        )

        def down(_text, _settings, **_kwargs):
            raise tts_handler.TtsGenerationError(
                "The speech service declined the text (SAFETY).",
                retryable=False,
                reason="content_refused",
            )

        with (
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=down),
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
            ),
        ):
            self.assertTrue(worker.run_once())

        with self.database.session() as session:
            self.assertEqual("completed", plan_blocks.block_by_id(session, segment_ids[1]).status)
            active_take = session.scalar(
                select(AudioTake.id).where(
                    AudioTake.generation_segment_id == segment_ids[1],
                    AudioTake.is_active.is_(True),
                )
            )
            self.assertEqual(original_take, active_take)
            # The original full run stays completed; the earlier audio is kept.
            self.assertEqual("completed", session.get(GenerationRun, run_id).status)
            self.assertEqual("succeeded", session.get(Job, regenerated["job_id"]).status)

    def test_partial_run_with_timing_repair_on_keeps_its_message(self):
        from pydub import AudioSegment

        calls = []

        def synthesize(text, _settings, **_kwargs):
            calls.append(text)
            if text == "Bravo":
                raise tts_handler.TtsGenerationError(
                    "Vertex AI declined to synthesise this text (SAFETY).",
                    retryable=False,
                    reason="content_refused",
                )
            return AudioSegment.silent(duration=20)

        with patch(
            "pandrator.web.workflow.workflow_handlers._voiceover_second_pass",
            return_value="repair",
        ):
            _run_id, _segment_ids, finished, details = self._run(
                ["Alpha", "Bravo", "Charlie"], synthesize
            )
        self.assertEqual("partial", finished["status"])
        self.assertIn(
            "Generation saved; 1 segment(s) remain, 1 declined or without audio",
            details[-1],
        )
        self.assertFalse(any("Voiceover timing checked" in item for item in details))

    def test_cancel_during_a_retry_wait_leaves_the_run_canceled(self):
        from pandrator.web.jobs import jobs as job_module

        session_id, _revision, segment_ids = self._create_case(texts=["Alpha", "Bravo"])
        started = self.generation.start(session_id, run_override=self._override())
        worker = job_module.Worker(
            self.services["jobs"],
            "cancel-worker",
            {"generation.run": self.handlers.handlers()["generation.run"]},
        )
        requested = threading.Event()

        def waiting(_text, _settings, **kwargs):
            cancel = kwargs.get("cancel_event")
            requested.set()
            if cancel is not None:
                cancel.wait(10)
            return None

        with (
            patch.object(self.handlers.tts_providers, "synthesize", side_effect=waiting),
            patch.object(
                self.handlers.tts_providers,
                "synthesis_capabilities",
                return_value=TtsCapabilities(batch_synthesis=False, streaming_batch=False),
            ),
        ):
            runner = threading.Thread(target=worker.run_once, daemon=True)
            runner.start()
            self.assertTrue(requested.wait(10))
            self.services["jobs"].request_cancel(started["job_id"])
            runner.join(timeout=10)

        job = self.services["jobs"].get(started["job_id"])
        self.assertEqual("canceled", job.status)
        with self.database.session() as session:
            self.assertEqual("canceled", session.get(GenerationRun, started["id"]).status)
            self.assertNotEqual("failed", plan_blocks.block_by_id(session, segment_ids[0]).status)


def test_exhausted_retry_budget_is_not_mistaken_for_a_refusal():
    from pandrator.logic.tts_retry import TtsRetryBudgetExceeded

    exhausted = TtsRetryBudgetExceeded("The TTS retry budget expired.")
    exhausted.__cause__ = TtsNoAudioError("empty")

    assert tts_failure_reason(exhausted) == "timeout"


class _FakeSpeechServer:
    """A local HTTP server that answers speech requests from a list."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.requests: list[dict] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                owner.requests.append({"path": self.path, "body": body})
                answer = (
                    owner.answers.pop(0)
                    if owner.answers
                    else (
                        500,
                        {"Content-Type": "application/json"},
                        b'{"detail":"no synthetic answer left"}',
                    )
                )
                if callable(answer):
                    answer = answer()
                status, headers, payload = answer
                self.send_response(status)
                for key, value in headers.items():
                    if key.lower() != "content-length":
                        self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                self.wfile.flush()

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=30)


def _wav_audio() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(b"\x00\x00" * 160)
    return buffer.getvalue()


def test_removed_custom_connection_is_a_configuration_fault_before_any_attempt():
    waited = Mock()
    settings = {
        "service": "Custom",
        "openai_audio_endpoint": "removed",
        "provider_configs": [
            {
                "id": "remaining",
                "name": "Remaining",
                "provider": "openai",
                "api_base": "https://remaining.invalid/v1",
            }
        ],
    }
    with (
        patch.object(tts_handler, "wait_for_retry", waited),
        patch.object(tts_handler, "_validate_openai_compatible_endpoint") as validate,
        pytest.raises(tts_handler.TtsConfigurationError) as raised,
    ):
        tts_handler.text_to_audio("Hello.", settings, max_attempts=10)

    assert "removed" in str(raised.value)
    assert "not defined" in str(raised.value)
    waited.assert_not_called()
    validate.assert_not_called()


def test_vertex_auth_transport_failure_is_retried(monkeypatch):
    import google.auth
    from google.auth.exceptions import TransportError

    settings = {"service": tts_handler.VERTEX_SERVICE}
    attempts = []
    real_access_token = tts_handler._vertex_access_token

    class RefreshingCredentials:
        valid = False
        token = None

        def refresh(self, _request):
            attempts.append(1)
            if len(attempts) == 1:
                raise TransportError("Connection broken: network is unreachable")
            self.token = "synthetic-token"
            self.valid = True

    monkeypatch.setattr(
        google.auth, "default", lambda **_kwargs: (RefreshingCredentials(), "synthetic-project")
    )
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)

    def request_audio(_text, _tts_settings):
        real_access_token({"vertex_project": "synthetic-project"})
        return SimpleNamespace(raise_for_status=lambda: None)

    monkeypatch.setattr(tts_handler, "_request_vertex_ai_audio", request_audio)
    monkeypatch.setattr(tts_handler, "_decode_audio_response", lambda _response: object())
    monkeypatch.setattr(tts_handler, "wait_for_retry", lambda *_args, **_kwargs: True)
    with patch.object(tts_handler.time, "sleep", lambda _delay: None):
        result = tts_handler.text_to_audio("Hello.", settings, max_attempts=3)
    assert result is not None
    assert len(attempts) == 2


def test_exhausted_vertex_auth_transport_failure_names_the_network(monkeypatch):
    import google.auth
    from google.auth.exceptions import TransportError

    settings = {"service": tts_handler.VERTEX_SERVICE}
    attempts = []

    class BrokenCredentials:
        valid = False
        token = None

        def refresh(self, _request):
            attempts.append(1)
            raise TransportError("Connection broken: Failed to establish a new connection")

    monkeypatch.setattr(
        google.auth, "default", lambda **_kwargs: (BrokenCredentials(), "synthetic-project")
    )
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setattr(tts_handler, "wait_for_retry", lambda *_args, **_kwargs: True)
    with patch.object(tts_handler.time, "sleep", lambda _delay: None):
        with pytest.raises(tts_handler.TtsGenerationError) as raised:
            tts_handler.text_to_audio("Hello.", settings, max_attempts=3)
    assert len(attempts) == 3
    assert raised.value.retryable
    message = str(raised.value)
    assert "Failed to establish a new connection" in message
    assert "credentials are not configured" not in message


def test_missing_vertex_credentials_stop_after_one_attempt(monkeypatch):
    import google.auth
    from google.auth.exceptions import DefaultCredentialsError

    def missing(**_kwargs):
        raise DefaultCredentialsError("synthetic missing ADC")

    monkeypatch.setattr(google.auth, "default", missing)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    waited = Mock()
    with (
        patch.object(tts_handler, "wait_for_retry", waited),
        pytest.raises(tts_handler.TtsGenerationError) as raised,
    ):
        tts_handler.text_to_audio(
            "Hello.", {"service": tts_handler.VERTEX_SERVICE}, max_attempts=10
        )
    assert not raised.value.retryable
    assert "after 1 attempt(s)" in str(raised.value)
    assert "credentials" in str(raised.value)
    waited.assert_not_called()


def test_fake_server_401_stops_after_one_attempt_and_keeps_provider_reason():
    with _FakeSpeechServer(
        [
            (
                401,
                {"Content-Type": "application/json"},
                b'{"detail":"Invalid API key for this speech service."}',
            )
        ]
    ) as server:
        waited = Mock()
        with (
            patch.object(tts_handler, "wait_for_retry", waited),
            pytest.raises(tts_handler.TtsGenerationError) as raised,
        ):
            tts_handler.text_to_audio(
                "Hello.",
                silero_settings(),
                silero_base_url=server.url,
                max_attempts=5,
            )
    assert len(server.requests) == 1
    waited.assert_not_called()
    assert not raised.value.retryable
    assert "HTTP 401" in str(raised.value)
    assert "Invalid API key for this speech service." in str(raised.value)
    assert "after 1 attempt(s)" in str(raised.value)


def test_shared_429_cooldown_is_published_before_the_local_budget_exits(monkeypatch):
    from pandrator.logic.tts_retry import TtsRetryGate
    from tests.test_tts_retry import FakeClock

    clock = FakeClock()
    provider_times = []

    def gate_waiter(delay, _event=None):
        clock.advance(delay)
        return True

    monkeypatch.setattr(
        tts_handler, "_TTS_RETRY_GATE", TtsRetryGate(clock=clock, waiter=gate_waiter)
    )
    monkeypatch.setattr(tts_handler, "wait_for_retry", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(tts_handler, "_decode_audio_response", lambda _response: object())

    def rate_limited():
        provider_times.append(clock())
        return (
            429,
            {"Content-Type": "application/json", "Retry-After": "5"},
            b'{"detail":"slow down"}',
        )

    def ok():
        provider_times.append(clock())
        return (200, {"Content-Type": "audio/wav"}, _wav_audio())

    with _FakeSpeechServer([rate_limited, ok]) as server:
        with pytest.raises(tts_handler.TtsGenerationError):
            tts_handler.text_to_audio(
                "Hello.",
                silero_settings(retry_timeout_seconds=1),
                silero_base_url=server.url,
                max_attempts=2,
            )
        result = tts_handler.text_to_audio(
            "Hello.",
            silero_settings(retry_timeout_seconds=20),
            silero_base_url=server.url,
            max_attempts=2,
        )
    assert result is not None
    assert provider_times == [0.0, 5.0]


def test_fake_server_429_reset_in_milliseconds_waits_seconds_and_recovers(monkeypatch):
    from pandrator.logic.tts_retry import TtsRetryGate
    from tests.test_tts_retry import FakeClock

    clock = FakeClock()

    def gate_waiter(delay, _event=None):
        clock.advance(delay)
        return True

    monkeypatch.setattr(
        tts_handler, "_TTS_RETRY_GATE", TtsRetryGate(clock=clock, waiter=gate_waiter)
    )
    reset_ms = int((time.time() + 30) * 1000)
    with _FakeSpeechServer(
        [
            (
                429,
                {"Content-Type": "application/json", "X-RateLimit-Reset": str(reset_ms)},
                b'{"detail":"slow down"}',
            ),
            (200, {"Content-Type": "audio/wav"}, _wav_audio()),
        ]
    ) as server:
        delays: list[float] = []

        def wait(delay, _event=None):
            delays.append(float(delay))
            clock.advance(float(delay))
            return True

        with (
            patch.object(tts_handler, "wait_for_retry", side_effect=wait),
            patch.object(tts_handler, "_decode_audio_response", return_value=object()),
        ):
            result = tts_handler.text_to_audio(
                "Hello.",
                silero_settings(),
                silero_base_url=server.url,
                max_attempts=3,
            )
    assert result is not None
    assert len(server.requests) == 2
    assert len(delays) == 1
    assert 25.0 <= delays[0] <= 35.0


def test_fake_server_reset_in_milliseconds_beyond_budget_stops_and_names_limit():
    reset_ms = int((time.time() + 3600) * 1000)
    with _FakeSpeechServer(
        [
            (
                429,
                {"Content-Type": "application/json", "X-RateLimit-Reset": str(reset_ms)},
                b'{"detail":"rate limited"}',
            )
        ]
    ) as server:
        waited = Mock()
        with (
            patch.object(tts_handler, "wait_for_retry", waited),
            pytest.raises(tts_handler.TtsGenerationError) as raised,
        ):
            tts_handler.text_to_audio(
                "Hello.",
                silero_settings(retry_timeout_seconds=10),
                silero_base_url=server.url,
                max_attempts=3,
            )
    assert len(server.requests) == 1
    waited.assert_not_called()
    message = str(raised.value)
    assert "rate limit ends in about 60 minutes" in message
    assert "Pandrator waits at most 1 minute" in message
    assert "Continue the run after that." in message
    assert "HTTP 429" in message


def test_fake_server_empty_audio_gets_three_tries_and_names_no_audio():
    with _FakeSpeechServer(
        [
            (200, {"Content-Type": "audio/wav", "Content-Length": "0"}, b""),
            (200, {"Content-Type": "audio/wav", "Content-Length": "0"}, b""),
            (200, {"Content-Type": "audio/wav", "Content-Length": "0"}, b""),
        ]
    ) as server:
        delays: list[float] = []
        with (
            patch.object(
                tts_handler,
                "wait_for_retry",
                side_effect=lambda delay, _event=None: delays.append(delay) or True,
            ),
            pytest.raises(tts_handler.TtsGenerationError) as raised,
        ):
            tts_handler.text_to_audio(
                "Hello.",
                silero_settings(),
                silero_base_url=server.url,
                max_attempts=5,
            )
    assert len(server.requests) == NO_AUDIO_MAX_ATTEMPTS
    assert len(delays) == NO_AUDIO_MAX_ATTEMPTS - 1
    assert raised.value.reason == "no_audio"
    assert not raised.value.retryable
    assert "empty response instead of audio" in str(raised.value)
    assert f"after {NO_AUDIO_MAX_ATTEMPTS} attempt(s)" in str(raised.value)


def _elevenlabs_turbo_settings(output_format: str = "pcm_24000"):
    return {
        "service": tts_handler.ELEVENLABS_SERVICE,
        "elevenlabs_model": elevenlabs_v4_audio.ELEVENLABS_V4_TURBO_MODEL,
        "speaker": "voice-id",
        "language": "en-US",
        "elevenlabs_output_format": output_format,
        "provider_configs": [
            {
                "id": "elevenlabs",
                "api_key": "test-secret-key",
                "api_base": "https://eleven.example.test",
            }
        ],
    }


def test_turbo_dropped_before_text_is_retried(monkeypatch):
    pcm = b"\x00\x00\xff\x7f" * 10
    connection = FakeConnection([_frame(audio=base64.b64encode(pcm).decode(), is_final=True)])
    connects = 0

    def connect(*_args, **_kwargs):
        nonlocal connects
        connects += 1
        if connects == 1:
            raise ConnectionResetError("dropped before the text")
        return connection

    _install_fake_connect(monkeypatch, connect)
    delays: list[float] = []
    with patch.object(
        tts_handler,
        "wait_for_retry",
        side_effect=lambda delay, _event=None: delays.append(delay) or True,
    ):
        audio = tts_handler.text_to_audio(
            "Hello there.",
            _elevenlabs_turbo_settings(),
            max_attempts=5,
        )
    assert connects == 2
    assert len(delays) == 1
    assert audio is not None and audio.raw_data == pcm
    assert connection.sent[1] == {
        "inputs": [{"text": "Hello there.", "voice_id": "voice-id"}],
        "flush": True,
    }


def test_turbo_dropped_after_text_is_not_retried(monkeypatch):
    connection = FakeConnection([ConnectionResetError("dropped after the text")])
    connects = 0

    def connect(*_args, **_kwargs):
        nonlocal connects
        connects += 1
        return connection

    _install_fake_connect(monkeypatch, connect)
    waited = Mock()
    with (
        patch.object(tts_handler, "wait_for_retry", waited),
        pytest.raises(tts_handler.TtsGenerationError) as raised,
    ):
        tts_handler.text_to_audio(
            "Hello there.",
            _elevenlabs_turbo_settings(),
            max_attempts=5,
        )
    assert connects == 1
    waited.assert_not_called()
    assert not raised.value.retryable
    assert "transport failed" in str(raised.value)
    assert connection.sent[-1]["close_socket"] is True


def test_elevenlabs_pcm_audio_decodes_by_its_output_format_without_ffmpeg():
    pcm = b"\x00\x00\xff\x7f" * 200
    settings = {
        "service": tts_handler.ELEVENLABS_SERVICE,
        "elevenlabs_model": "eleven_multilingual_v2",
        "speaker": "voice-id",
        "language": "en",
        "elevenlabs_output_format": "pcm_24000",
        "provider_configs": [
            {"id": "elevenlabs", "api_key": "secret", "api_base": "https://eleven.example.test"}
        ],
    }

    def raw_response(*_args, **_kwargs):
        response = requests.Response()
        response.status_code = 200
        response._content = pcm
        response.headers["Content-Type"] = "audio/pcm"
        return response

    with (
        patch.object(
            tts_handler._native_speech_http,
            "post_native_speech",
            side_effect=raw_response,
        ),
        patch("pydub.audio_segment.AudioSegment.from_file") as from_file,
    ):
        from_file.side_effect = AssertionError("raw PCM must not use ffmpeg")
        audio = tts_handler.text_to_audio("Hello.", settings, max_attempts=1)
    assert audio is not None
    assert audio.raw_data == pcm
    assert audio.frame_rate == 24000


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {"detail": [{"loc": ["body", "voice"], "msg": "Voice 'missing' was not found."}]},
            "Voice 'missing' was not found.",
        ),
        (
            {"detail": {"code": "voice_missing", "message": "Voice 'gone' is unavailable."}},
            "Voice 'gone' is unavailable.",
        ),
    ],
)
def test_structured_provider_error_detail_is_shown(payload, expected):
    response = Mock(
        status_code=422,
        headers={"Content-Type": "application/json"},
        text=json.dumps(payload),
    )
    response.json.return_value = payload
    response.raise_for_status.side_effect = requests.exceptions.HTTPError(
        "422 Client Error", response=response
    )
    with (
        patch("pandrator.logic.tts_handler.requests.post", return_value=response) as post,
        pytest.raises(tts_handler.TtsGenerationError) as raised,
    ):
        tts_handler.text_to_audio(
            "Hello.",
            silero_settings(),
            silero_base_url="https://silero.invalid",
            max_attempts=3,
        )
    assert post.call_count == 1
    assert expected in str(raised.value)


def test_timed_elevenlabs_decode_uses_normalised_mp3_hint():
    from pandrator.logic import tts_handler as handler

    audio = Mock()
    with patch.object(handler.AudioSegment, "from_file", return_value=audio) as from_file:
        assert handler._decode_audio_bytes(b"mp3-bytes", format_hint="mp3_44100_128") is audio
    assert from_file.call_args.kwargs["format"] == "mp3"
    assert from_file.call_count == 1
    with pytest.raises(RuntimeError, match="empty response"):
        handler._decode_audio_bytes(b"", format_hint="pcm_24000")
