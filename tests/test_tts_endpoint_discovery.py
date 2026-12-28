import io
import json
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from pandrator.logic import tts_endpoint_discovery


class FakeResponse:
    def __init__(self, status_code=404, payload=None, content_type="application/json"):
        self.status_code = status_code
        self._payload = payload
        self.headers = {"Content-Type": content_type}
        self.text = "" if payload is None else "{}"

    def json(self):
        return self._payload


def response_map(mapping):
    def fake_get(url, **_kwargs):
        return mapping.get(url, FakeResponse())

    return fake_get


class TTSEndpointDiscoveryTests(unittest.TestCase):
    def test_discovers_generic_styletts_openapi_mapping(self):
        openapi = {
            "info": {"title": "StyleTTS2 API"},
            "paths": {
                "/generate": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["text"],
                                        "properties": {
                                            "text": {"type": "string"},
                                            "speaker": {"type": "string", "enum": ["alice", "bob"]},
                                            "speed": {"type": "number", "default": 1.0},
                                        },
                                    }
                                }
                            }
                        },
                        "responses": {
                            "200": {"content": {"audio/wav": {"schema": {"type": "string"}}}}
                        },
                    }
                }
            },
        }
        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=response_map(
                {"http://localhost:8000/openapi.json": FakeResponse(200, openapi)}
            ),
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint("localhost:8000")

        self.assertTrue(result["success"])
        self.assertEqual(result["confidence"], "high")
        self.assertEqual(result["adapter"], "generic_json")
        self.assertEqual(result["speech_path"], "/generate")
        self.assertEqual(result["request_fields"]["text"], "text")
        self.assertEqual(result["request_fields"]["voice"], "speaker")
        self.assertEqual(result["request_defaults"], {"speed": 1.0})
        self.assertEqual(result["voices"], ["alice", "bob"])
        self.assertEqual(result["name"], "StyleTTS2 API")

    def test_discovers_openai_compatible_openapi_mapping(self):
        openapi = {
            "paths": {
                "/v1/audio/speech": {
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
                            "200": {"content": {"audio/mpeg": {"schema": {"type": "string"}}}}
                        },
                    }
                }
            }
        }
        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=response_map(
                {"http://localhost:9000/openapi.json": FakeResponse(200, openapi)}
            ),
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint("http://localhost:9000")

        self.assertTrue(result["success"])
        self.assertEqual(result["adapter"], "openai_compatible")
        self.assertEqual(result["speech_path"], "/v1/audio/speech")
        self.assertEqual(result["models"], ["tts-local"])
        self.assertEqual(result["voices"], ["nova"])

    def test_infers_likely_generic_route_without_openapi(self):
        with (
            patch(
                "pandrator.logic.tts_endpoint_discovery.requests.get",
                side_effect=response_map(
                    {"http://localhost:8000/generate": FakeResponse(405, None, "text/plain")}
                ),
            ) as get,
            patch("pandrator.logic.tts_endpoint_discovery.requests.post") as post,
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint("http://localhost:8000")

        get.assert_any_call(
            "http://localhost:8000/generate",
            headers={},
            timeout=tts_endpoint_discovery.DISCOVERY_TIMEOUT_SECONDS,
        )
        post.assert_not_called()

        self.assertTrue(result["success"])
        self.assertEqual(result["confidence"], "low")
        self.assertEqual(result["adapter"], "generic_json")
        self.assertEqual(result["speech_path"], "/generate")
        self.assertTrue(result["warnings"])

    def test_fails_when_no_supported_route_is_found(self):
        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=response_map({}),
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint("http://localhost:8000")

        self.assertFalse(result["success"])
        self.assertEqual(result["confidence"], "none")

    def test_ignores_blanket_auth_and_html_fallback_responses(self):
        responses = {
            "http://localhost:8000/v1/audio/speech": FakeResponse(401, None, "application/json"),
            "http://localhost:8000/audio/speech": FakeResponse(200, None, "text/html"),
        }
        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=response_map(responses),
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint("http://localhost:8000")

        self.assertFalse(result["success"])

    def test_discovers_service_under_a_path_prefix_and_keeps_the_prefix(self):
        base = "http://127.0.0.1:9000/tts/v1"
        responses = {
            "http://127.0.0.1:9000/tts/v1/models": FakeResponse(
                200, {"data": [{"id": "tts-local"}]}
            ),
            "http://127.0.0.1:9000/tts/v1/audio/voices": FakeResponse(
                200, {"data": [{"id": "nova"}]}
            ),
            "http://127.0.0.1:9000/tts/v1/audio/speech": FakeResponse(
                404, None, "text/plain"
            ),
        }
        calls = []

        def fake_get(url, **kwargs):
            calls.append((url, kwargs))
            return responses.get(url, FakeResponse())

        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=fake_get,
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint(
                base, api_key="server-key"
            )

        self.assertTrue(result["success"])
        self.assertEqual(result["speech_path"], "/tts/v1/audio/speech")
        self.assertEqual(result["models_path"], "/tts/v1/models")
        self.assertEqual(result["voices_path"], "/tts/v1/audio/voices")
        self.assertEqual(result["models"], ["tts-local"])
        self.assertEqual(result["voices"], ["nova"])
        self.assertTrue(calls)
        self.assertTrue(
            all(url.startswith("http://127.0.0.1:9000/tts/") for url, _ in calls)
        )
        self.assertTrue(
            all(
                kwargs.get("headers") == {"Authorization": "Bearer server-key"}
                for _, kwargs in calls
            )
        )

    def test_openapi_under_a_path_prefix_saves_prefixed_paths(self):
        base = "http://127.0.0.1:9000/tts/v1"
        openapi = {
            "paths": {
                "/v1/audio/speech": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {
                                            "input": {"type": "string"},
                                            "model": {"type": "string", "enum": ["tts-local"]},
                                        },
                                    }
                                }
                            }
                        },
                        "responses": {
                            "200": {"content": {"audio/wav": {"schema": {"type": "string"}}}}
                        },
                    }
                }
            }
        }
        calls = []

        def fake_get(url, **kwargs):
            calls.append(url)
            if url == "http://127.0.0.1:9000/tts/v1/openapi.json":
                return FakeResponse(200, openapi)
            return FakeResponse()

        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=fake_get,
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint(base)

        self.assertTrue(result["success"])
        self.assertEqual(result["speech_path"], "/tts/v1/audio/speech")
        self.assertTrue(all(url.startswith("http://127.0.0.1:9000/tts/") for url in calls))

    def test_small_server_under_prefix_with_key_is_found_saved_used_and_priced(self):
        from pandrator.logic import tts_handler
        from pandrator.web.settings_policy import adapt_runtime_settings

        output = io.BytesIO()
        with wave.open(output, "wb") as stream:
            stream.setnchannels(1)
            stream.setsampwidth(2)
            stream.setframerate(24000)
            stream.writeframes(b"\x00\x00" * 2400)
        audio_bytes = output.getvalue()
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def _authorized(self):
                return self.headers.get("Authorization") == "Bearer server-key"

            def _json(self, payload):
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                seen.append((self.command, self.path, self.headers.get("Authorization")))
                if self.path == "/tts/v1/models" and self._authorized():
                    self._json({"data": [{"id": "tts-local"}]})
                elif self.path == "/tts/v1/audio/voices" and self._authorized():
                    self._json({"data": [{"id": "nova"}]})
                else:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0") or 0)
                self.rfile.read(length)
                seen.append((self.command, self.path, self.headers.get("Authorization")))
                if self.path == "/tts/v1/audio/speech" and self._authorized():
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(audio_bytes)))
                    self.end_headers()
                    self.wfile.write(audio_bytes)
                else:
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()

            def log_message(self, format, *args):
                del format, args

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            result = tts_endpoint_discovery.discover_tts_endpoint(
                f"http://127.0.0.1:{server.server_port}/tts/v1",
                api_key="server-key",
            )
            self.assertTrue(result["success"])
            self.assertEqual(result["speech_path"], "/tts/v1/audio/speech")

            connection = {
                "id": "my-server",
                "name": "My server",
                "provider": "openai",
                "api_base": result["api_base"],
                "adapter": result["adapter"],
                "speech_path": result["speech_path"],
                "models_path": result["models_path"],
                "voices_path": result["voices_path"],
                "models": result["models"],
                "default_model": result["models"][0],
                "voices": result["voices"],
                "default_voice": result["voices"][0],
                "api_key": "server-key",
                "pricing": {
                    "tts-local": {"input_cost_per_million_characters": 10.0}
                },
            }
            runtime = adapt_runtime_settings(
                "tts",
                {
                    "service": "my-server",
                    "model": "tts-local",
                    "provider_configs": [connection],
                },
            )
            audio = tts_handler.text_to_audio("Hello.", runtime, max_attempts=1)
            self.assertIsNotNone(audio)
            self.assertIn(
                ("POST", "/tts/v1/audio/speech", "Bearer server-key"), seen
            )
            usage = tts_handler.estimate_tts_usage("Hello.", 100, runtime)
            self.assertIsNotNone(usage)
            self.assertAlmostEqual(usage["cost_usd"], 6 * 10.0 / 1_000_000)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
