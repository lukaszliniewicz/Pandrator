import hashlib
import ipaddress
import json
import os
import re
import ssl
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from pandrator_mcp.clients import application as application_client
from pandrator_mcp.clients.application import ApplicationClient
from pandrator_mcp.clients.connections import Connections
from pandrator_mcp.clients.manager_gateway import FallbackManagerGateway
from pandrator_mcp.clients.manager_recovery import (
    RecoveryManagerGateway,
)
from pandrator_mcp.credentials import (
    CredentialReference,
    CredentialResolver,
    SecretValue,
)
from pandrator_mcp.errors import PandratorMcpError
from pandrator_mcp.network_policy import NetworkPolicy, TargetMode
from pandrator_mcp.targets import TargetProfile, TargetRegistry
from pandrator_mcp.transport import PinnedAddressAdapter


class FakeResponse:
    def __init__(
        self,
        status_code: int,
        payload: dict[str, Any] | None = None,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self.body = body if body is not None else json.dumps(payload or {}).encode("utf-8")
        self.headers = headers or {}
        self.closed = False

    def iter_content(self, chunk_size: int):
        for offset in range(0, len(self.body), chunk_size):
            yield self.body[offset : offset + chunk_size]

    def close(self) -> None:
        self.closed = True


class FakeSession(requests.Session):
    def __init__(self, responses: list[FakeResponse]) -> None:
        super().__init__()
        self.responses = responses
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"url": url, **kwargs})
        return self.responses.pop(0)

    def request(
        self,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> FakeResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                **kwargs,
            }
        )
        return self.responses.pop(0)


class RaisingSession(requests.Session):
    def __init__(self, error: requests.RequestException) -> None:
        super().__init__()
        self.error = error
        self.calls: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"method": "GET", "url": url, **kwargs})
        raise self.error

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        raise self.error


class LostAnswerSession(requests.Session):
    """A write whose answer is lost, the lookups after it, and any replays."""

    def __init__(
        self,
        error: requests.RequestException,
        lookups: list[FakeResponse | requests.RequestException],
        replays: list[FakeResponse | requests.RequestException] | None = None,
    ) -> None:
        super().__init__()
        self.error = error
        self.lookups = lookups
        self.replays = replays or []
        self.writes: list[dict[str, Any]] = []
        self.reads: list[dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.reads.append({"url": url, **kwargs})
        answer = self.lookups.pop(0) if len(self.lookups) > 1 else self.lookups[0]
        if isinstance(answer, requests.RequestException):
            raise answer
        return answer

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        self.writes.append({"method": method, "url": url, **kwargs})
        if len(self.writes) == 1:
            raise self.error
        answer = self.replays.pop(0)
        if isinstance(answer, requests.RequestException):
            raise answer
        return answer


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.slept = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.slept += seconds


def lookup_answer(state: str) -> FakeResponse:
    return FakeResponse(
        200,
        {"key": "lost-answer:1", "state": state, "created_at": None, "expires_at": None},
    )


def local_registry(origin: str) -> TargetRegistry:
    profile = TargetProfile(
        name="local",
        mode=TargetMode.LOCAL_MANAGED,
        workspace="C:/Pandrator",
    )
    return TargetRegistry(
        [profile],
        network_policy=NetworkPolicy(lambda _host, _port: ("127.0.0.1",)),
        local_discovery=lambda _profile: (origin, "manager-id"),
    )


def private_registry(origin: str, ca_bundle: str) -> TargetRegistry:
    profile = TargetProfile(
        name="private",
        mode=TargetMode.PRIVATE_NETWORK,
        application_origin=origin,
        allowed_private_cidrs=("127.0.0.0/8",),
        ca_bundle=ca_bundle,
    )
    return TargetRegistry(
        [profile],
        network_policy=NetworkPolicy(lambda _host, _port: ("127.0.0.1",)),
    )


class MemoryCredentialBackend:
    name = "keyring"

    def __init__(self, values: dict[str, str]) -> None:
        self.values = values

    def resolve(
        self,
        reference: CredentialReference,
    ) -> SecretValue:
        return SecretValue(self.values[reference.reference])

    def store(
        self,
        reference: CredentialReference,
        value: SecretValue,
    ) -> None:
        self.values[reference.reference] = value.reveal()

    def delete(self, reference: CredentialReference) -> None:
        self.values.pop(reference.reference, None)


def create_test_ca(directory: Path) -> tuple[Path, Path, Path]:
    now = datetime.now(UTC)
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Pandrator test CA")])
    ca_certificate = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    server_certificate = (
        x509.CertificateBuilder()
        .subject_name(server_name)
        .issuer_name(ca_name)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
                ]
            ),
            critical=False,
        )
        .sign(ca_key, hashes.SHA256())
    )
    ca_path = directory / "ca.pem"
    certificate_path = directory / "server.pem"
    key_path = directory / "server-key.pem"
    ca_path.write_bytes(ca_certificate.public_bytes(serialization.Encoding.PEM))
    certificate_path.write_bytes(server_certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_path, certificate_path, key_path


class ApplicationClientTests(unittest.TestCase):
    def test_http_400_validation_error_uses_known_code_passthrough(self):
        response = FakeResponse(
            400,
            {
                "error": {
                    "code": "validation_error",
                    "message": "audio.cpp model selection is invalid.",
                    "details": {
                        "field": "desired.audio_cpp.options.models",
                    },
                }
            },
        )
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=FakeSession([response]),
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        with self.assertRaises(PandratorMcpError) as caught:
            client.health()

        self.assertEqual("validation_error", caught.exception.code)
        self.assertEqual(
            "audio.cpp model selection is invalid.",
            str(caught.exception),
        )
        self.assertEqual(
            "desired.audio_cpp.options.models",
            caught.exception.details["field"],
        )
        self.assertEqual(400, caught.exception.details["status"])

    def test_http_422_passes_the_validation_message_to_the_assistant(self):
        response = FakeResponse(
            422,
            {
                "error": {
                    "code": "validation_error",
                    "message": "name: should have at most 255 characters",
                    "details": [
                        {"loc": ["name"], "msg": "String should have at most 255 characters"}
                    ],
                }
            },
        )
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=FakeSession([response]),
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        with self.assertRaises(PandratorMcpError) as caught:
            client.health()

        self.assertEqual("validation_error", caught.exception.code)
        self.assertEqual(
            "name: should have at most 255 characters",
            str(caught.exception),
        )
        self.assertEqual(422, caught.exception.details["status"])

    def test_generation_history_limit_and_grouping_reach_the_http_request(self):
        session = FakeSession([FakeResponse(200, {"items": []}) for _ in range(3)])
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        client.list_generation_runs("session-1", limit=1, include_repairs=False)
        client.list_generation_runs("session-1", limit=2, include_repairs=True)
        client.list_generation_runs("session-1", limit=1, view="compact")
        self.assertEqual({"limit": 1, "include_repairs": "false"}, session.calls[0]["params"])
        self.assertEqual({"limit": 2, "include_repairs": "true"}, session.calls[1]["params"])
        self.assertEqual({"limit": 1, "view": "compact"}, session.calls[2]["params"])

    def test_artifact_list_offset_reaches_the_http_request_only_when_positive(self):
        session = FakeSession([FakeResponse(200, {"items": []}) for _ in range(3)])
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        client.list_artifacts(limit=10)
        client.list_artifacts(limit=10, offset=0)
        client.list_artifacts(limit=10, offset=200)
        self.assertEqual({"limit": 10}, session.calls[0]["params"])
        self.assertEqual({"limit": 10}, session.calls[1]["params"])
        self.assertEqual({"limit": 10, "offset": 200}, session.calls[2]["params"])

    def test_speech_plan_summary_flag_and_revision_detail_reach_the_http_request(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession([FakeResponse(200, {"items": []}) for _ in range(5)])
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        client.get_speech_plan_status("session-1", summary=True)
        client.get_speech_plan_status("session-1")
        client.list_speech_plan_revisions(
            "session-1", limit=3, before_revision_number=9, summary=True
        )
        client.list_speech_plan_revisions("session-1")
        client.get_speech_plan_revision("session-1", "rev/2")
        plan = f"{origin}/api/v1/sessions/session-1/generation-plan"
        self.assertEqual(f"{plan}/status", session.calls[0]["url"])
        self.assertEqual({"summary": "true"}, session.calls[0]["params"])
        self.assertEqual(f"{plan}/status", session.calls[1]["url"])
        self.assertFalse(session.calls[1].get("params"))
        self.assertEqual(f"{plan}/revisions", session.calls[2]["url"])
        self.assertEqual(
            {"limit": 3, "summary": "true", "before_revision_number": 9},
            session.calls[2]["params"],
        )
        self.assertEqual({"limit": 50}, session.calls[3]["params"])
        self.assertEqual(f"{plan}/revisions/rev%2F2", session.calls[4]["url"])
        self.assertFalse(session.calls[4].get("params"))

    def test_upload_catalog_and_generation_helpers_use_bounded_routes(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession(
            [
                FakeResponse(201, {"id": "upload-1", "chunk_count": 1}),
                FakeResponse(200, {"index": 0}),
                FakeResponse(201, {"artifact_id": "artifact-1"}),
                FakeResponse(200, {"services": []}),
                FakeResponse(200, {"items": []}),
            ]
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
            timeout_seconds=1200.0,
        )

        client.initialize_upload(
            filename="course.mp4",
            size_bytes=4,
            mime_type="video/mp4",
            sha256="a" * 64,
            idempotency_key="upload:course:1",
        )
        client.upload_chunk("upload-1", 0, b"data", sha256="b" * 64)
        client.complete_upload("upload-1")
        client.tts_catalog(service_id="audio_cpp")
        client.list_generation_runs("session-1")

        initialized, chunk, completed, catalog, runs = session.calls
        self.assertTrue(initialized["url"].endswith("/api/v1/uploads/init"))
        self.assertEqual("upload:course:1", initialized["headers"]["Idempotency-Key"])
        self.assertEqual("PUT", chunk["method"])
        self.assertEqual(b"data", chunk["data"])
        self.assertEqual(120.0, chunk["timeout"])
        self.assertEqual("b" * 64, chunk["headers"]["X-Chunk-SHA256"])
        self.assertTrue(completed["url"].endswith("/api/v1/uploads/upload-1/complete"))
        self.assertEqual({"service_id": "audio_cpp", "view": "summary"}, catalog["params"])
        self.assertTrue(runs["url"].endswith("/api/v1/sessions/session-1/generation-runs"))
        self.assertIsNone(runs["params"])

    def test_artifact_download_resumes_and_rejects_symlink_partials(self):
        origin = "http://127.0.0.1:8097"
        content = b"abcdef"
        session = FakeSession([FakeResponse(206, body=content[3:])])
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            stream_session_factory=lambda: session,
            local_bootstrap=lambda _target, _session: "csrf-value",
            timeout_seconds=1200.0,
        )
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "final.bin"
            partial = Path(directory) / ".pandrator-artifact-1.part"
            partial.write_bytes(content[:3])
            result = client.download_artifact(
                "artifact-1",
                destination,
                expected_size=len(content),
                expected_hash=hashlib.sha256(content).hexdigest(),
            )
            self.assertTrue(result["resumed"])
            self.assertEqual(content, destination.read_bytes())
            self.assertEqual("bytes=3-", session.calls[0]["headers"]["Range"])
            self.assertEqual(120.0, session.calls[0]["timeout"])

            other = Path(directory) / "other.bin"
            other.write_bytes(b"do not overwrite")
            malicious = Path(directory) / ".pandrator-artifact-2.part"
            malicious.symlink_to(other)
            with self.assertRaises(PandratorMcpError) as captured:
                client.download_artifact(
                    "artifact-2",
                    Path(directory) / "blocked.bin",
                    expected_size=4,
                    expected_hash=None,
                )
            self.assertEqual("network_policy_denied", captured.exception.code)
            self.assertEqual(b"do not overwrite", other.read_bytes())

    def _downloads(self, *responses):
        session = FakeSession(list(responses))
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=session,
            stream_session_factory=lambda: session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        def download(folder: str, artifact_id: str = "artifact-1", content: bytes = b"abcdef"):
            return client.download_artifact(
                artifact_id,
                Path(folder) / "final.bin",
                expected_size=len(content),
                expected_hash=hashlib.sha256(content).hexdigest(),
            )

        return session, download

    def test_a_complete_part_gets_its_name_without_another_request(self):
        session, download = self._downloads()
        with tempfile.TemporaryDirectory() as folder:
            partial = Path(folder) / ".pandrator-artifact-1.part"
            partial.write_bytes(b"abcdef")
            self.assertTrue(download(folder)["resumed"])
            self.assertEqual(b"abcdef", (Path(folder) / "final.bin").read_bytes())
            self.assertFalse(partial.exists())
        self.assertEqual([], session.calls)

    def test_a_newer_export_does_not_go_on_with_the_part_of_an_older_one(self):
        session, download = self._downloads(FakeResponse(200, body=b"newer!"))
        with tempfile.TemporaryDirectory() as folder:
            older = Path(folder) / ".pandrator-artifact-1.part"
            older.write_bytes(b"abc")
            download(folder, "artifact-2", b"newer!")
            self.assertEqual(b"newer!", (Path(folder) / "final.bin").read_bytes())
            self.assertEqual(b"abc", older.read_bytes())
        self.assertNotIn("Range", session.calls[0]["headers"])

    def test_a_part_that_cannot_become_the_file_is_removed(self):
        for answer in (FakeResponse(206, body=b"XXX"), FakeResponse(416)):
            with self.subTest(answer.status_code), tempfile.TemporaryDirectory() as folder:
                _session, download = self._downloads(answer, FakeResponse(200, body=b"abcdef"))
                partial = Path(folder) / ".pandrator-artifact-1.part"
                partial.write_bytes(b"abc")
                with self.assertRaises(PandratorMcpError) as refused:
                    download(folder)
                self.assertEqual("source_changed", refused.exception.code)
                self.assertTrue(refused.exception.retryable)
                self.assertFalse(partial.exists())
                self.assertFalse(download(folder)["resumed"])

    def test_a_full_disk_is_named_and_abandoned_parts_go(self):
        _session, download = self._downloads(FakeResponse(200, body=b"abcdef"))
        with tempfile.TemporaryDirectory() as folder:
            abandoned, recent = (Path(folder) / f".pandrator-{n}.part" for n in ("old", "new"))
            for part in (abandoned, recent):
                part.write_bytes(b"abc")
            os.utime(abandoned, (1, 1))
            with (
                patch(
                    "pandrator_mcp.clients.application.os.fsync",
                    side_effect=OSError(28, "No space left on device"),
                ),
                self.assertRaises(PandratorMcpError) as refused,
            ):
                download(folder)
            self.assertIn("No space left on device", str(refused.exception))
            self.assertTrue(refused.exception.retryable)
            self.assertFalse(abandoned.exists())
            self.assertTrue(recent.exists())

    def test_a_new_address_does_not_cut_off_a_request_that_is_about_to_go(self):
        def target(address):
            endpoint = SimpleNamespace(
                origin="https://pandrator.test", addresses=(address,), proxy_origin=None
            )
            return SimpleNamespace(application=endpoint)

        connections = Connections(None, requests.Session)
        waiting = connections.for_stream(target("192.0.2.1"), None)
        before = waiting.get_adapter("https://pandrator.test/")
        with patch.object(PinnedAddressAdapter, "close") as closed:
            after = connections.for_stream(target("192.0.2.2"), None)
        self.assertIsNot(before, after.get_adapter("https://pandrator.test/"))
        closed.assert_not_called()

    def test_an_old_part_that_another_download_goes_on_with_stays(self):
        with tempfile.TemporaryDirectory() as folder:
            part = Path(folder) / ".pandrator-Old.part"
            part.write_bytes(b"abc")
            os.utime(part, (1, 1))
            in_use = {application_client._path_key(part.resolve())}
            application_client.remove_abandoned_downloads(Path(folder), in_use)
            self.assertTrue(part.exists())
            application_client.remove_abandoned_downloads(Path(folder))
            self.assertFalse(part.exists())

    def test_a_download_does_not_hold_up_another_request(self):
        origin = "http://127.0.0.1:8097"
        content = b"abcdef"
        started = threading.Event()
        release = threading.Event()

        class BlockingResponse(FakeResponse):
            def iter_content(self, chunk_size: int):
                started.set()
                # Held until the test releases it, never on a timer, so a
                # check cannot run after the stream let itself go.
                release.wait()
                yield from super().iter_content(chunk_size)

        stream_session = FakeSession([BlockingResponse(200, body=content)])
        shared_session = FakeSession([FakeResponse(200, {"schema_version": "1"})])
        shared_session.cookies.set(
            "pandrator_session",
            "shared-cookie",
            domain="127.0.0.1",
            path="/",
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=shared_session,
            stream_session_factory=lambda: stream_session,
            local_bootstrap=lambda _target, _session: "csrf-value",
            timeout_seconds=1200.0,
        )
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "final.bin"
            outcome: dict[str, Any] = {}

            def download() -> None:
                try:
                    outcome["result"] = client.download_artifact(
                        "artifact-1",
                        destination,
                        expected_size=len(content),
                        expected_hash=hashlib.sha256(content).hexdigest(),
                    )
                except Exception as error:
                    outcome["error"] = error

            request: dict[str, Any] = {}

            def read_capabilities() -> None:
                request["capabilities"] = client.capabilities()

            worker = threading.Thread(target=download, daemon=True)
            reader = threading.Thread(target=read_capabilities, daemon=True)
            try:
                worker.start()
                self.assertTrue(started.wait(30), "the download did not start streaming")
                reader.start()
                reader.join(timeout=30)
                self.assertFalse(
                    reader.is_alive(),
                    "a second call waited for the streamed download",
                )
            finally:
                release.set()
                worker.join(timeout=30)
                if reader.ident is not None:
                    reader.join(timeout=30)
            self.assertEqual({"schema_version": "1"}, request.get("capabilities"))
            self.assertNotIn("error", outcome)
            self.assertFalse(worker.is_alive())
            self.assertEqual(content, destination.read_bytes())
            self.assertEqual(
                "shared-cookie",
                stream_session.cookies.get("pandrator_session"),
            )

    def test_a_rejected_download_keeps_a_newer_local_sign_in(self):
        origin = "http://127.0.0.1:8097"
        content = b"abcdef"
        bootstraps: list[str] = []

        def bootstrap(_target, _session):
            bootstraps.append("bootstrap")
            return f"csrf-{len(bootstraps)}"

        client: ApplicationClient

        shared_session = FakeSession([])

        class StaleSession(FakeSession):
            def get(self, url: str, **kwargs: Any) -> FakeResponse:
                # Another call signs in again while this download streams
                # with the older cookie, which the server then rejects.
                with client._sign_in_lock:
                    shared_session.cookies.set(
                        "pandrator_session", "newer-cookie", domain="127.0.0.1", path="/"
                    )
                    client._mark_local_authenticated(origin, "csrf-newer")
                return super().get(url, **kwargs)

        # Each attempt gets a fresh stream session, as in production.
        attempts = [
            StaleSession([FakeResponse(401, {"error": "stale"})]),
            FakeSession([FakeResponse(200, body=content)]),
        ]
        handed_out: list[FakeSession] = []

        def stream_session_factory() -> FakeSession:
            handed_out.append(attempts[len(handed_out)])
            return handed_out[-1]

        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=shared_session,
            stream_session_factory=stream_session_factory,
            local_bootstrap=bootstrap,
            timeout_seconds=1200.0,
        )
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "final.bin"
            client.download_artifact(
                "artifact-1",
                destination,
                expected_size=len(content),
                expected_hash=hashlib.sha256(content).hexdigest(),
            )
            self.assertEqual(content, destination.read_bytes())
        # The retry reused the newer sign-in instead of discarding it, and
        # streamed on a fresh session carrying the renewed cookie.
        self.assertEqual(["bootstrap"], bootstraps)
        self.assertEqual("csrf-newer", client._local_sign_ins[origin].csrf_token)
        self.assertEqual(2, len(handed_out))
        self.assertEqual("newer-cookie", handed_out[1].cookies.get("pandrator_session"))

    def test_a_download_signs_in_through_the_pinned_address(self):
        origin = "http://127.0.0.1:8097"
        content = b"abcdef"
        content_url = f"{origin}/api/v1/artifacts/artifact-1/content"
        shared_session = FakeSession([])
        bootstrap_adapters: list[Any] = []

        def bootstrap(_target, session):
            bootstrap_adapters.append(session.get_adapter(content_url))
            return "csrf-value"

        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=shared_session,
            stream_session_factory=lambda: FakeSession([FakeResponse(200, body=content)]),
            local_bootstrap=bootstrap,
            timeout_seconds=1200.0,
        )
        with tempfile.TemporaryDirectory() as directory:
            client.download_artifact(
                "artifact-1",
                Path(directory) / "final.bin",
                expected_size=len(content),
                expected_hash=hashlib.sha256(content).hexdigest(),
            )
        self.assertEqual(1, len(bootstrap_adapters))
        self.assertIsInstance(bootstrap_adapters[0], PinnedAddressAdapter)
        self.assertNotIsInstance(
            shared_session.get_adapter("http://127.0.0.1:9999/"), PinnedAddressAdapter
        )

    def test_a_rejected_request_keeps_a_newer_local_sign_in(self):
        origin = "http://127.0.0.1:8097"
        bootstraps: list[str] = []

        def bootstrap(_target, _session):
            bootstraps.append("bootstrap")
            return f"csrf-{len(bootstraps)}"

        client: ApplicationClient

        class StaleThenFreshSession(FakeSession):
            def get(self, url: str, **kwargs: Any) -> FakeResponse:
                if len(self.calls) == 1:
                    # A download signs in again while this request is in flight
                    # with the older cookie, which the server then rejects.
                    with client._sign_in_lock:
                        client._mark_local_authenticated(origin, "csrf-newer")
                return super().get(url, **kwargs)

        session = StaleThenFreshSession(
            [
                FakeResponse(200, {"schema_version": "1"}),
                FakeResponse(401, {"error": "stale"}),
                FakeResponse(200, {"schema_version": "1"}),
            ]
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=bootstrap,
        )
        client.capabilities()
        self.assertEqual({"schema_version": "1"}, client.capabilities())
        self.assertEqual(["bootstrap"], bootstraps)
        self.assertEqual("csrf-newer", client._local_sign_ins[origin].csrf_token)

    def test_a_second_download_to_the_same_path_is_refused_while_the_first_writes(self):
        origin = "http://127.0.0.1:8097"
        content = b"abcdef"
        started = threading.Event()
        release = threading.Event()

        class BlockingResponse(FakeResponse):
            def iter_content(self, chunk_size: int):
                started.set()
                # Held until the test releases it, never on a timer, so a
                # check cannot run after the stream let itself go.
                release.wait()
                yield from super().iter_content(chunk_size)

        stream_session = FakeSession([BlockingResponse(200, body=content)])
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=FakeSession([]),
            stream_session_factory=lambda: stream_session,
            local_bootstrap=lambda _target, _session: "csrf-value",
            timeout_seconds=1200.0,
        )
        digest = hashlib.sha256(content).hexdigest()
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "caf\u00e9.bin"
            outcome: dict[str, Any] = {}

            def download() -> None:
                try:
                    outcome["result"] = client.download_artifact(
                        "artifact-1", destination, expected_size=len(content), expected_hash=digest
                    )
                except Exception as error:
                    outcome["error"] = error

            worker = threading.Thread(target=download, daemon=True)
            try:
                worker.start()
                self.assertTrue(started.wait(30), "the download did not start streaming")
                # The same path spelled differently, the same name in another
                # case or Unicode form, and a destination that is the first
                # one's partial file.
                for name in (
                    "./caf\u00e9.bin",
                    "CAF\u00c9.bin",
                    "cafe\u0301.bin",
                    ".pandrator-artifact-1.part",
                ):
                    with self.subTest(name=name):
                        # Off the test thread, so a call that waits for the
                        # first download fails the test instead of hanging it.
                        refused: dict[str, Any] = {}

                        def second(name: str = name, refused: dict[str, Any] = refused) -> None:
                            try:
                                client.download_artifact(
                                    "artifact-1",
                                    Path(directory) / name,
                                    expected_size=len(content),
                                    expected_hash=digest,
                                )
                            except Exception as error:
                                refused["error"] = error

                        attempt = threading.Thread(target=second, daemon=True)
                        attempt.start()
                        attempt.join(30)
                        self.assertFalse(
                            attempt.is_alive(),
                            "waited for the first download instead of refusing",
                        )
                        caught = refused.get("error")
                        self.assertIsInstance(caught, PandratorMcpError)
                        assert isinstance(caught, PandratorMcpError)
                        self.assertEqual("state_conflict", caught.code)
                        self.assertTrue(caught.retryable)
            finally:
                release.set()
                worker.join(timeout=30)
            self.assertNotIn("error", outcome)
            self.assertEqual(content, destination.read_bytes())
            # Once the first download has finished, the path is free again.
            again = client.download_artifact(
                "artifact-1", destination, expected_size=len(content), expected_hash=digest
            )
            self.assertTrue(again["reused"])

    def test_session_creation_forwards_an_explicit_workspace(self):
        transport = FakeSession([FakeResponse(201, {"id": "session-1", "revision": 1})])
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=transport,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        client.create_session(
            name="Team project",
            workspace_id="workspace-team",
            workflow_kind="audiobook",
            source_language="en",
            target_language=None,
            workflow_preset="custom",
            included_stages=(),
            idempotency_key="session:team:1",
        )
        self.assertEqual(1, len(transport.calls))
        submitted = transport.calls[0]
        self.assertEqual("POST", submitted["method"])
        self.assertTrue(submitted["url"].endswith("/api/v1/sessions"))
        self.assertEqual("workspace-team", json.loads(submitted["data"])["workspace_id"])
        self.assertEqual("session:team:1", submitted["headers"]["Idempotency-Key"])

    def test_session_write_methods_map_exact_bodies_and_revisions(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession(
            [
                FakeResponse(201, {"id": "session-1", "revision": 1}),
                FakeResponse(200, {"id": "session-1", "revision": 2}),
                FakeResponse(
                    201,
                    {
                        "id": "attachment-1",
                        "session_revision": 3,
                    },
                ),
                FakeResponse(
                    200,
                    {"section": "tts", "revision": 1},
                ),
                FakeResponse(
                    200,
                    {"section": "tts", "revision": 2},
                ),
            ]
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        client.create_session(
            name="Project",
            workflow_kind="audiobook",
            source_language="en",
            target_language=None,
            workflow_preset="custom",
            included_stages=("prepare_text", "generate_audio"),
            idempotency_key="session:create:1",
        )
        client.update_session(
            "session-1",
            expected_revision=1,
            changes={"name": "Revised"},
            idempotency_key="session:update:1",
        )
        client.attach_existing_source(
            "session-1",
            source_asset_id="source-1",
            role="primary",
            expected_session_revision=2,
            idempotency_key="source:attach:1",
        )
        client.update_session_settings(
            "session-1",
            section="tts",
            value={"model": "model-1"},
            expected_revision=0,
            idempotency_key="settings:tts:1",
        )
        client.patch_session_settings(
            "session-1",
            section="tts",
            value={"performance_enabled": False},
            expected_revision=1,
            idempotency_key="settings:tts:patch:1",
        )

        create, update, attach, settings, settings_patch = session.calls
        self.assertEqual("POST", create["method"])
        self.assertTrue(create["url"].endswith("/api/v1/sessions"))
        self.assertEqual(
            {
                "name": "Project",
                "workflow_kind": "audiobook",
                "interface_mode": "simple",
                "source_language": "en",
                "target_language": None,
                "workflow_preset": "custom",
                "included_stages": [
                    "prepare_text",
                    "generate_audio",
                ],
            },
            json.loads(create["data"]),
        )
        self.assertEqual(
            "session:create:1",
            create["headers"]["Idempotency-Key"],
        )

        self.assertEqual("PATCH", update["method"])
        self.assertTrue(update["url"].endswith("/api/v1/sessions/session-1"))
        self.assertEqual({"name": "Revised"}, json.loads(update["data"]))
        self.assertEqual('"1"', update["headers"]["If-Match"])

        self.assertEqual("POST", attach["method"])
        self.assertTrue(attach["url"].endswith("/api/v1/sessions/session-1/sources"))
        self.assertEqual(
            {"source_asset_id": "source-1", "role": "primary"},
            json.loads(attach["data"]),
        )
        self.assertEqual('"2"', attach["headers"]["If-Match"])

        self.assertEqual("PUT", settings["method"])
        self.assertTrue(settings["url"].endswith("/api/v1/sessions/session-1/settings/tts"))
        self.assertEqual(
            {"value": {"model": "model-1"}},
            json.loads(settings["data"]),
        )
        self.assertEqual('"0"', settings["headers"]["If-Match"])
        self.assertEqual("PATCH", settings_patch["method"])
        self.assertTrue(settings_patch["url"].endswith("/api/v1/sessions/session-1/settings/tts"))
        self.assertEqual(
            {"value": {"performance_enabled": False}},
            json.loads(settings_patch["data"]),
        )
        self.assertEqual('"1"', settings_patch["headers"]["If-Match"])
        self.assertEqual(
            "settings:tts:patch:1",
            settings_patch["headers"]["Idempotency-Key"],
        )

    def test_session_trash_restore_and_output_delete_use_bounded_native_routes(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession(
            [
                FakeResponse(200, {"items": []}),
                FakeResponse(200, {"id": "session-1", "status": "trashed", "revision": 2}),
                FakeResponse(200, {"id": "session-1", "status": "ready", "revision": 3}),
                FakeResponse(200, {"artifact_id": "artifact-1", "state": "deleted"}),
            ]
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        client.list_sessions(include_trashed=True)
        client.trash_session("session-1", expected_revision=1)
        client.restore_session("session-1", expected_revision=2)
        client.delete_output("session-1", "artifact-1")

        listing, trash, restore, output = session.calls
        self.assertEqual("true", listing["params"]["include_trashed"])
        self.assertEqual("DELETE", trash["method"])
        self.assertEqual("/api/v1/sessions/session-1", trash["url"].split(origin)[-1])
        self.assertEqual('"1"', trash["headers"]["If-Match"])
        self.assertNotIn("Idempotency-Key", trash["headers"])
        self.assertEqual("POST", restore["method"])
        self.assertTrue(restore["url"].endswith("/api/v1/sessions/session-1/restore"))
        self.assertEqual('"2"', restore["headers"]["If-Match"])
        self.assertNotIn("Idempotency-Key", restore["headers"])
        self.assertEqual("DELETE", output["method"])
        self.assertTrue(output["url"].endswith("/api/v1/sessions/session-1/outputs/artifact-1"))
        self.assertIsNone(output["data"])
        self.assertNotIn("Idempotency-Key", output["headers"])

    def test_speech_block_topology_maps_revision_and_typed_operation(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession([FakeResponse(201, {"plan_revision_id": "plan-revision-4"})])
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        result = client.revise_generation_plan_topology(
            "session-1",
            expected_revision_id="plan-revision-3",
            action="split",
            segment_id="segment-1",
            cursor=7,
            text_layer="display",
            idempotency_key="topology:split:1",
        )

        self.assertEqual("plan-revision-4", result["plan_revision_id"])
        request = session.calls[0]
        self.assertEqual("POST", request["method"])
        self.assertTrue(
            request["url"].endswith("/api/v1/sessions/session-1/generation-plan/topology")
        )
        self.assertEqual(
            {
                "expected_revision_id": "plan-revision-3",
                "action": "split",
                "segment_id": "segment-1",
                "cursor": 7,
                "text_layer": "display",
            },
            json.loads(request["data"]),
        )
        self.assertEqual('"plan-revision-3"', request["headers"]["If-Match"])
        self.assertEqual(
            "topology:split:1",
            request["headers"]["Idempotency-Key"],
        )

    def test_speech_block_topology_batch_requests_extended_timeout(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession([FakeResponse(200, {"plan_revision_id": "plan-revision-4"})])
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        client.revise_generation_plan_topology_batch(
            "session-1",
            expected_revision_id="plan-revision-3",
            operations=[{"action": "split", "segment_id": "segment-1", "cursor": 7}],
            idempotency_key="topology:batch:1",
        )

        request = session.calls[0]
        self.assertEqual(120.0, request["timeout"])
        self.assertEqual("topology:batch:1", request["headers"]["Idempotency-Key"])

    def test_generation_segment_remove_restore_and_atomic_batch_routes(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession(
            [
                FakeResponse(200, {"id": "segment-1", "revision": 2, "removed": True}),
                FakeResponse(200, {"id": "segment-1", "revision": 3, "removed": False}),
                FakeResponse(200, {"items": [{"id": "segment-1", "revision": 4}]}),
            ]
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        client.update_generation_segments(
            "session-1",
            updates=[{"id": "segment-1", "revision": 1, "changes": {"removed": True}}],
            idempotency_key="segment-remove:1",
        )
        client.update_generation_segments(
            "session-1",
            updates=[{"id": "segment-1", "revision": 2, "changes": {"removed": False}}],
            idempotency_key="segment-restore:1",
        )
        updates = [
            {"id": "segment-1", "revision": 3, "changes": {"text": "Reviewed", "removed": False}}
        ]
        client.update_generation_segments(
            "session-1",
            updates=updates,
            idempotency_key="generation-batch:1",
        )

        remove, restore, batch = session.calls
        self.assertEqual("PATCH", remove["method"])
        self.assertTrue(remove["url"].endswith("/api/v1/sessions/session-1/generation-segments"))
        self.assertEqual(
            {"updates": [{"id": "segment-1", "revision": 1, "changes": {"removed": True}}]},
            json.loads(remove["data"]),
        )
        self.assertEqual("segment-remove:1", remove["headers"]["Idempotency-Key"])
        self.assertEqual("PATCH", restore["method"])
        self.assertEqual(
            {"updates": [{"id": "segment-1", "revision": 2, "changes": {"removed": False}}]},
            json.loads(restore["data"]),
        )
        self.assertEqual("segment-restore:1", restore["headers"]["Idempotency-Key"])
        self.assertEqual("PATCH", batch["method"])
        self.assertTrue(batch["url"].endswith("/api/v1/sessions/session-1/generation-segments"))
        self.assertEqual({"updates": updates}, json.loads(batch["data"]))
        self.assertEqual("generation-batch:1", batch["headers"]["Idempotency-Key"])

    def test_a_busy_database_is_reported_and_retried_only_with_the_same_key(self):
        message = "The database is busy. Check whether your change was saved, then try again."
        busy = {"error": {"code": "database_busy", "message": message}}
        origin = "http://127.0.0.1:8097"
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=FakeSession([FakeResponse(503, busy), FakeResponse(503, busy)]),
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        for key, retryable in (("same-request:1", True), (None, False)):
            with self.subTest(key=key), self.assertRaises(PandratorMcpError) as refused:
                client._request_json("/api/v1/test", method="POST", body={}, idempotency_key=key)
            self.assertEqual("application_unavailable", refused.exception.code)
            self.assertIn("Check whether your change was saved", str(refused.exception))
            self.assertEqual("database_busy", refused.exception.details["reason"])
            self.assertEqual("unknown", refused.exception.details["operation_outcome"])
            self.assertEqual(retryable, refused.exception.retryable)

    def test_request_timeouts_are_distinct_and_never_auto_retried(self):
        origin = "http://127.0.0.1:8097"

        def client_for(error: requests.RequestException):
            session = RaisingSession(error)
            client = ApplicationClient(
                local_registry(origin).bind("local"),
                CredentialResolver(()),
                session=session,
                local_bootstrap=lambda _target, _session: "csrf-value",
            )
            return client, session

        # An application without the lookup route behaves as it always did.
        session = LostAnswerSession(
            requests.exceptions.Timeout("late response"),
            [FakeResponse(404, {})],
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        with self.assertRaises(PandratorMcpError) as timed_out:
            client.update_generation_segments(
                "session-1",
                updates=[{"id": "segment-1", "revision": 1, "changes": {"removed": False}}],
                idempotency_key="generation-batch:timeout:1",
            )
        self.assertEqual("application_response_timeout", timed_out.exception.code)
        self.assertIn("outcome is unknown", str(timed_out.exception))
        self.assertEqual(
            {
                "timeout_seconds": 120.0,
                "operation_outcome": "unknown",
                "retry_policy": "same_request_and_idempotency_key",
            },
            timed_out.exception.details,
        )
        self.assertTrue(timed_out.exception.retryable)
        self.assertEqual((1, 1), (len(session.writes), len(session.reads)))

        client, session = client_for(requests.exceptions.Timeout("slow read"))
        with self.assertRaises(PandratorMcpError) as read_timeout:
            client.list_generation_segments("session-1")
        self.assertEqual("application_response_timeout", read_timeout.exception.code)
        self.assertEqual(15.0, read_timeout.exception.details["timeout_seconds"])
        self.assertEqual("not_applicable", read_timeout.exception.details["operation_outcome"])
        self.assertEqual("safe_to_retry_read", read_timeout.exception.details["retry_policy"])
        self.assertTrue(read_timeout.exception.retryable)
        self.assertEqual(1, len(session.calls))

        client, session = client_for(requests.exceptions.Timeout("unknown write"))
        with self.assertRaises(PandratorMcpError) as non_idempotent_timeout:
            client._request_json("/api/v1/test", method="PATCH", body={})
        self.assertEqual("inspect_state", non_idempotent_timeout.exception.details["retry_policy"])
        # The server answers that its database is busy after 30 s; wait for that.
        self.assertEqual(45.0, non_idempotent_timeout.exception.details["timeout_seconds"])
        self.assertFalse(non_idempotent_timeout.exception.retryable)
        self.assertEqual(1, len(session.calls))

        client, session = client_for(requests.exceptions.ConnectionError("offline"))
        with self.assertRaises(PandratorMcpError) as connection_error:
            client.list_generation_segments("session-1")
        self.assertEqual("application_unavailable", connection_error.exception.code)
        self.assertTrue(connection_error.exception.retryable)
        self.assertEqual(
            {
                "operation_outcome": "not_applicable",
                "retry_policy": "safe_to_retry_read",
            },
            connection_error.exception.details,
        )
        self.assertEqual(1, len(session.calls))

        client, session = client_for(requests.exceptions.Timeout("slow compilation"))
        with self.assertRaises(PandratorMcpError) as preview_timeout:
            client.performance_plan_request(
                "preview",
                {
                    "session_id": "s",
                    "plan_id": "p",
                    "segment_id": "segment",
                },
            )
        self.assertTrue(preview_timeout.exception.retryable)
        self.assertEqual("safe_to_retry_read", preview_timeout.exception.details["retry_policy"])
        self.assertEqual("not_applicable", preview_timeout.exception.details["operation_outcome"])
        self.assertEqual(1, len(session.calls))

        client, session = client_for(requests.exceptions.ConnectionError("unknown write"))
        with self.assertRaises(PandratorMcpError) as uncertain_write:
            client._request_json("/api/v1/test", method="POST", body={})
        self.assertFalse(uncertain_write.exception.retryable)
        self.assertEqual("inspect_state", uncertain_write.exception.details["retry_policy"])
        self.assertEqual(1, len(session.calls))

    def test_a_part_of_a_transcription_upload_may_be_sent_again(self):
        # The server takes the same index and bytes twice without another change.
        for answer in (requests.exceptions.Timeout("slow"), None):
            session = (
                RaisingSession(answer)
                if answer is not None
                else FakeSession([FakeResponse(502, {})])
            )
            client = ApplicationClient(
                local_registry("http://127.0.0.1:8097").bind("local"),
                CredentialResolver(()),
                session=session,
                local_bootstrap=lambda _target, _session: "csrf-value",
            )
            with self.subTest(answer=answer), self.assertRaises(PandratorMcpError) as failed:
                client.upload_transcription_chunk("transcription-1", 0, b"abc")
            self.assertTrue(failed.exception.retryable)
            self.assertEqual("same_request", failed.exception.details["retry_policy"])

    def test_naming_the_takes_asks_for_every_take(self):
        session = FakeSession([FakeResponse(200, {"items": []}) for _ in range(3)])
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        for fields, history in ((None, "selected"), (["text"], "selected"), (["takes"], None)):
            client.list_generation_segments("session-1", view="compact", fields=fields)
            with self.subTest(fields=fields):
                self.assertEqual(history, session.calls[-1]["params"].get("take_history"))

    def _lost_write(self, session: LostAnswerSession, clock: FakeClock, **kwargs: Any):
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        with patch("pandrator_mcp.clients.application.time", clock):
            return client._request_json(
                "/api/v1/test",
                method="POST",
                body={},
                idempotency_key="lost-answer:1",
                **kwargs,
            )

    def test_a_completed_lost_write_is_sent_once_more_with_the_same_key(self):
        stored = {"id": "job-1"}
        for error in (
            requests.exceptions.Timeout("late"),
            requests.exceptions.ConnectionError("dropped"),
        ):
            clock = FakeClock()
            session = LostAnswerSession(
                error,
                [
                    lookup_answer("unknown"),
                    requests.exceptions.ConnectionError("still away"),
                    lookup_answer("running"),
                    lookup_answer("completed"),
                ],
                [FakeResponse(202, stored)],
            )
            with self.subTest(error=type(error).__name__):
                self.assertEqual(stored, self._lost_write(session, clock))
                self.assertEqual(2, len(session.writes))
                first, second = session.writes
                for name in ("method", "url", "data", "params"):
                    self.assertEqual(first[name], second[name])
                self.assertEqual(
                    first["headers"]["Idempotency-Key"], second["headers"]["Idempotency-Key"]
                )
                # The second one asks for the answer only, never for the work.
                self.assertNotIn("Idempotency-Answer-Only", first["headers"])
                self.assertEqual("1", second["headers"]["Idempotency-Answer-Only"])
                # Six seconds of lookups are spent; the replay has the rest.
                self.assertEqual(6.0, clock.slept)
                self.assertEqual(6.0, second["timeout"])
                self.assertTrue(
                    session.reads[0]["url"].endswith("/api/v1/requests/lost-answer%3A1")
                )

    def test_a_refusal_or_conflict_met_by_the_replay_is_raised(self):
        for code, status in (("idempotency_conflict", 409), ("session_busy", 409)):
            session = LostAnswerSession(
                requests.exceptions.Timeout("late"),
                [lookup_answer("completed")],
                [FakeResponse(status, {"error": {"code": code, "message": "Refused."}})],
            )
            with self.subTest(code=code):
                with self.assertRaises(PandratorMcpError) as refused:
                    self._lost_write(session, FakeClock())
                self.assertEqual(code, refused.exception.code)
        session = LostAnswerSession(
            requests.exceptions.Timeout("late"),
            [lookup_answer("completed")],
            [FakeResponse(404, {})],
        )
        with self.assertRaises(PandratorMcpError) as gone:
            self._lost_write(session, FakeClock())
        self.assertEqual("not_found", gone.exception.code)

    def test_a_replay_that_gets_no_answer_stays_an_unknown_outcome(self):
        moved_on = {"error": {"code": "revision_conflict", "message": "It changed."}}
        for failure in (
            requests.exceptions.Timeout("late again"),
            requests.exceptions.ConnectionError("dropped again"),
            FakeResponse(409, moved_on),
            FakeResponse(409, {"error": {"code": "idempotency_in_progress", "message": "None."}}),
            FakeResponse(429, {}),
        ):
            session = LostAnswerSession(
                requests.exceptions.Timeout("late"), [lookup_answer("completed")], [failure]
            )
            with self.subTest(failure=type(failure).__name__):
                with self.assertRaises(PandratorMcpError) as unknown:
                    self._lost_write(session, FakeClock())
                self.assertEqual("application_response_timeout", unknown.exception.code)
                self.assertIn("outcome is unknown", str(unknown.exception))
                self.assertEqual({"state": "completed"}, unknown.exception.details["lookup"])
                # Sent once, and once again: the replay looks nothing up.
                self.assertEqual((2, 1), (len(session.writes), len(session.reads)))

    def test_an_unsettled_lookup_keeps_the_unknown_outcome_and_says_what_it_found(self):
        for timeout_seconds, budget in ((45.0, 12.0), (120.0, 10.0)):
            clock = FakeClock()
            session = LostAnswerSession(
                requests.exceptions.Timeout("late"), [lookup_answer("running")]
            )
            with self.subTest(timeout=timeout_seconds):
                with self.assertRaises(PandratorMcpError) as unknown:
                    self._lost_write(session, clock, request_timeout_seconds=timeout_seconds)
                self.assertEqual("application_response_timeout", unknown.exception.code)
                self.assertEqual({"state": "running"}, unknown.exception.details["lookup"])
                self.assertEqual(1, len(session.writes))
                self.assertLessEqual(clock.slept, budget)
                self.assertGreaterEqual(clock.slept, budget - 2.0)

    def test_waiting_for_a_sign_in_counts_against_the_time_for_the_answer(self):
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=LostAnswerSession(
                requests.exceptions.Timeout("late"), [lookup_answer("completed")]
            ),
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        held, release = threading.Event(), threading.Event()

        def another_sign_in() -> None:
            with client._sign_in_lock:
                held.set()
                release.wait(120)

        worker = threading.Thread(target=another_sign_in, daemon=True)
        worker.start()
        self.assertTrue(held.wait(30))
        try:
            with self.assertRaises(PandratorMcpError) as waited:
                client._request_json("/api/v1/test", _deadline=time.monotonic() + 0.1)
        finally:
            release.set()
            worker.join(30)
        self.assertEqual("application_unavailable", waited.exception.code)
        self.assertEqual([], client.session.reads)

    def test_a_file_saved_during_a_download_is_not_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            partial, destination = Path(directory) / ".a.part", Path(directory) / "a"
            for links in (True, False):
                with self.subTest(links=links):
                    partial.write_bytes(b"download")
                    destination.unlink(missing_ok=True)
                    refusal = None if links else OSError("no hard links here")
                    with patch(
                        "pandrator_mcp.clients.application.os.link",
                        side_effect=refusal,
                        wraps=os.link,
                    ):
                        ApplicationClient._publish_download(partial, destination)
                        self.assertEqual(b"download", destination.read_bytes())
                        self.assertFalse(partial.exists())
                        partial.write_bytes(b"another download")
                        with self.assertRaises(PandratorMcpError) as refused:
                            ApplicationClient._publish_download(partial, destination)
                    self.assertEqual("revision_conflict", refused.exception.code)
                    self.assertEqual(b"download", destination.read_bytes())
                    self.assertEqual(b"another download", partial.read_bytes())

    def test_a_server_that_is_getting_ready_is_reported_as_such(self):
        origin = "http://127.0.0.1:8097"
        starting = {
            "error": {
                "code": "starting",
                "message": "Pandrator is getting ready.",
                "details": None,
                "request_id": "",
            }
        }
        session = FakeSession([FakeResponse(503, starting), FakeResponse(503, {})])
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        with self.assertRaises(PandratorMcpError) as getting_ready:
            client._request_json("/api/v1/test", authenticated=False)
        self.assertEqual("application_unavailable", getting_ready.exception.code)
        self.assertIn("getting ready", str(getting_ready.exception))
        self.assertTrue(getting_ready.exception.retryable)
        # Any other 503 is still the server refusing.
        with self.assertRaises(PandratorMcpError) as refused:
            client._request_json("/api/v1/test", authenticated=False)
        self.assertEqual("downstream_unavailable", refused.exception.code)

    def test_the_local_sign_in_says_when_the_server_is_getting_ready(self):
        from types import SimpleNamespace
        from unittest import mock

        from pandrator_mcp.clients import local_manager

        starting = {"error": {"code": "starting", "message": "Getting ready."}}
        target = SimpleNamespace(
            workspace="/workspace",
            discovered_manager_instance_id=None,
            application=SimpleNamespace(origin="http://127.0.0.1:8097"),
        )
        manager = SimpleNamespace(
            descriptor=SimpleNamespace(instance_id="manager-1"), secret="secret"
        )

        class JsonResponse(FakeResponse):
            def json(self) -> Any:
                return json.loads(self.body)

        class PostSession(FakeSession):
            def post(self, url: str, **kwargs: Any) -> FakeResponse:
                self.calls.append({"url": url, **kwargs})
                return self.responses.pop(0)

        with mock.patch.object(local_manager, "_manager_client", return_value=manager):
            with self.assertRaises(PandratorMcpError) as getting_ready:
                local_manager.bootstrap_local_application(
                    target, PostSession([JsonResponse(503, starting)])
                )
            self.assertEqual("application_unavailable", getting_ready.exception.code)
            self.assertTrue(getting_ready.exception.retryable)
            with self.assertRaises(PandratorMcpError) as refused:
                local_manager.bootstrap_local_application(
                    target, PostSession([JsonResponse(401, {})])
                )
            self.assertEqual("authentication_required", refused.exception.code)

    def test_session_purge_timeouts_reach_transport_with_scoped_ceiling(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession([FakeResponse(200, {}) for _ in range(5)])
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
            timeout_seconds=15.0,
        )

        client.preview_session_deletion("session-1")
        client.delete_session_permanently("session-1", expected_revision=4, impact_token="a" * 64)
        client._request_json(
            "/api/v1/test",
            authenticated=False,
            request_timeout_seconds=999.0,
        )
        client._request_json(
            "/api/v1/test",
            authenticated=False,
            request_timeout_seconds=0.5,
            request_timeout_limit_seconds=10.0,
        )
        client._request_json(
            "/api/v1/test",
            authenticated=False,
            request_timeout_seconds=900.0,
            request_timeout_limit_seconds=300.0,
        )
        self.assertEqual(
            [300.0, 900.0, 120.0, 1.0, 300.0],
            [request["timeout"] for request in session.calls],
        )

        larger_session = FakeSession([FakeResponse(200, {}) for _ in range(4)])
        larger_client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=larger_session,
            local_bootstrap=lambda _target, _session: "csrf-value",
            timeout_seconds=1200.0,
        )
        larger_client.preview_session_deletion("session-1")
        larger_client.delete_session_permanently(
            "session-1", expected_revision=4, impact_token="a" * 64
        )
        larger_client.get_session("session-1")
        larger_client.upload_chunk("upload-1", 0, b"data", sha256="b" * 64)
        self.assertEqual(1200.0, larger_client.timeout_seconds)
        self.assertEqual(
            [1200.0, 1200.0, 120.0, 120.0],
            [request["timeout"] for request in larger_session.calls],
        )

    def test_request_timeout_limit_rejects_invalid_values_before_network(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession([])
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        invalid_limits: list[Any] = [
            0.99,
            1200.01,
            float("nan"),
            float("inf"),
            float("-inf"),
            "not numeric",
        ]

        for limit in invalid_limits:
            with self.subTest(limit=limit):
                with self.assertRaises(ValueError):
                    client._request_json(
                        "/api/v1/test",
                        authenticated=False,
                        request_timeout_limit_seconds=limit,
                    )
        self.assertEqual([], session.calls)

    def test_local_auth_retry_preserves_extended_request_timeout_limit(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession([FakeResponse(401, {"error": "expired"}), FakeResponse(200, {})])
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        client._request_json(
            "/api/v1/test",
            request_timeout_seconds=900.0,
            request_timeout_limit_seconds=1200.0,
        )
        self.assertEqual(2, len(session.calls))
        self.assertEqual([900.0, 900.0], [call["timeout"] for call in session.calls])

    def test_expensive_generation_mutations_use_extended_timeout_and_idempotency(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession([FakeResponse(200, {}) for _ in range(3)])
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        client.revise_generation_plan_topology(
            "session-1",
            expected_revision_id="plan-revision-3",
            action="split",
            segment_id="segment-1",
            cursor=7,
            idempotency_key="topology:single:timeout-1",
        )
        client.update_generation_segments(
            "session-1",
            updates=[{"id": "segment-1", "revision": 4, "changes": {"removed": False}}],
            idempotency_key="segment:batch:timeout-1",
        )
        client.start_generation_run(
            "session-1",
            speech_plan_revision_id="plan-revision-3",
            stale_only=True,
            idempotency_key="generation:run:timeout-1",
            view="compact",
            admission=False,
        )
        self.assertEqual({"view": "compact"}, session.calls[-1]["params"])
        self.assertNotIn("view", json.loads(session.calls[-1]["data"]))

        expected = [
            (
                "POST",
                "/api/v1/sessions/session-1/generation-plan/topology",
                "topology:single:timeout-1",
            ),
            (
                "PATCH",
                "/api/v1/sessions/session-1/generation-segments",
                "segment:batch:timeout-1",
            ),
            (
                "POST",
                "/api/v1/sessions/session-1/generation-runs",
                "generation:run:timeout-1",
            ),
        ]
        self.assertEqual(3, len(session.calls))
        for request, (method, path, idempotency_key) in zip(session.calls, expected, strict=True):
            with self.subTest(path=path):
                self.assertEqual(method, request["method"])
                self.assertTrue(request["url"].endswith(path))
                self.assertEqual(120.0, request["timeout"])
                self.assertEqual(idempotency_key, request["headers"]["Idempotency-Key"])

    def test_generation_admission_uses_normal_timeout_and_replays_same_identity(self):
        origin = "http://127.0.0.1:8097"
        admission = {
            "id": "admission-job-1",
            "job_id": "admission-job-1",
            "session_id": "session-1",
            "status": "queued",
            "stage": "preparing",
            "speech_plan_revision_id": "plan-revision-3",
            "request_id": "request-1",
        }
        session = FakeSession([FakeResponse(202, admission), FakeResponse(202, admission)])
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        first = client.start_generation_run(
            "session-1",
            speech_plan_revision_id="plan-revision-3",
            stale_only=True,
            idempotency_key="generation:admission:retry-1",
            view="full",
            admission=True,
        )
        replay = client.start_generation_run(
            "session-1",
            speech_plan_revision_id="plan-revision-3",
            stale_only=True,
            idempotency_key="generation:admission:retry-1",
            view="full",
            admission=True,
        )

        self.assertEqual("admission-job-1", first["job_id"])
        self.assertEqual(first, replay)
        self.assertEqual(2, len(session.calls))
        for request in session.calls:
            with self.subTest(url=request["url"]):
                self.assertEqual("POST", request["method"])
                self.assertTrue(
                    request["url"].endswith("/api/v1/sessions/session-1/generation-admissions")
                )
                self.assertEqual(
                    {
                        "operation": "generate",
                        "speech_plan_revision_id": "plan-revision-3",
                        "stale_only": True,
                    },
                    json.loads(request["data"]),
                )
                self.assertEqual(
                    "generation:admission:retry-1",
                    request["headers"]["Idempotency-Key"],
                )
                self.assertEqual(45.0, request["timeout"])
                self.assertNotIn("view", request.get("params") or {})

    def test_dispatch_methods_map_exact_routes_bodies_and_queries(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession(
            [
                FakeResponse(201, {"run_id": "run-1", "status": "queued"}),
                FakeResponse(200, {"items": []}),
                FakeResponse(200, {"run_id": "run-1", "status": "completed"}),
                FakeResponse(
                    200,
                    {
                        "run_id": "run-1",
                        "batch_id": "batch-1",
                        "lease_token": "lease-capability",
                        "expiry": "2030-01-01T00:00:00Z",
                        "prompt": "prompt",
                        "task": "task",
                        "source_batch": [{"id": "cue-1", "text": "Hello"}],
                    },
                ),
                FakeResponse(
                    200,
                    {"batch_id": "batch-1", "lease_token": "lease-capability"},
                ),
                FakeResponse(200, {"batch_id": "batch-1", "status": "released"}),
                FakeResponse(
                    200,
                    {"batch_id": "batch-1", "run_id": "run-1", "status": "accepted"},
                ),
            ]
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        client.create_dispatch_run(
            "session-1",
            kind="translation",
            source_artifact_id="artifact-1",
            source_language="en",
            target_language="pl",
            instructions="Preserve cue boundaries.",
            char_limit=6000,
            max_segments_per_batch=40,
            no_remove_subtitles=False,
            correction_style="faithful",
            timing_context_mode="full",
            substantial_gap_ms=2000,
            glossary={"Pandrator": "Pandrator"},
            idempotency_key="dispatch:create:1",
        )
        client.list_dispatch_runs("session-1", limit=20)
        client.get_dispatch_run("run-1")
        client.claim_dispatch_batch(
            "run-1",
            lease_seconds=900,
            idempotency_key="dispatch:claim:1",
        )
        client.renew_dispatch_batch(
            "batch-1",
            lease_token="lease-capability",
            lease_seconds=600,
            idempotency_key="dispatch:renew:1",
        )
        client.release_dispatch_batch(
            "batch-1",
            lease_token="lease-capability",
            idempotency_key="dispatch:release:1",
        )
        client.submit_dispatch_batch(
            "batch-1",
            lease_token="lease-capability",
            result={
                "kind": "translation",
                "translations": [{"cue_id": 1, "text": "Cześć"}],
            },
            idempotency_key="dispatch:submit:1",
        )

        create, listed, fetched, claim, renew, release, submit = session.calls
        self.assertEqual(
            {
                "kind": "translation",
                "source_artifact_id": "artifact-1",
                "source_language": "en",
                "target_language": "pl",
                "instructions": "Preserve cue boundaries.",
                "char_limit": 6000,
                "max_segments_per_batch": 40,
                "no_remove_subtitles": False,
                "correction_style": "faithful",
                "context_before": 8,
                "context_after": 2,
                "timing_context_mode": "full",
                "substantial_gap_ms": 2000,
                "glossary": {"Pandrator": "Pandrator"},
                "execution_mode": "serial",
                "max_parallel_batches": 1,
                "context_capsule": {},
            },
            json.loads(create["data"]),
        )
        self.assertEqual("dispatch:create:1", create["headers"]["Idempotency-Key"])
        self.assertEqual("GET", listed.get("method", "GET"))
        self.assertTrue(listed["url"].endswith("/api/v1/sessions/session-1/dispatch-runs"))
        self.assertEqual({"limit": 20}, listed["params"])
        self.assertTrue(fetched["url"].endswith("/api/v1/dispatch-runs/run-1"))
        self.assertEqual("POST", claim["method"])
        self.assertTrue(claim["url"].endswith("/api/v1/dispatch-runs/run-1/claim"))
        self.assertEqual({"lease_seconds": 900}, json.loads(claim["data"]))
        self.assertEqual("dispatch:claim:1", claim["headers"]["Idempotency-Key"])
        self.assertTrue(renew["url"].endswith("/api/v1/dispatch-batches/batch-1/renew"))
        self.assertEqual(
            {"lease_token": "lease-capability", "lease_seconds": 600},
            json.loads(renew["data"]),
        )
        self.assertTrue(release["url"].endswith("/api/v1/dispatch-batches/batch-1/release"))
        self.assertEqual({"lease_token": "lease-capability"}, json.loads(release["data"]))
        self.assertTrue(submit["url"].endswith("/api/v1/dispatch-batches/batch-1/submit"))
        self.assertEqual(
            {
                "lease_token": "lease-capability",
                "result": {
                    "kind": "translation",
                    "translations": [{"cue_id": 1, "text": "Cześć"}],
                },
                "context_delta": {},
            },
            json.loads(submit["data"]),
        )
        self.assertEqual("dispatch:renew:1", renew["headers"]["Idempotency-Key"])
        self.assertEqual("dispatch:release:1", release["headers"]["Idempotency-Key"])
        self.assertEqual("dispatch:submit:1", submit["headers"]["Idempotency-Key"])

    def test_speech_optimization_dispatch_maps_exact_routes_and_bodies(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession(
            [
                FakeResponse(201, {"id": "run-1", "status": "ready"}),
                FakeResponse(200, {"items": []}),
                FakeResponse(200, {"id": "run-1", "status": "ready"}),
                FakeResponse(200, {"batch_id": "batch-1"}),
                FakeResponse(200, {"batch_id": "batch-1"}),
                FakeResponse(200, {"batch_id": "batch-1"}),
                FakeResponse(200, {"batch_id": "batch-1", "accepted": True}),
            ]
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        client.create_speech_optimization_dispatch_run(
            "session-1",
            source_artifact_id=None,
            language="en",
            voice_language="en-US",
            tts_service="xtts",
            instructions="Natural delivery.",
            char_limit=50_000,
            max_units_per_batch=200,
            context_before=5,
            context_after=3,
            include_timing=True,
            idempotency_key="speech:create:1",
        )
        client.list_speech_optimization_dispatch_runs("session-1", limit=30)
        client.get_speech_optimization_dispatch_run("run-1")
        client.claim_speech_optimization_dispatch_batch(
            "run-1",
            lease_seconds=900,
            idempotency_key="speech:claim:1",
        )
        client.renew_speech_optimization_dispatch_batch(
            "batch-1",
            lease_token="lease-capability",
            lease_seconds=600,
            idempotency_key="speech:renew:1",
        )
        client.release_speech_optimization_dispatch_batch(
            "batch-1",
            lease_token="lease-capability",
            idempotency_key="speech:release:1",
        )
        client.submit_speech_optimization_dispatch_batch(
            "batch-1",
            lease_token="lease-capability",
            result={
                "kind": "speech_optimization",
                "items": [{"unit_id": 1, "text": "Doctor Jones"}],
            },
            idempotency_key="speech:submit:1",
        )

        create, listed, fetched, claim, renew, release, submit = session.calls
        self.assertEqual(
            {
                "instructions": "Natural delivery.",
                "char_limit": 50_000,
                "max_units_per_batch": 200,
                "context_before": 5,
                "context_after": 3,
                "include_timing": True,
                "language": "en",
                "voice_language": "en-US",
                "tts_service": "xtts",
                "execution_mode": "serial",
                "max_parallel_batches": 1,
                "context_capsule": {},
            },
            json.loads(create["data"]),
        )
        self.assertTrue(
            create["url"].endswith("/api/v1/sessions/session-1/speech-optimization-dispatch-runs")
        )
        self.assertEqual({"limit": 30}, listed["params"])
        self.assertTrue(fetched["url"].endswith("/api/v1/speech-optimization-dispatch-runs/run-1"))
        self.assertEqual({"lease_seconds": 900}, json.loads(claim["data"]))
        self.assertEqual(
            {"lease_token": "lease-capability", "lease_seconds": 600},
            json.loads(renew["data"]),
        )
        self.assertEqual({"lease_token": "lease-capability"}, json.loads(release["data"]))
        self.assertEqual(
            {
                "lease_token": "lease-capability",
                "result": {
                    "kind": "speech_optimization",
                    "items": [{"unit_id": 1, "text": "Doctor Jones"}],
                },
                "context_delta": {},
            },
            json.loads(submit["data"]),
        )

    def test_dispatch_error_codes_preserve_backend_message_and_details(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession(
            [
                FakeResponse(
                    409,
                    {
                        "error": {
                            "code": "lease_expired",
                            "message": "Lease expired before submission.",
                            "details": {"batch_id": "batch-1", "retryable": True},
                        }
                    },
                )
            ]
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        with self.assertRaises(PandratorMcpError) as caught:
            client.submit_dispatch_batch(
                "batch-1",
                lease_token="lease-capability",
                response_text="{}",
                idempotency_key="dispatch:submit:2",
            )
        self.assertEqual("lease_expired", caught.exception.code)
        self.assertEqual("Lease expired before submission.", str(caught.exception))
        self.assertEqual("batch-1", caught.exception.details["batch_id"])
        self.assertTrue(caught.exception.retryable)

    def test_revision_conflict_preserves_bounded_downstream_error(self):
        origin = "http://127.0.0.1:8097"
        downstream_details = {
            "expected_revision": 4,
            "current_revision": 5,
            **{f"detail_{index}": index for index in range(25)},
        }
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=FakeSession(
                [
                    FakeResponse(
                        409,
                        {
                            "error": {
                                "code": "revision_conflict",
                                "message": "The voice catalog changed; inspect it again.",
                                "details": downstream_details,
                            }
                        },
                    )
                ]
            ),
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        with self.assertRaises(PandratorMcpError) as caught:
            client._request_json("/api/v1/voices/design/google", method="POST", body={})

        self.assertEqual("revision_conflict", caught.exception.code)
        self.assertEqual("The voice catalog changed; inspect it again.", str(caught.exception))
        self.assertEqual(4, caught.exception.details["expected_revision"])
        self.assertEqual(5, caught.exception.details["current_revision"])
        self.assertEqual(409, caught.exception.details["status"])
        self.assertEqual(21, len(caught.exception.details))
        self.assertNotIn("detail_18", caught.exception.details)

    def test_workflow_conflict_preserves_backend_error_without_retrying(self):
        server_message = "workflow_conflict message sentinel"
        server_details = {"workflow_id": "workflow-1", "active_run_id": "run-1"}
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=FakeSession(
                [
                    FakeResponse(
                        409,
                        {
                            "error": {
                                "code": "workflow_conflict",
                                "message": server_message,
                                "details": server_details,
                            }
                        },
                    )
                ]
            ),
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        with self.assertRaises(PandratorMcpError) as caught:
            client._request_json("/api/v1/sessions/session-1/media-edit")

        self.assertEqual("workflow_conflict", caught.exception.code)
        self.assertEqual(server_message, str(caught.exception))
        self.assertEqual(
            {**server_details, "status": 409},
            caught.exception.details,
        )
        self.assertFalse(caught.exception.retryable)

    def test_incomplete_media_word_timing_preserves_backend_details_without_retrying(self):
        server_message = (
            "A retained-range boundary cuts inside a cue without complete word "
            "timing. Keep or remove the whole cue."
        )
        server_details = {
            "partial": 1,
            "unavailable": 0,
            "complete": 0,
            "issues_total": 1,
            "truncated": False,
            "issues": [
                {
                    "cue_id": "cue-17",
                    "status": "partial",
                    "missing_text": "leading text",
                    "missing_text_truncated": False,
                }
            ],
        }
        session = FakeSession(
            [
                FakeResponse(
                    422,
                    {
                        "error": {
                            "code": "media_edit_word_timing_incomplete",
                            "message": server_message,
                            "details": server_details,
                        }
                    },
                )
            ]
        )
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        with self.assertRaises(PandratorMcpError) as caught:
            client._request_json(
                "/api/v1/sessions/session-1/media-edit/render",
                method="POST",
                body={"revision": 1, "subtitles_only": True},
            )
        self.assertEqual("media_edit_word_timing_incomplete", caught.exception.code)
        self.assertEqual(server_message, str(caught.exception))
        self.assertEqual({**server_details, "status": 422}, caught.exception.details)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(1, len(session.calls))

    def test_evidence_project_scope_revision_and_conflict_survive_transport(self):
        session = FakeSession(
            [
                FakeResponse(200, {"routes": [], "audio_models": [{"id": "team-model"}]}),
                FakeResponse(
                    409,
                    {
                        "error": {
                            "code": "evidence_revision_conflict",
                            "message": "This evidence decision changed. Refresh it before saving.",
                        }
                    },
                ),
            ]
        )
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        choices = client.get_subtitle_evidence_routes(session_id="team-source", language="de")
        self.assertEqual("team-model", choices["audio_models"][0]["id"])
        self.assertEqual("team-source", session.calls[0]["params"]["session_id"])
        with self.assertRaises(PandratorMcpError) as caught:
            client.resolve_subtitle_evidence(
                "team-source",
                "evidence-1",
                action="dismissed",
                candidate_id=None,
                text=None,
                note="Keep the original.",
                expected_revision="a" * 64,
                idempotency_key="evidence:transport-conflict",
            )
        self.assertEqual("evidence_revision_conflict", caught.exception.code)
        self.assertEqual(409, caught.exception.details["status"])
        self.assertFalse(caught.exception.retryable)
        body = json.loads(session.calls[1]["data"])
        self.assertEqual("a" * 64, body["expected_revision"])
        self.assertEqual(2, len(session.calls))

    def test_unmodelled_conflict_keeps_the_application_reason(self):
        reason = "Timing repair requires a completed voiceover on its active speech plan."
        host_path = "/home/operator/Pandrator/sessions/a/output.wav"
        session = FakeSession(
            [
                FakeResponse(409, {"error": {"code": "invalid_state", "message": reason}}),
                FakeResponse(409, {}),
                FakeResponse(
                    409,
                    {
                        "error": {
                            "code": "artifact_delete_failed",
                            "message": f"The output file could not be removed: {host_path}",
                        }
                    },
                ),
                FakeResponse(
                    409, {"error": {"code": "new_code", "message": "The run has been replaced."}}
                ),
            ]
        )
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        with self.assertRaises(PandratorMcpError) as caught:
            client.repair_generation_timing("run-1", preview=True)
        # Not a revision race: re-reading would not help, the reason does.
        self.assertEqual("state_conflict", caught.exception.code)
        self.assertEqual(reason, str(caught.exception))
        self.assertEqual(
            {"status": 409, "downstream_code": "invalid_state"},
            caught.exception.details,
        )
        with self.assertRaises(PandratorMcpError) as bare:
            client.repair_generation_timing("run-1", preview=True)
        self.assertEqual("state_conflict", bare.exception.code)
        # A known code whose text can carry host paths keeps only its code.
        with self.assertRaises(PandratorMcpError) as opaque:
            client.repair_generation_timing("run-1", preview=True)
        self.assertEqual("state_conflict", opaque.exception.code)
        self.assertNotIn(host_path, str(opaque.exception))
        self.assertEqual(
            {"status": 409, "downstream_code": "artifact_delete_failed"},
            opaque.exception.details,
        )
        # A code this client has never heard of keeps its reason.
        with self.assertRaises(PandratorMcpError) as unknown:
            client.repair_generation_timing("run-1", preview=True)
        self.assertEqual("state_conflict", unknown.exception.code)
        self.assertEqual("The run has been replaced.", str(unknown.exception))
        self.assertEqual({"status": 409, "downstream_code": "new_code"}, unknown.exception.details)

    def test_workflow_plan_preflight_conflict_keeps_the_application_reason(self):
        reason = (
            "This workflow needs a prepared speech plan before it can run. "
            "Prepare the speech plan and plan the workflow again."
        )
        session = FakeSession(
            [
                FakeResponse(
                    409,
                    {
                        "error": {
                            "code": "generation_preflight_required",
                            "message": reason,
                        }
                    },
                ),
                FakeResponse(
                    409,
                    {
                        "error": {
                            "code": "generation_preflight_required",
                            "message": reason,
                        }
                    },
                ),
            ]
        )
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )
        with self.assertRaises(PandratorMcpError) as caught:
            client.create_workflow_plan(
                "session-1",
                target_stage="export",
                overrides={},
                expires_in_minutes=15,
            )
        # Not a revision race: re-reading does not help, preparing the speech
        # plan does, so the reason must reach agent context.
        self.assertEqual("state_conflict", caught.exception.code)
        self.assertEqual(reason, str(caught.exception))
        self.assertEqual(
            {"status": 409, "downstream_code": "generation_preflight_required"},
            caught.exception.details,
        )
        with self.assertRaises(PandratorMcpError) as executing:
            client.execute_workflow_plan(
                "plan-1",
                plan_digest="a" * 64,
                accepted_confirmations=(),
                idempotency_key="workflow-plan:execute-1",
            )
        self.assertEqual("state_conflict", executing.exception.code)
        self.assertEqual(reason, str(executing.exception))
        self.assertEqual(
            {"status": 409, "downstream_code": "generation_preflight_required"},
            executing.exception.details,
        )

    def test_bounded_post_uses_csrf_idempotency_and_typed_errors(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    {
                        "schema_version": "1",
                        "type": "job",
                        "id": "job-1",
                        "state": "cancelled",
                    },
                ),
                FakeResponse(
                    409,
                    {
                        "error": {
                            "code": "plan_stale",
                            "message": "Relevant workflow state changed.",
                            "details": {"retryable": False},
                        }
                    },
                ),
            ]
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: "csrf-value",
        )

        cancelled = client.cancel_work(
            "job-1",
            idempotency_key="cancel:job-1",
        )
        self.assertEqual("cancelled", cancelled["state"])
        call = session.calls[0]
        self.assertEqual("POST", call["method"])
        self.assertEqual(b"{}", call["data"])
        self.assertEqual(
            "cancel:job-1",
            call["headers"]["Idempotency-Key"],
        )
        self.assertEqual(
            "csrf-value",
            call["headers"]["X-CSRF-Token"],
        )
        self.assertFalse(call["allow_redirects"])

        with self.assertRaises(PandratorMcpError) as caught:
            client.execute_workflow_plan(
                "plan-1",
                plan_digest="a" * 64,
                accepted_confirmations=(),
                idempotency_key="workflow-plan:plan-1",
            )
        self.assertEqual("plan_stale", caught.exception.code)
        self.assertEqual(409, caught.exception.details["status"])

    def test_local_authentication_bootstraps_and_retries_only_once(self):
        origin = "http://127.0.0.1:8097"
        identity = {
            "schema_version": "1",
            "service": "pandrator",
            "instance_id": "application-id",
            "application_version": "0.6.0",
            "api_version": "v1",
            "protocol_version": "v1",
            "canonical_origin": origin,
            "managed": True,
            "manager_instance_id": "manager-id",
        }
        session = FakeSession(
            [
                FakeResponse(401, {"error": "expired"}),
                FakeResponse(200, identity),
            ]
        )
        bootstraps: list[str] = []
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda target, _session: bootstraps.append(target.application.origin),
        )

        self.assertEqual(identity, client.identity())
        self.assertEqual([origin, origin], bootstraps)
        self.assertEqual(2, len(session.calls))
        for call in session.calls:
            self.assertFalse(call["allow_redirects"])
            self.assertEqual({}, call["proxies"])
            self.assertIn("X-Request-ID", call["headers"])
            self.assertRegex(
                call["headers"]["traceparent"],
                re.compile(r"^00-[a-f0-9]{32}-[a-f0-9]{16}-01$"),
            )

    def test_redirects_size_limits_and_scope_errors_are_typed(self):
        origin = "http://127.0.0.1:8097"
        cases = [
            (
                FakeResponse(302, {}),
                "network_policy_denied",
            ),
            (
                FakeResponse(403, {}),
                "scope_denied",
            ),
            (
                FakeResponse(200, body=b"x" * (64 * 1024 + 1)),
                "response_too_large",
            ),
        ]
        for response, code in cases:
            with self.subTest(code=code):
                client = ApplicationClient(
                    local_registry(origin).bind("local"),
                    CredentialResolver(()),
                    session=FakeSession([response]),
                    local_bootstrap=lambda _target, _session: None,
                    maximum_response_bytes=64 * 1024,
                )
                method = client.health if code != "scope_denied" else client.capabilities
                with self.assertRaises(PandratorMcpError) as caught:
                    method()
                self.assertEqual(code, caught.exception.code)

    def test_reference_import_retains_actionable_artifact_errors(self):
        for status, code in (
            (422, "invalid_reference_artifact"),
            (422, "unsafe_reference_artifact"),
            (409, "reference_artifact_changed"),
        ):
            with self.subTest(code=code):
                response = FakeResponse(
                    status,
                    {"error": {"code": code, "message": "Reference cannot be imported."}},
                )
                client = ApplicationClient(
                    local_registry("http://127.0.0.1:8097").bind("local"),
                    CredentialResolver(()),
                    session=FakeSession([response]),
                    local_bootstrap=lambda _target, _session: None,
                )
                with self.assertRaises(PandratorMcpError) as caught:
                    client.import_voice_reference(
                        "voice-1",
                        artifact_id="artifact-1",
                        transcript=None,
                        language="en",
                        transcript_reviewed=False,
                        expected_voice_revision=1,
                        idempotency_key="reference-import-1",
                    )
                self.assertEqual(code, caught.exception.code)
                self.assertEqual(status, caught.exception.details["status"])
                self.assertEqual("Reference cannot be imported.", str(caught.exception))
                self.assertTrue(response.closed)

    def test_identity_canonical_origin_must_equal_configured_origin(self):
        origin = "https://application.example"
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    {
                        "schema_version": "1",
                        "service": "pandrator",
                        "instance_id": "application-id",
                        "application_version": "0.6.0",
                        "api_version": "v1",
                        "protocol_version": "v1",
                        "canonical_origin": "https://other.example",
                    },
                )
            ]
        )
        profile = TargetProfile(
            name="external",
            mode=TargetMode.EXTERNAL_HTTPS,
            application_origin=origin,
            application_credential=CredentialReference(
                backend="keyring",
                reference="token",
                audience="application",
            ),
        )
        registry = TargetRegistry(
            [profile],
            network_policy=NetworkPolicy(lambda _host, _port: ("8.8.8.8",)),
        )
        client = ApplicationClient(
            registry.bind("external"),
            CredentialResolver((MemoryCredentialBackend({"token": "secret"}),)),
            session=session,
        )
        with self.assertRaises(PandratorMcpError) as caught:
            client.identity()
        self.assertEqual("target_identity_mismatch", caught.exception.code)

    def test_identity_local_managed_allows_different_canonical_origin(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession(
            [
                FakeResponse(
                    200,
                    {
                        "schema_version": "1",
                        "service": "pandrator",
                        "instance_id": "application-id",
                        "application_version": "0.6.0",
                        "api_version": "v1",
                        "protocol_version": "v1",
                        "canonical_origin": "http://192.168.1.164:8097",
                        "managed": True,
                        "manager_instance_id": "manager-id",
                    },
                )
            ]
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: None,
        )
        payload = client.identity()
        self.assertEqual("http://192.168.1.164:8097", payload["canonical_origin"])

    def test_save_subtitle_review(self):
        origin = "http://127.0.0.1:8097"
        session = FakeSession(
            [
                FakeResponse(
                    201,
                    {
                        "artifact_id": "art-1",
                        "document_id": "doc-1",
                        "revision_id": "rev-2",
                        "revision": 2,
                    },
                ),
            ]
        )
        client = ApplicationClient(
            local_registry(origin).bind("local"),
            CredentialResolver(()),
            session=session,
            local_bootstrap=lambda _target, _session: None,
        )
        saved = client.save_subtitle_review(
            "session-1",
            "transcribe",
            expected_revision=1,
            segments=[{"start_ms": 0, "end_ms": 2500, "text": "Hello world", "speaker": "A"}],
            idempotency_key="sub-key-1",
        )
        self.assertEqual(2, saved["revision"])
        self.assertEqual("art-1", saved["artifact_id"])
        self.assertEqual(
            "http://127.0.0.1:8097/api/v1/sessions/session-1/subtitles/transcribe/review",
            session.calls[0]["url"],
        )
        self.assertEqual("sub-key-1", session.calls[0]["headers"]["Idempotency-Key"])

    def test_real_http_connection_keeps_host_header_while_using_pinned_ip(self):
        captured: dict[str, str] = {}

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                captured["host"] = str(self.headers.get("Host") or "")
                body = json.dumps({"status": "ok", "service": "pandrator"}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: Any) -> None:
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = int(server.server_address[1])
            origin = f"http://localhost:{port}"
            client = ApplicationClient(
                local_registry(origin).bind("local"),
                CredentialResolver(()),
            )
            self.assertEqual("ok", client.health()["status"])
            self.assertEqual(f"localhost:{port}", captured["host"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=30)

    def test_private_https_uses_explicit_ephemeral_ca_and_hostname(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ca_path, certificate_path, key_path = create_test_ca(root)

            class Handler(BaseHTTPRequestHandler):
                def do_GET(self):
                    body = json.dumps({"status": "ok", "service": "pandrator"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, _format: str, *_args: Any) -> None:
                    return

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certificate_path, key_path)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                port = int(server.server_address[1])
                origin = f"https://localhost:{port}"
                client = ApplicationClient(
                    private_registry(origin, str(ca_path)).bind("private"),
                    CredentialResolver(()),
                )
                self.assertEqual("ok", client.health()["status"])
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=30)


class RecoveryManagerGatewayTests(unittest.TestCase):
    @staticmethod
    def binding(*, with_credential: bool = True):
        reference = (
            CredentialReference(
                backend="keyring",
                reference="manager/recovery",
                audience="manager_recovery",
            )
            if with_credential
            else None
        )
        profile = TargetProfile(
            name="private",
            mode=TargetMode.PRIVATE_NETWORK,
            application_origin="https://application.home",
            manager_recovery_origin="https://manager.home",
            allowed_private_cidrs=("127.0.0.0/8",),
            manager_recovery_credential=reference,
            expected_identity={
                "manager_instance_id": "manager-id",
            },
        )
        registry = TargetRegistry(
            [profile],
            network_policy=NetworkPolicy(lambda _host, _port: ("127.0.0.1",)),
        )
        return registry.bind("private")

    def test_direct_recovery_uses_distinct_credential_and_pins_identity(self):
        identity = {
            "schema_version": "1",
            "service": "pandrator-manager",
            "manager_instance_id": "manager-id",
            "canonical_recovery_origin": "https://manager.home",
            "automation_enabled": True,
        }
        session = FakeSession(
            [
                FakeResponse(200, identity),
                FakeResponse(
                    200,
                    {"status": "ready"},
                    headers={"X-Pandrator-Manager-Instance": "manager-id"},
                ),
            ]
        )
        gateway = RecoveryManagerGateway(
            self.binding(),
            CredentialResolver((MemoryCredentialBackend({"manager/recovery": "recovery-secret"}),)),
            session=session,
        )

        result = gateway.status()

        self.assertEqual("direct_recovery", result["gateway"])
        self.assertNotIn("Authorization", session.calls[0]["headers"])
        self.assertEqual(
            "Bearer recovery-secret",
            session.calls[1]["headers"]["Authorization"],
        )
        self.assertEqual({}, session.calls[1]["proxies"])
        self.assertFalse(session.calls[1]["allow_redirects"])

    def test_recovery_redirect_identity_change_and_missing_enrollment_fail_closed(
        self,
    ):
        resolver = CredentialResolver(
            (MemoryCredentialBackend({"manager/recovery": "recovery-secret"}),)
        )
        redirect = RecoveryManagerGateway(
            self.binding(),
            resolver,
            session=FakeSession([FakeResponse(302, {})]),
        )
        with self.assertRaises(PandratorMcpError) as caught:
            redirect.identity()
        self.assertEqual("network_policy_denied", caught.exception.code)

        changed = RecoveryManagerGateway(
            self.binding(),
            resolver,
            session=FakeSession(
                [
                    FakeResponse(
                        200,
                        {
                            "schema_version": "1",
                            "service": "pandrator-manager",
                            "manager_instance_id": "other-manager",
                            "canonical_recovery_origin": ("https://manager.home"),
                            "automation_enabled": True,
                        },
                    )
                ]
            ),
        )
        with self.assertRaises(PandratorMcpError) as caught:
            changed.identity()
        self.assertEqual(
            "target_identity_mismatch",
            caught.exception.code,
        )

        missing = RecoveryManagerGateway(
            self.binding(with_credential=False),
            resolver,
            session=FakeSession([]),
        )
        with self.assertRaises(PandratorMcpError) as caught:
            missing.components()
        self.assertEqual(
            "recovery_enrollment_required",
            caught.exception.code,
        )

    def test_recovery_preserves_manager_plan_validation_error(self):
        session = FakeSession(
            [
                FakeResponse(
                    400,
                    {
                        "error": {
                            "code": "validation_error",
                            "message": "Unknown audio.cpp model package ID.",
                            "details": {
                                "field": "desired.audio_cpp.options.models",
                                "authorization": "Bearer private-value",
                            },
                        }
                    },
                )
            ]
        )
        gateway = RecoveryManagerGateway(
            self.binding(),
            CredentialResolver((MemoryCredentialBackend({"manager/recovery": "recovery-secret"}),)),
            session=session,
        )

        with self.assertRaises(PandratorMcpError) as caught:
            gateway.create_plan(
                kind="install",
                desired={"audio_cpp": {"options": {"models": ["unknown"]}}},
                expected_revision=0,
                idempotency_key="model-validation-400",
            )

        self.assertEqual("validation_error", caught.exception.code)
        self.assertEqual(
            "Unknown audio.cpp model package ID.",
            str(caught.exception),
        )
        self.assertEqual(
            "desired.audio_cpp.options.models",
            caught.exception.details["field"],
        )
        self.assertEqual(400, caught.exception.details["status"])
        self.assertNotIn("authorization", caught.exception.details)
        self.assertEqual(1, len(session.calls))

    def test_fallback_never_turns_authorization_failure_into_recovery(self):
        class Gateway:
            def __init__(self, outcome):
                self.outcome = outcome
                self.calls = 0

            def status(self):
                self.calls += 1
                if isinstance(self.outcome, Exception):
                    raise self.outcome
                return self.outcome

        primary = Gateway(
            PandratorMcpError(
                "scope_denied",
                "Primary authorization failed.",
            )
        )
        recovery = Gateway({"available": True})
        gateway = FallbackManagerGateway(primary, recovery)
        with self.assertRaises(PandratorMcpError) as caught:
            gateway.status()
        self.assertEqual("scope_denied", caught.exception.code)
        self.assertEqual(0, recovery.calls)

        primary.outcome = PandratorMcpError(
            "application_unavailable",
            "Application is down.",
        )
        self.assertEqual({"available": True}, gateway.status())
        self.assertEqual(1, recovery.calls)

        primary.outcome = PandratorMcpError(
            "validation_error",
            "The selected model IDs are invalid.",
        )
        recovery_calls = recovery.calls
        with self.assertRaises(PandratorMcpError) as caught:
            gateway.status()
        self.assertEqual("validation_error", caught.exception.code)
        self.assertEqual(recovery_calls, recovery.calls)

        # A refusal without a code of its own is an answer too; a broken server is not.
        for status, tried in ((400, 0), (500, 1), (200, 1)):
            with self.subTest(status=status):
                primary.outcome = PandratorMcpError(
                    "downstream_unavailable", "Refused.", details={"status": status}
                )
                recovery_calls = recovery.calls
                if tried:
                    self.assertEqual({"available": True}, gateway.status())
                else:
                    with self.assertRaises(PandratorMcpError):
                        gateway.status()
                self.assertEqual(tried, recovery.calls - recovery_calls)

    def test_a_request_an_older_application_does_not_know_is_named_as_that(self):
        origin = "http://127.0.0.1:8097"
        for status, error in (
            (404, {"code": "route_not_found", "message": "API route not found."}),
            (404, {"code": "not_found", "message": "API route not found."}),
            (405, {}),
        ):
            with self.subTest(status=status, **error):
                session = FakeSession([FakeResponse(status, {"error": error})])
                client = ApplicationClient(
                    local_registry(origin).bind("local"),
                    CredentialResolver(()),
                    session=session,
                    local_bootstrap=lambda _target, _session: "csrf-value",
                )
                with self.assertRaises(PandratorMcpError) as caught:
                    client.get_session("session-1")
                self.assertEqual("incompatible_downstream", caught.exception.code)
                self.assertIn("Update Pandrator", str(caught.exception))


def test_rejected_credential_message_names_expiry_and_login():
    from types import SimpleNamespace

    from pandrator_mcp.clients.application import _credential_rejection_message

    expired = SimpleNamespace(
        profile_name="team",
        mode=TargetMode.EXTERNAL_HTTPS,
        credential_expires_at="2026-12-01T00:00:00+00:00",
    )
    message = _credential_rejection_message(expired)
    assert "expired at 2026-12-01T00:00:00+00:00" in message
    assert "pandrator-mcp target login team" in message

    current = SimpleNamespace(
        profile_name="team",
        mode=TargetMode.EXTERNAL_HTTPS,
        credential_expires_at="2030-01-01T00:00:00+00:00",
    )
    message = _credential_rejection_message(current)
    assert "expires at 2030-01-01T00:00:00+00:00" in message
    assert "pandrator-mcp target login team" in message

    local = SimpleNamespace(profile_name="local", mode=TargetMode.LOCAL_MANAGED)
    message = _credential_rejection_message(local)
    assert "Manager" in message and "target login" not in message


def test_a_whole_film_of_captions_can_be_read_back():
    body = json.dumps({"stages": {}, "padding": "x" * (70 * 1024)}).encode()
    for method, arguments, readable in (
        ("get_subtitles", ("session-1",), True),
        ("get_session", ("session-1",), False),
    ):
        client = ApplicationClient(
            local_registry("http://127.0.0.1:8097").bind("local"),
            CredentialResolver(()),
            session=FakeSession([FakeResponse(200, body=body)]),
            local_bootstrap=lambda _target, _session: None,
            maximum_response_bytes=64 * 1024,
        )
        if readable:
            assert getattr(client, method)(*arguments)["stages"] == {}
        else:
            with pytest.raises(PandratorMcpError) as caught:
                getattr(client, method)(*arguments)
            assert caught.value.code == "response_too_large"


if __name__ == "__main__":
    unittest.main()
