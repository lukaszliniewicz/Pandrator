"""Requests to this computer's own services ignore the system proxy."""

import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest import mock

from pandrator_manager.components.builtin import MarkerComponentDriver
from pandrator_manager.models import HealthProbeSpec, HealthState
from pandrator_manager.supervisor.runtime import ProcessSupervisor


class _Server:
    """A local HTTP server on 127.0.0.1 that answers a fixed status and body."""

    def __init__(self, handler):
        self.requests = []
        requests = self.requests

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("Authorization")))
                handler(self)

            def log_message(self, format, *args):
                del format, args

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


def _healthy(handler):
    body = b'{"service": "pandrator", "protocol_version": "1"}'
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _refuse(handler):
    handler.send_error(502)


class LocalProbesIgnoreSystemProxyTests(unittest.TestCase):
    def setUp(self):
        self.proxy = _Server(_refuse)
        self.proxy.__enter__()
        self.addCleanup(self.proxy.__exit__, None, None, None)
        environment = {
            "HTTP_PROXY": self.proxy.url,
            "http_proxy": self.proxy.url,
            "NO_PROXY": "",
            "no_proxy": "",
        }
        patcher = mock.patch.dict(os.environ, environment)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_supervisor_health_probe_reaches_the_service_not_the_proxy(self):
        with _Server(_healthy) as service:
            spec = SimpleNamespace(
                service_id="pandrator-api",
                readiness=HealthProbeSpec(
                    kind="http",
                    url=f"{service.url}/v1/health",
                    expected_protocol="1",
                    timeout_seconds=2,
                ),
            )
            result = ProcessSupervisor._health(SimpleNamespace(), spec)

        self.assertEqual(result.state, HealthState.HEALTHY)
        self.assertEqual(self.proxy.requests, [])

    def test_component_health_probe_reaches_the_service_not_the_proxy(self):
        with _Server(_healthy) as service:
            result = MarkerComponentDriver.health_probe(
                SimpleNamespace(),
                None,
                SimpleNamespace(id="audio-cpp", endpoint=service.url),
            )

        self.assertEqual(result.state, HealthState.HEALTHY)
        self.assertEqual(self.proxy.requests, [])


if __name__ == "__main__":
    unittest.main()
