import base64
import contextlib
import ctypes
import errno
import hashlib
import json
import logging
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import closing
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psutil
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

import pandrator_manager.client as client_module
import pandrator_manager.control_files as control_files_module
import pandrator_manager.daemon as daemon
import pandrator_manager.releases.handoff as handoff_module
import pandrator_manager.releases.slots as slots_module
import pandrator_manager.releases.trust as trust_module
from pandrator_manager.api import create_api
from pandrator_manager.application import create_application
from pandrator_manager.auth import ensure_client_secret
from pandrator_manager.client import ManagerClient
from pandrator_manager.desktop import HOST_TEMP_MARKER
from pandrator_manager.environments.temporary import platform_temp_variables
from pandrator_manager.errors import ConflictError, ManagerError
from pandrator_manager.launcher_runtime import install_stable_launcher
from pandrator_manager.models import (
    ComponentState,
    ComputeVariant,
    ConnectionDescriptor,
    OperationState,
    TaskState,
)
from pandrator_manager.operations import OperationEngine
from pandrator_manager.releases import (
    ReleaseTrustNotProvisioned,
    TrustStore,
    canonical_json,
    release_cache_path,
)
from pandrator_manager.releases.handoff import (
    pending_handoffs,
    read_handoff,
)
from pandrator_manager.state import ManagerStore


def _public(private: Ed25519PrivateKey) -> str:
    return base64.b64encode(
        private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    ).decode()


def _signed(
    private: Ed25519PrivateKey,
    *,
    key_id: str = "test",
    version: str = "1.0.0",
    sequence: int = 1,
    product: str = "pandrator",
    rotation: dict | None = None,
    artifact: dict | None = None,
) -> dict:
    payload = {
        "schema_version": 1,
        "product": product,
        "channel": "stable",
        "version": version,
        "sequence": sequence,
        "published_at": datetime.now(UTC).isoformat(),
        "minimum_manager_version": "0.1",
        "artifacts": [
            artifact
            or {
                "filename": "pandrator.whl",
                "url": "https://releases.example.invalid/pandrator.whl",
                "sha256": "a" * 64,
                "size_bytes": 123,
                "kind": "wheel",
                "systems": ["Windows"],
                "architectures": ["AMD64"],
                "python_tags": ["cp312"],
            }
        ],
        "key_rotation": rotation,
    }
    signature = private.sign(canonical_json(payload))
    return {
        "signed": payload,
        "signatures": [
            {
                "key_id": key_id,
                "signature": base64.b64encode(signature).decode(),
            }
        ],
    }


def _release_bundle(
    path: Path,
    *,
    version: str = "1.0.0",
    product: str = "pandrator",
    application_root: str = "app",
) -> tuple[str, int]:
    python_name = "runtime/python.exe" if os.name == "nt" else "runtime/bin/python"
    executable = zipfile.ZipInfo(python_name)
    executable.external_attr = 0o100755 << 16
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "pandrator-release.json",
            json.dumps(
                {
                    "schema_version": 1,
                    "product": product,
                    "version": version,
                    "application_root": application_root,
                    "python": python_name,
                }
            ),
        )
        prefix = "" if application_root == "." else f"{application_root}/"
        archive.writestr(f"{prefix}pandrator/__init__.py", "")
        archive.writestr(f"{prefix}pyproject.toml", "")
        archive.writestr(f"{prefix}pandrator/web/cli.py", "# --public-url\n")
        archive.writestr(executable, b"private runtime")
    payload = path.read_bytes()
    return hashlib.sha256(payload).hexdigest(), len(payload)


class _FakeLaunchedProcess:
    def __init__(self):
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = 0

    def kill(self):
        self.terminated = True
        self.returncode = -9

    def wait(self, timeout=None):
        del timeout
        return self.returncode


class ReleaseTrustTests(unittest.TestCase):
    def setUp(self):
        self.private = Ed25519PrivateKey.generate()
        self.trust = TrustStore({"test": _public(self.private)})

    def test_signature_target_selection_and_exact_replay(self):
        document = _signed(self.private)
        verified = self.trust.verify(document)
        artifact = verified.select_artifact(
            system="windows",
            architecture="amd64",
            python_tag="cp312",
        )
        self.assertEqual(artifact.filename, "pandrator.whl")
        replay = self.trust.verify(
            document,
            current_version="1.0.0",
            last_sequence=1,
            current_manifest_digest=verified.digest,
        )
        self.assertEqual(replay.digest, verified.digest)

    def test_tampering_downgrade_and_sequence_reuse_are_rejected(self):
        document = _signed(self.private)
        document["signed"]["version"] = "1.0.1"
        with self.assertRaisesRegex(ValueError, "threshold"):
            self.trust.verify(document)
        with self.assertRaisesRegex(ValueError, "downgrade"):
            self.trust.verify(
                _signed(self.private, version="0.9.0", sequence=2),
                current_version="1.0.0",
                last_sequence=1,
            )
        with self.assertRaisesRegex(ValueError, "sequence"):
            self.trust.verify(
                _signed(self.private, version="1.1.0", sequence=1),
                current_version="1.0.0",
                last_sequence=1,
            )

    def test_signed_key_rotation_has_a_future_activation_boundary(self):
        next_private = Ed25519PrivateKey.generate()
        rotation = {
            "activates_at_sequence": 2,
            "threshold": 1,
            "keys": [
                {
                    "key_id": "next",
                    "algorithm": "ed25519",
                    "public_key": _public(next_private),
                }
            ],
        }
        authorization = self.trust.verify(_signed(self.private, rotation=rotation))
        rotated = self.trust.rotated(authorization)
        with self.assertRaisesRegex(ValueError, "not active"):
            rotated.verify(
                _signed(
                    next_private,
                    key_id="next",
                    version="1.0.1",
                    sequence=1,
                )
            )
        verified = rotated.verify(
            _signed(
                next_private,
                key_id="next",
                version="1.1.0",
                sequence=2,
            )
        )
        self.assertEqual(verified.verified_key_ids, ("next",))

    def test_unprovisioned_embedded_trust_fails_closed(self):
        with (
            mock.patch.object(
                trust_module,
                "EMBEDDED_RELEASE_KEYS",
                {},
            ),
            self.assertRaisesRegex(
                ReleaseTrustNotProvisioned,
                "trust is not provisioned",
            ),
        ):
            TrustStore.embedded()

    def test_embedded_trust_retains_historical_and_active_keys(self):
        embedded = TrustStore.embedded()

        self.assertEqual(
            set(embedded.keys),
            {"pandrator-2026-01", "pandrator-2026-02"},
        )

    def test_retired_key_signs_nothing_after_its_last_sequence(self):
        old = Ed25519PrivateKey.generate()
        new = Ed25519PrivateKey.generate()
        trust = TrustStore(
            {"old": _public(old), "new": _public(new)},
            last_sequences={"old": 14},
        )

        trust.verify(_signed(old, key_id="old", version="1.0.0", sequence=14))
        with self.assertRaisesRegex(ValueError, "threshold"):
            trust.verify(_signed(old, key_id="old", version="1.1.0", sequence=15))
        trust.verify(_signed(new, key_id="new", version="1.1.0", sequence=15))

    def test_embedded_trust_limits_the_replaced_key_to_its_last_sequence(self):
        self.assertEqual(
            {"pandrator-2026-01": 15},
            TrustStore.embedded().last_sequences,
        )


class ManagerUpdateDiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.private = Ed25519PrivateKey.generate()
        self.application = create_application(
            self.temporary.name,
            release_trust_root=TrustStore({"test": _public(self.private)}),
        )

    def _manifest(self, version="99.0.0"):
        return _signed(
            self.private,
            version=version,
            product="pandrator-manager",
            artifact={
                "filename": "pandrator-manager-host.zip",
                "url": ("https://releases.example.invalid/pandrator-manager-host.zip"),
                "sha256": "a" * 64,
                "size_bytes": 123,
                "kind": "zip",
                "systems": [self.application.context.system],
                "architectures": [self.application.context.architecture],
                "python_tags": [],
            },
        )

    def test_discovery_verifies_signature_before_offering_update(self):
        manifest = self._manifest()
        with mock.patch(
            "pandrator_manager.application.fetch_manager_manifest",
            return_value=manifest,
        ):
            update = self.application.manager_update()

        self.assertEqual("available", update["status"])
        self.assertEqual("99.0.0", update["version"])
        self.assertEqual(manifest, update["manifest"])

        tampered = json.loads(json.dumps(manifest))
        tampered["signed"]["version"] = "100.0.0"
        with (
            mock.patch(
                "pandrator_manager.application.fetch_manager_manifest",
                return_value=tampered,
            ),
            self.assertRaises(ManagerError) as raised,
        ):
            self.application.manager_update()
        self.assertEqual("release_verification_failed", raised.exception.code)

    def test_authenticated_update_endpoint_returns_verified_manifest(self):
        secret = "u" * 43
        self.application.instance_id = "update-discovery-api"
        client = create_api(
            self.application,
            mock.Mock(),
            client_secret=secret,
        ).test_client()
        with mock.patch(
            "pandrator_manager.application.fetch_manager_manifest",
            return_value=self._manifest(),
        ):
            self.assertEqual(
                401,
                client.get("/v1/releases/manager-update").status_code,
            )
            response = client.get(
                "/v1/releases/manager-update",
                headers={"Authorization": f"Bearer {secret}"},
            )

        self.assertEqual(200, response.status_code)
        self.assertEqual("available", response.get_json()["status"])


class ReleaseSlotTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.application = create_application(self.temporary.name)

    def test_atomic_json_publishes_through_durable_replace(self):
        path = Path(self.temporary.name) / "nested" / "journal.json"
        with mock.patch.object(
            control_files_module,
            "durable_replace",
            side_effect=os.replace,
        ) as publication:
            control_files_module.atomic_json(path, {"durable": True})

        publication.assert_called_once()
        source, destination = publication.call_args.args
        self.assertEqual(destination, path)
        self.assertFalse(source.exists())
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8")),
            {"durable": True},
        )

    @unittest.skipUnless(os.name != "nt", "POSIX directory fsync semantics")
    def test_durable_replace_posix_syncs_distinct_parents_in_order(self):
        source_parent = Path(self.temporary.name) / "staging"
        destination_parent = Path(self.temporary.name) / "versions"
        source_parent.mkdir()
        destination_parent.mkdir()
        source = source_parent / "release"
        destination = destination_parent / "release"
        source.write_text("release", encoding="utf-8")
        open_descriptors = {}
        synced_parents = []
        real_open = os.open
        real_fsync = os.fsync

        def tracked_open(path, flags):
            descriptor = real_open(path, flags)
            open_descriptors[descriptor] = Path(path)
            return descriptor

        def tracked_fsync(descriptor):
            synced_parents.append(open_descriptors[descriptor])
            return real_fsync(descriptor)

        with (
            mock.patch.object(control_files_module.os, "open", side_effect=tracked_open),
            mock.patch.object(control_files_module.os, "fsync", side_effect=tracked_fsync),
        ):
            control_files_module._durable_replace_posix(source, destination)

        self.assertEqual(
            synced_parents,
            [source_parent.resolve(), destination_parent.resolve()],
        )

    @unittest.skipUnless(os.name != "nt", "POSIX directory fsync semantics")
    def test_durable_replace_posix_deduplicates_a_shared_parent(self):
        parent = Path(self.temporary.name) / "releases"
        parent.mkdir()
        source = parent / "staged"
        destination = parent / "installed"
        source.write_text("release", encoding="utf-8")
        open_descriptors = {}
        synced_parents = []
        real_open = os.open
        real_fsync = os.fsync

        def tracked_open(path, flags):
            descriptor = real_open(path, flags)
            open_descriptors[descriptor] = Path(path)
            return descriptor

        def tracked_fsync(descriptor):
            synced_parents.append(open_descriptors[descriptor])
            return real_fsync(descriptor)

        with (
            mock.patch.object(control_files_module.os, "open", side_effect=tracked_open),
            mock.patch.object(control_files_module.os, "fsync", side_effect=tracked_fsync),
        ):
            control_files_module._durable_replace_posix(source, destination)

        self.assertEqual(synced_parents, [parent.resolve()])

    def test_durable_replace_windows_uses_write_through_replace(self):
        move_file_ex = mock.Mock(return_value=1)
        kernel32 = SimpleNamespace(MoveFileExW=move_file_ex)
        with mock.patch.object(
            ctypes,
            "WinDLL",
            return_value=kernel32,
            create=True,
        ):
            control_files_module._durable_replace_windows(
                Path("staged"),
                Path("destination"),
            )

        move_file_ex.assert_called_once_with("staged", "destination", 0x9)

    def test_durable_replace_windows_surfaces_move_failure_as_os_error(self):
        move_file_ex = mock.Mock(return_value=0)
        kernel32 = SimpleNamespace(MoveFileExW=move_file_ex)
        with (
            mock.patch.object(
                ctypes,
                "WinDLL",
                return_value=kernel32,
                create=True,
            ),
            mock.patch.object(
                ctypes,
                "get_last_error",
                return_value=5,
                create=True,
            ),
            mock.patch.object(
                ctypes,
                "FormatError",
                return_value="Access is denied.",
                create=True,
            ),
            self.assertRaises(OSError) as raised,
        ):
            control_files_module._durable_replace_windows(
                Path("staged"),
                Path("destination"),
            )

        self.assertEqual(raised.exception.strerror, "Access is denied.")
        self.assertEqual(raised.exception.filename, "staged")
        self.assertEqual(raised.exception.filename2, "destination")
        if os.name == "nt":
            self.assertIsInstance(raised.exception, PermissionError)
            self.assertEqual(raised.exception.winerror, 5)


class DurableApplicationReleaseTests(unittest.TestCase):
    def setUp(self):
        detected = {
            variant: (variant == ComputeVariant.CPU, "Deterministic release fixture.")
            for variant in ComputeVariant
        }
        for target in (
            "pandrator_manager.preflight.detect_compute",
            "pandrator_manager.application.detect_compute",
            "pandrator_manager.components.host.detect_compute",
        ):
            self.enterContext(mock.patch(target, return_value=detected))
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.private = Ed25519PrivateKey.generate()
        self.trust = TrustStore({"test": _public(self.private)})
        self.application = create_application(
            self.temporary.name,
            release_trust_root=self.trust,
        )
        self.layout = self.application.context.layout
        self.old_slot = self.layout.app_versions / "0.9.0"
        self.old_slot.mkdir(parents=True)
        (self.old_slot / "old.txt").write_text("old", encoding="utf-8")
        self.pointer = self.layout.root / "app" / "current.json"
        self.pointer.write_text(
            json.dumps(
                {
                    "product": "pandrator",
                    "version": "0.9.0",
                    "path": str(self.old_slot),
                }
            ),
            encoding="utf-8",
        )
        self.database = self.layout.data / "pandrator.sqlite3"
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("CREATE TABLE state(value TEXT)")
            connection.execute("INSERT INTO state(value) VALUES ('old')")

    @staticmethod
    def _database_value(path: Path) -> str:
        with closing(sqlite3.connect(path)) as connection:
            return connection.execute("SELECT value FROM state").fetchone()[0]

    def test_source_slot_and_legacy_application_markers_remain_present(self):
        definition = self.application.registry.definition("pandrator")
        driver = self.application.registry.driver("pandrator")
        for marker in definition.source_markers:
            path = self.old_slot / marker
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture", encoding="utf-8")
        pointer = json.loads(self.pointer.read_text(encoding="utf-8"))
        pointer.update(version="source-version", revision="source-revision")
        self.pointer.write_text(json.dumps(pointer), encoding="utf-8")
        inspection = driver.inspect(self.application.context, definition, None)
        self.assertEqual(inspection.state, ComponentState.PRESENT)
        self.assertEqual(inspection.installed_version, "source-version")
        self.assertEqual(inspection.installed_revision, "source-revision")

        self.pointer.unlink()
        for marker in definition.markers:
            path = self.layout.root / marker
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture", encoding="utf-8")
        inspection = driver.inspect(self.application.context, definition, None)
        self.assertEqual(inspection.state, ComponentState.PRESENT)
        self.assertIsNone(inspection.installed_version)
        self.assertIsNone(inspection.installed_revision)

    def _manager_manifest(self, version="1.0.0", sequence=1):
        fixture = self.layout.cache / f"manager-release-{version}.zip"
        digest, size = _release_bundle(
            fixture,
            version=version,
            product="pandrator-manager",
        )
        return _signed(
            self.private,
            product="pandrator-manager",
            version=version,
            sequence=sequence,
            artifact={
                "filename": "pandrator-manager.zip",
                "url": "https://releases.example.invalid/manager.zip",
                "sha256": digest,
                "size_bytes": size,
                "kind": "zip",
                "systems": [self.application.context.system],
                "architectures": [self.application.context.architecture],
                "python_tags": [],
            },
        )

    def _pandrator_manifest(self, version="1.0.0", sequence=1):
        fixture = self.layout.cache / f"pandrator-release-{version}.zip"
        digest, size = _release_bundle(fixture, version=version)
        return _signed(
            self.private,
            product="pandrator",
            version=version,
            sequence=sequence,
            artifact={
                "filename": f"pandrator-{version}-host.zip",
                "url": "https://releases.example.invalid/pandrator.zip",
                "sha256": digest,
                "size_bytes": size,
                "kind": "zip",
                "systems": [self.application.context.system],
                "architectures": [self.application.context.architecture],
                "python_tags": [],
            },
        )

    def test_release_plan_api_is_authenticated_typed_and_idempotent(self):
        self.application.release_planner._manager_is_native = lambda: True
        manifest = self._manager_manifest()
        secret = "r" * 43
        self.application.instance_id = "release-api"
        client = create_api(
            self.application,
            mock.Mock(),
            client_secret=secret,
        ).test_client()
        body = {
            "manifest": manifest,
            "offline": False,
        }
        self.assertEqual(
            client.post("/v1/releases/plans", json=body).status_code,
            401,
        )
        headers = {
            "Authorization": f"Bearer {secret}",
            "Idempotency-Key": "release-plan",
        }
        first = client.post(
            "/v1/releases/plans",
            headers=headers,
            json=body,
        )
        repeated = client.post(
            "/v1/releases/plans",
            headers=headers,
            json=body,
        )
        self.assertEqual(first.status_code, 201)
        self.assertEqual(
            first.get_json()["id"],
            repeated.get_json()["id"],
        )
        self.assertEqual(
            first.get_json()["impacts"]["release"]["version"],
            "1.0.0",
        )
        listed = client.get("/v1/releases", headers=headers)
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.get_json()["current"], {})

    def test_a_signed_pandrator_release_is_refused_with_the_sentence(self):
        manifest = self._pandrator_manifest()
        sentence = (
            "This release is not one of the Manager. Update Pandrator on the Maintenance page."
        )
        with self.assertRaises(ManagerError) as raised:
            self.application.release_plan(manifest, persist=False)
        error = raised.exception
        self.assertEqual(error.code, "unsupported_release_product")
        self.assertEqual(str(error), sentence)
        self.assertEqual(error.http_status, 409)
        self.assertEqual(
            error.details,
            {"product": "pandrator", "version": "1.0.0"},
        )

        secret = "p" * 43
        self.application.instance_id = "pandrator-release-refusal"
        client = create_api(
            self.application,
            mock.Mock(),
            client_secret=secret,
        ).test_client()
        response = client.post(
            "/v1/releases/plans",
            headers={
                "Authorization": f"Bearer {secret}",
                "Idempotency-Key": "pandrator-release",
            },
            json={"manifest": manifest, "offline": False},
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.get_json()["error"]["message"],
            sentence,
        )

    def test_the_command_line_refuses_a_signed_pandrator_release(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        from pandrator_manager import cli

        manifest_path = self.layout.cache / "pandrator-manifest.json"
        manifest_path.write_text(
            json.dumps(self._pandrator_manifest()),
            encoding="utf-8",
        )
        client = SimpleNamespace(
            layout=self.layout,
            create_release_plan=lambda manifest, **options: self.application.release_plan(
                manifest,
                offline=bool(options.get("offline")),
                persist=False,
            ),
        )
        output, errors = StringIO(), StringIO()
        with (
            redirect_stdout(output),
            redirect_stderr(errors),
            mock.patch(
                "pandrator_manager.cli.ManagerClient.ensure_running",
                return_value=client,
            ),
        ):
            code = cli.main(
                [
                    "--workspace",
                    str(self.layout.workspace),
                    "release-plan",
                    "--manifest",
                    str(manifest_path),
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn(
            "This release is not one of the Manager. Update Pandrator on the Maintenance page.",
            errors.getvalue(),
        )

    def test_a_store_with_a_pandrator_release_row_still_opens_and_shows(self):
        with self.application.store.transaction(write=True) as connection:
            connection.execute(
                """
                INSERT INTO release_slots(
                    product, version, slot_path, manifest_digest,
                    active, healthy, installed_at
                ) VALUES (?, ?, ?, ?, 1, 1, 0)
                """,
                (
                    "pandrator",
                    "0.9.0",
                    str(self.old_slot.resolve(strict=False)),
                    "a" * 64,
                ),
            )
            connection.execute(
                """
                INSERT INTO accepted_releases(
                    product, channel, version, sequence, manifest_digest,
                    envelope_json, artifact_json, verified_key_ids_json,
                    accepted_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "pandrator",
                    "stable",
                    "0.9.0",
                    1,
                    "a" * 64,
                    "{}",
                    "{}",
                    "[]",
                    0,
                ),
            )
        reopened = create_application(
            self.temporary.name,
            release_trust_root=self.trust,
        )
        self.assertEqual(
            reopened.store.accepted_release("pandrator")["version"],
            "0.9.0",
        )
        slots = reopened.store.release_slots("pandrator")
        self.assertEqual(len(slots), 1)
        self.assertEqual(slots[0]["version"], "0.9.0")

        secret = "s" * 43
        reopened.instance_id = "old-store"
        client = create_api(
            reopened,
            mock.Mock(),
            client_secret=secret,
        ).test_client()
        response = client.get(
            "/v1/releases",
            headers={"Authorization": f"Bearer {secret}"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["current"]["pandrator"]["version"], "0.9.0")
        self.assertIn(
            ("pandrator", "0.9.0"),
            {(item["product"], item["version"]) for item in payload["items"]},
        )
        self.assertTrue(reopened.doctor().healthy)
        self.assertEqual(
            reopened.store.release_slots("pandrator")[0]["version"],
            "0.9.0",
        )
        self.assertEqual(
            reopened.store.accepted_release("pandrator")["manifest_digest"],
            "a" * 64,
        )

    def test_pypi_managed_manager_update_returns_external_commands(self):
        fixture = self.layout.cache / "manager-release.zip"
        digest, size = _release_bundle(
            fixture,
            version="1.0.0",
            product="pandrator-manager",
        )
        manifest = _signed(
            self.private,
            product="pandrator-manager",
            artifact={
                "filename": "pandrator-manager.zip",
                "url": "https://releases.example.invalid/manager.zip",
                "sha256": digest,
                "size_bytes": size,
                "kind": "zip",
                "systems": [self.application.context.system],
                "architectures": [self.application.context.architecture],
                "python_tags": [],
            },
        )
        with self.assertRaisesRegex(
            ManagerError,
            "Python tool installer",
        ) as raised:
            self.application.release_plan(manifest, persist=False)
        error = raised.exception
        self.assertEqual(
            getattr(error, "code", None),
            "external_manager_update_required",
        )
        assert error.details is not None
        self.assertIn(
            "pipx upgrade pandrator-manager",
            error.details["commands"],
        )

    def _prepare_native_manager_plan(self):
        ensure_client_secret(self.layout.credential)
        fixture = self.layout.cache / "native-manager-release.zip"
        digest, size = _release_bundle(
            fixture,
            version="1.0.0",
            product="pandrator-manager",
        )
        artifact = {
            "filename": "pandrator-manager-native.zip",
            "url": "https://releases.example.invalid/manager-native.zip",
            "sha256": digest,
            "size_bytes": size,
            "kind": "zip",
            "systems": [self.application.context.system],
            "architectures": [self.application.context.architecture],
            "python_tags": [],
        }
        manifest = _signed(
            self.private,
            product="pandrator-manager",
            artifact=artifact,
        )
        selected = self.trust.verify(manifest).select_artifact(
            system=self.application.context.system,
            architecture=self.application.context.architecture,
        )
        cached = release_cache_path(self.layout, selected)
        cached.parent.mkdir(parents=True, exist_ok=True)
        os.replace(fixture, cached)
        self.application.release_planner._manager_is_native = lambda: True
        return self.application.release_plan(
            manifest,
            offline=True,
        )

    def _submit_manager_plan(self, plan):
        operation, _created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(confirmation.key for confirmation in plan.confirmations),
            idempotency_key=f"manager-{plan.id}",
        )
        return operation

    def _prepare_pending_manager_handoff(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=lambda _execution, _result: None,
        )
        engine._execute(operation.id)
        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.HANDOFF_PENDING,
        )
        return plan, operation

    def test_preparation_journal_is_durably_published_before_slot_move(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)
        journal = handoff_module.preparation_journal_path(
            self.layout,
            operation.id,
        )
        destination = self.layout.manager_versions / "1.0.0"
        completed = []
        real_durable_replace = control_files_module.durable_replace

        def tracked_replace(source, target):
            if target == destination:
                self.assertIn(journal, completed)
            result = real_durable_replace(source, target)
            completed.append(target)
            return result

        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=lambda _execution, _result: None,
        )
        with mock.patch.object(
            control_files_module,
            "durable_replace",
            side_effect=tracked_replace,
        ):
            engine._execute(operation.id)

        self.assertIn(journal, completed)
        self.assertIn(destination, completed)
        self.assertLess(completed.index(journal), completed.index(destination))

    def test_native_manager_update_pauses_for_authenticated_external_handoff(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)
        callbacks = []
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=(
                lambda execution, result: callbacks.append((execution.operation.id, result))
            ),
        )
        engine._execute(operation.id)
        pending = self.application.store.get_operation(operation.id)
        self.assertEqual(
            pending.state,
            OperationState.HANDOFF_PENDING,
        )
        self.assertEqual(len(callbacks), 1)
        self.assertEqual(pending_handoffs(self.layout), (operation.id,))
        envelope, _path = read_handoff(self.layout, operation.id)
        self.assertEqual(envelope.payload.version, "1.0.0")
        self.assertEqual(
            envelope.payload.manifest_digest,
            plan.impacts["release"]["manifest_digest"],
        )
        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())
        self.assertFalse((self.layout.root / "manager" / "current.json").exists())
        self.assertIsNone(self.application.store.accepted_release("pandrator-manager"))
        self.assertEqual(
            self.application.store.configuration_revision(),
            0,
        )
        engine._recover_interrupted()
        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.HANDOFF_PENDING,
        )
        with self.assertRaises(ConflictError):
            self.application.store.request_cancellation(operation.id)

    def test_manager_handoff_preparation_resumes_after_crash_before_descriptor(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=lambda _execution, _result: None,
        )

        with (
            mock.patch.object(
                handoff_module,
                "_write_envelope",
                side_effect=SystemExit,
            ),
            self.assertRaises(SystemExit),
        ):
            engine._execute(operation.id)

        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())
        self.assertFalse(
            handoff_module.handoff_descriptor_path(
                self.layout,
                operation.id,
            ).exists()
        )
        self.assertEqual(pending_handoffs(self.layout), ())
        interrupted = self.application.store.get_operation(operation.id)
        self.assertEqual(interrupted.state, OperationState.RUNNING)
        handoff_task = next(
            task
            for task in self.application.store.operation_tasks(operation.id)
            if task.task.kind == "prepare_manager_handoff"
        )
        self.assertEqual(handoff_task.state, TaskState.RUNNING)

        engine._recover_interrupted()
        engine._execute(operation.id)

        resumed = self.application.store.get_operation(operation.id)
        self.assertEqual(resumed.state, OperationState.HANDOFF_PENDING)
        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())
        self.assertEqual(pending_handoffs(self.layout), (operation.id,))
        envelope, _path = read_handoff(self.layout, operation.id)
        self.assertEqual(envelope.payload.version, "1.0.0")
        self.assertEqual(
            envelope.payload.manifest_digest,
            plan.impacts["release"]["manifest_digest"],
        )

    def test_manager_handoff_preparation_resumes_after_crash_before_move(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=lambda _execution, _result: None,
        )

        with (
            mock.patch.object(
                handoff_module,
                "_move_prepared_manager_release",
                side_effect=SystemExit,
            ),
            self.assertRaises(SystemExit),
        ):
            engine._execute(operation.id)

        self.assertTrue(
            handoff_module.preparation_journal_path(
                self.layout,
                operation.id,
            ).is_file()
        )
        self.assertFalse((self.layout.manager_versions / "1.0.0").exists())

        engine._recover_interrupted()
        engine._execute(operation.id)

        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.HANDOFF_PENDING,
        )
        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())
        self.assertFalse(
            handoff_module.preparation_journal_path(
                self.layout,
                operation.id,
            ).exists()
        )

    def test_manager_handoff_removes_stale_journal_after_descriptor_crash(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=lambda _execution, _result: None,
        )

        with (
            mock.patch.object(
                handoff_module,
                "_remove_preparation_journal",
                side_effect=SystemExit,
            ),
            self.assertRaises(SystemExit),
        ):
            engine._execute(operation.id)

        journal = handoff_module.preparation_journal_path(
            self.layout,
            operation.id,
        )
        self.assertTrue(journal.is_file())
        envelope, _path = read_handoff(self.layout, operation.id)
        self.assertEqual(envelope.payload.version, "1.0.0")
        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())

        engine._recover_interrupted()
        engine._execute(operation.id)

        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.HANDOFF_PENDING,
        )
        self.assertFalse(journal.exists())
        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())
        self.assertEqual(pending_handoffs(self.layout), (operation.id,))
        self.assertEqual(
            read_handoff(self.layout, operation.id)[0].payload.manifest_digest,
            plan.impacts["release"]["manifest_digest"],
        )

    def test_manager_handoff_keeps_descriptor_when_journal_cleanup_fails(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=lambda _execution, _result: None,
        )

        with mock.patch.object(
            handoff_module,
            "_remove_preparation_journal",
            side_effect=PermissionError("journal is temporarily locked"),
        ):
            engine._execute(operation.id)

        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.HANDOFF_PENDING,
        )
        self.assertTrue(
            handoff_module.handoff_descriptor_path(
                self.layout,
                operation.id,
            ).is_file()
        )
        self.assertTrue(
            handoff_module.preparation_journal_path(
                self.layout,
                operation.id,
            ).is_file()
        )
        self.assertEqual(pending_handoffs(self.layout), (operation.id,))
        self.assertEqual(
            read_handoff(self.layout, operation.id)[0].payload.manifest_digest,
            plan.impacts["release"]["manifest_digest"],
        )

    def test_manager_handoff_rejects_authenticated_journal_with_unsafe_path(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=lambda _execution, _result: None,
        )

        with (
            mock.patch.object(
                handoff_module,
                "_write_envelope",
                side_effect=SystemExit,
            ),
            self.assertRaises(SystemExit),
        ):
            engine._execute(operation.id)

        outside_temporary = tempfile.TemporaryDirectory()
        self.addCleanup(outside_temporary.cleanup)
        outside = Path(outside_temporary.name)
        marker = outside / "must-not-be-deleted"
        marker.write_text("outside", encoding="utf-8")
        journal = handoff_module.preparation_journal_path(
            self.layout,
            operation.id,
        )
        document = json.loads(journal.read_text(encoding="utf-8"))
        document["payload"]["staged_path"] = str(outside)
        document["authentication"] = control_files_module.authentication(
            document["payload"],
            handoff_module.read_client_secret(self.layout.credential),
        )
        journal.write_text(json.dumps(document), encoding="utf-8")

        engine._recover_interrupted()
        engine._execute(operation.id)

        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.RECOVERY_REQUIRED,
        )
        self.assertTrue(marker.is_file())
        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())
        self.assertTrue(journal.is_file())
        self.assertEqual(pending_handoffs(self.layout), ())

    def test_manager_handoff_rollback_rejects_disagreeing_slot_evidence(self):
        _plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(_plan)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=lambda _execution, _result: None,
        )

        with (
            mock.patch.object(
                handoff_module,
                "_remove_preparation_journal",
                side_effect=SystemExit,
            ),
            self.assertRaises(SystemExit),
        ):
            engine._execute(operation.id)

        other_slot = self.layout.manager_versions / "9.9.9"
        other_slot.mkdir(parents=True)
        marker = other_slot / "must-not-be-deleted"
        marker.write_text("other slot", encoding="utf-8")
        descriptor = handoff_module.handoff_descriptor_path(
            self.layout,
            operation.id,
        )
        journal = handoff_module.preparation_journal_path(
            self.layout,
            operation.id,
        )

        with self.assertRaises(ManagerError) as raised:
            handoff_module.rollback_prepared_manager_handoff(
                layout=self.layout,
                operation_id=operation.id,
                result={"slot_path": str(other_slot)},
            )

        self.assertEqual(raised.exception.code, "invalid_manager_handoff")
        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())
        self.assertTrue(marker.is_file())
        self.assertTrue(descriptor.is_file())
        self.assertTrue(journal.is_file())

    def test_manager_handoff_rejects_unexplained_existing_slot(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)
        destination = self.layout.manager_versions / "1.0.0"
        destination.mkdir(parents=True)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=lambda _execution, _result: None,
        )

        engine._execute(operation.id)

        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.FAILED,
        )
        self.assertTrue(destination.is_dir())
        self.assertFalse(
            handoff_module.preparation_journal_path(
                self.layout,
                operation.id,
            ).exists()
        )

    def test_manager_handoff_rollback_cleans_authenticated_preparation_journal(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=lambda _execution, _result: None,
        )

        with mock.patch.object(
            handoff_module,
            "_write_envelope",
            side_effect=RuntimeError("descriptor write failed"),
        ):
            engine._execute(operation.id)

        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.FAILED,
        )
        self.assertFalse((self.layout.manager_versions / "1.0.0").exists())
        self.assertFalse(
            handoff_module.preparation_journal_path(
                self.layout,
                operation.id,
            ).exists()
        )

    def test_manager_handoff_rejects_tampered_preparation_journal(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=lambda _execution, _result: None,
        )

        with (
            mock.patch.object(
                handoff_module,
                "_write_envelope",
                side_effect=SystemExit,
            ),
            self.assertRaises(SystemExit),
        ):
            engine._execute(operation.id)

        journal = handoff_module.preparation_journal_path(
            self.layout,
            operation.id,
        )
        document = json.loads(journal.read_text(encoding="utf-8"))
        document["authentication"] = "0" * 64
        journal.write_text(json.dumps(document), encoding="utf-8")

        engine._recover_interrupted()
        engine._execute(operation.id)

        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.RECOVERY_REQUIRED,
        )
        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())
        self.assertTrue(journal.is_file())
        self.assertEqual(pending_handoffs(self.layout), ())

    def test_handoff_directory_rejects_non_directory_redirection(self):
        directory = handoff_module.handoff_directory(self.layout)
        directory.write_text("not a directory", encoding="utf-8")

        with self.assertRaisesRegex(Exception, "not a real directory"):
            pending_handoffs(self.layout)

    def test_failed_handoff_launch_rolls_back_prepared_manager_slot(self):
        plan = self._prepare_native_manager_plan()
        operation = self._submit_manager_plan(plan)

        def fail_launch(_execution, _result):
            raise RuntimeError("helper could not start")

        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            release_authority=self.application.release_authority,
            manager_handoff_callback=fail_launch,
        )
        engine._execute(operation.id)
        failed = self.application.store.get_operation(operation.id)
        self.assertEqual(failed.state, OperationState.FAILED)
        self.assertFalse((self.layout.manager_versions / "1.0.0").exists())
        self.assertEqual(pending_handoffs(self.layout), ())

    def test_external_handoff_success_commits_only_after_new_health(self):
        plan, operation = self._prepare_pending_manager_handoff()
        launched = _FakeLaunchedProcess()

        def check_pending_until_healthy(*_args):
            pending = self.application.store.get_operation(operation.id)
            self.assertEqual(pending.state, OperationState.HANDOFF_PENDING)
            self.assertIsNone(self.application.store.accepted_release("pandrator-manager"))
            self.assertEqual(self.application.store.configuration_revision(), 0)

        with (
            mock.patch.object(handoff_module, "protect_path"),
            mock.patch.object(
                handoff_module,
                "_wait_for_old_manager",
            ),
            mock.patch.object(
                handoff_module,
                "_probe_new_runtime",
            ),
            mock.patch.object(
                handoff_module.subprocess,
                "Popen",
                return_value=launched,
            ),
            mock.patch.object(handoff_module, "LaunchedManagerProcess", return_value=launched),
            mock.patch.object(
                handoff_module,
                "_wait_for_new_manager",
                side_effect=check_pending_until_healthy,
            ) as health,
        ):
            result = handoff_module.run_handoff(
                self.layout.workspace,
                operation.id,
            )
        self.assertEqual(result, 0)
        health.assert_called_once()
        completed = self.application.store.get_operation(operation.id)
        self.assertEqual(completed.state, OperationState.SUCCEEDED)
        accepted = self.application.store.accepted_release("pandrator-manager")
        assert accepted is not None
        self.assertEqual(accepted["version"], "1.0.0")
        self.assertEqual(
            accepted["manifest_digest"],
            plan.impacts["release"]["manifest_digest"],
        )
        pointer = json.loads(
            (self.layout.root / "manager" / "current.json").read_text(encoding="utf-8")
        )
        self.assertEqual(pointer["version"], "1.0.0")
        self.assertEqual(pending_handoffs(self.layout), ())
        self.assertEqual(
            self.application.store.configuration_revision(),
            1,
        )

    def test_a_second_helper_stays_out_while_the_first_writes_its_record(self):
        """Without hard links the record of the owner is created first and written then."""

        _plan, operation = self._prepare_pending_manager_handoff()
        launched = _FakeLaunchedProcess()
        first = threading.current_thread()
        real_write = os.write
        writes: list[int] = []
        second_results: list[int] = []

        def second():
            second_results.append(handoff_module.run_handoff(self.layout.workspace, operation.id))

        def write(descriptor, payload):
            if threading.current_thread() is first:
                writes.append(descriptor)
                if len(writes) == 2:
                    # The record is there, and nobody is named in it yet.
                    other = threading.Thread(target=second)
                    other.start()
                    other.join(60)
            return real_write(descriptor, payload)

        with (
            mock.patch.object(handoff_module, "protect_path"),
            mock.patch.object(handoff_module, "_wait_for_old_manager") as begun,
            mock.patch.object(handoff_module, "_probe_new_runtime"),
            mock.patch.object(handoff_module.subprocess, "Popen", return_value=launched),
            mock.patch.object(handoff_module, "LaunchedManagerProcess", return_value=launched),
            mock.patch.object(handoff_module, "_wait_for_new_manager"),
            mock.patch.object(control_files_module.os, "link", side_effect=OSError(errno.EPERM)),
            mock.patch.object(control_files_module.os, "write", side_effect=write),
        ):
            result = handoff_module.run_handoff(self.layout.workspace, operation.id)
        self.assertEqual((result, second_results), (0, [0]))
        begun.assert_called_once()
        self.assertEqual(pending_handoffs(self.layout), ())
        self.assertEqual(list((self.layout.state / "handoffs").glob("*.lock")), [])

    def test_external_handoff_health_failure_restores_old_manager_state(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        launched = _FakeLaunchedProcess()
        restart = mock.Mock()
        with (
            mock.patch.object(handoff_module, "protect_path"),
            mock.patch.object(
                handoff_module,
                "_wait_for_old_manager",
            ),
            mock.patch.object(
                handoff_module,
                "_probe_new_runtime",
            ),
            mock.patch.object(
                handoff_module.subprocess,
                "Popen",
                return_value=launched,
            ),
            mock.patch.object(handoff_module, "LaunchedManagerProcess", return_value=launched),
            mock.patch.object(
                handoff_module,
                "_wait_for_new_manager",
                side_effect=RuntimeError("new daemon unhealthy"),
            ),
            mock.patch.object(
                handoff_module,
                "_restart_previous_manager",
                restart,
            ),
        ):
            result = handoff_module.run_handoff(
                self.layout.workspace,
                operation.id,
            )
        self.assertEqual(result, 2)
        self.assertTrue(launched.terminated)
        restart.assert_called_once()
        failed = self.application.store.get_operation(operation.id)
        self.assertEqual(failed.state, OperationState.FAILED)
        self.assertEqual(failed.error_code, "manager_handoff_failed")
        self.assertIsNone(self.application.store.accepted_release("pandrator-manager"))
        self.assertEqual(
            self.application.store.configuration_revision(),
            0,
        )
        self.assertFalse((self.layout.root / "manager" / "current.json").exists())
        self.assertFalse((self.layout.manager_versions / "1.0.0").exists())
        self.assertEqual(pending_handoffs(self.layout), ())

    def test_external_handoff_unconfirmed_stop_preserves_recovery_state(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        launched = _FakeLaunchedProcess()
        descriptor = handoff_module.handoff_descriptor_path(self.layout, operation.id)
        descriptor_bytes = descriptor.read_bytes()
        slot = self.layout.manager_versions / "1.0.0"
        with (
            mock.patch.object(handoff_module, "protect_path"),
            mock.patch.object(handoff_module, "_wait_for_old_manager"),
            mock.patch.object(handoff_module, "_probe_new_runtime"),
            mock.patch.object(handoff_module.subprocess, "Popen", return_value=launched),
            mock.patch.object(handoff_module, "LaunchedManagerProcess", return_value=launched),
            mock.patch.object(
                handoff_module, "_wait_for_new_manager", side_effect=RuntimeError("unhealthy")
            ),
            mock.patch.object(
                launched, "terminate", side_effect=RuntimeError("owned child still running")
            ),
            mock.patch.object(handoff_module, "_restore_sqlite") as restore,
            mock.patch.object(handoff_module.shutil, "rmtree") as remove,
            mock.patch.object(handoff_module, "_restart_previous_manager") as restart,
            self.assertRaisesRegex(RuntimeError, "handoff and rollback both failed"),
        ):
            handoff_module.run_handoff(self.layout.workspace, operation.id)
        restore.assert_not_called()
        remove.assert_not_called()
        restart.assert_not_called()
        self.assertTrue(slot.is_dir())
        self.assertEqual(descriptor.read_bytes(), descriptor_bytes)
        self.assertTrue(
            (self.layout.backups / operation.id / "manager-handoff" / "manager.sqlite3").is_file()
        )
        pointer = json.loads(
            (self.layout.root / "manager" / "current.json").read_text(encoding="utf-8")
        )
        self.assertEqual(pointer["activated_by"], operation.id)
        self.assertIsNone(self.application.store.accepted_release("pandrator-manager"))
        failed = self.application.store.get_operation(operation.id)
        self.assertEqual(failed.state, OperationState.RECOVERY_REQUIRED)
        self.assertEqual(failed.error_code, "manager_handoff_recovery_required")
        self.assertIn("owned child still running", failed.recovery["rollback_error"])
        with (
            mock.patch.object(handoff_module.subprocess, "Popen") as launch,
            self.assertRaisesRegex(RuntimeError, "requires review"),
        ):
            handoff_module.run_handoff(self.layout.workspace, operation.id)
        launch.assert_not_called()
        self.assertEqual(descriptor.read_bytes(), descriptor_bytes)
        self.assertTrue(slot.is_dir())

    def test_external_handoff_cleanup_failure_retains_accepted_manager_and_can_resume(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        launched = _FakeLaunchedProcess()
        with (
            mock.patch.object(handoff_module, "protect_path"),
            mock.patch.object(handoff_module, "_wait_for_old_manager"),
            mock.patch.object(handoff_module, "_probe_new_runtime"),
            mock.patch.object(handoff_module.subprocess, "Popen", return_value=launched),
            mock.patch.object(handoff_module, "LaunchedManagerProcess", return_value=launched),
            mock.patch.object(handoff_module, "_wait_for_new_manager"),
            mock.patch.object(handoff_module, "_cleanup_success", side_effect=OSError("locked")),
            mock.patch.object(handoff_module, "_rollback_handoff") as rollback,
            self.assertRaisesRegex(RuntimeError, "accepted manager was retained"),
        ):
            handoff_module.run_handoff(self.layout.workspace, operation.id)
        rollback.assert_not_called()
        self.assertFalse(launched.terminated)
        self.assertEqual(
            self.application.store.get_operation(operation.id).state, OperationState.SUCCEEDED
        )
        self.assertIsNotNone(self.application.store.accepted_release("pandrator-manager"))
        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())
        self.assertEqual(pending_handoffs(self.layout), (operation.id,))
        with mock.patch.object(handoff_module.subprocess, "Popen") as launch:
            self.assertEqual(handoff_module.run_handoff(self.layout.workspace, operation.id), 0)
        launch.assert_not_called()
        self.assertEqual(pending_handoffs(self.layout), ())

    def test_an_update_leaves_the_retiring_managers_temporary_folder(self):
        # A packaged program is unpacked in its temporary folder, and the one of
        # the retiring Manager is cleared when it has ended.
        _plan, operation = self._prepare_pending_manager_handoff()
        retiring = self.layout.state / "temp" / "process-retiring"
        retiring.mkdir(parents=True)
        variables = platform_temp_variables()
        environment = {
            **dict.fromkeys(variables, str(retiring)),
            HOST_TEMP_MARKER: json.dumps(dict.fromkeys(variables, "/persons/own")),
        }
        process = mock.Mock(pid=os.getpid())
        process.poll.return_value = None
        launched = _FakeLaunchedProcess()
        with (
            mock.patch.dict(os.environ, environment),
            mock.patch.object(handoff_module.sys, "frozen", True, create=True),
            mock.patch.object(
                handoff_module,
                "stage_cleanup_launcher",
                side_effect=OSError("not in this test"),
            ),
            mock.patch.object(handoff_module, "protect_path"),
            mock.patch.object(handoff_module, "_wait_for_old_manager"),
            mock.patch.object(handoff_module, "_probe_new_runtime"),
            mock.patch.object(handoff_module, "LaunchedManagerProcess", return_value=launched),
            mock.patch.object(handoff_module, "_wait_for_new_manager"),
            mock.patch.object(handoff_module.subprocess, "Popen", return_value=process) as start,
        ):
            descriptor = handoff_module.handoff_descriptor_path(self.layout, operation.id)
            handoff_module.ManagerHandoffCoordinator(self.layout, shutdown_callback=mock.Mock())(
                None, {"handoff_descriptor": str(descriptor)}
            )
            handoff_module.run_handoff(self.layout.workspace, operation.id)
        helper, manager = (call.kwargs["env"] for call in start.call_args_list)
        for variable in variables:
            self.assertEqual("/persons/own", helper[variable])
            own = Path(manager[variable])
            self.assertEqual(retiring.parent, own.parent)
            self.assertNotEqual(retiring, own)
            self.assertEqual(
                os.getpid(),
                json.loads((own / "process.json").read_text(encoding="utf-8"))["pid"],
            )

    def _run_daemon_without_listening(self, *, real_application=False):
        server = mock.Mock()
        server.effective_port = 12345
        server._map = {}
        supervisor = mock.Mock()
        supervisor.restore_desired.return_value = {}
        contexts = [
            mock.patch.object(daemon, "ProcessSupervisor", return_value=supervisor),
            mock.patch.object(daemon, "create_api", return_value=object()),
            mock.patch.object(daemon, "create_server", return_value=server),
            mock.patch.object(daemon, "pandrator_runtime_specs", return_value=()),
            mock.patch.object(daemon, "installed_component_runtime_specs", return_value=()),
            mock.patch.object(daemon.signal, "signal"),
            mock.patch.object(daemon.logging, "basicConfig"),
            mock.patch.object(daemon, "RotatingFileHandler", return_value=logging.NullHandler()),
            mock.patch.object(daemon, "_refresh_launcher_and_entry"),
            mock.patch.object(daemon, "cleanup_manager_helpers"),
            mock.patch.object(daemon, "autostart_adapter"),
            mock.patch.object(daemon, "_renew_launcher_and_tray"),
            mock.patch.object(daemon, "tidy_kept_downloads"),
        ]
        if not real_application:
            contexts.extend(
                [
                    mock.patch.object(daemon, "create_application", return_value=self.application),
                    mock.patch.object(self.application.computer, "start"),
                ]
            )
        with contextlib.ExitStack() as stack:
            for context in contexts:
                stack.enter_context(context)
            return daemon.run_daemon(self.layout.workspace, register_silero=False)

    def test_interrupted_manager_handoff_is_set_aside_and_the_manager_starts(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        store = self.application.store
        record = store.get_operation(operation.id)
        record.state = OperationState.RUNNING
        store.update_operation(record)
        handoff_task = next(
            task
            for task in store.operation_tasks(operation.id)
            if task.task.kind == "prepare_manager_handoff"
        )
        store.update_operation_task(
            operation.id,
            handoff_task.task.id,
            state=TaskState.RUNNING,
            attempt=1,
        )

        self.assertEqual(self._run_daemon_without_listening(), 0)

        self.assertEqual(pending_handoffs(self.layout), ())
        set_aside = handoff_module.set_aside_handoff_descriptor(self.layout, operation.id)
        self.assertTrue(set_aside.is_file())
        reason = handoff_module.set_aside_handoff_reason(self.layout, operation.id)
        self.assertIn("state: running", reason.read_text(encoding="utf-8"))
        self.assertFalse((self.layout.manager_versions / "1.0.0").exists())
        finished = store.get_operation(operation.id)
        self.assertEqual(finished.state, OperationState.FAILED)
        self.assertIn(
            "The Manager update did not finish, so the Manager was started again.",
            finished.recovery["failure"]["explanation"],
        )

        self.assertEqual(self._run_daemon_without_listening(), 0)
        self.assertEqual(pending_handoffs(self.layout), ())
        self.assertTrue(set_aside.is_file())

    def test_recovery_required_manager_handoff_is_set_aside_and_the_manager_starts(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        launched = _FakeLaunchedProcess()
        with (
            mock.patch.object(handoff_module, "protect_path"),
            mock.patch.object(handoff_module, "_wait_for_old_manager"),
            mock.patch.object(handoff_module, "_probe_new_runtime"),
            mock.patch.object(handoff_module.subprocess, "Popen", return_value=launched),
            mock.patch.object(handoff_module, "LaunchedManagerProcess", return_value=launched),
            mock.patch.object(
                handoff_module,
                "_wait_for_new_manager",
                side_effect=RuntimeError("unhealthy"),
            ),
            mock.patch.object(
                launched,
                "terminate",
                side_effect=RuntimeError("owned child still running"),
            ),
            mock.patch.object(handoff_module, "_restore_sqlite") as restore,
            mock.patch.object(handoff_module.shutil, "rmtree") as remove,
            mock.patch.object(handoff_module, "_restart_previous_manager") as restart,
            self.assertRaisesRegex(RuntimeError, "handoff and rollback both failed"),
        ):
            handoff_module.run_handoff(self.layout.workspace, operation.id)
        restore.assert_not_called()
        remove.assert_not_called()
        restart.assert_not_called()
        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.RECOVERY_REQUIRED,
        )

        self.assertEqual(self._run_daemon_without_listening(), 0)

        self.assertEqual(pending_handoffs(self.layout), ())
        self.assertTrue(
            handoff_module.set_aside_handoff_descriptor(self.layout, operation.id).is_file()
        )
        recovered = self.application.store.get_operation(operation.id)
        self.assertEqual(recovered.state, OperationState.RECOVERY_REQUIRED)
        self.assertIn(
            "The Manager update did not finish",
            recovered.recovery["failure"]["explanation"],
        )
        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())

    def test_slot_in_use_is_left_for_the_next_start_to_tidy(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        launched = _FakeLaunchedProcess()
        restart = mock.Mock()
        with (
            mock.patch.object(handoff_module, "protect_path"),
            mock.patch.object(handoff_module, "_wait_for_old_manager"),
            mock.patch.object(handoff_module, "_probe_new_runtime"),
            mock.patch.object(handoff_module.subprocess, "Popen", return_value=launched),
            mock.patch.object(handoff_module, "LaunchedManagerProcess", return_value=launched),
            mock.patch.object(
                handoff_module,
                "_wait_for_new_manager",
                side_effect=RuntimeError("unhealthy"),
            ),
            mock.patch.object(
                handoff_module.shutil,
                "rmtree",
                side_effect=PermissionError(13, "held by a scanner"),
            ),
            mock.patch.object(handoff_module, "_restart_previous_manager", restart),
        ):
            result = handoff_module.run_handoff(self.layout.workspace, operation.id)

        self.assertEqual(result, 2)
        restart.assert_called_once()
        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.FAILED,
        )
        self.assertEqual(pending_handoffs(self.layout), (operation.id,))
        self.assertTrue((self.layout.manager_versions / "1.0.0").is_dir())
        self.assertFalse((self.layout.root / "manager" / "current.json").exists())

        self.assertEqual(self._run_daemon_without_listening(), 0)

        self.assertEqual(pending_handoffs(self.layout), ())
        self.assertFalse((self.layout.manager_versions / "1.0.0").exists())
        reason = handoff_module.set_aside_handoff_reason(self.layout, operation.id)
        self.assertIn("state: failed", reason.read_text(encoding="utf-8"))

    def test_rollback_restores_the_manager_database_when_the_new_manager_migrated_it(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        launched = _FakeLaunchedProcess()

        def migrate_then_fail(*_args):
            with closing(sqlite3.connect(self.layout.database)) as connection:
                connection.execute(
                    "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                    (999, 0.0),
                )
                connection.execute("CREATE TABLE future_table (value TEXT)")
                connection.commit()
            raise RuntimeError("unhealthy")

        with (
            mock.patch.object(handoff_module, "protect_path"),
            mock.patch.object(handoff_module, "_wait_for_old_manager"),
            mock.patch.object(handoff_module, "_probe_new_runtime"),
            mock.patch.object(handoff_module.subprocess, "Popen", return_value=launched),
            mock.patch.object(handoff_module, "LaunchedManagerProcess", return_value=launched),
            mock.patch.object(
                handoff_module, "_wait_for_new_manager", side_effect=migrate_then_fail
            ),
            mock.patch.object(handoff_module, "_restart_previous_manager"),
        ):
            result = handoff_module.run_handoff(self.layout.workspace, operation.id)

        self.assertEqual(result, 2)
        self.assertEqual(
            self.application.store.get_operation(operation.id).state,
            OperationState.FAILED,
        )
        restored = ManagerStore(self.layout.database)
        self.assertEqual(restored.schema_version(), 6)
        with closing(sqlite3.connect(self.layout.database)) as connection:
            tables = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        self.assertNotIn("future_table", tables)
        self.assertEqual(pending_handoffs(self.layout), ())

    def test_restore_sqlite_failure_leaves_the_live_database_whole(self):
        snapshot = self.layout.backups / "snapshot.sqlite3"
        live = self.layout.data / "live.sqlite3"
        with closing(sqlite3.connect(snapshot)) as connection:
            connection.execute("CREATE TABLE state(value TEXT)")
            connection.execute("INSERT INTO state VALUES ('snapshot')")
            connection.commit()
        with closing(sqlite3.connect(live)) as connection:
            connection.execute("CREATE TABLE state(value TEXT)")
            connection.execute("INSERT INTO state VALUES ('live')")
            connection.commit()
        live_wal = Path(f"{live}-wal")
        live_shm = Path(f"{live}-shm")
        live_wal.write_bytes(b"wal")
        live_shm.write_bytes(b"shm")

        def failing_copy(source, target, *args, **kwargs):
            Path(target).write_bytes(b"partial")
            raise OSError(28, "No space left on device")

        with (
            mock.patch.object(slots_module.shutil, "copy2", side_effect=failing_copy),
            self.assertRaises(OSError),
        ):
            slots_module._restore_sqlite(snapshot, live)
        self.assertTrue(live_wal.is_file())
        self.assertTrue(live_shm.is_file())
        self.assertEqual(
            {entry.name for entry in live.parent.iterdir() if "restore" in entry.name},
            set(),
        )
        self.assertEqual(self._database_value(live), "live")

        slots_module._restore_sqlite(snapshot, live)
        self.assertEqual(self._database_value(live), "snapshot")
        self.assertFalse(live_wal.exists())
        self.assertFalse(live_shm.exists())

    def test_restore_sqlite_without_snapshot_keeps_the_live_database(self):
        live = self.layout.data / "live.sqlite3"
        with closing(sqlite3.connect(live)) as connection:
            connection.execute("CREATE TABLE state(value TEXT)")
            connection.execute("INSERT INTO state VALUES ('live')")
            connection.commit()
        with self.assertRaises(FileNotFoundError):
            slots_module._restore_sqlite(self.layout.backups / "missing.sqlite3", live)
        with closing(sqlite3.connect(live)) as connection:
            self.assertEqual(
                connection.execute("SELECT value FROM state").fetchone(),
                ("live",),
            )

    @unittest.skipIf(os.name == "nt", "killing a child process in a transaction is POSIX")
    def test_snapshot_sqlite_recovers_a_hot_journal(self):
        source = self.layout.data / "hot.sqlite3"
        snapshot = self.layout.backups / "hot.sqlite3"
        with closing(sqlite3.connect(source)) as connection:
            connection.execute("CREATE TABLE kept (value TEXT)")
            connection.executemany(
                "INSERT INTO kept VALUES (?)",
                [(f"row {index}",) for index in range(100)],
            )
            connection.commit()
        marker = self.layout.cache / "pages-written"
        script = (
            "import pathlib, sqlite3, sys, time\n"
            "connection = sqlite3.connect(sys.argv[1])\n"
            "connection.execute('PRAGMA cache_size=1')\n"
            "connection.execute('BEGIN IMMEDIATE')\n"
            "connection.executemany(\n"
            "    'INSERT INTO kept VALUES (?)',\n"
            "    [(f'uncommitted {index}',) for index in range(3000)],\n"
            ")\n"
            "pathlib.Path(sys.argv[2]).write_text('ready')\n"
            "time.sleep(60)\n"
        )
        child = subprocess.Popen([sys.executable, "-c", script, str(source), str(marker)])
        try:
            deadline = time.monotonic() + 10
            while not marker.exists():
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            journal = source.with_name(f"{source.name}-journal")
            self.assertTrue(journal.is_file() and journal.stat().st_size > 0)
            os.kill(child.pid, signal.SIGKILL)
            child.wait(timeout=10)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)

        self.assertTrue(slots_module._snapshot_sqlite(source, snapshot))
        with closing(sqlite3.connect(snapshot)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM kept").fetchone(),
                (100,),
            )

    def test_snapshot_sqlite_keeps_its_previous_file_on_failure(self):
        source = self.layout.data / "not-a-database.sqlite3"
        source.write_bytes(b"not a database")
        destination = self.layout.backups / "snapshot.sqlite3"
        destination.write_bytes(b"old snapshot")
        with self.assertRaises(sqlite3.DatabaseError):
            slots_module._snapshot_sqlite(source, destination)
        self.assertEqual(destination.read_bytes(), b"old snapshot")
        self.assertFalse(destination.with_name(f"{destination.name}.part").exists())

    def test_pending_handoff_with_nobody_alive_runs_the_helper_again(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        with mock.patch.object(daemon, "run_handoff", return_value=0) as helper:
            self.assertEqual(daemon.run_daemon(self.layout.workspace), 0)
        helper.assert_called_once_with(self.layout.workspace, operation.id)
        self.assertEqual(pending_handoffs(self.layout), (operation.id,))

    def test_pending_handoff_with_live_helper_runs_handoff_as_before(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        lock = handoff_module.handoff_descriptor_path(self.layout, operation.id).with_suffix(
            ".lock"
        )
        lock.write_text(
            json.dumps({"pid": os.getpid(), "create_time": psutil.Process().create_time()}),
            encoding="ascii",
        )
        with mock.patch.object(daemon, "run_handoff", return_value=0) as helper:
            self.assertEqual(daemon.run_daemon(self.layout.workspace), 0)
        helper.assert_called_once_with(self.layout.workspace, operation.id)

    def test_manager_update_confirmation_says_pandrator_keeps_running(self):
        plan = self._prepare_native_manager_plan()
        messages = [confirmation.message for confirmation in plan.confirmations]
        self.assertTrue(
            any(
                "the Manager will restart and Pandrator keeps running" in message
                for message in messages
            ),
            messages,
        )

    def test_two_failed_manager_handoff_descriptors_are_both_set_aside_and_manager_starts(self):
        _plan, first = self._prepare_pending_manager_handoff()
        store = self.application.store
        record = store.get_operation(first.id)
        record.state = OperationState.FAILED
        record.error_code = "manager_handoff_failed"
        record.error_message = "first attempt failed"
        record.finished_at = datetime.now(UTC)
        record.updated_at = record.finished_at
        store.update_operation(record)
        second_plan = self._prepare_native_manager_plan()
        second = self._submit_manager_plan(second_plan)
        record = store.get_operation(second.id)
        record.state = OperationState.FAILED
        record.error_code = "manager_handoff_failed"
        record.error_message = "second attempt failed"
        record.finished_at = datetime.now(UTC)
        record.updated_at = record.finished_at
        store.update_operation(record)
        envelope, _descriptor = read_handoff(self.layout, first.id)
        payload = envelope.payload.model_copy(
            update={
                "operation_id": second.id,
                "created_at": envelope.payload.created_at + timedelta(seconds=1),
            }
        )
        control_files_module.write_authenticated_json(
            handoff_module.handoff_descriptor_path(self.layout, second.id),
            payload.model_dump(mode="json"),
            handoff_module.read_client_secret(self.layout.credential),
        )
        self.assertEqual(
            daemon._pending_manager_handoffs_oldest_first(self.layout),
            [first.id, second.id],
        )
        self.assertEqual(len(pending_handoffs(self.layout)), 2)

        self.assertEqual(self._run_daemon_without_listening(), 0)

        self.assertEqual(pending_handoffs(self.layout), ())
        for operation in (first, second):
            self.assertTrue(
                handoff_module.set_aside_handoff_descriptor(self.layout, operation.id).is_file()
            )
            reason = handoff_module.set_aside_handoff_reason(self.layout, operation.id).read_text(
                encoding="utf-8"
            )
            self.assertIn("state: failed", reason)

    def test_start_restores_old_manager_database_migrated_by_newer_manager(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        backup = self.layout.backups / operation.id / "manager-handoff" / "manager.sqlite3"
        self.assertTrue(handoff_module._snapshot_sqlite(self.layout.database, backup))
        with closing(sqlite3.connect(self.layout.database)) as connection:
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (999, 0.0),
            )
            connection.execute("CREATE TABLE future_table (value TEXT)")
            connection.commit()

        self.assertEqual(self._run_daemon_without_listening(), 0)

        self.assertEqual(pending_handoffs(self.layout), ())
        self.assertTrue(
            handoff_module.set_aside_handoff_descriptor(self.layout, operation.id).is_file()
        )
        restored = ManagerStore(self.layout.database)
        self.assertEqual(restored.schema_version(), 6)
        with closing(sqlite3.connect(self.layout.database)) as connection:
            tables = {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        self.assertNotIn("future_table", tables)
        failed = restored.get_operation(operation.id)
        self.assertEqual(failed.state, OperationState.FAILED)
        self.assertIn("failure", failed.recovery)
        self.assertFalse((self.layout.root / "manager" / "current.json").exists())

    def test_restored_manager_database_also_restores_the_previous_pointer(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        previous = {
            "product": "pandrator-manager",
            "version": "0.9.41",
            "path": "/previous/manager",
        }
        envelope, descriptor = read_handoff(self.layout, operation.id)
        control_files_module.write_authenticated_json(
            descriptor,
            envelope.payload.model_copy(update={"previous_pointer": previous}).model_dump(
                mode="json"
            ),
            handoff_module.read_client_secret(self.layout.credential),
        )
        backup = self.layout.backups / operation.id / "manager-handoff" / "manager.sqlite3"
        self.assertTrue(handoff_module._snapshot_sqlite(self.layout.database, backup))
        with closing(sqlite3.connect(self.layout.database)) as connection:
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (999, 0.0),
            )
            connection.commit()
        pointer = self.layout.root / "manager" / "current.json"
        pointer.parent.mkdir(parents=True, exist_ok=True)
        pointer.write_text(
            json.dumps({"version": "1.0.0"}),
            encoding="utf-8",
        )

        self.assertEqual(self._run_daemon_without_listening(), 0)

        self.assertEqual(json.loads(pointer.read_text(encoding="utf-8")), previous)
        self.assertEqual(ManagerStore(self.layout.database).schema_version(), 6)

    def test_dead_helper_lock_with_a_waiting_operation_runs_the_handoff(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        lock = handoff_module.handoff_descriptor_path(self.layout, operation.id).with_suffix(
            ".lock"
        )
        lock.write_text(
            json.dumps({"pid": 999_999, "create_time": 1.0}),
            encoding="ascii",
        )
        self.assertFalse(handoff_module._handoff_helper_alive(self.layout, operation.id))
        self.assertTrue(handoff_module.manager_handoff_is_waiting(self.layout, operation.id))
        with mock.patch.object(daemon, "run_handoff", return_value=0) as helper:
            result = daemon._resolve_manager_handoff(self.layout, operation.id)
        self.assertEqual(result, 0)
        helper.assert_called_once_with(self.layout.workspace, operation.id)

    def test_waiting_operation_with_a_recorded_manager_alive_does_not_start_a_helper(
        self,
    ):
        _plan, operation = self._prepare_pending_manager_handoff()
        descriptor = ConnectionDescriptor(
            manager_version=handoff_module.__version__,
            workspace=str(self.layout.workspace),
            base_url="http://127.0.0.1:8097",
            instance_id="alive-manager",
            pid=os.getpid(),
            process_create_time=psutil.Process().create_time(),
            executable=sys.executable,
        )
        self.layout.descriptor.write_text(descriptor.model_dump_json(), encoding="utf-8")
        with mock.patch.object(daemon, "run_handoff", return_value=0) as helper:
            result = daemon._resolve_manager_handoff(self.layout, operation.id)
        self.assertEqual(result, 0)
        helper.assert_not_called()

    def test_waiting_operation_is_read_without_migrating_the_database(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        real_connect = sqlite3.connect
        with (
            mock.patch.object(
                handoff_module,
                "ManagerStore",
                side_effect=AssertionError("must not open the store"),
            ),
            mock.patch.object(
                handoff_module.sqlite3,
                "connect",
                wraps=real_connect,
            ) as connect,
        ):
            self.assertTrue(handoff_module.handoff_operation_waiting(self.layout, operation.id))
            self.assertIn("mode=ro", connect.call_args.args[0])
            with (
                mock.patch.object(client_module.subprocess, "Popen") as popen,
                mock.patch.object(client_module.threading, "Thread"),
            ):
                ManagerClient.start_daemon(self.layout.workspace)
        self.assertIn("pandrator_manager.releases.handoff", popen.call_args.args[0])

    def test_unreadable_database_is_not_a_waiting_operation(self):
        with mock.patch.object(
            handoff_module.sqlite3,
            "connect",
            side_effect=sqlite3.OperationalError("unable to open database file"),
        ):
            self.assertFalse(handoff_module.handoff_operation_waiting(self.layout, "operation-one"))

    def test_desktop_start_uses_the_ordinary_daemon_for_a_failed_descriptor(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        record = self.application.store.get_operation(operation.id)
        record.state = OperationState.FAILED
        record.error_code = "manager_handoff_failed"
        record.error_message = "interrupted"
        record.finished_at = datetime.now(UTC)
        record.updated_at = record.finished_at
        self.application.store.update_operation(record)

        with (
            mock.patch.object(client_module.subprocess, "Popen") as popen,
            mock.patch.object(client_module.threading, "Thread"),
        ):
            ManagerClient.start_daemon(self.layout.workspace)

        command = popen.call_args.args[0]
        self.assertIn("pandrator_manager.daemon", command)
        self.assertNotIn("pandrator_manager.releases.handoff", command)

    def test_desktop_start_uses_the_ordinary_daemon_for_two_descriptors(self):
        _plan, first = self._prepare_pending_manager_handoff()
        record = self.application.store.get_operation(first.id)
        record.state = OperationState.FAILED
        record.error_code = "manager_handoff_failed"
        record.error_message = "first attempt failed"
        record.finished_at = datetime.now(UTC)
        record.updated_at = record.finished_at
        self.application.store.update_operation(record)
        second_plan = self._prepare_native_manager_plan()
        second = self._submit_manager_plan(second_plan)
        envelope, _descriptor = read_handoff(self.layout, first.id)
        payload = envelope.payload.model_copy(
            update={
                "operation_id": second.id,
                "created_at": envelope.payload.created_at + timedelta(seconds=1),
            }
        )
        control_files_module.write_authenticated_json(
            handoff_module.handoff_descriptor_path(self.layout, second.id),
            payload.model_dump(mode="json"),
            handoff_module.read_client_secret(self.layout.credential),
        )
        self.assertEqual(len(pending_handoffs(self.layout)), 2)

        with (
            mock.patch.object(client_module.subprocess, "Popen") as popen,
            mock.patch.object(client_module.threading, "Thread"),
        ):
            ManagerClient.start_daemon(self.layout.workspace)

        command = popen.call_args.args[0]
        self.assertIn("pandrator_manager.daemon", command)
        self.assertNotIn("pandrator_manager.releases.handoff", command)

    def test_desktop_start_still_runs_the_handoff_when_the_operation_waits(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        with (
            mock.patch.object(client_module.subprocess, "Popen") as popen,
            mock.patch.object(client_module.threading, "Thread"),
        ):
            ManagerClient.start_daemon(self.layout.workspace)

        command = popen.call_args.args[0]
        self.assertIn("pandrator_manager.releases.handoff", command)
        self.assertIn(operation.id, command)

    def test_newer_manager_database_without_snapshot_still_refuses_start(self):
        _plan, _operation = self._prepare_pending_manager_handoff()
        with closing(sqlite3.connect(self.layout.database)) as connection:
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (999, 0.0),
            )
            connection.execute("CREATE TABLE future_table (value TEXT)")
            connection.commit()

        with self.assertRaisesRegex(RuntimeError, "made by a newer Manager"):
            self._run_daemon_without_listening(real_application=True)

    def test_packaged_manager_starts_its_update_helper_from_a_private_copy(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        runtime_source = self.layout.root / "manager" / "versions" / "running-manager"
        runtime_source.write_bytes(b"running manager binary")
        process = mock.Mock()
        process.poll.return_value = None
        shutdown = mock.Mock()
        with (
            mock.patch.object(handoff_module.sys, "frozen", True, create=True),
            mock.patch.object(
                handoff_module,
                "current_runtime_executable",
                return_value=runtime_source,
            ),
            mock.patch.object(handoff_module.subprocess, "Popen", return_value=process) as launched,
        ):
            handoff_module.ManagerHandoffCoordinator(self.layout, shutdown_callback=shutdown)(
                None,
                {
                    "handoff_descriptor": str(
                        handoff_module.handoff_descriptor_path(self.layout, operation.id)
                    )
                },
            )
        helper = handoff_module.manager_helper_launcher(self.layout, operation.id)
        self.assertEqual(helper.read_bytes(), b"running manager binary")
        self.assertTrue(helper.is_file())
        self.assertFalse(
            str(helper.resolve(strict=False)).startswith(
                str(self.layout.staging.resolve(strict=False))
            )
        )
        self.assertEqual(
            launched.call_args.args[0],
            [
                str(helper.resolve(strict=True)),
                "handoff",
                "--workspace",
                str(self.layout.workspace),
                "--operation-id",
                operation.id,
            ],
        )
        shutdown.assert_called_once_with()

    def test_an_unwritable_helper_falls_back_to_the_installed_launcher_and_logs(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        source = Path(self.temporary.name) / "installed-bootstrap"
        source.write_bytes(b"installed bootstrap")
        installed = install_stable_launcher(self.layout, source=source)
        runtime_source = self.layout.root / "manager" / "versions" / "running-manager"
        runtime_source.write_bytes(b"running manager binary")
        process = mock.Mock()
        process.poll.return_value = None
        with (
            mock.patch.object(handoff_module.sys, "frozen", True, create=True),
            mock.patch.object(
                handoff_module,
                "current_runtime_executable",
                return_value=runtime_source,
            ),
            mock.patch.object(
                handoff_module,
                "stage_cleanup_launcher",
                side_effect=OSError("disk full"),
            ),
            mock.patch.object(handoff_module.subprocess, "Popen", return_value=process) as launched,
            self.assertLogs("pandrator_manager.releases.handoff", level="WARNING") as logged,
        ):
            handoff_module.ManagerHandoffCoordinator(self.layout, shutdown_callback=mock.Mock())(
                None,
                {
                    "handoff_descriptor": str(
                        handoff_module.handoff_descriptor_path(self.layout, operation.id)
                    )
                },
            )
        self.assertEqual(launched.call_args.args[0][0], str(installed.executable.resolve()))
        self.assertIn("disk full", "\n".join(logged.output))

    def test_in_source_mode_the_update_helper_is_started_as_before(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        source = Path(self.temporary.name) / "installed-bootstrap"
        source.write_bytes(b"installed bootstrap")
        installed = install_stable_launcher(self.layout, source=source)
        process = mock.Mock()
        process.poll.return_value = None
        with (
            mock.patch.object(handoff_module.sys, "frozen", False, create=True),
            mock.patch.object(handoff_module.subprocess, "Popen", return_value=process) as launched,
        ):
            handoff_module.ManagerHandoffCoordinator(self.layout, shutdown_callback=mock.Mock())(
                None,
                {
                    "handoff_descriptor": str(
                        handoff_module.handoff_descriptor_path(self.layout, operation.id)
                    )
                },
            )
        self.assertFalse(handoff_module.manager_helpers_root(self.layout).exists())
        self.assertEqual(launched.call_args.args[0][0], str(installed.executable.resolve()))

    def test_the_handoff_lock_appears_only_with_its_owner_written(self):
        lock = self.layout.state / "atomic-owner.lock"
        real_link = os.link
        seen = []

        def link(source, target):
            self.assertFalse(Path(target).exists())
            seen.append(json.loads(Path(source).read_text(encoding="ascii")))
            real_link(source, target)

        with mock.patch.object(handoff_module.os, "link", side_effect=link):
            descriptor = control_files_module.acquire_handoff_lock(lock)
        try:
            self.assertIsNotNone(descriptor)
            self.assertEqual(seen[0]["pid"], os.getpid())
            self.assertEqual(
                json.loads(lock.read_text(encoding="ascii"))["pid"],
                os.getpid(),
            )
        finally:
            os.close(descriptor)
            lock.unlink(missing_ok=True)

    def test_the_handoff_lock_falls_back_when_links_do_not_work(self):
        lock = self.layout.state / "fallback-owner.lock"
        with mock.patch.object(
            handoff_module.os,
            "link",
            side_effect=OSError(errno.EPERM, "hard links are not supported"),
        ):
            descriptor = control_files_module.acquire_handoff_lock(lock)
        try:
            self.assertIsNotNone(descriptor)
            self.assertEqual(
                json.loads(lock.read_text(encoding="ascii"))["pid"],
                os.getpid(),
            )
        finally:
            os.close(descriptor)
            lock.unlink(missing_ok=True)

    def test_handoff_lock_closes_and_unlinks_after_owner_write_failures(self):
        for action in ("write", "fsync"):
            with self.subTest(action=action):
                lock = self.layout.state / f"handoff-{action}.lock"
                with (
                    mock.patch.object(handoff_module.os, action, side_effect=OSError("disk error")),
                    mock.patch.object(handoff_module.os, "close", wraps=os.close) as close,
                    self.assertRaisesRegex(OSError, "disk error"),
                ):
                    control_files_module.acquire_handoff_lock(lock)
                close.assert_called_once()
                with self.assertRaises(OSError):
                    os.fstat(close.call_args.args[0])
                self.assertFalse(lock.exists())

    def test_new_manager_health_requires_owned_native_process_and_authenticated_response(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        envelope, _descriptor = handoff_module.read_handoff(self.layout, operation.id)
        payload = envelope.payload.model_copy(update={"new_python": sys.executable})
        secret = "disposable-health-secret"
        instance_id = "disposable-manager-instance"
        received = []

        class HealthHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                received.append((self.path, self.headers.get("Authorization")))
                if self.headers.get("Authorization") != f"Bearer {secret}":
                    self.send_error(401)
                    return
                body = json.dumps(
                    {
                        "service": "pandrator-manager",
                        "version": payload.version,
                        "instance_id": instance_id,
                    }
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("X-Pandrator-Manager-Instance", instance_id)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):
                del format, args

        server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        # A system proxy that refuses every request, as a company proxy does for
        # a request it cannot route. The health check must not go through it, and
        # the Manager's secret must not be sent to it.
        proxy_requests = []

        class RefusingProxyHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                proxy_requests.append((self.path, self.headers.get("Authorization")))
                self.send_error(502)

            def log_message(self, format, *args):
                del format, args

        proxy = ThreadingHTTPServer(("127.0.0.1", 0), RefusingProxyHandler)
        proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
        proxy_thread.start()
        proxy_url = f"http://127.0.0.1:{proxy.server_port}"
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        owner = handoff_module.LaunchedManagerProcess(child)
        try:
            descriptor = ConnectionDescriptor(
                manager_version=payload.version,
                workspace=str(self.layout.workspace),
                base_url=f"http://127.0.0.1:{server.server_port}",
                instance_id=instance_id,
                pid=child.pid,
                process_create_time=psutil.Process(child.pid).create_time(),
                executable=sys.executable,
            )
            unrelated = descriptor.model_copy(
                update={"pid": os.getpid(), "process_create_time": psutil.Process().create_time()}
            )
            self.layout.descriptor.write_text(unrelated.model_dump_json(), encoding="utf-8")
            with self.assertRaisesRegex(TimeoutError, "process identity mismatch"):
                handoff_module._wait_for_new_manager(
                    self.layout, payload, secret, owner, timeout=0.1
                )
            self.assertEqual(received, [])
            self.layout.descriptor.write_text(descriptor.model_dump_json(), encoding="utf-8")
            with mock.patch.dict(
                os.environ,
                {"HTTP_PROXY": proxy_url, "http_proxy": proxy_url, "NO_PROXY": "", "no_proxy": ""},
            ):
                handoff_module._wait_for_new_manager(self.layout, payload, secret, owner, timeout=5)
            self.assertEqual(received, [("/v1/health", f"Bearer {secret}")])
            self.assertEqual(proxy_requests, [])
            self.assertIsNone(child.poll())
        finally:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
            server.shutdown()
            server.server_close()
            thread.join(timeout=30)
            proxy.shutdown()
            proxy.server_close()
            proxy_thread.join(timeout=30)


if __name__ == "__main__":
    unittest.main()
