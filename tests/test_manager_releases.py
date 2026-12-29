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
from dataclasses import replace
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
from pandrator_manager.legacy_data import reconcile_legacy_data
from pandrator_manager.models import (
    ComponentState,
    ComputeVariant,
    ConnectionDescriptor,
    HealthResult,
    HealthState,
    ManagedService,
    OperationState,
    ProcessIdentity,
    TaskState,
)
from pandrator_manager.network import (
    AccessMode,
    EndpointExposure,
    NetworkConfiguration,
    load_network_configuration,
    save_network_configuration,
)
from pandrator_manager.operations import (
    FilesystemTaskHandler,
    OperationEngine,
    OperationTaskContext,
)
from pandrator_manager.operations import release_tasks as release_tasks_module
from pandrator_manager.operations.release_tasks import ReleaseTasks
from pandrator_manager.releases import (
    ReleaseSlotManager,
    ReleaseTrustNotProvisioned,
    TrustStore,
    canonical_json,
    release_cache_path,
)
from pandrator_manager.releases.handoff import (
    pending_handoffs,
    read_handoff,
)
from pandrator_manager.releases.models import ReleaseArtifact
from pandrator_manager.runtime_specs import pandrator_runtime_specs
from pandrator_manager.state import ManagerStore
from pandrator_manager.supervisor import ProcessSupervisor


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


class _ReleaseSupervisor(ProcessSupervisor):
    def __init__(
        self,
        specs,
        database: Path,
        *,
        fail_new_health: bool = False,
        fail_start_service: str | None = None,
    ):
        self.specs = {spec.service_id: spec for spec in specs}
        self.running = set(self.specs)
        self.desired = set(self.specs)
        self.database = database
        self.fail_new_health = fail_new_health
        self.fail_start_service = fail_start_service

    def snapshot(self, *, wait_seconds=-1):
        return [
            ManagedService(
                id=service_id,
                component_id=self.specs[service_id].component_id,
                service_key=service_id,
                process=(
                    ProcessIdentity(
                        pid=999_999,
                        create_time=1.0,
                        executable="fixture-service",
                        manager_instance_id="fixture-manager",
                    )
                    if service_id in self.running
                    else None
                ),
                desired_running=service_id in self.desired,
            )
            for service_id in self.specs
        ]

    def spec(self, service_id):
        selected = self.specs.get(service_id)
        return selected.model_copy(deep=True) if selected is not None else None

    def service_process_status(self, service_id):
        if service_id in self.running:
            return "running"
        if service_id in self.desired:
            return "restarting"
        if service_id in self.specs:
            return "ended"
        return "unknown"

    def stop(self, service_id):
        self.running.discard(service_id)
        self.desired.discard(service_id)
        return ManagedService(
            id=service_id,
            component_id=self.specs[service_id].component_id,
            service_key=service_id,
        )

    def start(self, service_id, **_options):
        spec = self.specs[service_id]
        expected = spec.readiness.expected_json.get("version")
        if service_id == self.fail_start_service:
            raise RuntimeError(f"{service_id} could not start.")
        if service_id == "pandrator.api" and expected and self.fail_new_health:
            with closing(sqlite3.connect(self.database)) as connection, connection:
                connection.execute("UPDATE state SET value='migrated'")
            raise RuntimeError("new application health failed")
        self.running.add(service_id)
        self.desired.add(service_id)
        return ManagedService(
            id=service_id,
            component_id=spec.component_id,
            service_key=service_id,
            desired_running=True,
            health=HealthResult(
                state=HealthState.HEALTHY,
                service_id=service_id,
                details={"version": expected} if expected else {},
            )
        )

    def replace_spec(self, spec, *, before_replace=None):
        if spec.service_id in self.running:
            raise RuntimeError("cannot replace a running service")
        previous = self.specs.get(spec.service_id)
        if before_replace is not None:
            before_replace(previous.model_copy(deep=True) if previous is not None else None)
        self.specs[spec.service_id] = spec
        return previous

    def unregister(self, service_id):
        if service_id in self.running:
            raise RuntimeError("cannot unregister a running service")
        return self.specs.pop(service_id, None)

    def register(self, spec):
        if spec.service_id in self.specs:
            raise ValueError("duplicate service")
        self.specs[spec.service_id] = spec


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


def _start_health_server(responder):
    """A loopback health endpoint for release activation tests."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps(responder()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _stop_health_server(server, thread):
    server.shutdown()
    server.server_close()
    thread.join(timeout=30)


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

    def _plan(self):
        manifest = self._prepare_manifest()
        return self.application.release_plan(
            manifest,
            offline=True,
            start_after_activation=True,
        )

    def _prepare_manifest(
        self,
        *,
        private=None,
        key_id="test",
        version="1.0.0",
        sequence=1,
        rotation=None,
        application_root="app",
    ):
        signing_key = private or self.private
        fixture = self.layout.cache / f"release-fixture-{version}.zip"
        digest, size = _release_bundle(
            fixture, version=version, application_root=application_root
        )
        artifact = {
            "filename": f"pandrator-{version}-host.zip",
            "url": "https://releases.example.invalid/pandrator.zip",
            "sha256": digest,
            "size_bytes": size,
            "kind": "zip",
            "systems": [self.application.context.system],
            "architectures": [self.application.context.architecture],
            "python_tags": [],
        }
        manifest = _signed(
            signing_key,
            key_id=key_id,
            version=version,
            sequence=sequence,
            rotation=rotation,
            artifact=artifact,
        )
        selected_artifact = ReleaseArtifact.model_validate(artifact)
        cached = release_cache_path(self.layout, selected_artifact)
        cached.parent.mkdir(parents=True, exist_ok=True)
        os.replace(fixture, cached)
        return manifest

    def _execute(self, *, fail_new_health: bool):
        return self._execute_manifest(
            self._prepare_manifest(),
            fail_new_health=fail_new_health,
            idempotency_key=f"release-{fail_new_health}",
        )

    def _execute_manifest(
        self,
        manifest,
        *,
        fail_new_health: bool,
        idempotency_key: str,
        task_handler: FilesystemTaskHandler | None = None,
        fault_injector=None,
        start_after_activation: bool = True,
        initially_running: set[str] | None = None,
        fail_start_service: str | None = None,
        real_ready_wait: bool = False,
    ):
        old_specs = pandrator_runtime_specs(self.layout)
        supervisor = _ReleaseSupervisor(
            old_specs,
            self.database,
            fail_new_health=fail_new_health,
            fail_start_service=fail_start_service,
        )
        if initially_running is not None:
            supervisor.running = set(initially_running)
            supervisor.desired = set(initially_running)
        plan = self.application.release_plan(
            manifest,
            offline=True,
            start_after_activation=start_after_activation,
        )
        operation, created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=tuple(
                confirmation.key for confirmation in plan.confirmations
            ),
            idempotency_key=idempotency_key,
        )
        self.assertTrue(created)
        engine = OperationEngine(
            self.application.context,
            self.application.store,
            self.application.registry,
            supervisor=supervisor,
            task_handler=task_handler,
            fault_injector=fault_injector,
            release_authority=self.application.release_authority,
        )
        real_wait = release_tasks_module.wait_for_application_ready
        ready_patch = (
            mock.patch.object(
                release_tasks_module,
                "wait_for_application_ready",
                new=real_wait,
            )
            if real_ready_wait
            else mock.patch.object(
                release_tasks_module,
                "wait_for_application_ready",
                return_value=None,
            )
        )
        with ready_patch:
            engine._execute(operation.id)
        return (
            plan,
            self.application.store.get_operation(operation.id),
            supervisor,
        )

    @mock.patch.dict(os.environ, {"PANDRATOR_WORKER_COUNT": "2"})
    def test_release_quiesces_both_workers_before_migration_and_restores_actual_set(self):
        original_start = _ReleaseSupervisor.start
        observed = []

        def start(supervisor, service_id, **options):
            if service_id == "pandrator.api":
                observed.append(set(supervisor.running))
                self.assertFalse({"pandrator.worker", "pandrator.worker.2"} & supervisor.running)
            return original_start(supervisor, service_id, **options)

        with mock.patch.object(_ReleaseSupervisor, "start", autospec=True, side_effect=start):
            _plan, operation, supervisor = self._execute_manifest(
                self._prepare_manifest(), fail_new_health=False, idempotency_key="actual-worker-set",
                start_after_activation=False,
                initially_running={"pandrator.api", "pandrator.worker.2"},
            )
        self.assertEqual(operation.state, OperationState.SUCCEEDED)
        self.assertTrue(observed)
        self.assertEqual(supervisor.running, {"pandrator.api", "pandrator.worker.2"})

    @mock.patch.dict(os.environ, {"PANDRATOR_WORKER_COUNT": "2"})
    def test_failed_release_restores_secondary_without_starting_stopped_primary(self):
        _plan, operation, supervisor = self._execute_manifest(
            self._prepare_manifest(), fail_new_health=True, idempotency_key="rollback-worker-set",
            start_after_activation=False,
            initially_running={"pandrator.api", "pandrator.worker.2"},
        )
        self.assertEqual(operation.state, OperationState.FAILED)
        self.assertEqual(supervisor.running, {"pandrator.api", "pandrator.worker.2"})
        self.assertEqual(self._database_value(self.database), "old")

    @mock.patch.dict(os.environ, {"PANDRATOR_WORKER_COUNT": "2"})
    def test_legacy_single_worker_factory_remains_compatible(self):
        def single_worker(*args, **kwargs):
            return tuple(spec for spec in pandrator_runtime_specs(*args, **kwargs)
                         if spec.service_id != "pandrator.worker.2")

        with mock.patch("pandrator_manager.operations.release_tasks.pandrator_runtime_specs",
                        side_effect=single_worker):
            _plan, operation, supervisor = self._execute(fail_new_health=False)
        self.assertEqual(operation.state, OperationState.SUCCEEDED)
        self.assertEqual(supervisor.running, {"pandrator.api", "pandrator.worker"})

    def test_release_uses_worker_count_from_execution_context(self):
        self.application.context = replace(
            self.application.context, environment={"PANDRATOR_WORKER_COUNT": "1"}
        )
        with mock.patch.dict(os.environ, {"PANDRATOR_WORKER_COUNT": "2"}):
            _plan, operation, supervisor = self._execute(fail_new_health=False)
        self.assertEqual(operation.state, OperationState.SUCCEEDED)
        self.assertEqual(supervisor.running, {"pandrator.api", "pandrator.worker"})

    @mock.patch.dict(os.environ, {"PANDRATOR_WORKER_COUNT": "2"})
    def test_release_reports_mcp_dependency_without_starting_stopped_primary(self):
        original_factory = pandrator_runtime_specs

        def with_mcp(*args, **kwargs):
            return original_factory(*args, **{**kwargs, "mcp_supported": True})

        with (
            mock.patch(f"{__name__}.pandrator_runtime_specs", side_effect=with_mcp),
            mock.patch("pandrator_manager.operations.release_tasks.pandrator_runtime_specs",
                       side_effect=with_mcp),
        ):
            _plan, operation, supervisor = self._execute_manifest(
                self._prepare_manifest(), fail_new_health=False, idempotency_key="mcp-dependency",
                start_after_activation=False,
                initially_running={"pandrator.api", "pandrator.worker.2", "pandrator.mcp"},
            )
        self.assertEqual(operation.state, OperationState.SUCCEEDED)
        self.assertEqual(supervisor.running, {"pandrator.api", "pandrator.worker.2"})
        activation = next(record for record in self.application.store.operation_tasks(operation.id)
                          if record.task.kind == "activate_application_release")
        self.assertIn("primary worker was stopped", activation.result["mcp_error"])

    @staticmethod
    def _database_value(path: Path) -> str:
        with closing(sqlite3.connect(path)) as connection:
            return connection.execute("SELECT value FROM state").fetchone()[0]

    def test_release_handler_keeps_overrides_and_fresh_runtime_spec_binding(self):
        prior_calls: list[str] = []

        class ObservingHandler(FilesystemTaskHandler):
            @staticmethod
            def _prior(execution: OperationTaskContext, task_id: str) -> dict:
                prior_calls.append(task_id)
                return FilesystemTaskHandler._prior(execution, task_id)

        handler = ObservingHandler()
        for sequence, version in ((1, "1.0.0"), (2, "1.1.0")):
            with self.subTest(version=version):
                first_call = len(prior_calls)
                manifest = self._prepare_manifest(version=version, sequence=sequence)
                with mock.patch(
                    "pandrator_manager.operations.release_tasks.pandrator_runtime_specs",
                    wraps=pandrator_runtime_specs,
                ) as runtime_specs:
                    _plan, operation, _supervisor = self._execute_manifest(
                        manifest,
                        fail_new_health=False,
                        idempotency_key=f"fresh-specs-{sequence}",
                        task_handler=handler,
                    )

                self.assertEqual(operation.state, OperationState.SUCCEEDED)
                runtime_specs.assert_called_once_with(
                    self.layout,
                    exposure=load_network_configuration(
                        self.layout, environment=self.application.context.environment
                    ).application,
                    preferences={},
                )
                self.assertEqual(
                    prior_calls[first_call:],
                    ["release:download", "release:stage", "release:stop-application"],
                )
                accepted = self.application.store.accepted_release("pandrator")
                assert accepted is not None
                self.assertEqual(accepted["version"], version)
                self.assertEqual(accepted["sequence"], sequence)

    def test_signed_bundle_inspection_allows_backend_application_start(self):
        for sequence, application_root in enumerate(("app", "."), start=1):
            with self.subTest(application_root=application_root):
                version = f"1.{sequence}.0"
                manifest = self._prepare_manifest(
                    version=version,
                    sequence=sequence,
                    application_root=application_root,
                )
                _plan, operation, supervisor = self._execute_manifest(
                    manifest,
                    fail_new_health=False,
                    idempotency_key=f"inspection-{sequence}",
                )
                self.assertEqual(operation.state, OperationState.SUCCEEDED)
                definition = self.application.registry.definition("pandrator")
                inspection = self.application.registry.driver("pandrator").inspect(
                    self.application.context, definition, None
                )
                self.assertEqual(inspection.state, ComponentState.PRESENT)
                self.assertIsNone(inspection.installed_version)
                self.assertEqual(inspection.installed_revision, version)
                for service_id in tuple(supervisor.running):
                    supervisor.stop(service_id)
                secret = "s" * 43
                client = create_api(
                    self.application, supervisor, client_secret=secret
                ).test_client()
                response = client.post(
                    "/v1/application/start",
                    headers={
                        "Authorization": f"Bearer {secret}",
                        "Idempotency-Key": f"start-{sequence}",
                    },
                    json={},
                )
                self.assertEqual(response.status_code, 200, response.get_json())
                self.assertTrue(response.get_json()["installed"])
                self.assertEqual(response.get_json()["component_state"], "present")
                self.assertIn("pandrator.worker", supervisor.running)

    def test_release_activation_preserves_configured_application_exposure(self):
        profiles = (
            (EndpointExposure(port=8097), {}),
            (EndpointExposure(port=18197), {}),
            (
                EndpointExposure(
                    mode=AccessMode.HTTPS_PROXY,
                    bind_host="0.0.0.0",
                    port=18197,
                    public_url="https://pandrator.example",
                    trusted_hosts=("alias.example",),
                    proxy_hops=1,
                ),
                {},
            ),
            (EndpointExposure(port=8097), {"PANDRATOR_PORT": "18197"}),
        )
        executions = []
        for sequence, (exposure, environment) in enumerate(profiles, start=1):
            with self.subTest(exposure=exposure, environment=environment):
                save_network_configuration(
                    self.layout, NetworkConfiguration(application=exposure)
                )
                saved = self.layout.network_configuration.read_bytes()
                self.application.context = replace(
                    self.application.context, environment=environment
                )
                manifest = self._prepare_manifest(
                    version=f"1.{sequence}.0", sequence=sequence
                )
                plan, operation, supervisor = self._execute_manifest(
                    manifest,
                    fail_new_health=False,
                    idempotency_key=f"exposure-{sequence}",
                )
                self.assertEqual(operation.state, OperationState.SUCCEEDED)
                expected_exposure = load_network_configuration(
                    self.layout, environment=environment
                ).application
                expected = pandrator_runtime_specs(
                    self.layout, exposure=expected_exposure
                )
                api = next(spec for spec in expected if spec.service_id == "pandrator.api")
                self.assertEqual(supervisor.specs[api.service_id], api)
                execution = OperationTaskContext(
                    context=self.application.context,
                    store=self.application.store,
                    registry=self.application.registry,
                    supervisor=supervisor,
                    operation=operation,
                    plan=plan,
                    prior_results={},
                    cancellation=self.application.context.cancellation,
                )
                executions.append((execution, expected_exposure))
                self.assertEqual(self.layout.network_configuration.read_bytes(), saved)
        for execution, exposure in executions:
            # Rebuild after the final activation so only network policy differs.
            save_network_configuration(
                self.layout, NetworkConfiguration(application=exposure)
            )
            saved = self.layout.network_configuration.read_bytes()
            expected = pandrator_runtime_specs(self.layout, exposure=exposure)
            self.assertEqual(ReleaseTasks._release_runtime_specs(execution), expected)
            self.assertEqual(
                FilesystemTaskHandler._application_runtime_specs(execution, {}), expected
            )
            self.assertEqual(self.layout.network_configuration.read_bytes(), saved)

    def test_invalid_nested_bundle_metadata_does_not_use_foreign_markers(self):
        manifest = self._prepare_manifest()
        _plan, operation, _supervisor = self._execute_manifest(
            manifest, fail_new_health=False, idempotency_key="invalid-nested"
        )
        self.assertEqual(operation.state, OperationState.SUCCEEDED)
        slot = Path(json.loads(self.pointer.read_text(encoding="utf-8"))["path"])
        metadata_path = slot / "pandrator-release.json"
        valid_metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        foreign = self.layout.root / "foreign"
        for marker in ("pyproject.toml", "pandrator/web/cli.py"):
            path = foreign / marker
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture", encoding="utf-8")
        candidates = (
            "{malformed",
            json.dumps({**valid_metadata, "application_root": "../../../foreign"}),
        )
        definition = self.application.registry.definition("pandrator")
        for metadata in candidates:
            with self.subTest(metadata=metadata):
                metadata_path.write_text(metadata, encoding="utf-8")
                inspection = self.application.registry.driver("pandrator").inspect(
                    self.application.context, definition, None
                )
                self.assertEqual(inspection.state, ComponentState.ABSENT)
                self.assertEqual(inspection.evidence, ())

    def test_nested_bundle_symlink_does_not_use_foreign_markers(self):
        manifest = self._prepare_manifest()
        _plan, operation, _supervisor = self._execute_manifest(
            manifest, fail_new_health=False, idempotency_key="linked-nested"
        )
        self.assertEqual(operation.state, OperationState.SUCCEEDED)
        slot = Path(json.loads(self.pointer.read_text(encoding="utf-8"))["path"])
        foreign = self.layout.root / "foreign"
        for marker in ("pyproject.toml", "pandrator/web/cli.py"):
            path = foreign / marker
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("fixture", encoding="utf-8")
        try:
            (slot / "linked-app").symlink_to(foreign, target_is_directory=True)
        except (OSError, NotImplementedError) as error:
            if os.name != "nt":
                raise
            self.skipTest(f"Windows symbolic-link creation is unavailable: {error}")
        metadata_path = slot / "pandrator-release.json"
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        metadata["application_root"] = "linked-app"
        metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
        definition = self.application.registry.definition("pandrator")
        inspection = self.application.registry.driver("pandrator").inspect(
            self.application.context, definition, None
        )
        self.assertEqual(inspection.state, ComponentState.ABSENT)
        self.assertEqual(inspection.evidence, ())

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

    def test_success_atomically_accepts_release_slot_and_ownership(self):
        plan, operation, supervisor = self._execute(fail_new_health=False)
        self.assertEqual(operation.state, OperationState.SUCCEEDED)
        release = self.application.store.accepted_release("pandrator")
        assert release is not None
        self.assertEqual(release["version"], "1.0.0")
        self.assertEqual(release["sequence"], 1)
        self.assertEqual(
            release["manifest_digest"],
            plan.impacts["release"]["manifest_digest"],
        )
        pointer = json.loads(self.pointer.read_text(encoding="utf-8"))
        self.assertEqual(pointer["version"], "1.0.0")
        active = [
            slot
            for slot in self.application.store.release_slots("pandrator")
            if slot["active"]
        ]
        self.assertEqual(len(active), 1)
        self.assertTrue(active[0]["healthy"])
        ownership = self.application.store.owned_paths()
        self.assertTrue(
            any(
                item["owner_kind"] == "release" and item["owner_id"] == "pandrator"
                for item in ownership
            )
        )
        self.assertEqual(
            supervisor.specs["pandrator.api"].readiness.expected_json["version"],
            "1.0.0",
        )

    def test_application_release_reconciles_legacy_data_after_stopping_services(self):
        legacy_output = self.layout.root / "Pandrator" / "Outputs" / "Legacy Book"
        legacy_output.mkdir(parents=True)
        (legacy_output / "chapter.wav").write_bytes(b"legacy audio")

        plan, operation, _supervisor = self._execute(fail_new_health=False)

        self.assertEqual(operation.state, OperationState.SUCCEEDED)
        task_ids = [task.id for task in plan.tasks]
        self.assertLess(
            task_ids.index("release:stop-application"),
            task_ids.index("release:legacy-data"),
        )
        self.assertLess(
            task_ids.index("release:legacy-data"),
            task_ids.index("release:activate"),
        )
        self.assertEqual(
            (self.layout.data / "Outputs" / "Legacy Book" / "chapter.wav").read_bytes(),
            b"legacy audio",
        )
        self.assertTrue((legacy_output / "chapter.wav").is_file())

    def test_failed_new_health_restores_pointer_database_specs_and_services(self):
        _plan, operation, supervisor = self._execute(fail_new_health=True)
        self.assertEqual(operation.state, OperationState.FAILED)
        pointer = json.loads(self.pointer.read_text(encoding="utf-8"))
        self.assertEqual(pointer["version"], "0.9.0")
        self.assertEqual(self._database_value(self.database), "old")
        self.assertFalse((self.layout.app_versions / "1.0.0").exists())
        self.assertIsNone(self.application.store.accepted_release("pandrator"))
        self.assertEqual(
            supervisor.specs["pandrator.api"].readiness.expected_json,
            {},
        )
        self.assertEqual(
            supervisor.running,
            {"pandrator.api", "pandrator.worker"},
        )

    def _assert_activation_task_write_failure_rolls_back(self, *, fail_new_health):
        old_pointer = json.loads(self.pointer.read_text())
        old_source = (self.old_slot / "old.txt").read_bytes()
        store = self.application.store
        original_update = store.update_operation_task
        target = TaskState.FAILED if fail_new_health else TaskState.SUCCEEDED
        observed = []

        def fail_activation_write(operation_id, task_id, **kwargs):
            if task_id == "release:activate" and kwargs["state"] == target and not observed:
                self.assertEqual(json.loads(self.pointer.read_text())["version"], "1.0.0")
                journal = (
                    self.layout.staging / operation_id / "release" / "pandrator-activation.json"
                )
                self.assertTrue(journal.is_file())
                observed.append(operation_id)
                raise sqlite3.OperationalError("injected activation task journal write failure")
            return original_update(operation_id, task_id, **kwargs)

        with mock.patch.object(store, "update_operation_task", side_effect=fail_activation_write):
            _plan, operation, supervisor = self._execute(fail_new_health=fail_new_health)

        self.assertEqual(observed, [operation.id])
        self.assertEqual(operation.state, OperationState.FAILED)
        activation = next(
            task
            for task in store.operation_tasks(operation.id)
            if task.task.id == "release:activate"
        )
        self.assertEqual(activation.state, TaskState.ROLLED_BACK)
        self.assertEqual(json.loads(self.pointer.read_text()), old_pointer)
        self.assertEqual(self._database_value(self.database), "old")
        self.assertEqual((self.old_slot / "old.txt").read_bytes(), old_source)
        self.assertFalse((self.layout.app_versions / "1.0.0").exists())
        self.assertIsNone(store.accepted_release("pandrator"))
        self.assertEqual(store.configuration_revision(), 0)
        self.assertEqual(store.owned_paths(), [])
        self.assertEqual(operation.recovery["rollback_errors"], [])
        self.assertEqual(supervisor.specs["pandrator.api"].readiness.expected_json, {})
        self.assertEqual(supervisor.running, {"pandrator.api", "pandrator.worker"})

    def test_successful_activation_task_write_failure_rolls_back(self):
        self._assert_activation_task_write_failure_rolls_back(fail_new_health=False)

    def test_failed_activation_task_write_failure_rolls_back(self):
        self._assert_activation_task_write_failure_rolls_back(fail_new_health=True)

    def test_failed_library_upgrade_restores_the_old_release(self):
        server, thread = _start_health_server(
            lambda: {
                "status": "ok",
                "ready": False,
                "migration": "failed",
                "startup": {
                    "phase": "failed",
                    "error": "The library could not be upgraded.",
                },
            }
        )
        self.addCleanup(_stop_health_server, server, thread)
        save_network_configuration(
            self.layout,
            NetworkConfiguration(
                application=EndpointExposure(port=server.server_port)
            ),
        )
        with mock.patch.object(release_tasks_module, "READY_POLL_SECONDS", 0.01):
            _plan, operation, supervisor = self._execute_manifest(
                self._prepare_manifest(),
                fail_new_health=False,
                idempotency_key="failed-library-upgrade",
                real_ready_wait=True,
            )

        self.assertEqual(operation.state, OperationState.FAILED)
        self.assertIn("The library could not be upgraded.", operation.error_message or "")
        self.assertEqual(json.loads(self.pointer.read_text())["version"], "0.9.0")
        self.assertEqual(self._database_value(self.database), "old")
        self.assertFalse((self.layout.app_versions / "1.0.0").exists())
        self.assertIsNone(self.application.store.accepted_release("pandrator"))
        self.assertEqual(supervisor.specs["pandrator.api"].readiness.expected_json, {})
        self.assertEqual(supervisor.running, {"pandrator.api", "pandrator.worker"})

    def test_failure_after_upgrade_is_reported_and_new_release_stays(self):
        server, thread = _start_health_server(
            lambda: {"status": "ok", "ready": True, "migration": "complete"}
        )
        self.addCleanup(_stop_health_server, server, thread)
        save_network_configuration(
            self.layout,
            NetworkConfiguration(
                application=EndpointExposure(port=server.server_port)
            ),
        )
        with mock.patch.object(release_tasks_module, "READY_POLL_SECONDS", 0.01):
            _plan, operation, _supervisor = self._execute_manifest(
                self._prepare_manifest(),
                fail_new_health=False,
                idempotency_key="post-ready-failure",
                fail_start_service="pandrator.worker",
                real_ready_wait=True,
            )

        self.assertEqual(operation.state, OperationState.SUCCEEDED)
        self.assertIsNotNone(self.application.store.accepted_release("pandrator"))
        self.assertEqual(json.loads(self.pointer.read_text())["version"], "1.0.0")
        self.assertTrue((self.layout.app_versions / "1.0.0").is_dir())
        failed = operation.recovery.get("failed_start")
        self.assertIsInstance(failed, dict)
        self.assertIn("pandrator.worker could not start.", failed["message"])

    def test_an_upgrade_longer_than_fifteen_minutes_succeeds(self):
        polls = 0

        def responder():
            nonlocal polls
            polls += 1
            if polls <= 16:
                return {
                    "ready": False,
                    "startup": {
                        "phase": "migrating",
                        "step": f"revision-{polls}",
                        "step_index": polls,
                        "step_count": 16,
                    },
                }
            return {"ready": True}

        server, thread = _start_health_server(responder)
        self.addCleanup(_stop_health_server, server, thread)
        now = [0.0]

        def monotonic():
            return now[0]

        def sleep(seconds):
            now[0] += seconds

        reported = []
        execution = SimpleNamespace(
            check_cancelled=lambda: None,
            report_progress=lambda fraction, detail: reported.append((fraction, detail)),
        )
        spec = SimpleNamespace(
            readiness=SimpleNamespace(
                url=f"http://127.0.0.1:{server.server_port}/api/v1/health"
            )
        )

        release_tasks_module.wait_for_application_ready(
            execution,
            spec,
            progress_timeout_seconds=30 * 60,
            poll_seconds=60,
            monotonic=monotonic,
            sleep=sleep,
        )

        self.assertGreater(now[0], 15 * 60)
        self.assertTrue(
            any("step 1 of 16" in (detail or "") for _fraction, detail in reported)
        )

    def test_no_upgrade_progress_for_thirty_minutes_fails(self):
        now = [0.0]

        def monotonic():
            return now[0]

        def sleep(seconds):
            now[0] += seconds

        execution = SimpleNamespace(
            check_cancelled=lambda: None,
            report_progress=lambda _fraction, _detail: None,
        )
        spec = SimpleNamespace(readiness=SimpleNamespace(url="http://fixture/health"))
        with self.assertRaisesRegex(RuntimeError, "stopped reporting progress"):
            release_tasks_module.wait_for_application_ready(
                execution,
                spec,
                progress_timeout_seconds=30 * 60,
                poll_seconds=300,
                monotonic=monotonic,
                sleep=sleep,
                fetch=lambda _url: {
                    "ready": False,
                    "startup": {"phase": "migrating", "step": "revision-1"},
                },
            )
        self.assertGreaterEqual(now[0], 30 * 60)

    def test_a_health_answer_without_startup_counts_as_ready(self):
        clock = [0.0]
        sleeps = []

        def monotonic():
            return clock[0]

        def sleep(seconds):
            sleeps.append(seconds)
            clock[0] += seconds

        execution = SimpleNamespace(
            check_cancelled=lambda: None,
            report_progress=lambda _fraction, _detail: None,
        )
        spec = SimpleNamespace(readiness=SimpleNamespace(url="http://fixture/health"))
        release_tasks_module.wait_for_application_ready(
            execution,
            spec,
            progress_timeout_seconds=30 * 60,
            poll_seconds=60,
            monotonic=monotonic,
            sleep=sleep,
            fetch=lambda _url: {"status": "ok", "version": "0.21.0"},
        )
        self.assertEqual(sleeps, [])

    def test_rollback_activation_keeps_a_migrated_library(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE alembic_version (version_num TEXT)")
            connection.execute(
                "INSERT INTO alembic_version VALUES ('0099_old_revision')"
            )
            connection.commit()
        manifest_document = self._prepare_manifest()
        verified = self.application.release_authority.verify(manifest_document)
        staged = self.layout.staging / "rollback-migrated" / "release" / "bundle"
        staged.mkdir(parents=True)
        (staged / "old.txt").write_text("release", encoding="utf-8")
        slots = ReleaseSlotManager(self.layout, self.application.store)
        journal = slots.prepare_activation(
            verified.manifest,
            staged,
            operation_id="rollback-migrated",
            database=self.database,
        )
        self.assertEqual(journal["database_revision"], "0099_old_revision")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE alembic_version SET version_num = '0100_new_revision'"
            )
            connection.execute("UPDATE state SET value = 'migrated'")
            connection.commit()
        self.assertTrue(
            slots.activation_keeps_upgrade(
                operation_id="rollback-migrated",
                product="pandrator",
                result=journal,
            )
        )
        self.assertFalse(
            slots.rollback_activation(
                operation_id="rollback-migrated",
                product="pandrator",
                result=journal,
            )
        )
        self.assertEqual(json.loads(self.pointer.read_text())["version"], "1.0.0")
        self.assertEqual(self._database_value(self.database), "migrated")
        self.assertTrue((self.layout.app_versions / "1.0.0").is_dir())

    def test_missing_database_after_a_recorded_revision_restores_the_snapshot(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE alembic_version (version_num TEXT)")
            connection.execute(
                "INSERT INTO alembic_version VALUES ('0099_old_revision')"
            )
            connection.commit()
        manifest_document = self._prepare_manifest()
        verified = self.application.release_authority.verify(manifest_document)
        staged = self.layout.staging / "missing-database" / "release" / "bundle"
        staged.mkdir(parents=True)
        (staged / "old.txt").write_text("release", encoding="utf-8")
        slots = ReleaseSlotManager(self.layout, self.application.store)
        journal = slots.prepare_activation(
            verified.manifest,
            staged,
            operation_id="missing-database",
            database=self.database,
        )
        self.assertEqual(journal["database_revision"], "0099_old_revision")
        self.database.unlink()

        self.assertFalse(
            slots.activation_keeps_upgrade(
                operation_id="missing-database",
                product="pandrator",
                result=journal,
            )
        )
        self.assertTrue(
            slots.rollback_activation(
                operation_id="missing-database",
                product="pandrator",
                result=journal,
            )
        )
        self.assertEqual(self._database_value(self.database), "old")
        self.assertEqual(json.loads(self.pointer.read_text())["version"], "0.9.0")
        self.assertFalse((self.layout.app_versions / "1.0.0").exists())

    def test_activation_not_started_does_not_replace_service_specs_during_rollback(self):
        old_pointer = self.pointer.read_bytes()
        original_event = OperationEngine._event
        observed = []

        def fail_before_handler(engine, operation, event_type, payload, **kwargs):
            if event_type == "operation.task_started" and payload["task_id"] == "release:activate":
                observed.append(operation.id)
                raise sqlite3.OperationalError("injected task-start event failure")
            return original_event(engine, operation, event_type, payload, **kwargs)

        with (
            mock.patch.object(
                OperationEngine, "_event", autospec=True, side_effect=fail_before_handler
            ),
            mock.patch.object(_ReleaseSupervisor, "unregister", autospec=True) as unregister,
            mock.patch.object(_ReleaseSupervisor, "register", autospec=True) as register,
        ):
            _plan, operation, supervisor = self._execute(fail_new_health=False)

        self.assertEqual(observed, [operation.id])
        self.assertEqual(operation.state, OperationState.FAILED)
        unregister.assert_not_called()
        register.assert_not_called()
        self.assertEqual(self.pointer.read_bytes(), old_pointer)
        self.assertEqual(self._database_value(self.database), "old")
        self.assertFalse((self.layout.app_versions / "1.0.0").exists())
        self.assertEqual(supervisor.specs["pandrator.api"].readiness.expected_json, {})
        self.assertEqual(supervisor.running, {"pandrator.api", "pandrator.worker"})

    def test_failed_activation_rollback_retains_usable_journal_and_backup(self):
        old_pointer = json.loads(self.pointer.read_text())
        old_source = (self.old_slot / "old.txt").read_bytes()
        with mock.patch.object(
            ReleaseSlotManager,
            "rollback_activation",
            side_effect=RuntimeError("injected activation rollback failure"),
        ) as rollback:
            _plan, operation, _supervisor = self._execute(fail_new_health=True)

        rollback.assert_called_once()
        self.assertEqual(operation.state, OperationState.RECOVERY_REQUIRED)
        self.assertTrue(
            any(
                item["task_id"] == "release:activate"
                for item in operation.recovery["rollback_errors"]
            )
        )
        journal = self.layout.staging / operation.id / "release" / "pandrator-activation.json"
        backup = self.layout.backups / operation.id / "release" / "database.sqlite3"
        self.assertTrue(journal.is_file())
        self.assertTrue(backup.is_file())
        self.assertEqual(json.loads(journal.read_text())["previous_pointer"], old_pointer)
        self.assertEqual(self._database_value(backup), "old")
        self.assertEqual(self._database_value(self.database), "migrated")
        self.assertEqual((self.old_slot / "old.txt").read_bytes(), old_source)
        self.assertIsNone(self.application.store.accepted_release("pandrator"))
        self.assertEqual(self.application.store.configuration_revision(), 0)

        # Exercise the retained journal's real restoration path after the fault ends.
        ReleaseSlotManager(self.layout, self.application.store).rollback_activation(
            operation_id=operation.id,
            product="pandrator",
        )
        self.assertEqual(json.loads(self.pointer.read_text()), old_pointer)
        self.assertEqual(self._database_value(self.database), "old")
        self.assertFalse((self.layout.app_versions / "1.0.0").exists())
        self.assertTrue(journal.is_file())
        self.assertTrue(backup.is_file())

    def test_exact_signed_replay_is_a_no_mutation_plan(self):
        plan, operation, _supervisor = self._execute(fail_new_health=False)
        self.assertEqual(operation.state, OperationState.SUCCEEDED)
        accepted = self.application.store.accepted_release("pandrator")
        assert accepted is not None
        envelope = accepted["envelope"]
        replay = self.application.release_plan(
            envelope,
            expected_revision=self.application.store.configuration_revision(),
            persist=False,
        )
        self.assertEqual(replay.tasks, ())
        self.assertTrue(replay.impacts["release"]["exact_replay"])
        self.assertEqual(
            replay.impacts["release"]["manifest_digest"],
            plan.impacts["release"]["manifest_digest"],
        )

    def test_persisted_signed_rotation_authorizes_the_next_release(self):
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
        first_manifest = self._prepare_manifest(rotation=rotation)
        _first_plan, first, _ = self._execute_manifest(
            first_manifest,
            fail_new_health=False,
            idempotency_key="rotation-one",
        )
        self.assertEqual(first.state, OperationState.SUCCEEDED)

        second_manifest = self._prepare_manifest(
            private=next_private,
            key_id="next",
            version="1.1.0",
            sequence=2,
        )
        second_plan, second, _ = self._execute_manifest(
            second_manifest,
            fail_new_health=False,
            idempotency_key="rotation-two",
        )
        self.assertEqual(second.state, OperationState.SUCCEEDED)
        accepted = self.application.store.accepted_releases("pandrator")
        self.assertEqual(
            [(item["sequence"], item["version"]) for item in accepted],
            [(1, "1.0.0"), (2, "1.1.0")],
        )
        self.assertEqual(accepted[-1]["verified_key_ids"], ("next",))
        self.assertEqual(
            accepted[-1]["manifest_digest"],
            second_plan.impacts["release"]["manifest_digest"],
        )

    def test_release_plan_api_is_authenticated_typed_and_idempotent(self):
        manifest = self._prepare_manifest()
        supervisor = _ReleaseSupervisor(
            pandrator_runtime_specs(self.layout),
            self.database,
        )
        secret = "r" * 43
        self.application.instance_id = "release-api"
        client = create_api(
            self.application,
            supervisor,
            client_secret=secret,
        ).test_client()
        body = {
            "manifest": manifest,
            "offline": True,
            "start_after_activation": True,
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
            accepted_confirmations=tuple(
                confirmation.key for confirmation in plan.confirmations
            ),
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
                lambda execution, result: callbacks.append(
                    (execution.operation.id, result)
                )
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
            mock.patch.object(
                handoff_module, "LaunchedManagerProcess", return_value=launched
            ),
            mock.patch.object(handoff_module, "_wait_for_new_manager"),
            mock.patch.object(
                handoff_module.subprocess, "Popen", return_value=process
            ) as start,
        ):
            descriptor = handoff_module.handoff_descriptor_path(
                self.layout, operation.id
            )
            handoff_module.ManagerHandoffCoordinator(
                self.layout, shutdown_callback=mock.Mock()
            )(None, {"handoff_descriptor": str(descriptor)})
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
            mock.patch.object(
                daemon, "installed_component_runtime_specs", return_value=()
            ),
            mock.patch.object(daemon.signal, "signal"),
            mock.patch.object(daemon.logging, "basicConfig"),
            mock.patch.object(
                daemon, "RotatingFileHandler", return_value=logging.NullHandler()
            ),
            mock.patch.object(daemon, "_refresh_launcher_and_entry"),
            mock.patch.object(daemon, "cleanup_manager_helpers"),
            mock.patch.object(daemon, "autostart_adapter"),
            mock.patch.object(daemon, "_renew_launcher_and_tray"),
            mock.patch.object(daemon, "tidy_kept_downloads"),
        ]
        if not real_application:
            contexts.extend(
                [
                    mock.patch.object(
                        daemon, "create_application", return_value=self.application
                    ),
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
        set_aside = handoff_module.set_aside_handoff_descriptor(
            self.layout, operation.id
        )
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
            mock.patch.object(
                handoff_module, "LaunchedManagerProcess", return_value=launched
            ),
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
            handoff_module.set_aside_handoff_descriptor(
                self.layout, operation.id
            ).is_file()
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
            mock.patch.object(
                handoff_module, "LaunchedManagerProcess", return_value=launched
            ),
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
            mock.patch.object(
                handoff_module, "_restart_previous_manager", restart
            ),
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
            mock.patch.object(
                handoff_module, "LaunchedManagerProcess", return_value=launched
            ),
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
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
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
            slots_module._restore_sqlite(
                self.layout.backups / "missing.sqlite3", live
            )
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
        child = subprocess.Popen(
            [sys.executable, "-c", script, str(source), str(marker)]
        )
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
        self.assertFalse(
            destination.with_name(f"{destination.name}.part").exists()
        )

    def test_pending_handoff_with_nobody_alive_runs_the_helper_again(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        with mock.patch.object(daemon, "run_handoff", return_value=0) as helper:
            self.assertEqual(daemon.run_daemon(self.layout.workspace), 0)
        helper.assert_called_once_with(self.layout.workspace, operation.id)
        self.assertEqual(pending_handoffs(self.layout), (operation.id,))

    def test_pending_handoff_with_live_helper_runs_handoff_as_before(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        lock = handoff_module.handoff_descriptor_path(
            self.layout, operation.id
        ).with_suffix(".lock")
        lock.write_text(
            json.dumps(
                {"pid": os.getpid(), "create_time": psutil.Process().create_time()}
            ),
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
                handoff_module.set_aside_handoff_descriptor(
                    self.layout, operation.id
                ).is_file()
            )
            reason = handoff_module.set_aside_handoff_reason(
                self.layout, operation.id
            ).read_text(encoding="utf-8")
            self.assertIn("state: failed", reason)

    def test_start_restores_old_manager_database_migrated_by_newer_manager(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        backup = (
            self.layout.backups
            / operation.id
            / "manager-handoff"
            / "manager.sqlite3"
        )
        self.assertTrue(
            handoff_module._snapshot_sqlite(self.layout.database, backup)
        )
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
            handoff_module.set_aside_handoff_descriptor(
                self.layout, operation.id
            ).is_file()
        )
        restored = ManagerStore(self.layout.database)
        self.assertEqual(restored.schema_version(), 6)
        with closing(sqlite3.connect(self.layout.database)) as connection:
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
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
            envelope.payload.model_copy(
                update={"previous_pointer": previous}
            ).model_dump(mode="json"),
            handoff_module.read_client_secret(self.layout.credential),
        )
        backup = (
            self.layout.backups
            / operation.id
            / "manager-handoff"
            / "manager.sqlite3"
        )
        self.assertTrue(
            handoff_module._snapshot_sqlite(self.layout.database, backup)
        )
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
        lock = handoff_module.handoff_descriptor_path(
            self.layout, operation.id
        ).with_suffix(".lock")
        lock.write_text(
            json.dumps({"pid": 999_999, "create_time": 1.0}),
            encoding="ascii",
        )
        self.assertFalse(
            handoff_module._handoff_helper_alive(self.layout, operation.id)
        )
        self.assertTrue(
            handoff_module.manager_handoff_is_waiting(self.layout, operation.id)
        )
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
        self.layout.descriptor.write_text(
            descriptor.model_dump_json(), encoding="utf-8"
        )
        with mock.patch.object(daemon, "run_handoff", return_value=0) as helper:
            result = daemon._resolve_manager_handoff(self.layout, operation.id)
        self.assertEqual(result, 0)
        helper.assert_not_called()

    def test_waiting_operation_is_read_without_migrating_the_database(self):
        _plan, operation = self._prepare_pending_manager_handoff()
        real_connect = sqlite3.connect
        with (
            mock.patch.object(handoff_module, "ManagerStore", side_effect=AssertionError("must not open the store")),
            mock.patch.object(
                handoff_module.sqlite3,
                "connect",
                wraps=real_connect,
            ) as connect,
        ):
            self.assertTrue(
                handoff_module.handoff_operation_waiting(self.layout, operation.id)
            )
            self.assertIn("mode=ro", connect.call_args.args[0])
            with (
                mock.patch.object(client_module.subprocess, "Popen") as popen,
                mock.patch.object(client_module.threading, "Thread"),
            ):
                ManagerClient.start_daemon(self.layout.workspace)
        self.assertIn(
            "pandrator_manager.releases.handoff", popen.call_args.args[0]
        )

    def test_unreadable_database_is_not_a_waiting_operation(self):
        with mock.patch.object(
            handoff_module.sqlite3,
            "connect",
            side_effect=sqlite3.OperationalError("unable to open database file"),
        ):
            self.assertFalse(
                handoff_module.handoff_operation_waiting(self.layout, "operation-one")
            )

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

    def test_wait_fails_at_once_when_the_service_process_ended_without_a_restart(self):
        clock = [0.0]
        execution = SimpleNamespace(
            check_cancelled=lambda: None,
            report_progress=lambda _fraction, _detail: None,
            supervisor=SimpleNamespace(
                service_process_status=lambda _service_id: "ended"
            ),
        )
        spec = SimpleNamespace(
            service_id="pandrator.api",
            readiness=SimpleNamespace(url="http://fixture/health"),
        )
        with self.assertRaisesRegex(
            RuntimeError, "process ended while it was upgrading"
        ):
            release_tasks_module.wait_for_application_ready(
                execution,
                spec,
                progress_timeout_seconds=30 * 60,
                poll_seconds=60,
                monotonic=lambda: clock[0],
                sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
                fetch=lambda _url: None,
            )
        self.assertEqual(clock[0], 0.0)

    def test_ended_process_from_snapshot_without_status_method_is_detected(self):
        clock = [0.0]
        execution = SimpleNamespace(
            check_cancelled=lambda: None,
            report_progress=lambda _fraction, _detail: None,
            supervisor=SimpleNamespace(
                snapshot=lambda: [
                    ManagedService(
                        id="pandrator.api",
                        component_id="pandrator",
                        service_key="pandrator.api",
                        desired_running=True,
                        process=None,
                        health=HealthResult(
                            state=HealthState.FAILED,
                            service_id="pandrator.api",
                        ),
                    )
                ]
            ),
        )
        spec = SimpleNamespace(
            service_id="pandrator.api",
            readiness=SimpleNamespace(url="http://fixture/health"),
        )
        with self.assertRaisesRegex(
            RuntimeError, "process ended while it was upgrading"
        ):
            release_tasks_module.wait_for_application_ready(
                execution,
                spec,
                progress_timeout_seconds=30 * 60,
                poll_seconds=60,
                monotonic=lambda: clock[0],
                sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
                fetch=lambda _url: None,
            )
        self.assertEqual(clock[0], 0.0)

    def test_an_unanswered_health_request_alone_does_not_fail_the_wait(self):
        calls = [0]
        clock = [0.0]

        def fetch(_url):
            calls[0] += 1
            if calls[0] <= 3:
                return None
            return {"ready": True}

        execution = SimpleNamespace(
            check_cancelled=lambda: None,
            report_progress=lambda _fraction, _detail: None,
            supervisor=SimpleNamespace(
                service_process_status=lambda _service_id: "running"
            ),
        )
        spec = SimpleNamespace(
            service_id="pandrator.api",
            readiness=SimpleNamespace(url="http://fixture/health"),
        )
        release_tasks_module.wait_for_application_ready(
            execution,
            spec,
            progress_timeout_seconds=30 * 60,
            poll_seconds=60,
            monotonic=lambda: clock[0],
            sleep=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
            fetch=fetch,
        )
        self.assertEqual(calls[0], 4)
        self.assertEqual(clock[0], 180.0)

    def test_cancel_after_library_upgrade_is_ignored_and_operation_succeeds(self):
        server, thread = _start_health_server(
            lambda: {"status": "ok", "ready": True, "migration": "complete"}
        )
        self.addCleanup(_stop_health_server, server, thread)
        save_network_configuration(
            self.layout,
            NetworkConfiguration(
                application=EndpointExposure(port=server.server_port)
            ),
        )
        original_start = _ReleaseSupervisor.start
        cancelled = []

        def start_and_cancel(supervisor, service_id, **options):
            if service_id == "pandrator.worker":
                for active in self.application.store.list_operations(
                    active_only=True
                ):
                    self.application.store.request_cancellation(active.id)
                    cancelled.append(active.id)
            return original_start(supervisor, service_id, **options)

        with (
            mock.patch.object(
                _ReleaseSupervisor,
                "start",
                autospec=True,
                side_effect=start_and_cancel,
            ),
            mock.patch.object(release_tasks_module, "READY_POLL_SECONDS", 0.01),
        ):
            _plan, operation, _supervisor = self._execute_manifest(
                self._prepare_manifest(),
                fail_new_health=False,
                idempotency_key="cancel-after-upgrade",
                real_ready_wait=True,
            )

        self.assertTrue(cancelled)
        self.assertEqual(operation.state, OperationState.SUCCEEDED)
        self.assertIsNotNone(self.application.store.accepted_release("pandrator"))
        self.assertEqual(json.loads(self.pointer.read_text())["version"], "1.0.0")

    def test_cancel_during_library_upgrade_takes_effect(self):
        requested = []

        def responder():
            if not requested:
                for active in self.application.store.list_operations(
                    active_only=True
                ):
                    self.application.store.request_cancellation(active.id)
                    requested.append(active.id)
            return {
                "status": "ok",
                "ready": False,
                "migration": "running",
                "startup": {"phase": "migrating", "step": "revision-1"},
            }

        server, thread = _start_health_server(responder)
        self.addCleanup(_stop_health_server, server, thread)
        save_network_configuration(
            self.layout,
            NetworkConfiguration(
                application=EndpointExposure(port=server.server_port)
            ),
        )
        with mock.patch.object(release_tasks_module, "READY_POLL_SECONDS", 0.01):
            _plan, operation, _supervisor = self._execute_manifest(
                self._prepare_manifest(),
                fail_new_health=False,
                idempotency_key="cancel-during-upgrade",
                real_ready_wait=True,
            )

        self.assertTrue(requested)
        self.assertEqual(operation.state, OperationState.CANCELLED)
        self.assertEqual(json.loads(self.pointer.read_text())["version"], "0.9.0")
        self.assertFalse((self.layout.app_versions / "1.0.0").exists())
        self.assertIsNone(self.application.store.accepted_release("pandrator"))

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
            mock.patch.object(
                handoff_module.subprocess, "Popen", return_value=process
            ) as launched,
        ):
            handoff_module.ManagerHandoffCoordinator(
                self.layout, shutdown_callback=shutdown
            )(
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
            mock.patch.object(
                handoff_module.subprocess, "Popen", return_value=process
            ) as launched,
            self.assertLogs(
                "pandrator_manager.releases.handoff", level="WARNING"
            ) as logged,
        ):
            handoff_module.ManagerHandoffCoordinator(
                self.layout, shutdown_callback=mock.Mock()
            )(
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
            mock.patch.object(
                handoff_module.subprocess, "Popen", return_value=process
            ) as launched,
        ):
            handoff_module.ManagerHandoffCoordinator(
                self.layout, shutdown_callback=mock.Mock()
            )(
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

    def test_rollback_after_a_migrated_upgrade_keeps_reconciled_legacy_data(self):
        legacy = self.layout.root / "Pandrator" / "Outputs" / "Legacy Book"
        legacy.mkdir(parents=True)
        (legacy / "chapter.wav").write_bytes(b"legacy audio")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE alembic_version (version_num TEXT)")
            connection.execute(
                "INSERT INTO alembic_version VALUES ('0099_old_revision')"
            )
            connection.commit()
        copied = self.layout.data / "Outputs" / "Legacy Book" / "chapter.wav"

        def migrate_on_activation(_operation, task, _result):
            if task.kind == "activate_application_release":
                with closing(sqlite3.connect(self.database)) as connection:
                    connection.execute(
                        "UPDATE alembic_version SET version_num = '0100_new_revision'"
                    )
                    connection.commit()

        with mock.patch.object(
            OperationEngine,
            "_commit_success",
            side_effect=RuntimeError("failure after activation"),
        ):
            _plan, operation, _supervisor = self._execute_manifest(
                self._prepare_manifest(),
                fail_new_health=False,
                idempotency_key="keep-reconciled-data",
                fault_injector=migrate_on_activation,
            )

        self.assertEqual(operation.state, OperationState.FAILED)
        self.assertEqual(copied.read_bytes(), b"legacy audio")
        self.assertEqual(json.loads(self.pointer.read_text())["version"], "1.0.0")
        self.assertEqual(self._database_value(self.database), "old")
        with closing(sqlite3.connect(self.database)) as connection:
            self.assertEqual(
                connection.execute("SELECT version_num FROM alembic_version").fetchone(),
                ("0100_new_revision",),
            )

    def test_an_update_does_not_count_legacy_data_that_was_already_copied(self):
        legacy = self.layout.root / "Pandrator" / "Outputs" / "Legacy Book"
        legacy.mkdir(parents=True)
        (legacy / "chapter.wav").write_bytes(b"legacy audio" * 100)
        size = (legacy / "chapter.wav").stat().st_size
        before = self._plan()
        before_reconcile = next(
            task for task in before.tasks if task.id == "release:legacy-data"
        )
        self.assertEqual(before_reconcile.estimated_disk_bytes, size)
        reconcile_legacy_data(self.layout)
        after = self._plan()
        after_reconcile = next(
            task for task in after.tasks if task.id == "release:legacy-data"
        )
        self.assertEqual(after_reconcile.estimated_disk_bytes, 0)
        self.assertEqual(
            after.estimated_disk_bytes,
            before.estimated_disk_bytes - size,
        )

    def test_a_plan_counts_a_same_size_copy_without_reading_contents(self):
        legacy = self.layout.root / "Pandrator" / "Outputs" / "Legacy Book"
        legacy.mkdir(parents=True)
        payload = b"legacy audio" * 100
        (legacy / "chapter.wav").write_bytes(payload)
        copy = self.layout.data / "Outputs" / "Legacy Book" / "chapter.wav"
        copy.parent.mkdir(parents=True)
        copy.write_bytes(b"x" * len(payload))
        with mock.patch(
            "pandrator_manager.legacy_data._digest",
            side_effect=AssertionError("a plan read file contents"),
        ):
            plan = self._plan()
        reconcile = next(
            task for task in plan.tasks if task.id == "release:legacy-data"
        )
        self.assertEqual(0, reconcile.estimated_disk_bytes)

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
                    {"service": "pandrator-manager", "version": payload.version,
                     "instance_id": instance_id}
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
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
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
                handoff_module._wait_for_new_manager(self.layout, payload, secret, owner, timeout=0.1)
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
