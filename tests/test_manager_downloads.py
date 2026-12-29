"""A long download survives a dropped connection and a failed installation."""

from __future__ import annotations

import gzip
import hashlib
import ipaddress
import json
import os
import re
import ssl
import sys
import threading
import time
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psutil
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from pandrator_manager.application import create_application
from pandrator_manager.artifacts import download as download_module
from pandrator_manager.artifacts.download import ArtifactDownloader, ArtifactSpec
from pandrator_manager.components import kept_downloads
from pandrator_manager.components.audiocpp import MODEL_PACKAGES, resolve_assets
from pandrator_manager.components.slots import active_component_path
from pandrator_manager.context import CancellationToken
from pandrator_manager.errors import CancellationRequested
from pandrator_manager.failures import IncompleteDownload
from pandrator_manager.file_lock import FileLock
from pandrator_manager.models import (
    ComputeVariant,
    DesiredComponentState,
    OperationKind,
    OperationState,
)
from pandrator_manager.operations import staging_tasks
from pandrator_manager.operations.engine import OperationEngine, _TaskProgress

MODELS = ["qwen3_tts_1_7b_base_q8_0", "voxcpm2_q8_0", "chatterbox_q8_0"]


class _Server:
    """Serve ``payload``; ``behave`` says how each request ends."""

    def __init__(self, tls: ssl.SSLContext | None = None) -> None:
        self.payload = b"speech" * 4000
        self.requests: list[str] = []
        self.request_headers: list[dict[str, str]] = []
        self.support_range = False
        self.break_after: int | None = None
        self.etag: str | None = None
        self.changed_payload: bytes | None = None
        self.rate_limit_remaining = 0
        self.rate_limit_retry_after = "0"
        self.stall_bytes = 200_000
        self.behave = lambda path: "serve"
        self.release = threading.Event()
        server = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                server.requests.append(self.path)
                server.request_headers.append(dict(self.headers))
                how = server.behave(self.path)
                if how == "missing":
                    self.send_error(404)
                    return
                if how == "broken":
                    self.send_error(503)
                    return
                if how == "rate_limited" and server.rate_limit_remaining > 0:
                    server.rate_limit_remaining -= 1
                    self.send_response(429)
                    self.send_header("Retry-After", server.rate_limit_retry_after)
                    self.end_headers()
                    return
                if how == "etag_changed" and server.changed_payload is not None:
                    server.payload = server.changed_payload
                    server.etag = "v2"
                if how == "silent" or how == "stall":
                    start = 0
                    status = 200
                    range_headers: dict[str, str] = {}
                    whole = len(server.payload)
                    if how == "stall" and self.headers.get("Range", "").startswith("bytes="):
                        requested = self.headers["Range"].removeprefix("bytes=").split("-", 1)[0]
                        if requested.isdigit():
                            start = int(requested)
                        status = 206
                        range_headers["Content-Range"] = (
                            f"bytes {start}-{whole - 1}/{whole}"
                        )
                    # Declare the whole remaining length, send only a part,
                    # then say nothing at all.
                    self.send_response(status)
                    for name, value in range_headers.items():
                        self.send_header(name, value)
                    if server.etag:
                        self.send_header("ETag", server.etag)
                    self.send_header("Content-Length", str(whole - start))
                    self.end_headers()
                    chunk = min(
                        server.stall_bytes if how == "stall" else 100,
                        whole - start,
                    )
                    self.wfile.write(server.payload[start : start + chunk])
                    self.wfile.flush()
                    server.release.wait(120)
                    self.close_connection = True
                    return
                if how == "compressed":
                    packed = gzip.compress(server.payload)
                    self.send_response(200)
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(packed)))
                    self.end_headers()
                    self.wfile.write(packed)
                    return
                payload = server.payload
                start = 0
                status = 200
                range_headers: dict[str, str] = {}
                range_header = self.headers.get("Range")
                if (
                    server.support_range
                    and how != "etag_changed"
                    and range_header
                    and range_header.startswith("bytes=")
                ):
                    requested = range_header.removeprefix("bytes=").split("-", 1)[0]
                    if requested.isdigit():
                        start = int(requested)
                    if start >= len(payload):
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{len(payload)}")
                        self.end_headers()
                        return
                    status = 206
                    range_headers["Content-Range"] = (
                        f"bytes {start}-{len(payload) - 1}/{len(payload)}"
                    )
                body = payload[start:]
                self.send_response(status)
                for name, value in range_headers.items():
                    self.send_header(name, value)
                if server.etag:
                    self.send_header("ETag", server.etag)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if server.break_after is not None and len(body) > server.break_after:
                    self.wfile.write(body[: server.break_after])
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if how in {"serve", "etag_changed"}:
                    self.wfile.write(body)
                    return
                self.wfile.write(body[:100])
                self.wfile.flush()
                if how == "stop":
                    server.release.wait(120)
                self.close_connection = True

            def log_message(self, *_args):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls is not None:
            self.http.socket = tls.wrap_socket(self.http.socket, server_side=True)
        self.url = f"{'https' if tls else 'http'}://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.release.set()
        self.http.shutdown()
        self.http.server_close()


def _certificate(folder: Path) -> tuple[Path, ssl.SSLContext]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem = certificate.public_bytes(serialization.Encoding.PEM)
    public = folder / "ca.pem"
    public.write_bytes(pem)
    both = folder / "server.pem"
    both.write_bytes(
        pem
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(both)
    return public, context


@pytest.fixture
def https(tmp_path):
    authority, context = _certificate(tmp_path)
    server = _Server(context)
    yield server, {"SSL_CERT_FILE": str(authority)}
    server.close()


def _fetch(https, tmp_path, behaviour):
    server, environment = https
    answers = iter(behaviour)
    server.behave = lambda path: next(answers)
    specification = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        filename="program",
    )
    downloader = ArtifactDownloader(environment=environment, retry_delays=(0, 0))
    return downloader.download(specification, tmp_path / "program")


def test_a_dropped_connection_and_a_server_error_are_tried_three_times(https, tmp_path):
    path = _fetch(https, tmp_path, ["drop", "broken", "serve"])
    assert path.read_bytes() == https[0].payload
    assert len(https[0].requests) == 3


def test_the_third_drop_is_the_last(https, tmp_path):
    server = https[0]
    import hashlib

    digest = hashlib.sha256(server.payload).hexdigest()
    with pytest.raises(Exception) as raised:
        _fetch(https, tmp_path, ["drop"] * 3)
    assert len(server.requests) == 3
    part = tmp_path / f".program.{digest[:16]}.part"
    assert part.is_file()
    assert part.read_bytes() == server.payload[:100]
    from pandrator_manager.failures import explain

    failure = explain(raised.value, folder=tmp_path)
    assert failure and failure.retry
    assert "The download of program stopped." in failure.explanation


def test_a_compressed_answer_is_not_taken_for_a_dropped_one(https, tmp_path):
    https[0].payload = b"ab"  # Longer once compressed.
    path = _fetch(https, tmp_path, ["compressed"])
    assert path.read_bytes() == b"ab"


def test_a_refusal_is_not_tried_again(https, tmp_path):
    with pytest.raises(Exception, match="404"):
        _fetch(https, tmp_path, ["missing"])
    assert len(https[0].requests) == 1


def test_a_wrong_checksum_is_not_tried_again(https, tmp_path):
    server, environment = https
    with pytest.raises(ValueError, match="SHA-256"):
        ArtifactDownloader(environment=environment, retry_delays=(0, 0)).download(
            ArtifactSpec(url=f"{server.url}/program", sha256="0" * 64),
            tmp_path / "program",
        )
    assert len(server.requests) == 1


def _part_for(destination: Path, spec: ArtifactSpec) -> Path:
    return destination.parent / (
        f".{destination.name}.{spec.sha256.lower()[:16]}.part"
    )


def test_a_drop_after_a_third_is_continued_three_times(https, tmp_path):
    server, environment = https
    server.payload = b"speech again" * 40_000
    server.support_range = True
    attempts = 0

    def behave(_path):
        nonlocal attempts
        attempts += 1
        if attempts <= 3:
            server.break_after = len(server.payload) // 4
            return "serve"
        server.break_after = None
        return "serve"

    server.behave = behave
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    progress = []
    downloader = ArtifactDownloader(
        environment=environment,
        retry_delays=(0, 0, 0),
        on_progress=lambda done, total: progress.append((done, total)),
    )
    path = downloader.download(spec, tmp_path / "program")
    assert path.read_bytes() == server.payload
    assert len(server.requests) == 4
    ranges = [headers.get("Range") for headers in server.request_headers]
    assert ranges[0] is None
    assert ranges[1:] == [
        f"bytes={len(server.payload) // 4}-",
        f"bytes={2 * len(server.payload) // 4}-",
        f"bytes={3 * len(server.payload) // 4}-",
    ]
    assert all(
        headers["Accept-Encoding"] == "identity"
        for headers in server.request_headers
    )
    assert progress[-1] == (len(server.payload), len(server.payload))
    assert not list(tmp_path.glob(".*.part"))


def test_a_server_that_ignores_range_starts_the_file_again(https, tmp_path):
    server, environment = https
    server.support_range = False
    server.payload = b"speech without ranges" * 200
    answers = iter(["drop", "serve"])
    server.behave = lambda _path: next(answers)
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        filename="program",
    )
    path = ArtifactDownloader(
        environment=environment,
        retry_delays=(0, 0),
    ).download(spec, tmp_path / "program")
    assert path.read_bytes() == server.payload
    assert len(server.requests) == 2
    assert server.request_headers[0].get("Range") is None
    assert server.request_headers[1].get("Range") == "bytes=100-"


def test_changed_content_is_not_stitched_into_the_file(https, tmp_path):
    server, environment = https
    old = b"A" * 4000
    new = b"B" * 4000
    server.payload = old
    server.support_range = True
    requests = 0

    def behave(_path):
        nonlocal requests
        requests += 1
        if requests == 1:
            server.break_after = 1000
            return "serve"
        server.break_after = None
        server.payload = new
        return "serve"

    server.behave = behave
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(new).hexdigest(),
        size_bytes=len(new),
        filename="program",
    )
    path = ArtifactDownloader(
        environment=environment,
        retry_delays=(0, 0),
    ).download(spec, tmp_path / "program")
    assert path.read_bytes() == new
    assert len(server.requests) == 3
    assert server.request_headers[0].get("Range") is None
    assert server.request_headers[1].get("Range") == "bytes=1000-"
    assert server.request_headers[2].get("Range") is None


def test_a_wrong_digest_after_going_on_downloads_fresh(https, tmp_path):
    server, environment = https
    server.support_range = True
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    destination = tmp_path / "program"
    part = _part_for(destination, spec)
    part.write_bytes(b"Z" * 1000)
    path = ArtifactDownloader(
        environment=environment,
        retry_delays=(0, 0),
    ).download(spec, destination)
    assert path.read_bytes() == server.payload
    assert len(server.requests) == 2
    assert server.request_headers[0].get("Range") == "bytes=1000-"
    assert server.request_headers[1].get("Range") is None
    assert not list(tmp_path.glob(".*.part"))


def test_a_cancelled_download_is_continued_by_a_new_instance(https, tmp_path):
    server, environment = https
    server.support_range = True
    server.payload = b"cancelled and continued" * 120_000
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    destination = tmp_path / "program"
    token = CancellationToken()

    def stop_after_one_megabyte(done, _total):
        if done >= 1024 * 1024:
            token.request()

    with pytest.raises(CancellationRequested):
        ArtifactDownloader(
            environment=environment,
            cancellation=token,
            retry_delays=(0,),
            on_progress=stop_after_one_megabyte,
        ).download(spec, destination)
    part = _part_for(destination, spec)
    assert part.is_file()
    saved = part.stat().st_size
    assert saved > 0
    path = ArtifactDownloader(
        environment=environment,
        retry_delays=(0,),
    ).download(spec, destination)
    assert path.read_bytes() == server.payload
    assert len(server.requests) == 2
    assert server.request_headers[1].get("Range") == f"bytes={saved}-"
    assert not list(tmp_path.glob(".*.part"))


def test_two_downloads_of_one_file_at_once_do_not_share_a_part(https, tmp_path):
    server, environment = https
    server.support_range = True
    server.payload = b"two at once" * 10000
    first_seen = threading.Event()
    second_seen = threading.Event()

    def behave(_path):
        if not first_seen.is_set():
            first_seen.set()
            assert second_seen.wait(10)
        else:
            second_seen.set()
        return "serve"

    server.behave = behave
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    destination = tmp_path / "program"
    errors: list[BaseException] = []
    results: list[Path] = []

    def run():
        try:
            results.append(
                ArtifactDownloader(
                    environment=environment,
                    retry_delays=(0,),
                ).download(spec, destination)
            )
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert len(results) == 2
    assert destination.read_bytes() == server.payload
    assert len(server.requests) == 2
    assert not list(tmp_path.glob(".*.part"))


def test_a_finished_file_waits_until_nobody_holds_its_name(https, tmp_path, monkeypatch):
    server, environment = https
    server.payload = b"held by a scanner" * 100
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    move = os.replace
    refusals = [PermissionError(13, "Access is denied")] * 2

    def busy(source, destination):
        if refusals:
            raise refusals.pop()
        move(source, destination)

    monkeypatch.setattr(download_module.os, "replace", busy)
    monkeypatch.setattr(download_module, "_BUSY_FILE_DELAYS", (0, 0))
    downloader = ArtifactDownloader(environment=environment, retry_delays=())
    destination = tmp_path / "program"
    assert downloader.download(spec, destination).read_bytes() == server.payload
    assert len(server.requests) == 1

    # A second download that was first leaves nothing to do.
    other = tmp_path / "other"

    def taken(_source, target):
        other.write_bytes(server.payload)
        raise PermissionError(13, "Access is denied", str(target))

    monkeypatch.setattr(download_module.os, "replace", taken)
    assert downloader.download(spec, other).read_bytes() == server.payload

    # A scanner that holds this part as well ends nothing: the file is there.
    held_part = tmp_path / "held-part"
    discard = ArtifactDownloader._discard_part
    refusals = [PermissionError(13, "Access is denied")] * 2

    def taken_as_well(_source, target):
        held_part.write_bytes(server.payload)
        raise PermissionError(13, "Access is denied", str(target))

    def discard_later(part):
        if refusals:
            raise refusals.pop()
        discard(part)

    monkeypatch.setattr(download_module.os, "replace", taken_as_well)
    monkeypatch.setattr(ArtifactDownloader, "_discard_part", staticmethod(discard_later))
    assert downloader.download(spec, held_part).read_bytes() == server.payload
    assert not _part_for(held_part, spec).exists()
    refusals = [PermissionError(13, "Access is denied")] * 9
    held_part.unlink()
    assert downloader.download(spec, held_part).read_bytes() == server.payload
    monkeypatch.setattr(ArtifactDownloader, "_discard_part", staticmethod(discard))

    # Somebody who never lets go ends in an error, and the bytes are kept.
    def held(_source, _target):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(download_module.os, "replace", held)
    with pytest.raises(PermissionError):
        downloader.download(spec, tmp_path / "third")
    assert _part_for(tmp_path / "third", spec).read_bytes() == server.payload


def test_a_scanner_that_holds_a_part_of_its_own_ends_no_download(
    https, tmp_path, monkeypatch, caplog
):
    """Two downloads of one file at once: the second writes a part with a name of its own."""
    server, environment = https
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    destination = tmp_path / "program"
    part = _part_for(destination, spec)
    other_download = FileLock(part.with_name(part.name + ".lock"))
    assert other_download.acquire()
    unlink = Path.unlink
    held = []

    def taken(_source, target):
        destination.write_bytes(server.payload)
        raise PermissionError(13, "Access is denied", str(target))

    def refuse(path, missing_ok=False):
        if path.suffix == ".part":
            held.append(path)
            raise PermissionError(13, "Access is denied", str(path))
        unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(download_module, "_BUSY_FILE_DELAYS", (0, 0))
    monkeypatch.setattr(download_module.os, "replace", taken)
    monkeypatch.setattr(Path, "unlink", refuse)
    try:
        downloader = ArtifactDownloader(environment=environment, retry_delays=())
        assert downloader.download(spec, destination).read_bytes() == server.payload
        assert held and part not in held
        assert str(held[-1]) in caplog.text
    finally:
        monkeypatch.undo()
        other_download.release()


def test_a_part_too_large_for_the_declared_size_is_deleted_and_fetched_again(
    https, tmp_path
):
    server, environment = https
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    destination = tmp_path / "program"
    part = _part_for(destination, spec)
    part.write_bytes(b"x" * (len(server.payload) + 100))
    path = ArtifactDownloader(
        environment=environment,
        retry_delays=(0,),
    ).download(spec, destination)
    assert path.read_bytes() == server.payload
    assert len(server.requests) == 1
    assert server.request_headers[0].get("Range") is None
    assert not list(tmp_path.glob(".*.part"))


def test_a_416_response_starts_the_file_again_once(https, tmp_path):
    server, environment = https
    server.support_range = True
    server.payload = b"short file" * 100
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        filename="program",
    )
    destination = tmp_path / "program"
    part = _part_for(destination, spec)
    part.write_bytes(b"x" * (len(server.payload) + 500))
    path = ArtifactDownloader(
        environment=environment,
        retry_delays=(0,),
    ).download(spec, destination)
    assert path.read_bytes() == server.payload
    assert len(server.requests) == 2
    assert server.request_headers[0].get("Range") == f"bytes={len(server.payload) + 500}-"
    assert server.request_headers[1].get("Range") is None


def test_old_parts_are_removed_when_a_download_in_the_same_folder_starts(
    https, tmp_path
):
    server, environment = https
    old = tmp_path / ".old.deadbeefdeadbeef.part"
    recent = tmp_path / ".recent.0123456789abcdef.part"
    old.write_bytes(b"old")
    recent.write_bytes(b"recent")
    for part in (old, recent):
        part.with_name(part.name + ".lock").write_bytes(b"")
    aged = time.time() - 15 * 24 * 60 * 60
    os.utime(old, (aged, aged))
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        filename="program",
    )
    ArtifactDownloader(environment=environment, retry_delays=()).download(
        spec, tmp_path / "program"
    )
    assert not old.exists()
    assert recent.is_file()


def test_an_old_part_whose_lock_is_held_is_left_alone(tmp_path):
    part = tmp_path / ".old.deadbeefdeadbeef.part"
    lock_path = part.with_name(part.name + ".lock")
    part.write_bytes(b"old")
    aged = time.time() - 15 * 24 * 60 * 60
    os.utime(part, (aged, aged))
    held = FileLock(lock_path)
    assert held.acquire()
    try:
        ArtifactDownloader._cleanup_stale_parts(tmp_path / "program")
        assert part.is_file()
    finally:
        held.release()


def test_an_old_part_that_ended_in_an_error_is_cleared_away(tmp_path):
    """The lock goes with the download, so only the age tells of such a part."""
    part = tmp_path / ".fallback.0123456789abcdef.part"
    recent = tmp_path / ".recent.0123456789abcdef.part"
    for path in (part, part.with_name(part.name + ".etag"), recent):
        path.write_bytes(b"old")
    aged = time.time() - 15 * 24 * 60 * 60
    os.utime(part, (aged, aged))
    ArtifactDownloader._cleanup_stale_parts(tmp_path / "program")
    assert list(tmp_path.iterdir()) == [recent]


def test_a_part_is_checked_for_age_again_while_its_lock_is_held(tmp_path):
    part = tmp_path / ".old.deadbeefdeadbeef.part"
    lock_path = part.with_name(part.name + ".lock")
    part.write_bytes(b"old")
    lock_path.write_bytes(b"")
    aged = time.time() - 15 * 24 * 60 * 60
    os.utime(part, (aged, aged))
    original_acquire = FileLock.acquire

    def acquire(self, *, timeout=0.0):
        acquired = original_acquire(self, timeout=timeout)
        if acquired:
            os.utime(part, None)
        return acquired

    with mock.patch.object(FileLock, "acquire", acquire):
        ArtifactDownloader._cleanup_stale_parts(tmp_path / "program")
    assert part.is_file()


def test_an_etag_guards_a_continued_download(https, tmp_path):
    server, environment = https
    old = b"A" * 4000
    new = b"B" * 4000
    server.payload = old
    server.changed_payload = new
    server.etag = "v1"
    server.support_range = True
    answers = iter(["drop", "etag_changed"])
    server.behave = lambda _path: next(answers)
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(new).hexdigest(),
        size_bytes=len(new),
        filename="program",
    )
    path = ArtifactDownloader(
        environment=environment,
        retry_delays=(0, 0),
    ).download(spec, tmp_path / "program")
    assert path.read_bytes() == new
    assert len(server.requests) == 2
    assert server.request_headers[1].get("Range") == "bytes=100-"
    assert server.request_headers[1].get("If-Range") == "v1"
    assert not list(tmp_path.glob("*.etag"))


def test_a_429_is_tried_again_after_the_time_the_server_names(https, tmp_path):
    server, environment = https
    server.rate_limit_remaining = 1
    server.rate_limit_retry_after = "2"
    answers = iter(["rate_limited", "serve"])
    server.behave = lambda _path: next(answers)
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        filename="program",
    )
    waits: list[float] = []
    with mock.patch.object(
        ArtifactDownloader, "_wait", lambda _self, seconds: waits.append(seconds)
    ):
        path = ArtifactDownloader(
            environment=environment,
            retry_delays=(0, 0),
        ).download(spec, tmp_path / "program")
    assert path.read_bytes() == server.payload
    assert waits == [2.0]
    assert len(server.requests) == 2


def test_a_silent_line_ends_and_the_next_attempt_goes_on(https, tmp_path):
    server, environment = https
    server.support_range = True
    server.payload = b"speech data" * 100_000
    answers = iter(["stall", "serve"])
    server.behave = lambda _path: next(answers)
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    resumed: list[tuple[int, int | None]] = []
    with mock.patch("pandrator_manager.artifacts.download.READ_TIMEOUT_SECONDS", 0.2):
        path = ArtifactDownloader(
            environment=environment,
            retry_delays=(0, 0),
            on_resume=lambda saved, total: resumed.append((saved, total)),
        ).download(spec, tmp_path / "program")
    assert path.read_bytes() == server.payload
    assert len(server.requests) == 2
    assert [headers.get("Range") for headers in server.request_headers] == [
        None,
        f"bytes={server.stall_bytes}-",
    ]
    assert resumed == [(server.stall_bytes, len(server.payload))]


def test_four_breaks_with_new_data_each_still_succeed_with_two_delays(https, tmp_path):
    server, environment = https
    server.support_range = True
    server.payload = b"speech data" * 100_000
    answers = iter(["stall"] * 4 + ["serve"])
    server.behave = lambda _path: next(answers)
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    with mock.patch("pandrator_manager.artifacts.download.READ_TIMEOUT_SECONDS", 0.2):
        path = ArtifactDownloader(
            environment=environment,
            retry_delays=(0, 0),
        ).download(spec, tmp_path / "program")
    assert path.read_bytes() == server.payload
    assert len(server.requests) == 5
    assert [headers.get("Range") for headers in server.request_headers] == [
        None,
        f"bytes={server.stall_bytes}-",
        f"bytes={server.stall_bytes * 2}-",
        f"bytes={server.stall_bytes * 3}-",
        f"bytes={server.stall_bytes * 4}-",
    ]


def test_a_server_without_ranges_that_breaks_at_the_same_place_ends_after_three_requests(
    https, tmp_path
):
    server, environment = https
    server.support_range = False
    server.behave = lambda _path: "drop"
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    with pytest.raises(IncompleteDownload):
        ArtifactDownloader(
            environment=environment,
            retry_delays=(0, 0),
        ).download(spec, tmp_path / "program")
    assert len(server.requests) == 3
    assert _part_for(tmp_path / "program", spec).stat().st_size == 100


def test_a_weak_etag_is_not_sent_as_if_range(https, tmp_path):
    server, environment = https
    server.support_range = True
    server.etag = "W/weak"
    server.stall_bytes = 8_000
    answers = iter(["stall", "serve"])
    server.behave = lambda _path: next(answers)
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    with mock.patch("pandrator_manager.artifacts.download.READ_TIMEOUT_SECONDS", 0.2):
        path = ArtifactDownloader(
            environment=environment,
            retry_delays=(0, 0),
        ).download(spec, tmp_path / "program")
    assert path.read_bytes() == server.payload
    assert len(server.request_headers) == 2
    assert server.request_headers[1].get("Range") == "bytes=8000-"
    assert all(
        "If-Range" not in headers for headers in server.request_headers
    )


def test_cancel_ends_a_silent_line_within_a_second(https, tmp_path):
    server, environment = https
    server.support_range = True
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    token = CancellationToken()
    cancelled: list[float] = []

    def cancel() -> None:
        cancelled.append(time.monotonic())
        token.request()

    timer = threading.Timer(0.5, cancel)

    def fall_silent(_path: str) -> str:
        # Reaching the server can take a while on a busy computer.
        timer.start()
        return "silent"

    server.behave = fall_silent
    try:
        with mock.patch(
            "pandrator_manager.artifacts.download.READ_TIMEOUT_SECONDS", 30
        ), pytest.raises(CancellationRequested):
            ArtifactDownloader(
                environment=environment,
                cancellation=token,
                retry_delays=(0,),
            ).download(spec, tmp_path / "program")
    finally:
        timer.cancel()
    assert time.monotonic() - cancelled[0] < 1.0
    assert _part_for(tmp_path / "program", spec).stat().st_size == 100


def test_resume_counts_what_was_already_there_and_says_so_once(https, tmp_path):
    server, environment = https
    server.support_range = True
    spec = ArtifactSpec(
        url=f"{server.url}/program",
        sha256=hashlib.sha256(server.payload).hexdigest(),
        size_bytes=len(server.payload),
        filename="program",
    )
    destination = tmp_path / "program"
    _part_for(destination, spec).write_bytes(server.payload[:1000])
    progress: list[int] = []
    resumed: list[tuple[int, int | None]] = []
    path = ArtifactDownloader(
        environment=environment,
        on_progress=lambda done, _total: progress.append(done),
        on_resume=lambda saved, total: resumed.append((saved, total)),
    ).download(spec, destination)
    assert path.read_bytes() == server.payload
    assert resumed == [(1000, len(server.payload))]
    assert progress[0] >= 1000

    class Capture:
        messages: list[tuple[float | None, str]] = []

        def report_progress(self, fraction: float | None, message: str) -> None:
            self.messages.append((fraction, message))

    capture = Capture()
    from pandrator_manager.operations.staging_tasks import _going_on_progress

    _going_on_progress(capture, 340 * 1_000_000, 525 * 1_000_000)
    _going_on_progress(capture, 950, 1000, before=0, total=11000)
    assert capture.messages == [
        (340 / 525, "Going on at 324 MB of 501 MB"),
        (950 / 11000, "Going on at 950 B of 1000 B"),
    ]


# Stands in for audio.cpp's model manager: like it, it writes into a hidden
# folder beside the destination and renames it when every byte has arrived.
_INSTALLER = """
import shutil, sys, tempfile, urllib.request
from pathlib import Path
package, root = sys.argv[2], Path(sys.argv[4])
sys.path.insert(0, {source!r})
from pandrator_manager.components.audiocpp import MODEL_PACKAGES, resolve_assets
target = MODEL_PACKAGES[package].required_paths(root)[0]
root.mkdir(parents=True, exist_ok=True)
prefix = "." + MODEL_PACKAGES[package].target_directory.replace("/", "_") + "."
staging = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
with urllib.request.urlopen({url!r} + "/" + package, timeout=60) as response:
    expected = int(response.headers["Content-Length"])
    total = 0
    with (staging / "part").open("wb") as output:
        while chunk := response.read1(1024):
            output.write(chunk)
            output.flush()
            total += len(chunk)
if total != expected:
    raise RuntimeError(f"downloaded size mismatch for {{target}}: {{total}} != {{expected}}")
target.parent.mkdir(parents=True, exist_ok=True)
(staging / "part").replace(target)
shutil.rmtree(staging)
"""


class _Install:
    """A real audio.cpp installation, with the archive and installer stood in."""

    def __init__(self, tmp_path: Path, server: _Server) -> None:
        self.server = server
        self.application = create_application(tmp_path / "workspace")
        self.layout = self.application.context.layout
        self.archive = tmp_path / "runtime.zip"
        system = self.application.context.system
        name = "audiocpp_server.exe" if system == "Windows" else "audiocpp_server"
        source = str(Path(__file__).resolve().parents[1])
        with zipfile.ZipFile(self.archive, "w") as output:
            output.writestr(name, "#!/bin/sh\n")
            output.writestr(
                "tools/model_manager_v2.py",
                _INSTALLER.format(source=source, url=server.url),
            )
            for package_id in MODELS:
                family = MODEL_PACKAGES[package_id].family
                output.writestr(
                    f"model_specs/{family}.json",
                    f'{{"family": "{family}", "packages": [{{"id": "{package_id}"}}]}}',
                )
        digest = hashlib.sha256(server.payload).hexdigest()
        packages = {
            package_id: MODEL_PACKAGES[package_id].__class__(
                **{
                    **{
                        field: getattr(MODEL_PACKAGES[package_id], field)
                        for field in MODEL_PACKAGES[package_id].__dataclass_fields__
                    },
                    "sha256": (digest,),
                }
            )
            for package_id in MODELS
        }
        self.patches = [
            mock.patch.dict(MODEL_PACKAGES, packages),
            mock.patch(
                "pandrator_manager.operations.handlers.ArtifactDownloader.download",
                return_value=self.archive,
            ),
            mock.patch.object(staging_tasks, "python_command", lambda _layout: [sys.executable]),
            mock.patch.object(staging_tasks, "prepare_espeak", return_value={}),
            mock.patch.object(staging_tasks, "RETRY_DELAYS", (0, 0)),
            mock.patch.object(staging_tasks, "_MODEL_TICK_SECONDS", 0.1),
            mock.patch(
                "pandrator_manager.components.host.host_glibc_version", return_value=(2, 43)
            ),
        ]

    def __enter__(self):
        for patch in self.patches:
            patch.start()
        return self

    def __exit__(self, *_error):
        for patch in reversed(self.patches):
            patch.stop()

    def plan(self, kind=OperationKind.INSTALL):
        return self.application.plan(
            kind=kind,
            desired={
                "audio_cpp": DesiredComponentState(
                    compute=ComputeVariant.CPU, options={"models": MODELS}
                )
            },
        )

    def run(self, plan):
        operation, _ = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(item.key for item in plan.confirmations),
            idempotency_key=plan.id,
        )
        engine = OperationEngine(
            self.application.context, self.application.store, self.application.registry
        )
        # The services check is not what is tested here.
        engine.task_handler._execute_validate_service = lambda *_a: {}
        engine._execute(operation.id)
        return self.application.store.get_operation(operation.id)

    def asked(self) -> list[str]:
        return [path.removeprefix("/") for path in self.server.requests]


@pytest.fixture
def install(tmp_path):
    server = _Server()
    with _Install(tmp_path, server) as value:
        yield value
    server.close()


def test_the_second_attempt_downloads_only_what_is_missing(install):
    third = MODELS[2]
    install.server.behave = lambda path: "missing" if third in path else "serve"
    failed = install.run(install.plan())

    assert failed.state == OperationState.FAILED
    assert install.asked() == MODELS
    layout = install.layout
    assert [kept_downloads.is_kept(layout, name) for name in MODELS] == [True, True, False]
    assert not list(layout.staging.iterdir())

    plan = install.application.retry_plan(failed.id)
    stage = next(task for task in plan.tasks if task.kind == "stage_audio_cpp")
    everything = stage.inputs["models"]
    assert everything == MODELS
    # Only the third model and the runtime are still to be downloaded.
    third_size = next(
        model.estimated_download_bytes
        for model in install.application.registry.definition("audio_cpp").models
        if model.id == third
    )
    definition = install.application.registry.definition("audio_cpp")
    runtime_assets, _effective = resolve_assets(
        install.application.context, ComputeVariant.CPU, definition
    )
    runtime_download = sum(asset.size_bytes for asset in runtime_assets)
    assert stage.estimated_download_bytes == third_size + runtime_download

    install.server.behave = lambda path: "serve"
    install.server.requests.clear()
    succeeded = install.run(plan)

    assert succeeded.state == OperationState.SUCCEEDED, succeeded.error_message
    assert install.asked() == [third]
    assert not any(kept_downloads.is_kept(layout, name) for name in MODELS)


def test_a_connection_that_drops_twice_is_retried_and_leaves_no_partial_files(install):
    answers = iter(["drop", "broken", "serve", "serve", "serve"])
    install.server.behave = lambda path: next(answers)
    operation = install.run(install.plan())

    assert operation.state == OperationState.SUCCEEDED, operation.error_message
    assert install.asked() == [MODELS[0]] * 3 + MODELS[1:]
    assert not list(install.layout.services.rglob(".Qwen*"))


def test_a_download_that_stops_is_given_up_and_said_in_words(install):
    install.server.behave = lambda path: "stop" if MODELS[1] in path else "serve"
    started = time.monotonic()
    with mock.patch.object(staging_tasks, "_MODEL_STALL_SECONDS", 4.0):
        failed = install.run(install.plan())

    assert time.monotonic() - started < 60
    assert failed.state == OperationState.FAILED
    assert install.asked() == [MODELS[0]] + [MODELS[1]] * 3
    assert failed.retry is True
    assert failed.explanation.startswith("The download of ")
    assert "what has been downloaded is kept" in failed.explanation
    assert kept_downloads.is_kept(install.layout, MODELS[0])
    stored = install.application.store.get_operation(failed.id)
    assert stored.explanation == failed.explanation
    with install.application.store.transaction() as connection:
        record = connection.execute("SELECT record_json FROM operations").fetchone()[0]
    assert json.loads(record)["recovery"]["failure"]["retry"] is True


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _kept(layout, package_id):
    slot = kept_downloads.kept_slot(layout, package_id)
    return MODEL_PACKAGES[package_id].required_paths(slot / "models")[0]


@pytest.mark.parametrize("error", [RuntimeError("no dictionaries"), CancellationRequested()])
def test_models_are_kept_when_a_later_step_fails(install, error):
    with mock.patch.object(staging_tasks, "prepare_espeak", side_effect=error):
        failed = install.run(install.plan())
    assert failed.state in {OperationState.FAILED, OperationState.CANCELLED}
    assert all(kept_downloads.is_kept(install.layout, name) for name in MODELS)
    assert not list(install.layout.staging.iterdir())

    install.server.requests.clear()
    assert install.run(install.plan()).state == OperationState.SUCCEEDED
    assert install.asked() == []


def test_models_are_kept_when_a_first_installation_goes_on_without_audio_cpp(install):
    def leave_out(engine, execution, _task, error):
        operation = execution.operation
        operation.recovery = {
            **operation.recovery, "left_out": {"audio_cpp": {"message": str(error)}}
        }
        engine.store.update_operation(operation)
        engine._undo_left_out(execution, engine._left_out(operation))
        return True

    with (
        mock.patch.object(OperationEngine, "_leave_out", leave_out),
        mock.patch.object(staging_tasks, "prepare_espeak", side_effect=OSError("no dictionaries")),
    ):
        assert install.run(install.plan()).state == OperationState.SUCCEEDED
    assert all(kept_downloads.is_kept(install.layout, name) for name in MODELS)

    install.server.requests.clear()
    assert install.run(install.plan()).state == OperationState.SUCCEEDED
    assert install.asked() == []
    assert not any(kept_downloads.is_kept(install.layout, name) for name in MODELS)


def test_a_damaged_kept_model_makes_room_for_its_replacement(install):
    install.server.behave = lambda path: "missing" if MODELS[2] in path else "serve"
    install.run(install.plan())
    _kept(install.layout, MODELS[0]).write_bytes(b"damaged")
    install.server.requests.clear()

    install.run(install.plan())
    assert install.asked() == [MODELS[0], MODELS[2]]
    assert _kept(install.layout, MODELS[0]).read_bytes() == install.server.payload


def test_a_damaged_installed_model_does_not_stand_for_its_replacement(install):
    assert install.run(install.plan()).state == OperationState.SUCCEEDED
    active = active_component_path(install.layout, "audio_cpp")
    MODEL_PACKAGES[MODELS[0]].required_paths(active / "models")[0].write_bytes(b"damaged")
    install.server.requests.clear()
    with mock.patch.object(staging_tasks, "prepare_espeak", side_effect=RuntimeError("no")):
        failed = install.run(install.plan(kind=OperationKind.REPAIR))
    assert failed.state == OperationState.FAILED
    assert install.asked() == [MODELS[0]]
    # The others are installed undamaged: only the fresh one is worth keeping.
    assert [kept_downloads.is_kept(install.layout, name) for name in MODELS] == [
        True, False, False,
    ]


def test_old_kept_downloads_are_removed_when_an_operation_finishes(tmp_path):
    layout = create_application(tmp_path).context.layout
    package = MODEL_PACKAGES[MODELS[0]]
    path = package.required_paths(kept_downloads.kept_slot(layout, package.id) / "models")[0]
    path.parent.mkdir(parents=True)
    path.write_bytes(b"x")
    kept_downloads.tidy(layout, installed=False)
    assert path.is_file()
    old = time.time() - kept_downloads.KEEP_SECONDS - 60
    os.utime(path, (old, old))
    kept_downloads.tidy(layout, installed=False)
    assert not kept_downloads.kept_slot(layout, package.id).exists()


def test_versions_that_share_a_file_are_both_kept(tmp_path):
    layout = create_application(tmp_path / "workspace").context.layout
    slot = tmp_path / "slot"
    packages = {}
    for name in ("kitten_tts2_q4", "kitten_tts2_q8_v2"):
        package = MODEL_PACKAGES[name]
        for path in package.required_paths(slot / "models"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(path.name.encode())
        packages[name] = replace(
            package, sha256=tuple(_digest(path) for path in package.required_paths(slot / "models"))
        )
        staging_tasks.ComponentStagingTasks._merge_model_package_provenance(
            packages[name].marker_path(slot / "models"), packages[name]
        )
    first, second = (set(item.required_paths(slot)) for item in packages.values())
    assert first & second

    with mock.patch.dict(MODEL_PACKAGES, packages):
        kept_downloads.keep_packages(layout, slot, digest=_digest)
        assert all(kept_downloads.is_kept(layout, name) for name in packages)


def test_a_damaged_kept_model_is_replaced_only_if_there_is_room(install):
    install.server.behave = lambda path: "missing" if MODELS[2] in path else "serve"
    install.run(install.plan())
    _kept(install.layout, MODELS[0]).write_bytes(b"damaged")
    plan = install.plan()
    install.server.requests.clear()
    with mock.patch.object(staging_tasks, "free_bytes", return_value=1024):
        failed = install.run(plan)
    assert failed.state == OperationState.FAILED
    assert install.asked() == []
    assert "disk" in failed.explanation


def test_the_packages_of_python_do_not_count_as_a_model_that_stands_still(install, tmp_path):
    # Stands in for "pixi run", which first installs its environment.
    pixi = tmp_path / "pixi.py"
    pixi.write_text(
        "import subprocess, sys, time\n"
        "from pathlib import Path\n"
        "ready = Path(__file__).with_suffix('.ready')\n"
        "if not ready.exists():\n"
        "    time.sleep(6)\n"
        "    ready.touch()\n"
        "raise SystemExit(subprocess.call([sys.executable, *sys.argv[1:]]))\n",
        encoding="utf-8",
    )
    said = []
    report = _TaskProgress.__call__

    def listen(self, fraction, detail):
        said.append(detail)
        return report(self, fraction, detail)

    with (
        mock.patch.object(
            staging_tasks, "python_command", lambda _layout: [sys.executable, str(pixi)]
        ),
        mock.patch.object(staging_tasks, "_MODEL_STALL_SECONDS", 4.0),
        mock.patch.object(_TaskProgress, "__call__", listen),
    ):
        operation = install.run(install.plan())
    assert operation.state == OperationState.SUCCEEDED, operation.error_message
    assert install.asked() == MODELS
    # A quick computer may have written a megabyte before the first look.
    assert any(
        "Downloading Pandrator's Python packages, which happens once" in detail
        for detail in said
    )


def test_python_package_progress_counts_written_bytes_without_walking(tmp_path):
    from pandrator_manager.operations.staging_tasks import ComponentStagingTasks

    application = create_application(tmp_path / "workspace")
    layout = application.context.layout
    script = tmp_path / "pixi.py"
    script.write_text("import time\ntime.sleep(0.35)\n", encoding="utf-8")
    said: list[tuple[float | None, str]] = []
    execution = SimpleNamespace(
        context=SimpleNamespace(layout=layout, environment={}),
        cancellation=CancellationToken(),
        check_cancelled=lambda: None,
        report_progress=lambda fraction, detail: said.append((fraction, detail)),
    )
    counters = SimpleNamespace(write_bytes=345_000_000)

    def walked(*_args, **_kwargs):
        raise AssertionError("the package cache was walked")

    with (
        mock.patch.object(
            staging_tasks,
            "python_command",
            lambda _layout: [sys.executable, str(script)],
        ),
        mock.patch.object(staging_tasks, "_MODEL_TICK_SECONDS", 0.05),
        mock.patch.object(
            psutil.Process, "io_counters", lambda _process: counters, create=True
        ),
        # On Windows Python can be a process that starts another one.
        mock.patch.object(psutil.Process, "children", lambda _process, **_k: []),
        mock.patch.object(os, "scandir", side_effect=walked),
        mock.patch.object(os, "walk", side_effect=walked),
    ):
        ComponentStagingTasks()._prepare_python(execution, {}, 0.5)

    details = [detail for _fraction, detail in said]
    assert "Downloading Pandrator's Python packages, which happens once" in details
    written = re.fullmatch(
        r"Downloading Pandrator's Python packages, which happens once "
        r"\(([\d,]+) MB written so far\)",
        details[-1],
    )
    # Looked at several times, counted once.
    assert written and written[1] == "345"
