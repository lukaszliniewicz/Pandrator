import hashlib
import json
import os
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import psutil
import requests

from pandrator_manager import __version__, tray
from pandrator_manager.api import create_api
from pandrator_manager.api.app import _scoped_recovery_cookie_name
from pandrator_manager.application import create_application
from pandrator_manager.application_runtime import ApplicationRuntime, browser_handoff_url
from pandrator_manager.auth import (
    RecoverySessionManager,
    derive_browser_session_keys,
)
from pandrator_manager.autostart import LinuxSystemdAutostart, WindowsAutostart
from pandrator_manager.client import ManagerClient
from pandrator_manager.daemon import ManagerAlreadyRunning, ManagerInstanceLock
from pandrator_manager.launcher_runtime import LauncherRuntime
from pandrator_manager.models import (
    API_VERSION,
    ComponentState,
    DesiredComponentState,
    HealthProbeSpec,
    ManagedProcessSpec,
    OperationKind,
    OperationState,
    ProcessIdentity,
    RestartPolicy,
)
from pandrator_manager.network import EndpointExposure
from pandrator_manager.supervisor import ProcessSupervisor
from pandrator_manager.supervisor import runtime as supervisor_runtime
from pandrator_manager.supervisor.runtime import _RuntimeProcess
from pandrator_manager.tray import (
    TrayApplication,
    configure_tray_autostart,
    stop_tray_background,
    tray_available,
)


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


def fake_http_spec(
    directory: str,
    *,
    port: int,
    bad_marker: Path | None = None,
    restart: RestartPolicy | None = None,
):
    marker_expression = repr(str(bad_marker)) if bad_marker else "''"
    code = f"""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
bad_marker = Path({marker_expression}) if {bool(bad_marker)!r} else None
class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/health':
            self.send_response(404); self.end_headers(); return
        service = 'wrong' if bad_marker is not None and bad_marker.exists() else 'fake-service'
        payload = json.dumps({{'status':'ok','service':service,'protocol_version':'v1'}}).encode()
        self.send_response(200)
        self.send_header('Content-Type','application/json')
        self.send_header('Content-Length',str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
    def log_message(self, *_args):
        pass
HTTPServer(('127.0.0.1',{port}), Handler).serve_forever()
"""
    return ManagedProcessSpec(
        service_id="fake.service",
        component_id="fake",
        label="Fake service",
        executable=sys.executable,
        arguments=("-c", code),
        cwd=directory,
        ports=(port,),
        readiness=HealthProbeSpec(
            kind="http",
            url=f"http://127.0.0.1:{port}/health",
            expected_service="fake-service",
            expected_protocol="v1",
            timeout_seconds=1,
        ),
        startup_timeout_seconds=30,
        shutdown_timeout_seconds=3,
        restart=restart or RestartPolicy(maximum_restarts=1),
    )


def launcher_release_path(child_pid_path: Path) -> Path:
    return child_pid_path.with_name("launcher.release")


def release_launcher(child_pid_path: Path) -> None:
    launcher_release_path(child_pid_path).write_text("", encoding="ascii")


def escaped_child_spec(directory: str, child_pid_path: Path) -> ManagedProcessSpec:
    code = f"""
import subprocess
import sys
import time
from pathlib import Path
child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
Path({str(child_pid_path)!r}).write_text(str(child.pid), encoding='ascii')
release = Path({str(launcher_release_path(child_pid_path))!r})
deadline = time.monotonic() + 60
while not release.exists() and time.monotonic() < deadline:
    time.sleep(0.05)
"""
    # The launcher exits when the test releases it, not on a timer: one gone
    # before the supervisor's first readiness check counts as a failed start,
    # and Windows CI was slow enough to outlast fixed sleeps of 0.5 and 2 s.
    return ManagedProcessSpec(
        service_id="escaped.child",
        component_id="fake",
        label="Escaped child service",
        executable=sys.executable,
        arguments=("-c", code),
        cwd=directory,
        readiness=HealthProbeSpec(kind="none"),
        startup_timeout_seconds=30,
        shutdown_timeout_seconds=1,
        restart=RestartPolicy(
            maximum_restarts=0,
            base_backoff_seconds=0,
            maximum_backoff_seconds=0,
        ),
    )


def exec_transition_spec(directory: str, *, port: int) -> ManagedProcessSpec:
    original = fake_http_spec(directory, port=port)
    server_code = original.arguments[-1]
    bash = shutil.which("bash")
    if bash is None:
        raise unittest.SkipTest("The exec-transition regression requires bash.")
    return original.model_copy(
        update={
            "service_id": "exec.transition",
            "label": "Exec transition service",
            "executable": bash,
            "arguments": (
                "-c",
                (f"sleep 0.3; exec {shlex.quote(sys.executable)} -c {shlex.quote(server_code)}"),
            ),
        }
    )


def wait_for_process_exit(pid: int, *, timeout_seconds: float = 5) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            process = psutil.Process(pid)
            if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.05)
    return False


class SupervisorIntegrationTests(unittest.TestCase):
    def _cleanup_owned_test_process(self, supervisor, runtime, process, service_id):
        try:
            if service_id in supervisor._runtime:
                supervisor.stop(service_id)
        finally:
            if process.poll() is None:
                process.kill()
            self.assertIsNotNone(process.wait(timeout=5))
            if runtime.log_handle is not None:
                runtime.log_handle.close()
                runtime.log_handle = None

    def test_legacy_process_identity_payload_remains_valid(self):
        identity = ProcessIdentity.model_validate(
            {
                "pid": 123,
                "create_time": 1.0,
                "executable": sys.executable,
                "manager_instance_id": "legacy-manager",
            }
        )
        self.assertIsNone(identity.ownership_token)
        self.assertIsNone(identity.process_group_id)
        self.assertIsNone(identity.session_id)

    def test_owned_service_starts_reports_identity_and_stops(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
                monitor_interval_seconds=0.1,
            )
            spec = fake_http_spec(directory, port=free_port())
            supervisor.register(spec)
            service = supervisor.start(spec.service_id)
            pid = service.process.pid
            try:
                self.assertTrue(psutil.pid_exists(pid))
                self.assertEqual(service.health.state.value, "healthy")
                self.assertEqual(service.process.manager_instance_id, "manager-test")
                persisted = application.store.list_services()[0]
                self.assertEqual(persisted.process.pid, pid)
            finally:
                supervisor.stop(spec.service_id)
            self.assertFalse(psutil.pid_exists(pid))

    def test_unowned_port_conflict_is_reported_and_listener_is_not_killed(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
        ):
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            application = create_application(directory)
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
            )
            spec = fake_http_spec(directory, port=port)
            supervisor.register(spec)
            with self.assertRaisesRegex(RuntimeError, "unrecognized process"):
                supervisor.start(spec.service_id)
            self.assertEqual(listener.getsockname()[1], port)

    def test_stop_removes_token_owned_child_processes(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            child_pid_path = Path(directory) / "child.pid"
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
            )
            spec = escaped_child_spec(directory, child_pid_path)
            supervisor.register(spec)
            service = supervisor.start(spec.service_id)
            deadline = time.monotonic() + 3
            while not child_pid_path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(child_pid_path.exists())
            child_pid = int(child_pid_path.read_text(encoding="ascii"))
            try:
                self.assertEqual(
                    psutil.Process(child_pid).environ().get("PANDRATOR_PROCESS_OWNERSHIP_TOKEN"),
                    service.process.ownership_token,
                )
            finally:
                supervisor.stop(spec.service_id)
            self.assertTrue(wait_for_process_exit(child_pid))

    def test_monitor_cleans_token_owned_child_after_launcher_exits(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            child_pid_path = Path(directory) / "child.pid"
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
            )
            spec = escaped_child_spec(directory, child_pid_path)
            supervisor.register(spec)
            service = supervisor.start(spec.service_id)
            launcher_pid = service.process.pid
            release_launcher(child_pid_path)
            deadline = time.monotonic() + 3
            while not child_pid_path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(child_pid_path.exists())
            self.assertTrue(wait_for_process_exit(launcher_pid))
            child_pid = int(child_pid_path.read_text(encoding="ascii"))
            try:
                supervisor.monitor_once()
                self.assertTrue(wait_for_process_exit(child_pid))
                self.assertNotIn(spec.service_id, supervisor._runtime)
            finally:
                if spec.service_id in supervisor._runtime:
                    supervisor.stop(spec.service_id)

    def test_new_manager_adopts_and_stops_token_owned_orphaned_family(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            child_pid_path = Path(directory) / "child.pid"
            spec = escaped_child_spec(directory, child_pid_path)
            first = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-one",
            )
            first.register(spec)
            started = first.start(spec.service_id)
            launcher_pid = started.process.pid
            release_launcher(child_pid_path)
            deadline = time.monotonic() + 3
            while not child_pid_path.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(child_pid_path.exists())
            self.assertTrue(wait_for_process_exit(launcher_pid))
            child_pid = int(child_pid_path.read_text(encoding="ascii"))
            unrelated = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            first.shutdown(stop_children=False)
            second = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-two",
            )
            try:
                second.register(spec)
                self.assertIn(spec.service_id, second._runtime)
                self.assertEqual(
                    second._runtime[spec.service_id].identity.ownership_token,
                    started.process.ownership_token,
                )
                second.stop(spec.service_id)
                self.assertTrue(wait_for_process_exit(child_pid))
                self.assertIsNone(unrelated.poll())
            finally:
                if spec.service_id in second._runtime:
                    second.stop(spec.service_id)
                if unrelated.poll() is None:
                    unrelated.terminate()
                    unrelated.wait(timeout=5)

    def test_health_probe_rejects_expected_json_mismatch(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
            )
            original = fake_http_spec(directory, port=free_port())
            spec = original.model_copy(
                update={
                    "readiness": original.readiness.model_copy(
                        update={"expected_json": {"ready": True}}
                    ),
                    "startup_timeout_seconds": 0.5,
                }
            )
            supervisor.register(spec)
            with self.assertRaisesRegex(
                RuntimeError, "did not answer within 0.5 seconds of its start"
            ):
                supervisor.start(spec.service_id)
            self.assertIsNone(supervisor.snapshot()[0].process)

    def test_a_service_that_ends_during_startup_is_not_called_slow(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
            )
            # It ends once it has been identified, never before.
            identified = Path(directory) / "identified"
            wait_then_end = (
                "import pathlib, time\n"
                f"while not pathlib.Path({str(identified)!r}).exists(): time.sleep(0.01)\n"
                "raise SystemExit(3)"
            )
            spec = fake_http_spec(directory, port=free_port()).model_copy(
                update={
                    "executable": sys.executable,
                    "arguments": ("-c", wait_then_end),
                    "startup_timeout_seconds": 30,
                }
            )
            supervisor.register(spec)
            capture = supervisor_runtime.capture_identity

            def capture_then_release(*args, **kwargs):
                identity = capture(*args, **kwargs)
                identified.touch()
                return identity

            with (
                mock.patch.object(supervisor_runtime, "capture_identity", capture_then_release),
                self.assertRaisesRegex(
                    RuntimeError, r"stopped during its start \(exit code 3\)"
                ) as raised,
            ):
                supervisor.start(spec.service_id)
            self.assertNotIn("timeout", str(raised.exception))

    def test_live_unhealthy_service_restarts_with_backoff_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            bad_marker = Path(directory) / "unhealthy"
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
            )
            spec = fake_http_spec(
                directory,
                port=free_port(),
                bad_marker=bad_marker,
                restart=RestartPolicy(
                    maximum_restarts=2,
                    base_backoff_seconds=0,
                    maximum_backoff_seconds=0,
                    health_failure_threshold=1,
                    stable_after_seconds=60,
                ),
            )
            supervisor.register(spec)
            original = supervisor.start(spec.service_id)
            original_pid = original.process.pid
            try:
                bad_marker.write_text("", encoding="utf-8")
                supervisor.monitor_once()
                self.assertFalse(psutil.pid_exists(original_pid))
                bad_marker.unlink()
                supervisor.monitor_once()
                restarted = supervisor.snapshot()[0]
                self.assertNotEqual(restarted.process.pid, original_pid)
                self.assertEqual(restarted.restart_count, 1)
            finally:
                supervisor.stop(spec.service_id)

    def test_stop_refuses_reused_or_tampered_process_identity(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
            )
            spec = fake_http_spec(directory, port=free_port())
            supervisor.register(spec)
            supervisor.start(spec.service_id)
            runtime = supervisor._runtime[spec.service_id]
            original_identity = runtime.identity
            runtime.identity = ProcessIdentity(
                pid=original_identity.pid,
                create_time=1.0,
                executable=original_identity.executable,
                manager_instance_id=original_identity.manager_instance_id,
            )
            try:
                with self.assertRaisesRegex(RuntimeError, "unverifiable PID"):
                    supervisor.stop(spec.service_id)
                self.assertTrue(psutil.pid_exists(original_identity.pid))
            finally:
                runtime.identity = original_identity
                supervisor._runtime[spec.service_id] = runtime
                supervisor.stop(spec.service_id)

    @unittest.skipUnless(
        os.name != "nt" and shutil.which("bash"),
        "The exec-transition regression requires POSIX bash.",
    )
    def test_token_proven_exec_transition_survives_monitor_adoption_and_stop(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            port = free_port()
            spec = exec_transition_spec(directory, port=port)
            first = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-one",
            )
            first.register(spec)
            started = first.start(spec.service_id)
            pid = started.process.pid
            try:
                self.assertNotEqual(
                    os.path.realpath(started.process.executable),
                    os.path.realpath(spec.executable),
                )
                first.monitor_once()
                self.assertNotIn(spec.service_id, first._pending)
                self.assertEqual(first._runtime[spec.service_id].identity.pid, pid)

                # Simulate a pre-transition durable record written by an
                # older Manager: the live root has exec'd, but the persisted
                # executable is still the shell launcher.
                persisted = application.store.list_services()[0]
                persisted.process = persisted.process.model_copy(
                    update={"executable": spec.executable}
                )
                application.store.save_service(persisted)
                first.shutdown(stop_children=False)

                second = ProcessSupervisor(
                    application.context,
                    application.store,
                    manager_instance_id="manager-two",
                )
                try:
                    second.register(spec)
                    self.assertIn(spec.service_id, second._runtime)
                    adopted = second._runtime[spec.service_id].identity
                    self.assertEqual(adopted.pid, pid)
                    self.assertNotEqual(
                        os.path.realpath(adopted.executable),
                        os.path.realpath(spec.executable),
                    )
                    # Exercise the stop path while the durable/runtime
                    # identity still resembles the pre-exec shell record.
                    second._runtime[spec.service_id].identity = adopted.model_copy(
                        update={"executable": spec.executable}
                    )
                    second.stop(spec.service_id)
                    self.assertTrue(wait_for_process_exit(pid))
                    self.assertTrue(second._port_available(port))
                finally:
                    if spec.service_id in second._runtime:
                        second.stop(spec.service_id)
            finally:
                if spec.service_id in first._runtime:
                    first.stop(spec.service_id)

    def test_monitor_refuses_identity_mismatch_without_ownership_token(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
            )
            spec = fake_http_spec(directory, port=free_port())
            supervisor.register(spec)
            service = supervisor.start(spec.service_id)
            runtime = supervisor._runtime[spec.service_id]
            original_identity = runtime.identity
            runtime.identity = original_identity.model_copy(
                update={
                    "executable": "/definitely/not-the-managed-executable",
                    "ownership_token": None,
                }
            )
            try:
                supervisor.monitor_once()
                self.assertIn(spec.service_id, supervisor._runtime)
                self.assertNotIn(spec.service_id, supervisor._pending)
                self.assertTrue(psutil.pid_exists(service.process.pid))
            finally:
                runtime.identity = original_identity
                supervisor._runtime[spec.service_id] = runtime
                supervisor.stop(spec.service_id)

    def test_stop_retains_runtime_when_identity_cannot_be_proven(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
            )
            spec = fake_http_spec(directory, port=free_port())
            supervisor.register(spec)
            service = supervisor.start(spec.service_id)
            runtime = supervisor._runtime[spec.service_id]
            original_identity = runtime.identity
            runtime.identity = original_identity.model_copy(
                update={
                    "executable": "/definitely/not-the-managed-executable",
                    "ownership_token": None,
                }
            )
            try:
                with self.assertRaisesRegex(
                    RuntimeError,
                    "Refusing to stop unverifiable PID",
                ):
                    supervisor.stop(spec.service_id)
                self.assertIs(supervisor._runtime[spec.service_id], runtime)
                self.assertTrue(psutil.pid_exists(service.process.pid))
            finally:
                runtime.identity = original_identity
                supervisor.stop(spec.service_id)

    def test_stop_retains_runtime_when_exit_cannot_be_confirmed(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
            )
            spec = fake_http_spec(directory, port=free_port())
            supervisor.register(spec)
            supervisor.start(spec.service_id)
            runtime = supervisor._runtime[spec.service_id]
            process = runtime.process
            log_handle = runtime.log_handle
            persisted_identity = application.store.list_services()[0].process
            self.assertIsNotNone(process)
            self.assertIsNotNone(log_handle)

            try:
                with (
                    mock.patch.object(supervisor, "_cleanup_owned_family"),
                    mock.patch.object(
                        process,
                        "wait",
                        side_effect=subprocess.TimeoutExpired(
                            cmd=process.args,
                            timeout=5,
                        ),
                    ),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "Could not confirm exit of managed PID",
                    ) as failure:
                        supervisor.stop(spec.service_id)

                self.assertIsInstance(failure.exception.__cause__, subprocess.TimeoutExpired)
                self.assertIs(supervisor._runtime[spec.service_id], runtime)
                self.assertIs(runtime.log_handle, log_handle)
                self.assertFalse(log_handle.closed)
                self.assertNotIn(spec.service_id, supervisor._pending)
                self.assertEqual(
                    application.store.list_services()[0].process,
                    persisted_identity,
                )
            finally:
                self._cleanup_owned_test_process(
                    supervisor,
                    runtime,
                    process,
                    spec.service_id,
                )

    def test_monitor_retains_runtime_when_exit_cannot_be_confirmed(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            supervisor = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-test",
            )
            bad_marker = Path(directory) / "unhealthy"
            spec = fake_http_spec(
                directory,
                port=free_port(),
                bad_marker=bad_marker,
                restart=RestartPolicy(
                    maximum_restarts=1,
                    base_backoff_seconds=0,
                    maximum_backoff_seconds=0,
                    health_failure_threshold=1,
                ),
            )
            supervisor.register(spec)
            supervisor.start(spec.service_id)
            runtime = supervisor._runtime[spec.service_id]
            process = runtime.process
            log_handle = runtime.log_handle
            persisted_identity = application.store.list_services()[0].process
            self.assertIsNotNone(process)
            self.assertIsNotNone(log_handle)
            bad_marker.write_text("", encoding="utf-8")

            try:
                with (
                    mock.patch.object(supervisor, "_cleanup_owned_family"),
                    mock.patch.object(
                        process,
                        "wait",
                        side_effect=subprocess.TimeoutExpired(
                            cmd=process.args,
                            timeout=5,
                        ),
                    ),
                ):
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "Could not confirm exit of managed PID",
                    ) as failure:
                        supervisor.monitor_once()

                self.assertIsInstance(failure.exception.__cause__, subprocess.TimeoutExpired)
                self.assertIs(supervisor._runtime[spec.service_id], runtime)
                self.assertIs(runtime.log_handle, log_handle)
                self.assertFalse(log_handle.closed)
                self.assertNotIn(spec.service_id, supervisor._pending)
                self.assertEqual(
                    application.store.list_services()[0].process,
                    persisted_identity,
                )
            finally:
                self._cleanup_owned_test_process(
                    supervisor,
                    runtime,
                    process,
                    spec.service_id,
                )

    def test_new_manager_instance_adopts_a_surviving_owned_service(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            spec = fake_http_spec(directory, port=free_port())
            first = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-one",
            )
            first.register(spec)
            initial = first.start(spec.service_id)
            pid = initial.process.pid
            first.shutdown(stop_children=False)
            second = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-two",
            )
            try:
                second.register(spec)
                adopted = second.snapshot()[0]
                self.assertEqual(adopted.process.pid, pid)
                self.assertEqual(
                    adopted.process.manager_instance_id,
                    "manager-two",
                )
                self.assertTrue(psutil.pid_exists(pid))
            finally:
                second.stop(spec.service_id)
            self.assertFalse(psutil.pid_exists(pid))

    def test_new_manager_restores_a_persisted_desired_service_that_exited(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            spec = fake_http_spec(directory, port=free_port())
            first = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-one",
            )
            first.register(spec)
            original = first.start(spec.service_id)
            original_pid = original.process.pid
            first.stop(spec.service_id)
            desired = application.store.list_services()[0]
            desired.desired_running = True
            application.store.save_service(desired)

            second = ProcessSupervisor(
                application.context,
                application.store,
                manager_instance_id="manager-two",
            )
            second.register(spec)
            try:
                self.assertEqual(second.restore_desired(), {})
                restored = second.snapshot()[0]
                self.assertTrue(restored.desired_running)
                self.assertIsNotNone(restored.process)
                self.assertNotEqual(restored.process.pid, original_pid)
            finally:
                second.stop(spec.service_id)


class RecoverySessionManagerTests(unittest.TestCase):
    def test_transient_and_remembered_expiry_are_enforced_and_sliding(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            now = [1_000.0]
            sessions = RecoverySessionManager(
                store=application.store,
                token_ttl_seconds=10,
                session_ttl_seconds=60,
                remembered_idle_ttl_seconds=120,
                remembered_absolute_ttl_seconds=300,
                touch_interval_seconds=30,
                clock=lambda: now[0],
            )

            transient = sessions.exchange(
                sessions.mint_launch_token(),
                remember=False,
            )
            self.assertIsNotNone(transient)
            now[0] += 61
            self.assertIsNone(sessions.authenticate(transient.session_id))

            now[0] = 2_000
            remembered = sessions.exchange(
                sessions.mint_launch_token(),
                remember=True,
            )
            self.assertIsNotNone(remembered)
            now[0] = 2_100
            touched = sessions.authenticate(remembered.session_id)
            self.assertIsNotNone(touched)
            self.assertEqual(2_220, touched.expires_at)
            now[0] = 2_210
            self.assertIsNotNone(sessions.authenticate(remembered.session_id))
            now[0] = 2_301
            self.assertIsNone(sessions.authenticate(remembered.session_id))

    def test_foreign_security_context_does_not_delete_session(self):
        with tempfile.TemporaryDirectory() as directory:
            application = create_application(directory)
            source = RecoverySessionManager(
                store=application.store,
                security_context="source",
            )
            foreign = RecoverySessionManager(
                store=application.store,
                security_context="foreign",
            )
            session = source.exchange(source.mint_launch_token())
            self.assertIsNotNone(session)

            with mock.patch.object(foreign, "_prune"):
                self.assertIsNone(foreign.authenticate(session.session_id))
            self.assertIsNotNone(source.authenticate(session.session_id))


class ApiContractTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.application = create_application(self.temporary.name)
        self.application.instance_id = "api-test"
        self.supervisor = ProcessSupervisor(
            self.application.context,
            self.application.store,
            manager_instance_id="api-test",
        )
        self.secret = "s" * 43
        self.sessions = RecoverySessionManager(store=self.application.store)
        self.api = create_api(
            self.application,
            self.supervisor,
            client_secret=self.secret,
            recovery_sessions=self.sessions,
        )
        self.client = self.api.test_client()
        self.auth = {"Authorization": f"Bearer {self.secret}"}

    def tearDown(self):
        self.temporary.cleanup()

    def test_loopback_host_and_bearer_boundaries(self):
        self.assertEqual(self.client.get("/v1/status").status_code, 401)
        self.assertEqual(
            self.client.get("/v1/status", headers=self.auth).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                "/v1/status",
                headers={**self.auth, "Host": "attacker.example"},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                "/v1/status",
                headers=self.auth,
                environ_base={"REMOTE_ADDR": "10.0.0.20"},
            ).status_code,
            403,
        )

    def test_the_assistant_command_holds_no_key_and_says_why_it_is_not_ready(self):
        self.assertEqual(401, self.client.get("/v1/automation/assistant-command").status_code)
        payload = self.client.get("/v1/automation/assistant-command", headers=self.auth).get_json()
        self.assertEqual({"server_name", "command", "args", "ready", "reason"}, set(payload))
        self.assertEqual("pandrator", payload["server_name"])
        self.assertEqual("mcp-stdio", payload["args"][-1])
        self.assertIs(False, payload["ready"])
        self.assertIn("Pandrator", payload["reason"])

        # A packaged Manager is started by its launcher; its own file takes no arguments of Python.
        with mock.patch.object(sys, "frozen", True, create=True):
            packaged = self.client.get("/v1/automation/assistant-command", headers=self.auth)
        self.assertIs(False, packaged.get_json()["ready"])
        self.assertIn("launcher is missing", packaged.get_json()["reason"])

        document = self.client.get("/v1/openapi.json", headers=self.auth).get_json()
        operation = document["paths"]["/v1/automation/assistant-command"]["get"]
        self.assertIn({"managerAutomationBearer": ["manager.read"]}, operation["security"])
        undoing = document["paths"]["/v1/operations/{operation_id}/finish-undo"]["post"]
        self.assertIn("202", undoing["responses"])
        self.assertNotIn("200", undoing["responses"])

    def test_the_component_list_is_sent_again_only_when_it_has_changed(self):
        first = self.client.get("/v1/components", headers=self.auth)
        tag = first.headers["ETag"]
        again = self.client.get("/v1/components", headers={**self.auth, "If-None-Match": tag})
        self.assertEqual((304, b""), (again.status_code, again.data))
        self.assertEqual(tag, again.headers["ETag"])
        # Without the tag, as an older page or tray asks, everything comes.
        self.assertEqual(200, self.client.get("/v1/components", headers=self.auth).status_code)

        identifier = first.get_json()["items"][0]["definition"]["id"]
        self.application.store.save_component(
            self.application.inspect_component(identifier),
            desired=DesiredComponentState(present=True),
        )
        changed = self.client.get("/v1/components", headers={**self.auth, "If-None-Match": tag})
        self.assertEqual(200, changed.status_code)
        self.assertNotEqual(tag, changed.headers["ETag"])

    def test_a_menu_gets_the_components_without_their_models(self):
        full = self.client.get("/v1/components", headers=self.auth)
        with mock.patch("pandrator_manager.application.detect_compute") as probe:
            short = self.client.get("/v1/components?summary=1", headers=self.auth)
        probe.assert_not_called()
        self.assertEqual(200, short.status_code)
        pairs = [
            (item["definition"]["id"], item["inspection"]["state"])
            for item in full.get_json()["items"]
        ]
        self.assertEqual(
            pairs,
            [
                (item["definition"]["id"], item["inspection"]["state"])
                for item in short.get_json()["items"]
            ],
        )
        self.assertNotIn(b"model_info", short.data)
        self.assertLess(len(short.data) * 50, len(full.data))

    def test_authenticated_inventory_has_exact_contract_and_openapi_scope(self):
        components = [{"definition": {"id": "fixture"}}]
        with (
            mock.patch.object(
                self.application,
                "list_components",
                return_value=components,
            ),
            mock.patch.object(self.supervisor, "snapshot", return_value=[]),
        ):
            response = self.client.get("/v1/inventory", headers=self.auth)
        self.assertEqual(200, response.status_code)
        payload = response.get_json()
        self.assertEqual(
            {"health", "status", "components", "services"},
            set(payload),
        )
        self.assertEqual(
            {
                "status": "ok",
                "service": "pandrator-manager",
                "protocol_version": API_VERSION,
                "version": __version__,
                "instance_id": "api-test",
            },
            payload["health"],
        )
        self.assertIsInstance(payload["status"], dict)
        self.assertEqual(components, payload["components"])
        self.assertEqual([], payload["services"])

        document = self.client.get(
            "/v1/openapi.json",
            headers=self.auth,
        ).get_json()
        operation = document["paths"]["/v1/inventory"]["get"]
        self.assertEqual("getManagerInventory", operation["operationId"])
        self.assertIn(
            {"managerAutomationBearer": ["manager.read"]},
            operation["security"],
        )

    def test_planning_and_recovery_do_not_wait_for_a_running_start(self):
        started = threading.Event()
        release = threading.Event()

        def hold_start(_runtime):
            started.set()
            self.assertTrue(release.wait(120))
            return {}

        body = {
            "kind": "install",
            "desired": {"silero": DesiredComponentState().model_dump(mode="json")},
        }
        with (
            mock.patch.object(ApplicationRuntime, "start", hold_start),
            # A graphics card of this computer that answers late is not what is measured.
            mock.patch("pandrator_manager.components.host._rocm_report", return_value=""),
        ):
            starting = threading.Thread(
                target=lambda: self.client.post(
                    "/v1/application/start",
                    headers={**self.auth, "Idempotency-Key": "start-that-waits"},
                    json={},
                ),
                daemon=True,
            )
            starting.start()
            self.addCleanup(release.set)
            self.addCleanup(starting.join, 10)
            self.assertTrue(started.wait(30))
            began = time.monotonic()
            plan = self.client.post(
                "/v1/plans",
                headers={**self.auth, "Idempotency-Key": "plan-while-starting"},
                json=body,
            )
            recovery = self.client.post(
                "/v1/recovery-sessions",
                headers={**self.auth, "Idempotency-Key": "recovery-while-starting"},
                json={},
            )
            revoke = self.client.delete(
                "/v1/automation/clients/" + str(uuid.uuid4()),
                headers={**self.auth, "Idempotency-Key": "revoke-while-starting"},
            )
            elapsed = time.monotonic() - began
            release.set()
            starting.join(30)
        self.assertEqual(201, plan.status_code)
        self.assertEqual(200, recovery.status_code)
        self.assertEqual(404, revoke.status_code)
        self.assertLess(elapsed, 2.0)

    def test_two_plan_requests_with_one_key_are_served_one_after_the_other(self):
        body = {
            "kind": "install",
            "desired": {"silero": DesiredComponentState().model_dump(mode="json")},
        }
        entered = threading.Event()
        release = threading.Event()
        calls: list[dict] = []
        original = self.application.plan

        def slow_plan(**kwargs):
            calls.append(kwargs)
            entered.set()
            self.assertTrue(release.wait(120))
            return original(**kwargs)

        answers: list[tuple[int, dict]] = []
        with mock.patch.object(self.application, "plan", side_effect=slow_plan):

            def post():
                response = self.api.test_client().post(
                    "/v1/plans",
                    headers={**self.auth, "Idempotency-Key": "same-plan-key"},
                    json=body,
                )
                answers.append((response.status_code, response.get_json()))

            self.addCleanup(release.set)
            first = threading.Thread(target=post, daemon=True)
            first.start()
            self.addCleanup(first.join, 10)
            self.assertTrue(entered.wait(30))
            second = threading.Thread(target=post, daemon=True)
            second.start()
            self.addCleanup(second.join, 10)
            time.sleep(0.2)
            release.set()
            first.join(30)
            second.join(30)

        self.assertEqual(len(calls), 1)
        self.assertEqual([201, 201], sorted(code for code, _ in answers))
        self.assertEqual(answers[0][1]["id"], answers[1][1]["id"])

    def test_one_key_is_not_run_in_two_lock_groups_at_once(self):
        body = {
            "kind": "install",
            "desired": {"silero": DesiredComponentState().model_dump(mode="json")},
        }
        entered = threading.Event()
        release = threading.Event()
        start_calls: list[str] = []
        from pandrator_manager.application_runtime import ApplicationRuntime

        original_plan = self.application.plan
        original_start = ApplicationRuntime.start

        def slow_plan(**kwargs):
            entered.set()
            self.assertTrue(release.wait(120))
            return original_plan(**kwargs)

        def counted_start(runtime):
            start_calls.append("called")
            return original_start(runtime)

        answers: list[tuple[str, int, dict]] = []
        with (
            mock.patch.object(self.application, "plan", side_effect=slow_plan),
            mock.patch.object(ApplicationRuntime, "start", counted_start),
        ):

            def post(path, payload):
                response = self.api.test_client().post(
                    path,
                    headers={**self.auth, "Idempotency-Key": "one-key"},
                    json=payload,
                )
                answers.append((path, response.status_code, response.get_json()))

            self.addCleanup(release.set)
            first = threading.Thread(target=post, args=("/v1/plans", body), daemon=True)
            first.start()
            self.addCleanup(first.join, 10)
            self.assertTrue(entered.wait(30))
            post("/v1/application/start", {})
            second = threading.Thread(target=post, args=("/v1/plans", body), daemon=True)
            second.start()
            self.addCleanup(second.join, 10)
            time.sleep(0.2)
            release.set()
            first.join(30)
            second.join(30)

        self.assertEqual(start_calls, [])
        refused = next(item for item in answers if item[0] == "/v1/application/start")
        self.assertEqual(refused[1], 409)
        self.assertEqual(
            refused[2]["error"]["message"],
            "Idempotency key was already used for a different request.",
        )
        plans = [item for item in answers if item[0] == "/v1/plans"]
        self.assertEqual([item[1] for item in plans], [201, 201])
        self.assertEqual(plans[0][2]["id"], plans[1][2]["id"])

    def test_plans_and_operations_are_exact_and_idempotent(self):
        body = {
            "kind": "install",
            "desired": {"silero": DesiredComponentState().model_dump(mode="json")},
        }
        self.assertEqual(
            self.client.post("/v1/plans", headers=self.auth, json=body).status_code,
            400,
        )
        plan_headers = {**self.auth, "Idempotency-Key": "plan-key"}
        first = self.client.post("/v1/plans", headers=plan_headers, json=body)
        repeated = self.client.post("/v1/plans", headers=plan_headers, json=body)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(first.get_json()["id"], repeated.get_json()["id"])
        changed = self.client.post(
            "/v1/plans",
            headers=plan_headers,
            json={
                "kind": "install",
                "desired": {"xtts": DesiredComponentState().model_dump(mode="json")},
            },
        )
        self.assertEqual(changed.status_code, 409)

        plan = first.get_json()
        operation_body = {
            "plan_id": plan["id"],
            "plan_digest": plan["digest"],
            "accepted_confirmations": [],
        }
        operation_headers = {**self.auth, "Idempotency-Key": "operation-key"}
        operation = self.client.post(
            "/v1/operations",
            headers=operation_headers,
            json=operation_body,
        )
        operation_repeat = self.client.post(
            "/v1/operations",
            headers=operation_headers,
            json=operation_body,
        )
        self.assertEqual(operation.status_code, 202)
        self.assertEqual(
            operation.get_json()["id"],
            operation_repeat.get_json()["id"],
        )

    def test_plan_validation_errors_are_400_and_unexpected_errors_stay_500(self):
        invalid_model_selections = (
            [],
            ["../model"],
            ["qwen3_tts_1_7b_base_q8_0"] * 2,
            ["unsupported-model"],
        )
        for index, model_ids in enumerate(invalid_model_selections):
            with self.subTest(model_ids=model_ids):
                response = self.client.post(
                    "/v1/plans",
                    headers={
                        **self.auth,
                        "Idempotency-Key": f"plan-validation-{index}",
                    },
                    json={
                        "kind": "install",
                        "desired": {
                            "audio_cpp": {
                                "compute": "cpu",
                                "options": {"models": model_ids},
                            }
                        },
                    },
                )
                self.assertEqual(400, response.status_code)
                error = response.get_json()["error"]
                self.assertEqual("validation_error", error["code"])
                expected = (
                    "Unknown model: unsupported-model."
                    if model_ids == ["unsupported-model"]
                    else "audio.cpp"
                )
                self.assertIn(expected, error["message"])

        # An update that carries no option at all must not answer 500 with an
        # internal error: the resolver's refusal names the missing selection.
        missing_options = self.client.post(
            "/v1/plans",
            headers={
                **self.auth,
                "Idempotency-Key": "plan-validation-missing-options",
            },
            json={
                "kind": "update",
                "desired": {"audio_cpp": {"compute": "cpu", "options": {}}},
            },
        )
        self.assertEqual(400, missing_options.status_code)
        missing_error = missing_options.get_json()["error"]
        self.assertEqual("validation_error", missing_error["code"])
        self.assertIn("audio.cpp", missing_error["message"])
        self.assertIn("options.models", missing_error["message"])

        invalid_compute = self.client.post(
            "/v1/plans",
            headers={
                **self.auth,
                "Idempotency-Key": "plan-validation-compute",
            },
            json={
                "kind": "install",
                "desired": {"silero": {"compute": "unsupported"}},
            },
        )
        self.assertEqual(400, invalid_compute.status_code)
        self.assertEqual(
            "validation_error",
            invalid_compute.get_json()["error"]["code"],
        )
        self.assertIn("desired.silero.compute", invalid_compute.get_json()["error"]["message"])

        with mock.patch.object(
            self.application,
            "plan",
            side_effect=RuntimeError("unexpected plan failure"),
        ):
            response = self.client.post(
                "/v1/plans",
                headers={
                    **self.auth,
                    "Idempotency-Key": "plan-unexpected-failure",
                },
                json={
                    "kind": "install",
                    "desired": {"silero": DesiredComponentState().model_dump(mode="json")},
                },
            )
        self.assertEqual(500, response.status_code)
        self.assertEqual("internal_error", response.get_json()["error"]["code"])

        audio_cpp_driver = self.application.planner.registry.driver("audio_cpp")
        with mock.patch.object(
            audio_cpp_driver,
            "plan_install",
            side_effect=ValueError("unexpected driver failure"),
        ):
            response = self.client.post(
                "/v1/plans",
                headers={
                    **self.auth,
                    "Idempotency-Key": "plan-driver-unexpected-value-error",
                },
                json={
                    "kind": "install",
                    "desired": {
                        "audio_cpp": {
                            "compute": "cpu",
                            "options": {"models": ["qwen3_tts_1_7b_base_q8_0"]},
                        }
                    },
                },
            )
        self.assertEqual(500, response.status_code)
        self.assertEqual("internal_error", response.get_json()["error"]["code"])

    def test_runtime_action_rejects_during_maintenance_without_supervisor_call(self):
        self.application.lifecycle_lock = threading.Lock()
        self.application.lifecycle_lock.acquire()
        self.addCleanup(self.application.lifecycle_lock.release)
        with mock.patch.object(self.supervisor, "snapshot") as snapshot:
            response = self.client.post(
                "/v1/runtime/start",
                headers={
                    **self.auth,
                    "Idempotency-Key": "runtime-maintenance-conflict",
                },
                json={"service_ids": ["fake.service"]},
            )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.get_json()["error"]["code"],
            "maintenance_in_progress",
        )
        snapshot.assert_not_called()

    def test_runtime_action_rejects_handoff_pending_operation_without_lock(self):
        plan = self.application.plan(
            kind=OperationKind.INSTALL,
            desired={},
        )
        operation, created = self.application.submit_operation(
            plan_id=plan.id,
            plan_digest=plan.digest,
            accepted_confirmations=(),
            idempotency_key="handoff-pending-operation",
        )
        self.assertTrue(created)
        operation.state = OperationState.HANDOFF_PENDING
        self.application.store.update_operation(operation)

        with mock.patch.object(self.supervisor, "snapshot") as snapshot:
            response = self.client.post(
                "/v1/runtime/start",
                headers={
                    **self.auth,
                    "Idempotency-Key": "runtime-handoff-conflict",
                },
                json={"service_ids": ["fake.service"]},
            )

        self.assertEqual(response.status_code, 409)
        error = response.get_json()["error"]
        self.assertEqual(error["code"], "maintenance_in_progress")
        self.assertEqual(
            error["details"]["active_operation_id"],
            operation.id,
        )
        self.assertEqual(
            error["details"]["active_operation_state"],
            OperationState.HANDOFF_PENDING.value,
        )
        snapshot.assert_not_called()

    def test_recovery_token_is_single_use_and_cookie_auth_needs_csrf_for_writes(self):
        response = self.client.post(
            "/v1/recovery-sessions",
            headers={**self.auth, "Idempotency-Key": "recovery-key"},
            json={},
        )
        recovery_url = response.get_json()["url"]
        token = parse_qs(urlsplit(recovery_url).fragment)["token"][0]
        exchange = self.client.post(
            "/v1/recovery/exchange",
            json={"token": token},
            headers={"Origin": "http://localhost"},
        )
        self.assertEqual(exchange.status_code, 200)
        exchanged_csrf = exchange.get_json()["csrf_token"]
        with closing(sqlite3.connect(self.application.context.layout.database)) as database:
            stored = database.execute(
                "SELECT 1 FROM api_idempotency WHERE idempotency_key=?",
                ("recovery-key",),
            ).fetchone()
        self.assertIsNone(stored)
        document = self.client.get("/v1/openapi.json", headers=self.auth).get_json()
        scheme = document["components"]["securitySchemes"]["managerBrowserSession"]
        self.assertIsNotNone(self.client.get_cookie(scheme["name"]))
        resumed = self.client.get("/v1/session")
        self.assertEqual(resumed.status_code, 200)
        self.assertEqual(exchanged_csrf, resumed.get_json()["csrf_token"])
        self.assertEqual(1, resumed.get_json()["active_session_count"])
        csrf = resumed.get_json()["csrf_token"]
        self.assertEqual(self.client.get("/v1/status").status_code, 200)
        self.assertEqual(
            self.client.post("/v1/plans", json={}).status_code,
            401,
        )
        self.assertNotEqual(
            self.client.post(
                "/v1/plans",
                json={},
                headers={
                    "X-CSRF-Token": csrf,
                    "Idempotency-Key": str(uuid.uuid4()),
                },
            ).status_code,
            401,
        )
        self.assertEqual(
            self.client.post(
                "/v1/recovery/exchange",
                json={"token": token},
                headers={"Origin": "http://localhost"},
            ).status_code,
            401,
        )

    def test_recovery_assets_are_external_and_served_with_strict_headers(self):
        response = self.client.get("/recovery")
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertIn('src="/recovery/app.js"', html)
        self.assertNotIn("<script>", html)
        self.assertIn('role="tablist"', html)
        self.assertIn('id="tab-install"', html)
        self.assertIn('id="tab-maintenance"', html)
        self.assertIn('id="tab-activity"', html)
        self.assertIn('id="application-state"', html)
        self.assertIn('id="open-software-maintenance"', html)
        self.assertIn('id="mcp-summary"', html)
        self.assertIn('id="mcp-action"', html)
        self.assertIn('aria-controls="software-maintenance"', html)
        self.assertIn('id="software-maintenance"', html)
        self.assertEqual(html.count('class="panel maintenance-overview"'), 1)
        self.assertIn('id="pandrator-maintenance-title"', html)
        self.assertIn('id="manager-maintenance-title"', html)
        self.assertIn('id="selection-bar"', html)
        self.assertIn('class="health-indicator"', html)
        self.assertNotIn("application-mark", html)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        policy = response.headers["Content-Security-Policy"]
        self.assertIn("script-src 'self'", policy)
        self.assertNotIn("'unsafe-inline'", policy)
        self.assertEqual(response.headers["X-Frame-Options"], "DENY")
        script = self.client.get("/recovery/app.js")
        self.addCleanup(script.close)
        self.assertEqual(script.status_code, 200)
        source = script.get_data(as_text=True)
        self.assertIn("Detected components", source)
        self.assertIn("Authorization required", source)
        self.assertIn('fetch("/v1/session"', source)
        self.assertIn("Browser remembered", source)
        self.assertIn("buildComponentDetails", source)
        self.assertIn("function openSoftwareMaintenance()", source)
        self.assertIn("function renderMcpAccess()", source)
        self.assertIn('runtime("pandrator.mcp", action)', source)
        self.assertIn("if (nodes.detailsBuilt) return", source)
        self.assertIn('component.definition.id !== "pandrator"', source)
        self.assertIn('"voice_design"', source)
        self.assertIn('"emotion_steering"', source)
        self.assertIn('"/v1/diagnostics/bundle"', source)
        request_script = self.client.get("/recovery/request.js")
        self.addCleanup(request_script.close)
        self.assertEqual(request_script.status_code, 200)
        request_source = request_script.get_data(as_text=True)
        self.assertIn('typeof crypto.randomUUID === "function"', request_source)
        self.assertIn("crypto.getRandomValues", request_source)
        operations_script = self.client.get("/recovery/operations.js")
        self.addCleanup(operations_script.close)
        self.assertEqual(operations_script.status_code, 200)
        self.assertIn("operation.error_message", operations_script.get_data(as_text=True))
        self.assertIn("Copy issue summary", html)
        self.assertIn("Save a report for support", html)
        self.assertNotIn('"gpu_required", "GPU required"', source)
        self.assertIn("sectionState", source)
        self.assertNotIn("makeCapabilityChips", source)
        stylesheet = self.client.get("/recovery/styles.css")
        self.addCleanup(stylesheet.close)
        self.assertEqual(stylesheet.status_code, 200)
        css = stylesheet.get_data(as_text=True)
        self.assertIn(".manager-tabs", css)
        self.assertIn(".maintenance-product-grid", css)
        self.assertIn(".selection-bar", css)
        self.assertIn(".engine-chevron", css)
        self.assertIn("grid-template-columns: minmax(0, 1fr);", css)
        self.assertNotIn(".compact-chips", css)
        self.assertNotIn(".detail-box", css)

    def test_legacy_application_launch_falls_back_to_owner_login(self):
        legacy = mock.Mock(status_code=405)
        self.assertEqual(
            browser_handoff_url(
                legacy,
                "http://192.168.1.164:8097",
            ),
            "http://192.168.1.164:8097/",
        )
        current = mock.Mock(status_code=200)
        current.json.return_value = {"token": "one-use-token"}
        self.assertEqual(
            browser_handoff_url(
                current,
                "https://pandrator.example/",
            ),
            "https://pandrator.example/#bootstrap=one-use-token",
        )

    def test_application_launch_uses_the_browser_bootstrap_endpoint(self):
        api_service = mock.Mock(
            id="pandrator.api",
            process=mock.Mock(),
            endpoint="http://127.0.0.1:8097",
        )
        api_service.health.state.value = "healthy"
        api_service.model_dump.return_value = {"id": "pandrator.api"}
        worker_service = mock.Mock(
            id="pandrator.worker",
            process=mock.Mock(),
        )
        worker_service.model_dump.return_value = {"id": "pandrator.worker"}
        mcp_service = mock.Mock(
            id="pandrator.mcp",
            process=mock.Mock(),
            endpoint="http://127.0.0.1:8099",
        )
        mcp_service.health.state.value = "healthy"
        mcp_service.model_dump.return_value = {"id": "pandrator.mcp"}
        handoff = mock.Mock(status_code=200)
        handoff.json.return_value = {"token": "browser-token"}

        with (
            mock.patch.object(
                self.application,
                "inspect_component",
                return_value=SimpleNamespace(state=ComponentState.PRESENT),
            ),
            mock.patch.object(
                self.supervisor,
                "snapshot",
                return_value=[api_service, mcp_service, worker_service],
            ),
            mock.patch("pandrator_manager.application_runtime.requests.Session") as session_factory,
        ):
            outbound = session_factory.return_value.__enter__.return_value
            outbound.post.return_value = handoff
            response = self.client.post(
                "/v1/application/launch",
                headers={
                    **self.auth,
                    "Idempotency-Key": "browser-bootstrap-endpoint",
                },
                json={},
            )

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            "http://127.0.0.1:8097/#bootstrap=browser-token",
            response.get_json()["launch_url"],
        )
        application = response.get_json()["application"]
        self.assertTrue(application["mcp_available"])
        self.assertTrue(application["mcp_healthy"])
        self.assertEqual(
            "http://127.0.0.1:8099/mcp",
            application["mcp_endpoint"],
        )
        outbound.post.assert_called_once_with(
            "http://127.0.0.1:8097/api/v1/auth/manager-browser-bootstrap",
            headers={"Authorization": f"Bearer {self.secret}"},
            timeout=(3, 10),
        )

    def test_opening_a_running_application_takes_no_maintenance_guard(self):
        api_service = mock.Mock(
            id="pandrator.api",
            process=mock.Mock(),
            endpoint="http://127.0.0.1:8097",
        )
        api_service.health.state.value = "healthy"
        api_service.model_dump.return_value = {"id": "pandrator.api"}
        worker_service = mock.Mock(id="pandrator.worker", process=mock.Mock())
        worker_service.model_dump.return_value = {"id": "pandrator.worker"}
        handoff = mock.Mock(status_code=200)
        handoff.json.return_value = {"token": "browser-token"}
        # An operation or another change holds the lifecycle lock.
        self.application.lifecycle_lock = threading.Lock()
        self.application.lifecycle_lock.acquire()
        self.addCleanup(self.application.lifecycle_lock.release)
        with (
            mock.patch.object(
                self.application,
                "inspect_component",
                return_value=SimpleNamespace(state=ComponentState.PRESENT),
            ),
            mock.patch.object(
                self.supervisor,
                "snapshot",
                return_value=[api_service, worker_service],
            ),
            mock.patch("pandrator_manager.application_runtime.requests.Session") as session_factory,
        ):
            session_factory.return_value.__enter__.return_value.post.return_value = handoff
            response = self.client.post(
                "/v1/application/launch",
                headers={
                    **self.auth,
                    "Idempotency-Key": "launch-no-maintenance-guard",
                },
                json={},
            )

        self.assertEqual(200, response.status_code)
        self.assertEqual(
            "http://127.0.0.1:8097/#bootstrap=browser-token",
            response.get_json()["launch_url"],
        )

    def test_launch_does_not_start_an_application_that_is_only_slow(self):
        def service(service_id, state):
            item = mock.Mock(id=service_id, process=mock.Mock(), endpoint="http://127.0.0.1:8097")
            item.health.state.value = state
            item.model_dump.return_value = {"id": service_id, "health": {"state": state}}
            return item

        handoff = mock.Mock(status_code=200)
        handoff.json.return_value = {"token": "browser-token"}
        with (
            mock.patch.object(
                self.application,
                "inspect_component",
                return_value=SimpleNamespace(state=ComponentState.PRESENT),
            ),
            mock.patch.object(
                self.supervisor,
                "snapshot",
                return_value=[
                    service("pandrator.api", "degraded"),
                    service("pandrator.worker", "healthy"),
                ],
            ),
            # Known services: a start would reach the supervisor.
            mock.patch.object(self.supervisor, "spec", return_value=mock.Mock()),
            mock.patch.object(self.supervisor, "start") as start,
            mock.patch("pandrator_manager.application_runtime.requests.Session") as session_factory,
        ):
            session_factory.return_value.__enter__.return_value.post.return_value = handoff
            response = self.client.post(
                "/v1/application/launch",
                headers={**self.auth, "Idempotency-Key": "launch-slow"},
                json={},
            )

        self.assertEqual(200, response.status_code)
        start.assert_not_called()

    def test_launch_failure_while_pandrator_is_being_updated_or_stopped(self):
        running_api = mock.Mock(
            id="pandrator.api",
            process=mock.Mock(),
            endpoint="http://127.0.0.1:8097",
        )
        running_api.health.state.value = "healthy"
        running_api.model_dump.return_value = {"id": "pandrator.api"}
        running_worker = mock.Mock(id="pandrator.worker", process=mock.Mock())
        running_worker.model_dump.return_value = {"id": "pandrator.worker"}
        stopped_api = mock.Mock(
            id="pandrator.api",
            process=None,
            endpoint="http://127.0.0.1:8097",
        )
        stopped_api.health.state.value = "stopped"
        stopped_api.model_dump.return_value = {"id": "pandrator.api"}
        stopped_worker = mock.Mock(id="pandrator.worker", process=None)
        stopped_worker.model_dump.return_value = {"id": "pandrator.worker"}
        with (
            mock.patch.object(
                self.application,
                "inspect_component",
                return_value=SimpleNamespace(state=ComponentState.PRESENT),
            ),
            mock.patch.object(
                self.supervisor,
                "snapshot",
                side_effect=[
                    [running_api, running_worker],
                    [stopped_api, stopped_worker],
                ],
            ),
            mock.patch("pandrator_manager.application_runtime.requests.Session") as session_factory,
        ):
            outbound = session_factory.return_value.__enter__.return_value
            outbound.post.side_effect = requests.ConnectionError("connection refused")
            response = self.client.post(
                "/v1/application/launch",
                headers={**self.auth, "Idempotency-Key": "launch-while-changing"},
                json={},
            )
        self.assertEqual(409, response.status_code)
        error = response.get_json()["error"]
        self.assertEqual("application_changing", error["code"])
        self.assertEqual(
            "Pandrator is being updated or stopped at the moment. Try again shortly.",
            error["message"],
        )

    def test_services_report_the_last_restart_nobody_asked_for(self):
        spec = ManagedProcessSpec(
            service_id="fake.service",
            component_id="fake",
            label="Fake service",
            executable="fake",
            restart=RestartPolicy(base_backoff_seconds=0, maximum_backoff_seconds=0),
        )
        self.supervisor.register(spec)
        identity = ProcessIdentity(
            pid=12345,
            create_time=1.0,
            executable="/usr/bin/fake",
            manager_instance_id="api-test",
        )

        def running():
            self.supervisor._runtime[spec.service_id] = _RuntimeProcess(
                spec=spec,
                identity=identity,
                process=None,
                log_handle=None,
                started_monotonic=time.monotonic(),
            )

        def entries():
            listed = self.client.get("/v1/services", headers=self.auth).get_json()
            one = self.client.get("/v1/services/fake.service", headers=self.auth).get_json()
            inventory = self.client.get("/v1/inventory", headers=self.auth).get_json()
            self.assertEqual(listed["items"][0], one)
            self.assertEqual(
                inventory["services"][0]["last_unrequested_restart"],
                one["last_unrequested_restart"],
            )
            return one["last_unrequested_restart"]

        with mock.patch.object(self.supervisor, "_terminate"):
            running()
            self.supervisor.stop(spec.service_id)
            self.assertIsNone(entries())

            # A restart from more than a week ago is no longer news.
            with mock.patch(
                "pandrator_manager.state.store._timestamp",
                return_value=time.time() - 8 * 86400,
            ):
                self.application.context.event_sink.emit(
                    "service.restarted",
                    {"reason": "long ago"},
                    service_id=spec.service_id,
                )
            self.assertIsNone(entries())

            with (
                mock.patch(
                    "pandrator_manager.supervisor.runtime.validate_identity",
                    return_value=None,
                ),
                mock.patch.object(self.supervisor, "_cleanup_owned_family"),
                mock.patch.object(self.supervisor, "_start_one") as start,
            ):
                # Stopped by hand before the restart was due: there was none.
                running()
                self.supervisor.monitor_once()
                self.assertIsNone(entries())
                self.supervisor.stop(spec.service_id)
                self.supervisor.monitor_once()
                start.assert_not_called()
                self.assertIsNone(entries())

                running()
                self.supervisor.monitor_once()
                start.side_effect = [RuntimeError("port in use"), None]
                with self.assertLogs(level="ERROR"):
                    self.supervisor.monitor_once()
                self.assertIsNone(entries())
                self.supervisor.monitor_once()

        restart = entries()
        # Why it ended, not why the first attempt to start it failed.
        self.assertEqual("Managed process exited.", restart["reason"])
        with mock.patch.object(self.supervisor, "stop") as stop:
            stop.return_value = self.supervisor.snapshot()[0]
            acted = self.client.post(
                "/v1/runtime/stop",
                headers={**self.auth, "Idempotency-Key": "stop-after-restart"},
                json={"service_ids": [spec.service_id]},
            ).get_json()
        self.assertEqual(restart, acted["items"][0]["last_unrequested_restart"])
        at = datetime.fromisoformat(restart["at"])
        self.assertLess(abs(datetime.now(timezone.utc) - at), timedelta(minutes=1))
        for service in self.application.store.list_services():
            self.assertNotIn("last_unrequested_restart", service.model_dump())

    def test_a_restart_outlives_the_events_that_follow_it(self):
        store = self.application.store
        store.event_retention = 100
        with mock.patch(
            "pandrator_manager.state.store._timestamp",
            return_value=time.time() - 8 * 86400,
        ):
            store.append_event("service.restarted", {}, service_id="old.service")
        kept = store.append_event("service.restarted", {}, service_id="fake.service")
        for index in range(105):
            store.append_event("test.event", {"index": index})
        since = datetime.now(timezone.utc) - timedelta(days=30)
        restarts = store.latest_service_events("service.restarted", since=since)
        self.assertEqual({"fake.service"}, set(restarts))
        self.assertEqual(kept.cursor, restarts["fake.service"].cursor)
        first, last = store.event_bounds()
        self.assertEqual(100, last - first + 1)

    def test_unknown_routes_and_unexpected_errors_use_redacted_json(self):
        missing = self.client.get("/v1/not-a-route", headers=self.auth)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.content_type, "application/json")

        with mock.patch.object(
            self.application,
            "list_components",
            side_effect=RuntimeError("secret implementation detail"),
        ):
            failed = self.client.get("/v1/components", headers=self.auth)
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(failed.get_json()["error"]["code"], "internal_error")
        self.assertNotIn("secret implementation detail", failed.get_data(as_text=True))

    def test_runtime_errors_are_typed_without_stopping_unknown_processes(self):
        response = self.client.post(
            "/v1/runtime/start",
            headers={**self.auth, "Idempotency-Key": "missing-service"},
            json={"service_ids": ["unknown.service"]},
        )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.get_json()["error"]["code"], "not_found")

    def test_legacy_import_requires_exact_review_and_is_idempotent(self):
        source = self.application.context.layout.root / "config.json"
        source.write_text(
            json.dumps({"silero_support": False}),
            encoding="utf-8",
        )
        inspection = self.client.get("/v1/legacy", headers=self.auth)
        self.assertEqual(inspection.status_code, 200)
        report = inspection.get_json()["report"]
        self.assertTrue(report["valid"])

        headers = {
            **self.auth,
            "Idempotency-Key": "legacy-import",
        }
        rejected = self.client.post(
            "/v1/legacy/import",
            headers={**self.auth, "Idempotency-Key": "legacy-unconfirmed"},
            json={
                "source_digest": report["source_digest"],
                "confirmed": False,
            },
        )
        self.assertEqual(rejected.status_code, 409)

        imported = self.client.post(
            "/v1/legacy/import",
            headers=headers,
            json={
                "source_digest": report["source_digest"],
                "confirmed": True,
            },
        )
        replay = self.client.post(
            "/v1/legacy/import",
            headers=headers,
            json={
                "source_digest": report["source_digest"],
                "confirmed": True,
            },
        )
        self.assertEqual(imported.status_code, 200)
        self.assertEqual(imported.get_json(), replay.get_json())


class DurableBrowserSessionTests(unittest.TestCase):
    secret = "d" * 43

    @classmethod
    def _cookie_name(cls, *, secret=None, exposure=None):
        security_context, _csrf_secret = derive_browser_session_keys(
            secret or cls.secret,
            (exposure or EndpointExposure(port=0)).model_dump(mode="json"),
        )
        return _scoped_recovery_cookie_name(security_context)

    @staticmethod
    def _api(directory, *, secret=None, exposure=None):
        application = create_application(directory)
        application.instance_id = "durable-session-test"
        supervisor = ProcessSupervisor(
            application.context,
            application.store,
            manager_instance_id="durable-session-test",
        )
        api = create_api(
            application,
            supervisor,
            client_secret=secret or DurableBrowserSessionTests.secret,
            manager_exposure=exposure,
        )
        return api, application

    @staticmethod
    def _authorize(api, *, key, secret=None, remember=True):
        client = api.test_client()
        bearer = secret or DurableBrowserSessionTests.secret
        issued = client.post(
            "/v1/recovery-sessions",
            headers={
                "Authorization": f"Bearer {bearer}",
                "Idempotency-Key": key,
            },
            json={},
        )
        token = parse_qs(urlsplit(issued.get_json()["url"]).fragment)["token"][0]
        exchanged = client.post(
            "/v1/recovery/exchange",
            json={"token": token, "remember": remember},
        )
        if exchanged.status_code != 200:
            raise AssertionError(exchanged.get_data(as_text=True))
        return client, exchanged.get_json()

    def test_remembered_cookie_and_reload_survive_manager_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            first_api, first_application = self._api(directory)
            first_client, exchanged = self._authorize(
                first_api,
                key="durable-first",
            )
            cookie = first_client.get_cookie(self._cookie_name())
            self.assertIsNotNone(cookie)
            raw_cookie = cookie.value

            with closing(sqlite3.connect(first_application.context.layout.database)) as database:
                row = database.execute("SELECT token_digest FROM browser_sessions").fetchone()
                columns = {
                    item[1] for item in database.execute("PRAGMA table_info(browser_sessions)")
                }
            self.assertEqual(hashlib.sha256(raw_cookie.encode()).hexdigest(), row[0])
            self.assertNotEqual(raw_cookie, row[0])
            self.assertNotIn("csrf_token", columns)

            second_api, _second_application = self._api(directory)
            second_client = second_api.test_client()
            second_client.set_cookie(self._cookie_name(), raw_cookie)
            resumed = second_client.get("/v1/session")
            self.assertEqual(200, resumed.status_code)
            self.assertEqual(exchanged["csrf_token"], resumed.get_json()["csrf_token"])
            self.assertTrue(resumed.get_json()["session"]["remembered"])
            self.assertNotEqual(
                401,
                second_client.post(
                    "/v1/plans",
                    headers={
                        "X-CSRF-Token": resumed.get_json()["csrf_token"],
                        "Idempotency-Key": "durable-after-restart",
                    },
                    json={},
                ).status_code,
            )

    def test_sign_out_and_forget_all_are_revocable_per_browser(self):
        with tempfile.TemporaryDirectory() as directory:
            api, _application = self._api(directory)
            first, first_payload = self._authorize(api, key="browser-first")
            second, second_payload = self._authorize(api, key="browser-second")

            listed = first.get("/v1/browser-sessions")
            self.assertEqual(200, listed.status_code)
            self.assertEqual(2, len(listed.get_json()["items"]))
            self.assertEqual(
                1,
                sum(item["current"] for item in listed.get_json()["items"]),
            )

            signed_out = first.delete(
                "/v1/session",
                headers={"X-CSRF-Token": first_payload["csrf_token"]},
            )
            self.assertEqual(200, signed_out.status_code)
            self.assertIsNone(first.get_cookie(self._cookie_name()))
            self.assertEqual(401, first.get("/v1/status").status_code)
            self.assertEqual(200, second.get("/v1/status").status_code)

            forgotten = second.delete(
                "/v1/browser-sessions",
                headers={"X-CSRF-Token": second_payload["csrf_token"]},
            )
            self.assertEqual(200, forgotten.status_code)
            self.assertEqual(1, forgotten.get_json()["revoked"])
            self.assertIsNone(second.get_cookie(self._cookie_name()))
            self.assertEqual(401, second.get("/v1/status").status_code)

    def test_fresh_launch_link_rotates_an_existing_browser_session(self):
        with tempfile.TemporaryDirectory() as directory:
            api, _application = self._api(directory)
            client, _payload = self._authorize(api, key="rotation-first")
            previous_cookie = client.get_cookie(self._cookie_name()).value
            issued = client.post(
                "/v1/recovery-sessions",
                headers={
                    "Authorization": f"Bearer {self.secret}",
                    "Idempotency-Key": "rotation-second",
                },
                json={},
            )
            token = parse_qs(urlsplit(issued.get_json()["url"]).fragment)["token"][0]
            exchanged = client.post(
                "/v1/recovery/exchange",
                json={"token": token, "remember": True},
            )

            self.assertEqual(200, exchanged.status_code)
            self.assertEqual(1, exchanged.get_json()["active_session_count"])
            self.assertNotEqual(
                previous_cookie,
                client.get_cookie(self._cookie_name()).value,
            )
            stale_client = api.test_client()
            stale_client.set_cookie(self._cookie_name(), previous_cookie)
            self.assertEqual(401, stale_client.get("/v1/session").status_code)

    def test_secret_or_network_boundary_change_invalidates_authorization(self):
        with tempfile.TemporaryDirectory() as directory:
            first_api, _application = self._api(directory)
            first_client, _payload = self._authorize(
                first_api,
                key="boundary-first",
            )
            raw_cookie = first_client.get_cookie(self._cookie_name()).value

            changed_api, _application = self._api(
                directory,
                exposure=EndpointExposure(port=18098),
            )
            changed_client = changed_api.test_client()
            changed_exposure = EndpointExposure(port=18098)
            changed_client.set_cookie(
                self._cookie_name(exposure=changed_exposure),
                raw_cookie,
            )
            self.assertEqual(401, changed_client.get("/v1/session").status_code)

            original_api, _application = self._api(directory)
            original_client, _payload = self._authorize(
                original_api,
                key="boundary-second",
            )
            raw_cookie = original_client.get_cookie(self._cookie_name()).value
            rotated_api, _application = self._api(
                directory,
                secret="r" * 43,
            )
            rotated_client = rotated_api.test_client()
            rotated_client.set_cookie(
                self._cookie_name(secret="r" * 43),
                raw_cookie,
            )
            self.assertEqual(401, rotated_client.get("/v1/session").status_code)

    def test_scoped_cookies_isolate_managers_sharing_a_browser_jar(self):
        exposure_a = EndpointExposure(port=18101)
        exposure_b = EndpointExposure(port=18102)
        with tempfile.TemporaryDirectory() as directory:
            api_a, _application_a = self._api(directory, exposure=exposure_a)
            api_b, _application_b = self._api(directory, exposure=exposure_b)
            client_a, payload_a = self._authorize(api_a, key="isolated-a")
            client_b, _payload_b = self._authorize(api_b, key="isolated-b")
            cookie_a = self._cookie_name(exposure=exposure_a)
            cookie_b = self._cookie_name(exposure=exposure_b)
            self.assertNotEqual(cookie_a, cookie_b)

            # Simulate one browser retaining cookies for both Manager ports.
            client_a.set_cookie(cookie_b, client_b.get_cookie(cookie_b).value)
            client_b.set_cookie(cookie_a, client_a.get_cookie(cookie_a).value)
            self.assertEqual(200, client_a.get("/v1/session").status_code)
            self.assertEqual(200, client_b.get("/v1/session").status_code)

            signed_out = client_a.delete(
                "/v1/session",
                headers={"X-CSRF-Token": payload_a["csrf_token"]},
            )
            self.assertEqual(200, signed_out.status_code)
            self.assertEqual(401, client_a.get("/v1/session").status_code)
            self.assertEqual(200, client_b.get("/v1/session").status_code)
            self.assertIsNotNone(client_b.get_cookie(cookie_b))

    def test_invalid_scoped_cookie_is_deleted(self):
        with tempfile.TemporaryDirectory() as directory:
            api, _application = self._api(directory)
            scoped_cookie = self._cookie_name()
            mixed = api.test_client()
            mixed.set_cookie(scoped_cookie, "x" * 32)
            rejected = mixed.get("/v1/session")

            self.assertEqual(401, rejected.status_code)
            self.assertIsNone(mixed.get_cookie(scoped_cookie))
            self.assertIn(
                f"{scoped_cookie}=;",
                rejected.headers.get("Set-Cookie", ""),
            )


class ManagerLockTests(unittest.TestCase):
    def test_lock_refuses_a_live_owner_and_replaces_reused_pid(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manager.lock"
            first = ManagerInstanceLock(path)
            first.acquire()
            try:
                with self.assertRaises(ManagerAlreadyRunning):
                    ManagerInstanceLock(path).acquire()
            finally:
                first.release()

            path.write_text(
                json.dumps(
                    {
                        "pid": psutil.Process().pid,
                        "create_time": 1.0,
                        "executable": sys.executable,
                        "manager_instance_id": "stale",
                    }
                ),
                encoding="utf-8",
            )
            replacement = ManagerInstanceLock(path)
            replacement.acquire()
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(
                    payload["manager_instance_id"],
                    replacement.instance_id,
                )
            finally:
                replacement.release()


class DaemonClientIntegrationTests(unittest.TestCase):
    def test_a_newer_download_takes_over_from_a_running_manager(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            client = ManagerClient.ensure_running(directory, timeout_seconds=20)
            owner = psutil.Process(client.descriptor.pid)
            try:
                self.assertIsNone(ManagerClient.stop_older(directory, than=__version__))
                self.assertTrue(owner.is_running())
                working = mock.Mock()
                working.json.return_value = {
                    "items": [{"state": "succeeded"}, {"state": "running"}]
                }
                with mock.patch.object(ManagerClient, "request", return_value=working):
                    self.assertIn(
                        "still working", ManagerClient.stop_older(directory, than="999") or ""
                    )
                self.assertTrue(owner.is_running())
                with (
                    mock.patch.object(
                        ManagerClient, "stop_manager", side_effect=requests.ConnectionError
                    ),
                    mock.patch.object(
                        ManagerClient, "_wait_for_shutdown_confirmation", return_value=False
                    ),
                ):
                    self.assertIn(
                        "did not stop", ManagerClient.stop_older(directory, than="999") or ""
                    )
                self.assertIsNone(ManagerClient.stop_older(directory, than="999"))
                owner.wait(timeout=10)
                self.assertIsNone(ManagerClient.stop_older(directory, than="999"))
            finally:
                if client.layout.descriptor.exists():
                    client.stop_manager()

    def test_the_newest_of_download_and_update_starts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            updated = SimpleNamespace(
                application_root=root,
                python=root / "updated",
                metadata=SimpleNamespace(runtime_kind="native_launcher", version="0.9.37"),
            )
            for version, starts in (
                ("0.9.36", "updated"),
                ("0.9.37", "updated"),
                ("0.9.38", "opened"),
            ):
                opened = LauncherRuntime(
                    mode="native_launcher", executable=root / "opened", version=version
                )
                with (
                    self.subTest(version),
                    mock.patch(
                        "pandrator_manager.client.active_manager_bundle", return_value=updated
                    ),
                    mock.patch("pandrator_manager.client.installed_launcher", return_value=opened),
                    mock.patch("pandrator_manager.client.subprocess.Popen") as popen,
                ):
                    ManagerClient.start_daemon(directory)
                    self.assertEqual(str(root / starts), popen.call_args.args[0][0])

    def test_client_bootstraps_and_stops_manager_without_tray(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as directory:
            client = ManagerClient.ensure_running(directory, timeout_seconds=20)
            descriptor = client.layout.descriptor
            self.assertTrue(client.status()["ready"])
            self.assertFalse(client.request("GET", "/v1/capabilities").json()["tray_required"])
            self.assertTrue(descriptor.is_file())
            original_request = client.request

            with (
                mock.patch.object(
                    client,
                    "request",
                    side_effect=requests.ConnectionError("fixture connection failure"),
                ),
                mock.patch.object(
                    client,
                    "_wait_for_shutdown_confirmation",
                    return_value=False,
                ),
                self.assertRaises(requests.ConnectionError),
            ):
                client.stop_manager()

            def disconnect_after_shutdown(*args, **kwargs):
                original_request(*args, **kwargs)
                raise requests.ConnectionError("fixture dropped the shutdown response")

            with mock.patch.object(
                client,
                "request",
                side_effect=disconnect_after_shutdown,
            ):
                client.stop_manager()
            deadline = time.monotonic() + 10
            while descriptor.exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            self.assertFalse(descriptor.exists())
            log = client.layout.logs / "manager.log"
            content = log.read_text(encoding="utf-8")
            self.assertNotIn("Bad file descriptor", content)
            self.assertNotIn("Traceback", content)


class OptionalDesktopIntegrationTests(unittest.TestCase):
    def test_an_icon_needs_a_session_that_somebody_sees(self):
        with mock.patch.object(tray.sys, "platform", "win32"):
            for session, seen in ((0, False), (1, True), (None, True)):
                with mock.patch.object(tray, "_windows_session", return_value=session):
                    self.assertIs(tray.desktop_session_available(), seen)
        self.assertEqual(tray._windows_session() is not None, os.name == "nt")

    def test_headless_linux_tray_check_does_not_import_x11_backend(self):
        with (
            mock.patch("pandrator_manager.tray.sys.platform", "linux"),
            mock.patch.dict(
                "pandrator_manager.tray.os.environ",
                {},
                clear=True,
            ),
        ):
            available, reason = tray_available()

        self.assertFalse(available)
        self.assertEqual(
            reason,
            "No graphical desktop session is available.",
        )

    def test_autostart_files_are_per_user_explicit_and_shell_payload_is_bounded(self):
        class _Key:
            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

        class _Registry(ModuleType):
            HKEY_CURRENT_USER = 1
            KEY_SET_VALUE = 2
            REG_SZ = 1
            REG_DWORD = 4

            def __init__(self):
                super().__init__("winreg")
                self.values = {}

            def CreateKeyEx(self, *_args):
                return _Key()

            def SetValueEx(self, _key, name, _reserved, _kind, value):
                self.values[name] = value

            def DeleteValue(self, _key, name):
                self.values.pop(name, None)

            def OpenKey(self, *_args):
                return _Key()

            def QueryValueEx(self, _key, name):
                if name not in self.values:
                    raise FileNotFoundError(name)
                return self.values[name], 1

        with tempfile.TemporaryDirectory() as directory:
            application = create_application(Path(directory) / "workspace")
            integrations = Path(directory) / "integrations"
            registry = _Registry()
            with mock.patch.dict(sys.modules, {"winreg": registry}):
                windows = WindowsAutostart(
                    application.context.layout,
                    startup_directory=integrations / "startup",
                )
                windows_status = windows.install()
                command = next(iter(registry.values.values()))
                self.assertIn("pandrator_manager.cli", command)
                self.assertIn("start-manager", command)
                self.assertIn(str(application.context.layout.workspace), command)
                self.assertNotIn("Users:", command)
                self.assertTrue(windows_status.path.startswith("HKCU\\"))
                self.assertFalse(integrations.exists())
                self.assertFalse(windows.remove().installed)
            self.assertEqual({}, registry.values)

            linux = LinuxSystemdAutostart(
                application.context.layout,
                unit_directory=integrations / "systemd",
                systemctl="systemctl",
            )
            linux_status = linux.install(activate=False)
            unit = Path(linux_status.path).read_text(encoding="utf-8")
            self.assertIn("ExecStart=", unit)
            self.assertIn("pandrator_manager.cli", unit)
            self.assertIn("start-manager", unit)
            self.assertIn("Type=oneshot", unit)
            self.assertIn("RemainAfterExit=yes", unit)
            self.assertIn("KillMode=process", unit)
            self.assertNotIn("Restart=", unit)
            self.assertNotIn("WantedBy=multi-user.target", unit)

    def test_linux_tray_autostart_targets_the_stable_launcher_command(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = create_application(Path(directory) / "workspace").context.layout
            config = Path(directory) / "config"
            with (
                mock.patch("pandrator_manager.tray.sys.platform", "linux"),
                mock.patch.dict(
                    "pandrator_manager.tray.os.environ",
                    {"XDG_CONFIG_HOME": str(config)},
                    clear=True,
                ),
                mock.patch(
                    "pandrator_manager.tray_autostart._tray_command",
                    return_value=(
                        "/opt/pandrator/PandratorManager",
                        "tray",
                        "--workspace",
                        str(layout.workspace),
                    ),
                ),
            ):
                path = configure_tray_autostart(layout, enabled=True)

            content = path.read_text(encoding="utf-8")
            self.assertIn(
                "Exec=/opt/pandrator/PandratorManager tray --workspace",
                content,
            )
            self.assertIn("X-KDE-autostart-after=panel", content)
            self.assertNotIn("-m pandrator_manager.tray", content)

    @unittest.skipUnless(
        sys.platform.startswith("win"),
        "Windows registry startup integration requires winreg.",
    )
    def test_windows_tray_autostart_uses_registry_without_a_batch_window(self):
        import winreg

        with tempfile.TemporaryDirectory() as directory:
            layout = create_application(Path(directory) / "workspace").context.layout
            legacy = Path(directory) / "PandratorTray.cmd"
            legacy.write_text("@echo off\n", encoding="utf-8")
            key = mock.MagicMock()
            opened = mock.MagicMock()
            opened.__enter__.return_value = key
            with (
                mock.patch("pandrator_manager.tray.sys.platform", "win32"),
                mock.patch(
                    "pandrator_manager.tray_autostart._tray_autostart_path",
                    return_value=legacy,
                ),
                mock.patch(
                    "pandrator_manager.tray_autostart._tray_command",
                    return_value=(
                        r"C:\Program Files\Pandrator\manager.exe",
                        "tray",
                        "--workspace",
                        str(layout.workspace),
                    ),
                ),
                mock.patch.object(
                    winreg,
                    "CreateKeyEx",
                    return_value=opened,
                ),
                mock.patch.object(winreg, "SetValueEx") as set_value,
            ):
                location = configure_tray_autostart(layout, enabled=True)

            command = set_value.call_args.args[4]
            self.assertIn(r'"C:\Program Files\Pandrator\manager.exe"', command)
            self.assertIn(" tray ", command)
            self.assertNotIn("cmd.exe", command.casefold())
            self.assertTrue(str(location).startswith("HKCU\\"))
            self.assertFalse(legacy.exists())

    def test_quitting_tray_only_stops_the_tray_icon(self):
        client = mock.Mock()
        tray = TrayApplication(client)
        icon = mock.Mock()
        tray.quit_tray(icon)
        icon.stop.assert_called_once_with()
        client.runtime.assert_not_called()
        client.stop_manager.assert_not_called()

    def test_stopping_tray_validates_identity_before_terminating_process(self):
        with tempfile.TemporaryDirectory() as directory:
            layout = create_application(Path(directory) / "workspace").context.layout
            layout.state.mkdir(parents=True, exist_ok=True)
            identity = layout.state / "tray.pid"
            identity.write_text(
                json.dumps({"pid": 8123, "create_time": 45.5}),
                encoding="ascii",
            )
            process = mock.Mock()
            process.create_time.return_value = 45.5
            process.cmdline.return_value = [
                str(layout.bin / "pandrator-manager-launcher.exe"),
                "tray",
                "--workspace",
                str(layout.workspace),
            ]
            with (
                mock.patch(
                    "pandrator_manager.tray_lifecycle.psutil.Process",
                    return_value=process,
                ),
                mock.patch(
                    "pandrator_manager.tray_lifecycle.psutil.wait_procs",
                    return_value=([process], []),
                ),
            ):
                stopped, reason = stop_tray_background(layout)

            self.assertTrue(stopped)
            self.assertEqual("", reason)
            process.terminate.assert_called_once_with()
            self.assertFalse(identity.exists())


if __name__ == "__main__":
    unittest.main()
