"""A model of several gigabytes arrives in pieces, over a real connection that breaks off."""

from __future__ import annotations

import hashlib
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

import pytest

from pandrator.logic import audio_cpp_assets, pinned_download
from pandrator.logic.audio_cpp_assets import MODELS, AudioAssetsError, cache_path, ensure_model
from pandrator.logic.cancellable_process import ProcessCancelled
from tests.test_audio_cpp_assets import probe_spec
from tests.test_audio_cpp_assets import settings as settings  # noqa: F401
from tests.test_audio_cpp_assets import workspace as workspace  # noqa: F401

PAYLOAD = os.urandom(4 * 1024 * 1024 + 17)


class Server:
    """Sends at most ``piece`` bytes for each request, then drops the connection."""

    def __init__(self) -> None:
        self.piece = len(PAYLOAD)
        self.knows_ranges = True
        self.refuse_with: int | None = None
        self.first_bytes: list[int] = []
        server = self

        class Answer(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                wanted = re.fullmatch(r"bytes=(\d+)-", self.headers.get("Range") or "")
                start = int(wanted[1]) if wanted and server.knows_ranges else 0
                server.first_bytes.append(start)
                if server.refuse_with is not None:
                    self.send_error(server.refuse_with)
                    return
                self.send_response(206 if start else 200)
                self.send_header("Content-Length", str(len(PAYLOAD) - start))
                self.end_headers()
                self.wfile.write(PAYLOAD[start : start + server.piece])

            def log_message(self, format: str, *args) -> None:
                del format, args

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Answer)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def open(self, request: Request, timeout: float):
        url = f"http://127.0.0.1:{self.http.server_port}/model"
        return urlopen(Request(url, headers=dict(request.header_items())), timeout=timeout)


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setattr(pinned_download, "_PAUSES_SECONDS", (0.0, 0.0))
    entry, _payload = probe_spec(payload=PAYLOAD)
    monkeypatch.setitem(MODELS, "probe", entry)
    running = Server()
    yield running
    running.http.shutdown()
    running.http.server_close()


def unfinished(settings):  # noqa: F811
    destination = cache_path("probe", settings)
    return pinned_download.unfinished_path(destination, hashlib.sha256(PAYLOAD).hexdigest())


def test_a_connection_that_breaks_off_is_gone_on_with(
    settings,  # noqa: F811
    server,
    host_model_acquisition,
):
    server.piece = 1_500_000
    seen = []
    path = ensure_model(
        "probe", settings, progress=lambda *step: seen.append(step), opener=server.open
    )
    assert path.read_bytes() == PAYLOAD
    assert server.first_bytes == [0, 1_500_000, 3_000_000]
    assert not unfinished(settings).exists()
    done = [size for stage, size, _total in seen if stage == "download"]
    assert done == sorted(done)
    assert seen[-1] == ("verify", len(PAYLOAD), len(PAYLOAD))


def test_a_canceled_download_goes_on_another_day(
    settings,  # noqa: F811
    server,
    host_model_acquisition,
):
    cancel = threading.Event()

    def cancel_in_the_middle(_stage, done, _total):
        if done >= 2 * 1024 * 1024:
            cancel.set()

    with pytest.raises(ProcessCancelled):
        ensure_model("probe", settings, cancel, cancel_in_the_middle, opener=server.open)
    kept = unfinished(settings).stat().st_size
    assert 0 < kept < len(PAYLOAD)

    assert ensure_model("probe", settings, opener=server.open).read_bytes() == PAYLOAD
    assert server.first_bytes == [0, kept]


def test_a_server_without_ranges_sends_the_file_again(
    settings,  # noqa: F811
    server,
    host_model_acquisition,
):
    unfinished(settings).parent.mkdir(parents=True)
    unfinished(settings).write_bytes(PAYLOAD[:1000])
    server.knows_ranges = False
    assert ensure_model("probe", settings, opener=server.open).read_bytes() == PAYLOAD


def test_a_kept_part_that_does_not_belong_is_not_used_twice(
    settings,  # noqa: F811
    server,
    host_model_acquisition,
):
    unfinished(settings).parent.mkdir(parents=True)
    unfinished(settings).write_bytes(b"damaged" * 1000)
    with pytest.raises(AudioAssetsError, match="SHA-256"):
        ensure_model("probe", settings, opener=server.open)
    assert ensure_model("probe", settings, opener=server.open).read_bytes() == PAYLOAD


def test_a_dead_connection_is_given_up_and_a_refusal_at_once(
    settings,  # noqa: F811
    server,
    host_model_acquisition,
):
    server.piece = 0
    with pytest.raises(AudioAssetsError, match="interrupted at 0 %"):
        ensure_model("probe", settings, opener=server.open)
    assert len(server.first_bytes) == 3
    server.first_bytes.clear()
    server.refuse_with = 404
    with pytest.raises(AudioAssetsError, match="HTTP 404"):
        ensure_model("probe", settings, opener=server.open)
    assert len(server.first_bytes) == 1


def test_what_earlier_versions_left_goes(
    settings,  # noqa: F811
    server,
    host_model_acquisition,
):
    folder = unfinished(settings).parent
    folder.mkdir(parents=True)
    others = [folder / ".probe-download-k3j4", folder / ".probe.gguf.0123456789ab.part"]
    for other in others:
        other.write_bytes(b"x")
    ensure_model("probe", settings, opener=server.open)
    assert {path.name for path in folder.iterdir()} == {"probe.gguf", "probe.lock"}


def test_a_download_that_nobody_goes_on_with_is_removed_after_a_week(tmp_path, monkeypatch, server):
    monkeypatch.setenv("PANDRATOR_WORKSPACE", str(tmp_path))
    folder = tmp_path / "Pandrator/cache/audio_cpp/probe"
    folder.mkdir(parents=True)
    model, new, old = (folder / name for name in ("a.gguf", ".b.gguf.0.part", ".c-download-x"))
    for path in (model, new, old):
        path.write_bytes(b"x")
    for path in (model, old):
        os.utime(path, (time.time() - 8 * 86400,) * 2)
    assert audio_cpp_assets.remove_unfinished_downloads() == 1
    assert model.exists() and new.exists() and not old.exists()
    monkeypatch.delenv("PANDRATOR_WORKSPACE")
    assert audio_cpp_assets.remove_unfinished_downloads() == 0
