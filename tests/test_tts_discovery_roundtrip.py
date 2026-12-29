"""Discovery addresses save into a connection that speaks to a local server."""

from __future__ import annotations

import io
import json
import threading
import wave
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from pandrator.logic import tts_endpoint_discovery, tts_handler
from pandrator.web.settings_policy import adapt_runtime_settings
from tests.test_account_authentication_integration import case as case  # noqa: F401


class _ThreadedServer(ThreadingHTTPServer):
    daemon_threads = True


def wav_bytes():
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(24000)
        stream.writeframes(b"\x00\x00" * 2400)
    return output.getvalue()


def send_json(handler, status, payload):
    body = json.dumps(payload).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def send_empty(handler, status):
    handler.send_response(status)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def send_audio(handler, audio):
    handler.send_response(200)
    handler.send_header("Content-Type", "audio/wav")
    handler.send_header("Content-Length", str(len(audio)))
    handler.end_headers()
    handler.wfile.write(audio)


@contextmanager
def speech_server(*, speech_path, models_path, openapi=None):
    audio = wav_bytes()
    voices_path = speech_path.replace("/audio/speech", "/audio/voices")
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(
                {
                    "method": "GET",
                    "path": self.path,
                    "headers": dict(self.headers),
                }
            )
            if openapi is not None and self.path == "/openapi.json":
                send_json(self, 200, openapi)
            elif self.path == models_path:
                send_json(self, 200, {"data": [{"id": "tts-local"}]})
            elif self.path == voices_path:
                send_json(self, 200, {"data": [{"id": "nova"}]})
            elif self.path == speech_path:
                send_empty(self, 405)
            else:
                send_empty(self, 404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else None
            except ValueError:
                payload = None
            seen.append(
                {
                    "method": "POST",
                    "path": self.path,
                    "headers": dict(self.headers),
                    "json": payload,
                }
            )
            if self.path == speech_path:
                send_audio(self, audio)
            else:
                send_empty(self, 404)

        def log_message(self, format, *args):
            del format, args

    server = _ThreadedServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, seen
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=30)


def api_openapi():
    return {
        "openapi": "3.1.0",
        "info": {"title": "Mounted local speech server"},
        "paths": {
            "/api/v1/audio/speech": {
                "post": {
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "type": "object",
                                    "properties": {
                                        "input": {"type": "string"},
                                        "model": {"type": "string", "enum": ["tts-local"]},
                                        "voice": {"type": "string", "enum": ["nova"]},
                                        "response_format": {"type": "string"},
                                    },
                                }
                            }
                        }
                    },
                    "responses": {
                        "200": {
                            "content": {
                                "audio/wav": {"schema": {"type": "string"}}
                            }
                        }
                    },
                }
            },
            "/api/v1/models": {"get": {}},
        },
    }


def save_connection(case, connection, revision):
    response = case.client.put(
        "/api/v1/settings/services.tts",
        json={"value": {"provider_configs": [connection]}},
        headers={"X-CSRF-Token": case.csrf, "If-Match": f'"{revision}"'},
    )
    assert response.status_code == 200, response.get_json()
    saved = response.get_json()
    return saved


def test_discovery_saving_and_speaking_for_every_address_form(case):
    cases = [
        {
            "label": "plain origin",
            "base": lambda root: root,
            "speech_path": "/v1/audio/speech",
            "models_path": "/v1/models",
            "openapi": None,
        },
        {
            "label": "proxy prefix",
            "base": lambda root: f"{root}/proxy/v1",
            "speech_path": "/proxy/v1/audio/speech",
            "models_path": "/proxy/v1/models",
            "openapi": None,
        },
        {
            "label": "proxy full speech address",
            "base": lambda root: f"{root}/proxy/v1/audio/speech",
            "speech_path": "/proxy/v1/audio/speech",
            "models_path": "/proxy/v1/models",
            "openapi": None,
        },
        {
            "label": "full speech address",
            "base": lambda root: f"{root}/v1/audio/speech",
            "speech_path": "/v1/audio/speech",
            "models_path": "/v1/models",
            "openapi": None,
        },
        {
            "label": "api v1 with origin openapi",
            "base": lambda root: f"{root}/api/v1",
            "speech_path": "/api/v1/audio/speech",
            "models_path": "/api/v1/models",
            "openapi": api_openapi(),
        },
    ]
    posts = {}
    revision = 0
    for spec in cases:
        label = spec["label"]
        with speech_server(
            speech_path=spec["speech_path"],
            models_path=spec["models_path"],
            openapi=spec["openapi"],
        ) as (server, seen):
            root = f"http://127.0.0.1:{server.server_port}"
            base_url = spec["base"](root)
            discovered = tts_endpoint_discovery.discover_tts_endpoint(base_url)
            assert discovered["success"], (label, discovered)
            assert discovered["speech_path"] == spec["speech_path"], label
            models = discovered["models"] or ["tts-local"]
            voices = discovered["voices"] or ["nova"]
            connection = {
                "id": "local-server",
                "name": "Local server",
                "provider": discovered["provider"],
                "api_base": discovered["api_base"],
                "adapter": discovered["adapter"],
                "speech_path": discovered["speech_path"],
                "models_path": discovered["models_path"],
                "voices_path": discovered["voices_path"],
                "request_fields": discovered["request_fields"],
                "request_defaults": discovered["request_defaults"],
                "models": models,
                "default_model": models[0],
                "voices": voices,
                "default_voice": voices[0],
            }
            saved = save_connection(case, connection, revision)
            revision = saved["revision"]
            stored = saved.get("value")
            assert isinstance(stored, dict), (label, saved)
            runtime = adapt_runtime_settings(
                "tts",
                {
                    **stored,
                    "service": connection["id"],
                    "model": connection["default_model"],
                    "voice": connection["default_voice"],
                },
            )
            audio = tts_handler.text_to_audio("Hello.", runtime, max_attempts=1)
            assert audio is not None, label

            requests = [item for item in seen if item["method"] == "POST"]
            assert len(requests) == 1, (label, seen)
            request = requests[0]
            assert request["path"] == spec["speech_path"], (label, request)
            assert request["headers"].get("Authorization") is None, label
            assert request["json"]["input"] == "Hello.", (label, request)
            posts[label] = {
                "path": request["path"],
                "json": request["json"],
                "authorization": request["headers"].get("Authorization"),
            }
            get_paths = [item["path"] for item in seen if item["method"] == "GET"]
            assert not any(
                path.startswith(f"{spec['speech_path']}/") for path in get_paths
            ), (label, get_paths)
            if spec["openapi"] is not None:
                assert "/openapi.json" in get_paths
                assert not any("/api/api/" in path for path in get_paths)

    # Release 0.21.3 asked the origin /v1/audio/speech for both (a) and (c).
    assert posts["plain origin"]["path"] == "/v1/audio/speech"
    assert posts["full speech address"]["path"] == "/v1/audio/speech"
    assert posts["plain origin"] == posts["full speech address"]
