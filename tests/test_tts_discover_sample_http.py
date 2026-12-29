"""Real-server speech sample requests from endpoint discovery."""

from __future__ import annotations

import io
import json
import logging
import threading
import time
import wave
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from sqlalchemy import func, select

from pandrator.logic import tts_discovery_sample, tts_handler
from pandrator.web import models as m
from tests.test_account_authentication_integration import case as case  # noqa: F401
from tests.test_collaboration_authentication import enable, new_account
from tests.test_project_sharing_routes import login

SAMPLE_PATH = "/api/v1/services/tts/discover/sample"
SECRET = "synthetic-sample-secret-key"


class _ThreadedServer(ThreadingHTTPServer):
    daemon_threads = True


@contextmanager
def sample_server(responder):
    seen: list[dict[str, Any]] = []
    stop = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else None
            except ValueError:
                payload = None
            record = {"path": self.path, "headers": dict(self.headers), "json": payload}
            seen.append(record)
            responder(self, record, stop)

        def log_message(self, format, *args):
            del format, args

    server = _ThreadedServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, seen, stop
    finally:
        stop.set()
        server.shutdown()
        server.server_close()
        thread.join(timeout=30)


def send_bytes(handler, status, body, content_type="application/octet-stream"):
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def wav_bytes(frames=2400):
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(24000)
        stream.writeframes(b"\x00\x00" * frames)
    return output.getvalue()


def sample_body(
    base_url,
    *,
    api_key="",
    speech_path="/v1/audio/speech",
    adapter="openai_compatible",
    provider="openai",
    request_fields=None,
    request_defaults=None,
    model="tts-local",
    voice="nova",
    text="Hello from the trial.",
):
    body = {
        "base_url": base_url,
        "speech_path": speech_path,
        "adapter": adapter,
        "provider": provider,
        "request_fields": (
            request_fields
            if request_fields is not None
            else {
                "text": "input",
                "model": "model",
                "voice": "voice",
                "speed": "speed",
                "format": "response_format",
            }
        ),
        "request_defaults": {} if request_defaults is None else request_defaults,
        "model": model,
        "voice": voice,
        "text": text,
    }
    if api_key:
        body["api_key"] = api_key
    return body


def table_counts(case):
    tables = (
        m.WorkspaceSetting,
        m.WorkspaceSettingHistory,
        m.AppSetting,
        m.AppSettingHistory,
        m.StoredCredential,
        m.UsageEvent,
        m.Job,
        m.Artifact,
    )
    with case.database.snapshot_session() as session:
        return [
            session.scalar(select(func.count()).select_from(table))
            for table in tables
        ]


def test_sample_speaks_wav_with_the_narration_request_and_stores_nothing(case):
    audio = wav_bytes()

    def responder(handler, _record, _stop):
        # A real media type is sniffed from the bytes, not taken from the header.
        send_bytes(handler, 200, audio, "application/octet-stream")

    with sample_server(responder) as (server, seen, _stop):
        before = table_counts(case)
        response = case.client.post(
            SAMPLE_PATH,
            json=sample_body(
                f"http://127.0.0.1:{server.server_port}",
                api_key="server-secret-key",
            ),
            headers={"X-CSRF-Token": case.csrf},
        )
        after = table_counts(case)

    assert response.status_code == 200, response.get_json(silent=True)
    assert response.data == audio
    assert response.headers["Content-Type"].split(";")[0] == "audio/wav"
    assert "no-store" in response.headers["Cache-Control"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert before == after
    assert len(seen) == 1
    request = seen[0]
    assert request["path"] == "/v1/audio/speech"
    assert request["headers"]["Authorization"] == "Bearer server-secret-key"
    assert request["json"] == {
        "model": "tts-local",
        "input": "Hello from the trial.",
        "voice": "nova",
        "response_format": "wav",
        "speed": 1.0,
    }


def test_sample_generic_json_request_uses_its_mapping_and_defaults(case):
    ogg = b"OggS\x00\x02\x00\x00\x00\x00\x00\x00"

    def responder(handler, _record, _stop):
        send_bytes(handler, 200, ogg, "text/plain")

    with sample_server(responder) as (server, seen, _stop):
        response = case.client.post(
            SAMPLE_PATH,
            json=sample_body(
                f"http://127.0.0.1:{server.server_port}",
                speech_path="/generate",
                adapter="generic_json",
                provider="openai",
                request_fields={
                    "text": "text",
                    "model": "model_id",
                    "voice": "speaker",
                    "speed": "rate",
                    "format": "output_format",
                },
                request_defaults={"language": "en"},
                model="style-model",
                voice="alice",
            ),
            headers={"X-CSRF-Token": case.csrf},
        )

    assert response.status_code == 200, response.get_json(silent=True)
    assert response.data == ogg
    assert response.headers["Content-Type"].split(";")[0] == "audio/ogg"
    assert "no-store" in response.headers["Cache-Control"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert len(seen) == 1
    assert seen[0]["path"] == "/generate"
    assert seen[0]["json"] == {
        "language": "en",
        "text": "Hello from the trial.",
        "model_id": "style-model",
        "speaker": "alice",
        "output_format": "wav",
    }


@pytest.mark.parametrize(
    ("content_type", "body"),
    [
        (
            "application/json",
            json.dumps({"error": {"message": f"invalid key {SECRET}"}}).encode(),
        ),
        ("text/plain", f"invalid key {SECRET}".encode()),
    ],
)
def test_sample_refuses_401_and_hides_the_key(case, caplog, content_type, body):
    def responder(handler, _record, _stop):
        send_bytes(handler, 401, body, content_type)

    with caplog.at_level(logging.DEBUG):
        with sample_server(responder) as (server, seen, _stop):
            response = case.client.post(
                SAMPLE_PATH,
                json=sample_body(
                    f"http://127.0.0.1:{server.server_port}", api_key=SECRET
                ),
                headers={"X-CSRF-Token": case.csrf},
            )

    assert response.status_code == 502
    payload = response.get_json()
    assert payload["error"]["code"] == "speech_sample_failed"
    assert payload["error"]["message"] == (
        "The service answered 401: invalid key [REDACTED]"
    )
    assert SECRET not in response.get_data(as_text=True)
    assert SECRET not in caplog.text
    assert len(seen) == 1
    assert seen[0]["headers"]["Authorization"] == f"Bearer {SECRET}"


def test_sample_refuses_an_html_200_response(case):
    raw = b"<!DOCTYPE html><html><body>Not speech</body></html>"

    def responder(handler, _record, _stop):
        send_bytes(handler, 200, raw, "text/html")

    with sample_server(responder) as (server, seen, _stop):
        response = case.client.post(
            SAMPLE_PATH,
            json=sample_body(f"http://127.0.0.1:{server.server_port}"),
            headers={"X-CSRF-Token": case.csrf},
        )

    assert response.status_code == 502
    payload = response.get_json()
    assert payload["error"]["code"] == "speech_sample_failed"
    assert payload["error"]["message"] == (
        "The service answered 200, but did not return speech audio."
    )
    assert "Not speech" not in response.get_data(as_text=True)
    assert len(seen) == 1


def test_sample_makes_one_request_even_when_the_service_answers_404(case):
    def responder(handler, _record, _stop):
        send_bytes(handler, 404, b"not found", "text/plain")

    with sample_server(responder) as (server, seen, _stop):
        response = case.client.post(
            SAMPLE_PATH,
            json=sample_body(f"http://127.0.0.1:{server.server_port}"),
            headers={"X-CSRF-Token": case.csrf},
        )

    assert response.status_code == 502
    assert response.get_json()["error"]["code"] == "speech_sample_failed"
    assert response.get_json()["error"]["message"] == "The service answered 404: not found"
    assert len(seen) == 1


def test_sample_stops_when_the_service_never_answers(case, monkeypatch):
    monkeypatch.setattr(tts_discovery_sample, "TTS_DISCOVER_SAMPLE_TIMEOUT_SECONDS", 1)

    def responder(_handler, _record, stop):
        stop.wait(10)

    with sample_server(responder) as (server, seen, _stop):
        started = time.monotonic()
        response = case.client.post(
            SAMPLE_PATH,
            json=sample_body(f"http://127.0.0.1:{server.server_port}"),
            headers={"X-CSRF-Token": case.csrf},
        )
        elapsed = time.monotonic() - started

    assert response.status_code == 502
    payload = response.get_json()
    assert payload["error"]["code"] == "speech_sample_failed"
    assert "timed out" in payload["error"]["message"]
    assert elapsed < 5
    assert len(seen) == 1


def test_sample_rejects_an_oversized_response(case, monkeypatch):
    monkeypatch.setattr(tts_discovery_sample, "TTS_DISCOVER_SAMPLE_MAX_BYTES", 64)
    audio = wav_bytes()

    def responder(handler, _record, _stop):
        send_bytes(handler, 200, audio, "audio/wav")

    with sample_server(responder) as (server, _seen, _stop):
        response = case.client.post(
            SAMPLE_PATH,
            json=sample_body(f"http://127.0.0.1:{server.server_port}"),
            headers={"X-CSRF-Token": case.csrf},
        )

    assert response.status_code == 502
    assert response.get_json()["error"]["code"] == "speech_sample_failed"


def test_sample_requires_an_administrator(case, monkeypatch):
    def responder(handler, _record, _stop):
        send_bytes(handler, 200, wav_bytes(), "audio/wav")

    new_account(case, "alice")
    enable(case, monkeypatch)
    client, csrf = login(case, "alice")
    with sample_server(responder) as (server, seen, _stop):
        before = table_counts(case)
        response = client.post(
            SAMPLE_PATH,
            json=sample_body(f"http://127.0.0.1:{server.server_port}"),
            headers=csrf,
        )
        after = table_counts(case)

    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "administrator_required"
    assert seen == []
    assert before == after


def test_sample_rejects_invalid_bodies_without_sending_a_request(case):
    def responder(handler, _record, _stop):
        send_bytes(handler, 200, wav_bytes(), "audio/wav")

    with sample_server(responder) as (server, seen, _stop):
        base = f"http://127.0.0.1:{server.server_port}"
        too_long = case.client.post(
            SAMPLE_PATH,
            json=sample_body(base, text="x" * 301),
            headers={"X-CSRF-Token": case.csrf},
        )
        extra = sample_body(base)
        extra["unknown"] = "field"
        unexpected = case.client.post(
            SAMPLE_PATH,
            json=extra,
            headers={"X-CSRF-Token": case.csrf},
        )
        empty_text = case.client.post(
            SAMPLE_PATH,
            json=sample_body(base, text=""),
            headers={"X-CSRF-Token": case.csrf},
        )

    assert too_long.status_code == 422
    assert unexpected.status_code == 422
    assert empty_text.status_code == 422
    assert seen == []


@pytest.mark.parametrize("step", (1024, 1))
def test_sample_deadline_holds_until_the_last_byte(case, monkeypatch, step):
    monkeypatch.setattr(tts_discovery_sample, "TTS_DISCOVER_SAMPLE_TIMEOUT_SECONDS", 1)
    audio = wav_bytes()

    def responder(handler, _record, _stop):
        handler.send_response(200)
        handler.send_header("Content-Type", "audio/wav")
        handler.send_header("Content-Length", str(len(audio)))
        handler.end_headers()
        for offset in range(0, len(audio), step):
            try:
                handler.wfile.write(audio[offset : offset + step])
                handler.wfile.flush()
            except OSError:
                return
            time.sleep(0.35)

    with sample_server(responder) as (server, _seen, _stop):
        started = time.monotonic()
        response = case.client.post(
            SAMPLE_PATH,
            json=sample_body(f"http://127.0.0.1:{server.server_port}"),
            headers={"X-CSRF-Token": case.csrf},
        )
        elapsed = time.monotonic() - started

    assert response.status_code == 502
    assert "timed out" in response.get_json()["error"]["message"]
    assert elapsed < 3


def test_sample_never_sends_a_key_to_another_address(case):
    def responder(handler, _record, _stop):
        send_bytes(handler, 200, wav_bytes(), "audio/wav")

    with (
        sample_server(responder) as (entered, seen, _stop),
        sample_server(responder) as (elsewhere, elsewhere_seen, _stop),
    ):
        entered_url = f"http://127.0.0.1:{entered.server_port}"
        other_url = f"http://127.0.0.1:{elsewhere.server_port}/v1/audio/speech"
        response = case.client.post(
            SAMPLE_PATH,
            json=sample_body(entered_url, api_key=SECRET, speech_path=other_url),
            headers={"X-CSRF-Token": case.csrf},
        )

    assert response.status_code == 502
    message = response.get_json()["error"]["message"]
    assert entered_url in message
    assert other_url in message
    assert seen == []
    assert elsewhere_seen == []


def test_sample_refuses_an_https_to_http_downgrade(case):
    def responder(handler, _record, _stop):
        send_bytes(handler, 200, wav_bytes(), "audio/wav")

    with sample_server(responder) as (server, seen, _stop):
        entered_url = "https://speech.example.invalid"
        downgraded_url = f"http://127.0.0.1:{server.server_port}/v1/audio/speech"
        response = case.client.post(
            SAMPLE_PATH,
            json=sample_body(entered_url, api_key=SECRET, speech_path=downgraded_url),
            headers={"X-CSRF-Token": case.csrf},
        )

    assert response.status_code == 502
    message = response.get_json()["error"]["message"]
    assert entered_url in message
    assert downgraded_url in message
    assert seen == []


def test_sample_never_takes_googles_own_route(case, monkeypatch):
    calls = []

    def native(_payload, endpoint, **_kwargs):
        calls.append(endpoint)
        return object()

    monkeypatch.setattr(tts_handler, "_request_gemini_native_audio", native)
    response = case.client.post(
        SAMPLE_PATH,
        json=sample_body(
            tts_handler.GEMINI_AUDIO_BASE_URL, api_key="synthetic-google-key", provider="gemini"
        ),
        headers={"X-CSRF-Token": case.csrf},
    )

    assert response.status_code == 502
    assert (
        "Gemini is a service of its own in the list"
        in response.get_json()["error"]["message"]
    )
    assert calls == []


def test_sample_redacts_a_key_split_across_the_detail_cut(case):
    key = "prefix-of-a-long-synthetic-sample-key-" + "Z" * 40
    detail = "x" * 975 + key

    def responder(handler, _record, _stop):
        body = json.dumps({"error": {"message": detail}}).encode()
        send_bytes(handler, 401, body, "application/json")

    with sample_server(responder) as (server, _seen, _stop):
        response = case.client.post(
            SAMPLE_PATH,
            json=sample_body(f"http://127.0.0.1:{server.server_port}", api_key=key),
            headers={"X-CSRF-Token": case.csrf},
        )

    assert response.status_code == 502
    text = response.get_data(as_text=True)
    assert key[:20] not in text
    assert key not in text


@pytest.mark.parametrize(
    ("data", "media_type"),
    [
        (wav_bytes(), "audio/wav"),
        (b"ID3\x04\x00\x00\x00\x00\x00\x00", "audio/mpeg"),
        (b"\xff\xfb\x90\x00", "audio/mpeg"),
        (b"OggS\x00\x02", "audio/ogg"),
        (b"fLaC\x00\x00\x00\x22", "audio/flac"),
    ],
)
def test_sample_sniffs_supported_audio_formats(data, media_type):
    assert tts_discovery_sample._sniff_audio_media_type(data) == media_type
    assert tts_discovery_sample._sniff_audio_media_type(b"not audio") == ""


@pytest.mark.parametrize(
    ("entered", "speech_path", "same"),
    [
        ("https://voice.example", "https://voice.example:443/tts", True),
        ("http://voice.example:80", "http://voice.example/tts", True),
        ("https://voice.example", "https://voice.example:8443/tts", False),
        ("https://voice.example", "http://voice.example/tts", False),
    ],
)
def test_a_port_that_goes_without_saying_is_the_same_server(entered, speech_path, same):
    from pandrator.logic.tts_discovery_sample import SpeechSampleError, _validate_sample_url

    if same:
        assert _validate_sample_url(entered, speech_path) == speech_path
    else:
        with pytest.raises(SpeechSampleError, match="another server"):
            _validate_sample_url(entered, speech_path)
