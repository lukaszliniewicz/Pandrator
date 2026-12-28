"""An OpenAI-compatible speech service for browser tests that answers with tones."""

from __future__ import annotations

import io
import json
import math
import struct
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RATE = 24000
MODEL = "tone"
VOICES = ("low", "high")


def tone(text: str, voice: str) -> bytes:
    """A tone as long as the text would take to read, at twenty letters a second."""
    frames = int(RATE * max(0.4, len(text) / 20))
    pitch = 440 if voice == "high" else 220
    period = [
        int(8000 * math.sin(2 * math.pi * pitch * frame / RATE)) for frame in range(RATE)
    ]
    samples = (period * (frames // RATE + 1))[:frames]
    output = io.BytesIO()
    with wave.open(output, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(RATE)
        file.writeframes(struct.pack(f"<{frames}h", *samples))
    return output.getvalue()


class _Service(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def _send(self, status: int, body: bytes, kind: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, body: object) -> None:
        self._send(status, json.dumps(body).encode(), "application/json")

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path in ("/", "/health"):
            self._json(200, {"status": "ok"})
        elif path == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": MODEL, "object": "model"}]})
        elif path == "/v1/audio/voices":
            self._json(200, {"voices": [{"id": voice, "name": voice} for voice in VOICES]})
        elif path == "/v1/audio/speech":
            self._json(405, {"error": {"message": "Use POST"}})
        else:
            self._json(404, {"error": {"message": "Not found"}})

    def do_POST(self) -> None:
        request = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path != "/v1/audio/speech":
            self._json(404, {"error": {"message": "Not found"}})
            return
        self._send(
            200, tone(str(request.get("input", "")), str(request.get("voice", ""))), "audio/wav"
        )


def start(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", port), _Service)
    threading.Thread(target=server.serve_forever, name="tone-speech", daemon=True).start()
    return server
