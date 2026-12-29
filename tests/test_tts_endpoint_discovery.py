import io
import json
import socket
import threading
import unittest
import wave
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import urlparse

from pandrator.logic import tts_endpoint_discovery


class _ThreadedServer(ThreadingHTTPServer):
    daemon_threads = True


@contextmanager
def local_server(handler):
    server = _ThreadedServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=30)


def _send_json(handler, status, payload):
    body = json.dumps(payload).encode()
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _send_empty(handler, status):
    handler.send_response(status)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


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
        self.assertFalse(result["route_assumed"])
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
        self.assertFalse(result["route_assumed"])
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
        self.assertFalse(result["route_assumed"])
        self.assertTrue(result["warnings"])

    def test_fails_when_no_supported_route_is_found(self):
        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=response_map({}),
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint("http://localhost:8000")

        self.assertFalse(result["success"])
        self.assertEqual(result["confidence"], "none")
        self.assertFalse(result["route_assumed"])
        self.assertEqual(
            result["message"], "Could not identify a supported speech-generation route."
        )
        self.assertEqual(result["error"]["code"], "speech_service_not_found")
        self.assertEqual(result["error"]["message"], result["message"])
        self.assertEqual(
            result["error"]["details"],
            {"evidence": result["evidence"], "warnings": result["warnings"]},
        )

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
        self.assertEqual(
            result["message"],
            "The server refused the request. It needs a key, or the key is wrong.",
        )
        self.assertEqual(result["error"]["code"], "speech_service_not_found")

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
        self.assertTrue(result["route_assumed"])
        self.assertEqual(result["confidence"], "low")
        self.assertEqual(result["speech_path"], "/tts/v1/audio/speech")
        self.assertEqual(result["models_path"], "/tts/v1/models")
        self.assertEqual(result["voices_path"], "/tts/v1/audio/voices")
        self.assertEqual(result["models"], ["tts-local"])
        self.assertEqual(result["voices"], ["nova"])
        self.assertIn(
            "Speech route /tts/v1/audio/speech is assumed, not found.",
            result["evidence"],
        )
        self.assertTrue(result["message"].startswith("Models were found, "))
        self.assertTrue(calls)
        self.assertTrue(
            all(
                url.startswith("http://127.0.0.1:9000/tts/")
                or url
                in {
                    "http://127.0.0.1:9000/tts",
                    "http://127.0.0.1:9000/openapi.json",
                }
                for url, _ in calls
            )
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

    def test_base_path_url_takes_off_common_route_paths_before_v1(self):
        cases = {
            "http://h:8000/v1/audio/speech": "http://h:8000",
            "http://h:8000/proxy/v1/audio/speech": "http://h:8000/proxy",
            "http://h:8000/tts/generate": "http://h:8000",
            "http://h:8000/api/tts": "http://h:8000",
            "http://h:8000/api/v1/models": "http://h:8000/api",
            "http://h:8000/proxy/v1/audio/models": "http://h:8000/proxy",
            "http://h:8000/proxy/v1/audio/voices": "http://h:8000/proxy",
            "http://h:8000/proxy/v1": "http://h:8000/proxy",
            "http://h:8000/PROXY/V1/AUDIO/SPEECH": "http://h:8000/PROXY",
            "http://h:8000/proxy/v1x": "http://h:8000/proxy/v1x",
            "http://h:8000/proxy/v10/audio/speech": "http://h:8000/proxy/v10",
        }
        for url, expected in cases.items():
            with self.subTest(url=url):
                self.assertEqual(
                    expected, tts_endpoint_discovery._base_path_url(url)
                )
        self.assertEqual(
            "http://h:8000/tts",
            tts_endpoint_discovery._base_path_url(
                "http://h:8000/tts", strip_common_path=False
            ),
        )
        self.assertEqual(
            "http://h:8000/api/v1/models",
            tts_endpoint_discovery._url_for_path(
                "http://h:8000/api", "/api/v1/models"
            ),
        )
        self.assertEqual(
            "http://h:8000/api/v1/models",
            tts_endpoint_discovery._url_for_path(
                "http://h:8000/api", "/v1/models"
            ),
        )
        self.assertEqual(
            "/api/v1/models",
            tts_endpoint_discovery._prefixed_path("/api", "/api/v1/models"),
        )

    def test_full_speech_addresses_ask_at_their_prefix_without_doubling(self):
        cases = (
            ("http://h:8000/v1/audio/speech", "/v1/audio/speech"),
            ("http://h:8000/proxy/v1/audio/speech", "/proxy/v1/audio/speech"),
            ("http://h:8000/tts/generate", "/tts/generate"),
            ("http://h:8000/api/tts", "/api/tts"),
        )
        for url, expected_speech_path in cases:
            with self.subTest(url=url):
                calls = []

                def fake_get(
                    call_url, _calls=calls, _expected=expected_speech_path, **kwargs
                ):
                    del kwargs
                    _calls.append(call_url)
                    origin = (
                        "http://h:8000/proxy/v1/audio/speech"
                        if _expected.startswith("/proxy/")
                        else f"http://h:8000{_expected}"
                    )
                    if call_url == origin:
                        return FakeResponse(405, None, "text/plain")
                    return FakeResponse()

                with patch(
                    "pandrator.logic.tts_endpoint_discovery.requests.get",
                    side_effect=fake_get,
                ):
                    result = tts_endpoint_discovery.discover_tts_endpoint(url)

                self.assertTrue(result["success"], result)
                self.assertEqual(result["speech_path"], expected_speech_path)
                self.assertFalse(result["route_assumed"])
                self.assertTrue(calls)
                for call_url in calls:
                    path = urlparse(call_url).path
                    self.assertFalse(
                        path.startswith(f"{expected_speech_path}/"),
                        call_url,
                    )

    def test_ambiguous_tts_path_is_tried_as_prefix_first(self):
        responses = {
            "http://h:8000/tts/v1/models": FakeResponse(
                200, {"data": [{"id": "prefix-model"}]}
            ),
            "http://h:8000/tts/v1/audio/speech": FakeResponse(
                405, None, "text/plain"
            ),
            "http://h:8000/v1/models": FakeResponse(
                200, {"data": [{"id": "origin-model"}]}
            ),
        }
        calls = []

        def fake_get(url, **kwargs):
            del kwargs
            calls.append(url)
            return responses.get(url, FakeResponse())

        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=fake_get,
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint("http://h:8000/tts")

        self.assertTrue(result["success"], result)
        self.assertEqual(result["speech_path"], "/tts/v1/audio/speech")
        self.assertEqual(result["models"], ["prefix-model"])
        self.assertIn("Path /tts was taken as a path prefix.", result["evidence"])
        self.assertNotIn("http://h:8000/v1/models", calls)

    def test_another_route_of_the_server_does_not_replace_an_assumed_prefix(self):
        responses = {
            "http://h:8000/tts/v1/models": FakeResponse(200, {"data": [{"id": "prefix-model"}]}),
            "http://h:8000/v1/models": FakeResponse(200, {"data": [{"id": "origin-model"}]}),
            "http://h:8000/v1/audio/speech": FakeResponse(405, None, "text/plain"),
        }

        def fake_get(url, **kwargs):
            del kwargs
            return responses.get(url, FakeResponse())

        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=fake_get,
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint("http://h:8000/tts")

        self.assertEqual("/tts/v1/audio/speech", result["speech_path"])
        self.assertEqual(["prefix-model"], result["models"])

    def test_documented_route_beats_an_assumed_prefix_route(self):
        speech_schema = {
            "requestBody": {
                "content": {
                    "application/json": {
                        "schema": {
                            "type": "object",
                            "properties": {
                                "input": {"type": "string"},
                                "voice": {"type": "string"},
                            },
                        }
                    }
                }
            },
            "responses": {
                "200": {"content": {"audio/wav": {"schema": {"type": "string"}}}}
            },
        }
        openapi = {
            "info": {"title": "Mounted API"},
            "paths": {
                "/tts": {"post": speech_schema},
                "/tts/voices": {"get": {"responses": {"200": {}}}},
            },
        }
        responses = {
            "http://h:8000/openapi.json": FakeResponse(200, openapi),
            "http://h:8000/tts/voices": FakeResponse(200, {"data": [{"id": "nova"}]}),
            "http://h:8000/tts": FakeResponse(200, "<html>docs</html>", "text/html"),
        }

        def fake_get(url, **kwargs):
            del kwargs
            return responses.get(url, FakeResponse())

        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=fake_get,
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint("http://h:8000/tts")

        self.assertTrue(result["success"], result)
        self.assertEqual("/tts", result["speech_path"])
        self.assertFalse(result["route_assumed"])
        self.assertEqual("high", result["confidence"])

    def test_ambiguous_tts_path_falls_back_to_speech_route_after_empty_prefix(self):
        responses = {
            "http://h:8000/v1/models": FakeResponse(
                200, {"data": [{"id": "origin-model"}]}
            ),
            "http://h:8000/tts": FakeResponse(405, None, "text/plain"),
        }
        calls = []

        def fake_get(url, **kwargs):
            del kwargs
            calls.append(url)
            return responses.get(url, FakeResponse())

        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=fake_get,
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint("http://h:8000/tts")

        self.assertTrue(result["success"], result)
        self.assertEqual(result["speech_path"], "/tts")
        self.assertEqual(result["models"], ["origin-model"])
        self.assertIn("Path /tts was taken as the speech route.", result["evidence"])
        self.assertNotIn("Path /tts was taken as a path prefix.", result["evidence"])
        self.assertIn("http://h:8000/tts/v1/models", calls)
        self.assertIn("http://h:8000/v1/models", calls)

    def test_origin_openapi_is_accepted_only_for_paths_under_the_prefix(self):
        def speech_schema():
            return {
                "requestBody": {
                    "content": {
                        "application/json": {
                            "schema": {
                                "type": "object",
                                "properties": {
                                    "input": {"type": "string"},
                                    "model": {"type": "string", "enum": ["api-model"]},
                                    "voice": {"type": "string", "enum": ["nova"]},
                                    "response_format": {"type": "string"},
                                },
                            }
                        }
                    }
                },
                "responses": {
                    "200": {"content": {"audio/wav": {"schema": {"type": "string"}}}}
                },
            }

        openapi = {
            "info": {"title": "Mounted API"},
            "paths": {
                "/other/v1/audio/speech": {"post": speech_schema()},
                "/api-docs/audio/speech": {"post": speech_schema()},
                "/api/v1/audio/speech": {"post": speech_schema()},
                "/api/v1/models": {"get": {}},
            },
        }
        responses = {
            "http://h:8000/openapi.json": FakeResponse(200, openapi),
            "http://h:8000/api/v1/models": FakeResponse(
                200, {"data": [{"id": "api-model"}]}
            ),
        }
        calls = []

        def fake_get(url, **kwargs):
            del kwargs
            calls.append(url)
            return responses.get(url, FakeResponse())

        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=fake_get,
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint(
                "http://h:8000/api/v1"
            )

        self.assertTrue(result["success"], result)
        self.assertEqual(result["adapter"], "openai_compatible")
        self.assertEqual(result["speech_path"], "/api/v1/audio/speech")
        self.assertEqual(result["models_path"], "/api/v1/models")
        self.assertEqual(result["models"], ["api-model"])
        self.assertIn(
            "OpenAPI schema found at http://h:8000/openapi.json.",
            result["evidence"],
        )
        self.assertIn(
            "Only OpenAPI paths under /api were used.", result["evidence"]
        )
        self.assertIn(
            calls.index("http://h:8000/api/openapi.json"),
            range(len(calls)),
        )
        self.assertLess(
            calls.index("http://h:8000/api/openapi.json"),
            calls.index("http://h:8000/openapi.json"),
        )
        self.assertIn("http://h:8000/api/v1/models", calls)
        self.assertFalse(any("/api/api/" in url for url in calls))
        self.assertFalse(any("/other/" in url for url in calls))

    def test_origin_openapi_of_another_program_is_not_used(self):
        openapi = {
            "paths": {
                "/other/v1/audio/speech": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"input": {"type": "string"}},
                                    }
                                }
                            }
                        },
                        "responses": {
                            "200": {"content": {"audio/wav": {"schema": {"type": "string"}}}}
                        },
                    }
                },
                "/api-docs/v1/audio/speech": {
                    "post": {
                        "requestBody": {
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "properties": {"input": {"type": "string"}},
                                    }
                                }
                            }
                        },
                        "responses": {
                            "200": {"content": {"audio/wav": {"schema": {"type": "string"}}}}
                        },
                    }
                },
            }
        }
        responses = {"http://h:8000/openapi.json": FakeResponse(200, openapi)}
        calls = []

        def fake_get(url, **kwargs):
            del kwargs
            calls.append(url)
            return responses.get(url, FakeResponse())

        with patch(
            "pandrator.logic.tts_endpoint_discovery.requests.get",
            side_effect=fake_get,
        ):
            result = tts_endpoint_discovery.discover_tts_endpoint(
                "http://h:8000/api/v1"
            )

        self.assertFalse(result["success"])
        self.assertEqual(
            result["message"], "Could not identify a supported speech-generation route."
        )
        self.assertNotIn(
            "OpenAPI schema found at http://h:8000/openapi.json.", result["evidence"]
        )
        self.assertIn("http://h:8000/api/v1/models", calls)
        self.assertFalse(any("/other/" in url for url in calls))
        self.assertFalse(any("/api-docs/" in url for url in calls))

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
            self.assertTrue(result["route_assumed"])
            self.assertEqual(result["confidence"], "low")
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
            thread.join(timeout=30)
            self.assertFalse(thread.is_alive())


    def test_real_server_404_first_path_then_405_takes_the_later_route(self):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                if self.path == "/generate":
                    _send_empty(self, 405)
                else:
                    _send_empty(self, 404)

            def log_message(self, format, *args):
                del format, args

        with local_server(Handler) as server:
            result = tts_endpoint_discovery.discover_tts_endpoint(
                f"http://127.0.0.1:{server.server_port}"
            )

        self.assertTrue(result["success"])
        self.assertFalse(result["route_assumed"])
        self.assertEqual(result["adapter"], "generic_json")
        self.assertEqual(result["speech_path"], "/generate")
        self.assertIn("/v1/audio/speech", seen)
        self.assertIn("/generate", seen)
        self.assertIn(
            "Likely speech route found at /generate (safe GET returned 405).",
            result["evidence"],
        )

    def test_real_server_model_list_and_404_everywhere_is_assumed(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/v1/models":
                    _send_json(self, 200, {"data": [{"id": "tts-local"}]})
                else:
                    _send_empty(self, 404)

            def log_message(self, format, *args):
                del format, args

        with local_server(Handler) as server:
            result = tts_endpoint_discovery.discover_tts_endpoint(
                f"http://127.0.0.1:{server.server_port}"
            )

        self.assertTrue(result["success"])
        self.assertTrue(result["route_assumed"])
        self.assertEqual(result["confidence"], "low")
        self.assertEqual(result["adapter"], "openai_compatible")
        self.assertEqual(result["speech_path"], "/v1/audio/speech")
        self.assertEqual(result["models"], ["tts-local"])
        self.assertEqual(
            result["message"],
            "Models were found, but the server does not say how it is asked for speech. "
            "It may be an OpenAI-compatible service: try it with a short sentence before you add it.",
        )
        self.assertIn(
            "Speech route /v1/audio/speech is assumed, not found.", result["evidence"]
        )

    def test_real_server_auth_refusal_everywhere_is_reported(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                _send_json(self, 401, {"error": "a key is required"})

            def log_message(self, format, *args):
                del format, args

        with local_server(Handler) as server:
            result = tts_endpoint_discovery.discover_tts_endpoint(
                f"http://127.0.0.1:{server.server_port}"
            )

        self.assertFalse(result["success"])
        self.assertEqual(result["confidence"], "none")
        self.assertFalse(result["route_assumed"])
        self.assertEqual(
            result["message"],
            "The server refused the request. It needs a key, or the key is wrong.",
        )
        self.assertEqual(result["api_base"], f"http://127.0.0.1:{server.server_port}")
        self.assertEqual(result["error"]["code"], "speech_service_not_found")
        self.assertEqual(result["error"]["message"], result["message"])
        self.assertEqual(
            result["error"]["details"],
            {"evidence": result["evidence"], "warnings": result["warnings"]},
        )

    def test_real_nothing_listening_is_reported(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        base = f"http://127.0.0.1:{port}"

        result = tts_endpoint_discovery.discover_tts_endpoint(base)

        self.assertFalse(result["success"])
        self.assertEqual(result["confidence"], "none")
        self.assertFalse(result["route_assumed"])
        self.assertEqual(result["api_base"], base)
        self.assertEqual(
            result["message"],
            f"Nothing answered at {base}. Check that the server is running and the address is right.",
        )
        self.assertEqual(result["error"]["code"], "speech_service_not_found")
        self.assertEqual(result["error"]["message"], result["message"])
        self.assertEqual(result["evidence"], [])
        self.assertEqual(result["warnings"], [])

    def test_real_server_prefix_models_with_404_speech_is_assumed_with_prefixed_path(self):
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/tts/v1/models":
                    _send_json(self, 200, {"data": [{"id": "tts-local"}]})
                else:
                    _send_empty(self, 404)

            def log_message(self, format, *args):
                del format, args

        with local_server(Handler) as server:
            base = f"http://127.0.0.1:{server.server_port}/tts/v1"
            result = tts_endpoint_discovery.discover_tts_endpoint(base)

        self.assertTrue(result["success"])
        self.assertTrue(result["route_assumed"])
        self.assertEqual(result["confidence"], "low")
        self.assertEqual(result["speech_path"], "/tts/v1/audio/speech")
        self.assertEqual(result["models_path"], "/tts/v1/models")
        self.assertEqual(result["models"], ["tts-local"])
        self.assertIn(
            "Speech route /tts/v1/audio/speech is assumed, not found.",
            result["evidence"],
        )
        self.assertTrue(result["message"].startswith("Models were found, "))


if __name__ == "__main__":
    unittest.main()
