"""Cloud transcription retries, cancellation, heard language and GPU claims.

The fake server lives on an ephemeral localhost port; no test calls Azure.
"""

from __future__ import annotations

import json
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests

from pandrator.logic.cancellable_process import ProcessCancelled
from pandrator.logic.dubbing import cloud_stt
from pandrator.logic.dubbing.stt_provider_profiles import (
    CLOUD_STT_ENGINE_IDS,
    get_stt_provider_profile,
)
from pandrator.web.jobs.stt_resources import stt_resource_keys

_AZURE_SETTINGS = {
    "stt_engine": "azure_mai_transcribe_2",
    "stt_api_base": "https://example.cognitiveservices.azure.com",
    "stt_api_key": "secret",
    "stt_language": "auto",
    "stt_cloud_max_chunk_seconds": 2,
    "stt_cloud_min_chunk_seconds": 1,
}


def _write_wav(path: Path, seconds: int = 3) -> None:
    with wave.open(str(path), "wb") as target:
        target.setnchannels(1)
        target.setsampwidth(2)
        target.setframerate(16000)
        target.writeframes(b"\0\0" * (16000 * seconds))


def _timed_payload() -> dict:
    return {
        "phrases": [
            {
                "locale": "fr-FR",
                "text": "Bonjour le monde",
                "words": [
                    {"word": "Bonjour", "offsetMilliseconds": 0, "durationMilliseconds": 400},
                    {"word": "le", "offsetMilliseconds": 420, "durationMilliseconds": 100},
                    {"word": "monde", "offsetMilliseconds": 540, "durationMilliseconds": 0},
                ],
            },
            {
                "locale": "fr-FR",
                "text": "encore",
                "words": [
                    {"word": "encore", "offsetMilliseconds": 700, "durationMilliseconds": 300},
                ],
            },
        ]
    }


class _FakeAzureHandler(BaseHTTPRequestHandler):
    responses: list[tuple[int, dict | None, dict[str, str]]] = []
    requests_seen: list[bytes] = []
    on_request = None

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or "0")
        self.requests_seen.append(self.rfile.read(length))
        index = len(self.requests_seen) - 1
        if self.on_request is not None:
            self.on_request(index)
        status, payload, headers = self.responses[min(index, len(self.responses) - 1)]
        body = json.dumps(payload or {}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


class _FakeAzure:
    def __init__(self, responses, on_request=None):
        self.responses = responses
        self.on_request = on_request
        self.requests_seen: list[bytes] = []
        handler = type(
            "_BoundHandler",
            (_FakeAzureHandler,),
            {
                "responses": responses,
                "requests_seen": self.requests_seen,
                "on_request": staticmethod(on_request) if on_request is not None else None,
            },
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def request_func(self, url, **kwargs):
        assert url.startswith("https://example.cognitiveservices.azure.com/")
        return requests.post(
            f"http://127.0.0.1:{self.port}/speech/transcribe",
            headers=kwargs.get("headers"),
            files=kwargs.get("files"),
            timeout=kwargs.get("timeout", 10),
        )

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=30)


def test_fake_azure_two_parts_retries_429_and_accepts_silence(tmp_path):
    responses = [
        (429, {"error": "busy"}, {"Retry-After": "0"}),
        (200, _timed_payload(), {}),
        (200, {"phrases": []}, {}),
    ]
    fake = _FakeAzure(responses)
    try:
        audio = tmp_path / "source.wav"
        _write_wav(audio)
        progress: list[tuple[float, str | None]] = []
        result = cloud_stt.transcribe(
            audio,
            session_dir=tmp_path,
            output_name="source",
            settings=_AZURE_SETTINGS,
            request_func=fake.request_func,
            cancel_event=threading.Event(),
            progress_callback=lambda v, d=None: progress.append((v, d)),
        )
        payload = json.loads(Path(result.word_timestamps_path).read_text(encoding="utf-8"))
    finally:
        fake.close()

    assert len(fake.requests_seen) == 3
    assert payload["language"] == "fr"
    words = [word for segment in payload["segments"] for word in segment["words"]]
    assert [word["text"] for word in words] == ["Bonjour", "le monde", "encore"]
    assert payload["segments"][0]["metadata"]["locale"] == "fr-FR"
    assert progress[0][0] == 0.0
    assert progress[-1][0] == 1.0


def test_cancel_after_first_part_stops_further_uploads(tmp_path):
    cancel_event = threading.Event()

    def on_request(index):
        if index == 0:
            cancel_event.set()

    fake = _FakeAzure(
        [(200, _timed_payload(), {}), (200, _timed_payload(), {})],
        on_request=on_request,
    )
    try:
        audio = tmp_path / "source.wav"
        _write_wav(audio)
        with pytest.raises(ProcessCancelled):
            cloud_stt.transcribe(
                audio,
                session_dir=tmp_path,
                output_name="source",
                settings=_AZURE_SETTINGS,
                request_func=fake.request_func,
                cancel_event=cancel_event,
            )
        assert not (tmp_path / "source_words.json").exists()
    finally:
        fake.close()

    assert len(fake.requests_seen) == 1


def test_429_retry_respects_retry_after_cap_and_attempt_limit(tmp_path):
    assert cloud_stt._retry_after_seconds({"Retry-After": "999"}) == 120.0
    assert cloud_stt._retry_after_seconds({"retry-after": "5"}) == 5.0
    assert cloud_stt._retry_after_seconds({"Retry-After": "not-a-date"}) is None
    assert cloud_stt._retry_after_seconds({}) is None

    cancelled = threading.Event()
    threading.Timer(0.02, cancelled.set).start()
    error = cloud_stt.CloudSTTRequestError("Azure Speech request failed with HTTP 429.")
    error.retry_after = 120.0
    with pytest.raises(ProcessCancelled):
        cloud_stt._wait_for_retry(1, error, cancelled)

    fake = _FakeAzure([(429, {"error": "busy"}, {"Retry-After": "0"})])
    try:
        audio = tmp_path / "source.wav"
        _write_wav(audio, seconds=1)
        with pytest.raises(cloud_stt.CloudSTTRequestError):
            cloud_stt.transcribe(
                audio,
                session_dir=tmp_path,
                output_name="source",
                settings=_AZURE_SETTINGS,
                request_func=fake.request_func,
                cancel_event=threading.Event(),
            )
    finally:
        fake.close()

    assert len(fake.requests_seen) == 3


def test_expired_price_is_not_shown():
    profile = get_stt_provider_profile("azure_mai_transcribe_2")
    expired = {**profile, "pricing": {**profile["pricing"], "price_effective_until": "2020-01-01"}}
    usage = cloud_stt._estimated_usage(
        SimpleNamespace(frame_count=16000, sample_rate=16000), expired
    )
    assert usage["estimated_cost_usd"] is None
    assert usage["cost_source"] is None
    assert usage["price_effective_until"] == "2020-01-01"


@pytest.mark.parametrize("engine", sorted(CLOUD_STT_ENGINE_IDS))
def test_cloud_engines_claim_no_gpu_for_recognition(engine):
    keys = stt_resource_keys(
        {
            "stt_engine": engine,
            "stt_compute_backend": "cuda",
            "stt_language": "ja",
        }
    )
    assert "gpu:default" not in keys
    assert "service:tts:audio_cpp" not in keys
    assert "service:stt" in keys

    isolated = stt_resource_keys(
        {
            "stt_engine": engine,
            "stt_compute_backend": "cuda",
            "transcription_vocal_isolation": "bs_roformer",
        }
    )
    assert "gpu:default" in isolated
    assert "service:tts:audio_cpp" in isolated


@pytest.mark.parametrize(
    ("words", "spoken"),
    [
        # A word without a length goes with the one before it...
        ([("Bonjour", 0, 400), ("le", 420, 100), ("monde", 540, 0)], ["Bonjour", "le monde"]),
        # ...or, at the start, with the one after it.
        ([("Bonjour", 0, 0), ("le", 420, 100)], ["Bonjour le"]),
        # With no length at all, the phrase says when it was spoken.
        ([("Bonjour", 0, 0), ("monde", 0, 0)], ["Bonjour monde"]),
    ],
)
def test_the_text_of_a_word_without_a_length_is_kept(words, spoken):
    transcript = cloud_stt.parse_azure_response(
        {
            "phrases": [
                {
                    "text": " ".join(word for word, _, _ in words),
                    "offsetMilliseconds": 0,
                    "durationMilliseconds": 900,
                    "words": [
                        {"word": word, "offsetMilliseconds": start, "durationMilliseconds": length}
                        for word, start, length in words
                    ],
                }
            ]
        }
    )

    assert [word.text for word in transcript.segments[0].words] == spoken
    assert all(word.end_ms > word.start_ms for word in transcript.segments[0].words)
