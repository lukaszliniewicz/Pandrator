"""Typed process supervision with durable identity and bounded restart policy."""

from __future__ import annotations

import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from typing import BinaryIO
from urllib.error import HTTPError, URLError

import psutil

from ..components.audiocpp_server_options import sync_server_options
from ..context import CancellationSignal, DirectStartSignal, ManagerContext
from ..errors import CancellationRequested
from ..local_http import local_urlopen
from ..models import (
    HealthResult,
    HealthState,
    ManagedProcessSpec,
    ManagedService,
    ProcessIdentity,
)
from ..processes.identity import (
    IdentityInspectionFailed,
    IdentityMismatch,
    capture_identity,
    validate_identity,
)
from ..processes.runner import CommandRunner
from ..state import ManagerStore
from ..state.store import SERVICE_RESTARTED

# A live process that does not answer in time is slow, not dead: a busy disk or
# swapped-out memory can stall it for longer than several probes. It is
# restarted only after this long without a good answer.
UNRESPONSIVE_RESTART_SECONDS = 120.0
# A probe holds the supervisor's lock until it times out, so a silent service is
# asked less often.
DEGRADED_PROBE_SECONDS = 5.0
# The most that one gap between two probes adds to a silence. Starting another
# service can hold the lock for minutes in which nobody asked this one.
SILENCE_GAP_SECONDS = 15.0
# How long a page waits for the live state of the services before it gets what
# was last recorded.
READ_WAIT_SECONDS = 1.0
# The first start of some services installs their own packages. Past its time
# limit such a start goes on if it has written files and still does: it ends
# after this long with less than INSTALLING_BYTES written, or after
# STARTUP_LIMIT_FACTOR times its limit.
INSTALLING_STALL_SECONDS = 600.0
INSTALLING_BYTES = 1024 * 1024
WRITTEN_SAMPLE_SECONDS = 10.0
STARTUP_LIMIT_FACTOR = 6
# From this much on, a start is reported as an installation.
INSTALLING_REPORT_BYTES = 20_000_000


def _failure_kind(error: BaseException) -> str:
    """Name a failed probe: no answer in time, nobody listening, or a wrong answer."""

    if isinstance(error, HTTPError):
        return "invalid"
    reason = error.reason if isinstance(error, URLError) else error
    if isinstance(reason, TimeoutError):
        return "timeout"
    return "refused" if isinstance(reason, OSError) else "invalid"


class _WrittenBytes:
    """What a process and its descendants write, to tell an installation from a hang."""

    def __init__(self, process: psutil.Process, now: float) -> None:
        self._process = process
        self._seen: dict[tuple[int, float], int] = {}
        self._pending = 0
        self.total = 0
        self._sampled = now
        self._grew_at: float | None = None

    def sample(self, now: float) -> bool:
        """Look again if it is time to; True when it was."""

        if now - self._sampled < WRITTEN_SAMPLE_SECONDS:
            return False
        self._sampled = now
        try:
            family = [self._process, *self._process.children(recursive=True)]
        except (psutil.Error, OSError):
            return False
        for member in family:
            try:
                key = (member.pid, member.create_time())
                written = int(member.io_counters().write_bytes)
            except (psutil.Error, OSError, AttributeError, NotImplementedError):
                continue
            added = max(0, written - self._seen.get(key, 0))
            self._pending += added
            self.total += added
            self._seen[key] = written
        if self._pending >= INSTALLING_BYTES:
            self._pending = 0
            self._grew_at = now
        return True

    def going_on(self, now: float) -> bool:
        """Whether it has written enough lately to be an installation."""

        return self._grew_at is not None and now - self._grew_at < INSTALLING_STALL_SECONDS


@dataclass(slots=True)
class _RuntimeProcess:
    spec: ManagedProcessSpec
    identity: ProcessIdentity
    process: subprocess.Popen | None
    log_handle: BinaryIO | None
    started_monotonic: float
    restart_count: int = 0
    health_failures: int = 0
    last_persisted_service: ManagedService | None = None
    last_persisted_monotonic: float | None = None
    # The first failed probe since the last good answer, and how long the service
    # has been silent since then.
    silent_since_at: str = ""
    silent_seconds: float = 0.0
    # When the last failed probe returned.
    probed_monotonic: float = 0.0
    # Set while the service is degraded; readers get this instead of a probe.
    degraded_health: HealthResult | None = None


@dataclass(slots=True)
class _PendingRestart:
    spec: ManagedProcessSpec
    restart_count: int
    due_monotonic: float
    # Why the service was ended or found ended, kept over failed attempts to start it.
    cause: str = ""


class ProcessSupervisor:
    def __init__(
        self,
        context: ManagerContext,
        store: ManagerStore,
        *,
        manager_instance_id: str,
        monitor_interval_seconds: float = 1.0,
        persistence_interval_seconds: float = 300.0,
    ) -> None:
        self.context = context
        self.store = store
        self.manager_instance_id = manager_instance_id
        self.monitor_interval_seconds = max(0.1, float(monitor_interval_seconds))
        self.persistence_interval_seconds = max(
            self.monitor_interval_seconds,
            float(persistence_interval_seconds),
        )
        self._specs: dict[str, ManagedProcessSpec] = {}
        self._runtime: dict[str, _RuntimeProcess] = {}
        self._pending: dict[str, _PendingRestart] = {}
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._monitor_thread: threading.Thread | None = None
        self._environment_builder = CommandRunner(
            cancellation=context.cancellation,
            base_environment=context.environment,
        )

    def register(self, spec: ManagedProcessSpec) -> None:
        with self._lock:
            if spec.service_id in self._specs:
                raise ValueError(f"Duplicate managed service ID: {spec.service_id}")
            occupied = {
                port: service_id
                for service_id, existing in self._specs.items()
                for port in existing.ports
            }
            for port in spec.ports:
                if port in occupied:
                    raise ValueError(
                        f"Services {occupied[port]} and {spec.service_id} both "
                        f"declare port {port}."
                    )
            self._specs[spec.service_id] = spec
            self._validate_graph()
            self._adopt_if_owned(spec)

    def register_many(self, specs: tuple[ManagedProcessSpec, ...]) -> None:
        for spec in specs:
            self.register(spec)

    def spec(self, service_id: str) -> ManagedProcessSpec | None:
        """Return the immutable launch contract currently registered."""

        with self._lock:
            selected = self._specs.get(service_id)
            return selected.model_copy(deep=True) if selected is not None else None

    @contextmanager
    def service_transition_guard(self):
        """Keep service contracts and processes stable across a group transition."""

        with self._lock:
            yield

    def replace_spec(
        self,
        spec: ManagedProcessSpec,
        *,
        before_replace: Callable[[ManagedProcessSpec | None], None] | None = None,
    ) -> ManagedProcessSpec | None:
        with self._lock:
            if spec.service_id in self._runtime:
                raise RuntimeError(
                    f"Cannot replace running service specification {spec.service_id}."
                )
            previous = self._specs.get(spec.service_id)
            if before_replace is not None:
                before_replace(previous.model_copy(deep=True) if previous is not None else None)
            previous = self._specs.pop(spec.service_id, None)
            try:
                occupied = {
                    port: service_id
                    for service_id, existing in self._specs.items()
                    for port in existing.ports
                }
                for port in spec.ports:
                    if port in occupied:
                        raise ValueError(
                            f"Services {occupied[port]} and {spec.service_id} "
                            f"both declare port {port}."
                        )
                self._specs[spec.service_id] = spec
                self._validate_graph()
                self.validate_complete()
            except Exception:
                self._specs.pop(spec.service_id, None)
                if previous is not None:
                    self._specs[previous.service_id] = previous
                raise
            return previous

    def unregister(self, service_id: str) -> ManagedProcessSpec | None:
        with self._lock:
            if service_id in self._runtime or service_id in self._pending:
                raise RuntimeError(
                    f"Cannot unregister active service specification {service_id}."
                )
            previous = self._specs.pop(service_id, None)
            try:
                self.validate_complete()
            except Exception:
                if previous is not None:
                    self._specs[service_id] = previous
                raise
            return previous

    def _validate_graph(self) -> None:
        for spec in self._specs.values():
            unknown = set(spec.dependencies).difference(self._specs)
            if unknown:
                # Registration can be incremental; only reject unknown
                # dependencies once all earlier specs should exist.
                continue
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(service_id: str) -> None:
            if service_id in visited:
                return
            if service_id in visiting:
                raise ValueError(f"Managed service dependency cycle includes {service_id}.")
            visiting.add(service_id)
            for dependency in self._specs[service_id].dependencies:
                if dependency in self._specs:
                    visit(dependency)
            visiting.remove(service_id)
            visited.add(service_id)

        for service_id in self._specs:
            visit(service_id)

    def validate_complete(self) -> None:
        unknown = {
            dependency
            for spec in self._specs.values()
            for dependency in spec.dependencies
            if dependency not in self._specs
        }
        if unknown:
            raise ValueError(
                "Managed service dependencies are not registered: "
                + ", ".join(sorted(unknown))
            )

    def _adopt_if_owned(self, spec: ManagedProcessSpec) -> None:
        existing = next(
            (
                service
                for service in self.store.list_services()
                if service.id == spec.service_id and service.process is not None
            ),
            None,
        )
        if existing is None or existing.process is None:
            return
        adopted_identity: ProcessIdentity | None = None
        try:
            root = validate_identity(existing.process)
        except IdentityMismatch:
            # A POSIX launcher can exec its final server in place.  The PID
            # and create time remain stable, but the executable changes.  A
            # persisted launch token is the only proof that this is an
            # intentional transition rather than PID reuse.
            token = existing.process.ownership_token
            root = self._token_process_for_identity(existing.process)
            if root is None:
                if not token or not self._token_processes(token):
                    return
            else:
                try:
                    adopted_identity = capture_identity(
                        root,
                        manager_instance_id=self.manager_instance_id,
                        ownership_token=token,
                    )
                except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                    return
        except IdentityInspectionFailed:
            return
        if root is None:
            # A launcher can exit after leaving a token-inheriting child alive.
            # On a new Manager instance the dead root is no longer enough to
            # adopt, but a live token match is a positive ownership proof.
            if not existing.process.ownership_token or not self._token_processes(
                existing.process.ownership_token
            ):
                return
        # A service from a previous manager instance remains owned only through
        # its full recorded identity or a persisted token-proven surviving
        # family; assign the new instance on adoption.
        if adopted_identity is None:
            adopted_identity = ProcessIdentity(
                pid=existing.process.pid,
                create_time=existing.process.create_time,
                executable=existing.process.executable,
                manager_instance_id=self.manager_instance_id,
                ownership_token=existing.process.ownership_token,
                process_group_id=existing.process.process_group_id,
                session_id=existing.process.session_id,
            )
        self._runtime[spec.service_id] = _RuntimeProcess(
            spec=spec,
            identity=adopted_identity,
            process=None,
            log_handle=None,
            started_monotonic=time.monotonic(),
            restart_count=existing.restart_count,
        )
        existing.process = adopted_identity
        existing.desired_running = True
        self._save_runtime_service(
            self._runtime[spec.service_id],
            existing,
            force=True,
        )

    @staticmethod
    def _port_available(port: int) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.25)
            return probe.connect_ex(("127.0.0.1", port)) != 0

    def _check_ports(self, spec: ManagedProcessSpec) -> None:
        for port in spec.ports:
            if not self._port_available(port):
                raise RuntimeError(
                    f"{spec.label} cannot start because port {port} is in use "
                    "by an unrecognized process."
                )

    @staticmethod
    def _rotate_log(path: Path, *, maximum_bytes: int = 10 * 1024 * 1024) -> None:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return
        if size < maximum_bytes:
            return
        backup = path.with_suffix(path.suffix + ".1")
        try:
            backup.unlink()
        except FileNotFoundError:
            pass
        os.replace(path, backup)

    @staticmethod
    def _popen_options() -> dict:
        if os.name == "nt":
            return {
                "creationflags": (
                    subprocess.CREATE_NEW_PROCESS_GROUP
                    | subprocess.CREATE_NO_WINDOW
                )
            }
        return {"start_new_session": True}

    def _health(self, spec: ManagedProcessSpec) -> HealthResult:
        probe = spec.readiness
        if probe.kind == "none":
            return HealthResult(
                state=HealthState.HEALTHY,
                service_id=spec.service_id,
            )
        if probe.kind == "tcp":
            # HealthProbeSpec validates the target for each probe kind.
            assert probe.port is not None
            try:
                with socket.create_connection(
                    (probe.host, int(probe.port)),
                    timeout=probe.timeout_seconds,
                ):
                    pass
            except OSError as error:
                return HealthResult(
                    state=HealthState.UNHEALTHY,
                    service_id=spec.service_id,
                    details={"failure": _failure_kind(error)},
                )
            return HealthResult(state=HealthState.HEALTHY, service_id=spec.service_id)

        assert probe.url is not None
        try:
            with local_urlopen(probe.url, timeout=probe.timeout_seconds) as response:
                if not 200 <= int(response.status) < 300:
                    raise ValueError("Health endpoint did not return success.")
                payload = json.loads(response.read().decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Health payload must be a JSON object.")
            if (
                probe.expected_service
                and payload.get("service") != probe.expected_service
            ):
                raise ValueError("Health payload identifies another service.")
            protocol = payload.get("protocol_version") or payload.get("api_version")
            if probe.expected_protocol and protocol != probe.expected_protocol:
                raise ValueError("Health payload reports an incompatible protocol.")
            mismatches = {
                key: {"expected": expected, "actual": payload.get(key)}
                for key, expected in probe.expected_json.items()
                if payload.get(key) != expected
            }
            if mismatches:
                raise ValueError(
                    "Health payload does not match the expected contract: "
                    + ", ".join(sorted(mismatches))
                )
            return HealthResult(
                state=HealthState.HEALTHY,
                service_id=spec.service_id,
                protocol_version=str(protocol) if protocol is not None else None,
                details={
                    key: payload[key]
                    for key in (
                        "status",
                        "service",
                        "version",
                        "protocol_version",
                        *probe.expected_json,
                    )
                    if key in payload
                },
            )
        except (
            URLError,
            OSError,
            HTTPException,
            ValueError,
            TypeError,
            json.JSONDecodeError,
        ) as error:
            return HealthResult(
                state=HealthState.UNHEALTHY,
                service_id=spec.service_id,
                message=str(error),
                details={"failure": _failure_kind(error)},
            )

    def _service_snapshot(
        self,
        runtime: _RuntimeProcess,
        health: HealthResult,
        *,
        desired_running: bool = True,
    ) -> ManagedService:
        port = runtime.spec.ports[0] if runtime.spec.ports else None
        endpoint = (
            f"http://127.0.0.1:{port}"
            if port is not None
            else None
        )
        return ManagedService(
            id=runtime.spec.service_id,
            component_id=runtime.spec.component_id,
            service_key=runtime.spec.service_id,
            desired_running=desired_running,
            endpoint=endpoint,
            port=port,
            health=health,
            process=runtime.identity,
            restart_count=runtime.restart_count,
        )

    @staticmethod
    def _service_persistence_value(service: ManagedService) -> dict:
        """Return every durable service field except the probe timestamp."""

        return service.model_dump(
            mode="python",
            exclude={"health": {"checked_at"}},
        )

    def _save_runtime_service(
        self,
        runtime: _RuntimeProcess,
        service: ManagedService,
        *,
        force: bool = False,
    ) -> None:
        previous = runtime.last_persisted_service
        now = time.monotonic()
        changed = previous is None or (
            self._service_persistence_value(previous)
            != self._service_persistence_value(service)
        )
        interval_elapsed = (
            runtime.last_persisted_monotonic is None
            or now - runtime.last_persisted_monotonic
            >= self.persistence_interval_seconds
        )
        if not (force or changed or interval_elapsed):
            return

        self.store.save_service(service.model_copy(deep=True))
        runtime.last_persisted_service = service.model_copy(deep=True)
        runtime.last_persisted_monotonic = time.monotonic()

    def _update_server_options(self, spec: ManagedProcessSpec) -> None:
        """Give an installed speech server options this Manager has since added."""

        if spec.service_id != "tts.audio_cpp" or not spec.cwd:
            return
        try:
            changed = sync_server_options(Path(spec.cwd), self.context.system)
        except Exception:
            # The old file still works, so the service starts with it.
            logging.warning("Could not update audio.cpp's server.json", exc_info=True)
            return
        if changed:
            logging.info("Updated audio.cpp options for %s", ", ".join(changed))

    def _empty_temporary(self, spec: ManagedProcessSpec, *, create: bool = False) -> None:
        """Empty the service's own temporary folder, if it has one."""

        folder = Path(spec.environment.get("TEMP") or "/")
        if folder.parent != self.context.layout.temporary:
            return
        shutil.rmtree(folder, ignore_errors=True)
        if create:
            folder.mkdir(parents=True, exist_ok=True)

    def _start_one(
        self,
        spec: ManagedProcessSpec,
        *,
        restart_count: int = 0,
        cancellation: CancellationSignal | None = None,
        report: Callable[[str, int], None] | None = None,
    ) -> ManagedService:
        prior_desired_running = next(
            (
                service.desired_running
                for service in self.store.list_services()
                if service.id == spec.service_id
            ),
            False,
        )
        self._check_ports(spec)
        self._update_server_options(spec)
        log_path = self.context.layout.logs / "services" / f"{spec.service_id}.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._rotate_log(log_path)
        log_handle = log_path.open("ab", buffering=0)
        if cancellation is not None:
            cancellation.raise_if_requested()
        self._empty_temporary(spec, create=True)
        environment = self._environment_builder.environment(spec.environment)
        environment["PANDRATOR_MANAGER_INSTANCE"] = self.manager_instance_id
        ownership_token = secrets.token_urlsafe(32)
        environment["PANDRATOR_PROCESS_OWNERSHIP_TOKEN"] = ownership_token
        process = None
        try:
            process = subprocess.Popen(
                list(spec.argv),
                cwd=spec.cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                shell=False,
                **self._popen_options(),
            )
            child = psutil.Process(process.pid)
            identity = capture_identity(
                child,
                manager_instance_id=self.manager_instance_id,
                ownership_token=ownership_token,
            )
        except Exception:
            if process is not None and process.poll() is None:
                CommandRunner.terminate_tree(process)
            log_handle.close()
            raise
        runtime = _RuntimeProcess(
            spec=spec,
            identity=identity,
            process=process,
            log_handle=log_handle,
            started_monotonic=time.monotonic(),
            restart_count=restart_count,
        )
        self._runtime[spec.service_id] = runtime
        try:
            self._save_runtime_service(
                runtime,
                self._service_snapshot(
                    runtime,
                    HealthResult(state=HealthState.STARTING, service_id=spec.service_id),
                ),
                force=True,
            )
        except Exception:
            self._terminate(runtime)
            self._runtime.pop(spec.service_id, None)
            raise
        self.context.event_sink.emit(
            "service.starting",
            {"service_id": spec.service_id, "pid": identity.pid},
            component_id=spec.component_id,
            service_id=spec.service_id,
        )
        started = time.monotonic()
        written = _WrittenBytes(child, started)
        exit_code: int | None = None
        while True:
            now = time.monotonic()
            elapsed = now - started
            if (
                written.sample(now)
                and report is not None
                and written.total >= INSTALLING_REPORT_BYTES
            ):
                name = "Pandrator" if spec.component_id == "pandrator" else spec.label
                report(
                    f"{name} is setting itself up at its first start: "
                    f"{written.total / 1e6:,.0f} MB written so far",
                    written.total,
                )
            if elapsed >= spec.startup_timeout_seconds and (
                not written.going_on(now)
                or elapsed >= spec.startup_timeout_seconds * STARTUP_LIMIT_FACTOR
            ):
                break
            if cancellation is not None and cancellation.requested:
                break
            exit_code = process.poll()
            if exit_code is not None:
                break
            health = self._health(spec)
            if cancellation is not None and cancellation.requested:
                break  # It came while the service was being asked.
            if health.state == HealthState.HEALTHY:
                # Readiness can be reached only after a shell launcher has
                # exec'd the real server. Refresh the durable identity before
                # publishing it so later monitoring/adoption sees the same
                # executable that is actually serving traffic.
                self._refresh_runtime_identity(runtime)
                service = self._service_snapshot(runtime, health)
                self._save_runtime_service(runtime, service, force=True)
                self.context.event_sink.emit(
                    "service.healthy",
                    {"service_id": spec.service_id, "pid": identity.pid},
                    component_id=spec.component_id,
                    service_id=spec.service_id,
                )
                return service
            time.sleep(0.2)
        self._terminate(runtime)
        self._empty_temporary(spec)
        self._runtime.pop(spec.service_id, None)
        service = self._service_snapshot(
            runtime,
            HealthResult(state=HealthState.FAILED, service_id=spec.service_id),
            desired_running=prior_desired_running,
        )
        service.process = None
        self._save_runtime_service(runtime, service, force=True)
        if cancellation is not None:
            cancellation.raise_if_requested()
        raise RuntimeError(
            f"{spec.label} did not become healthy before its startup timeout. "
            f"See {log_path}."
            if exit_code is None
            else f"{spec.label} stopped while it was being set up or started "
            f"(exit code {exit_code}). The reason is at the end of {log_path}."
        )

    def start(
        self,
        service_id: str,
        *,
        cancellation: CancellationSignal | None = None,
        report: Callable[[str, int], None] | None = None,
    ) -> ManagedService:
        """Start a service and its dependencies, and wait until it answers.

        ``cancellation`` ends the wait and the process; the first start of an
        engine can install packages for half an hour, and tells ``report`` how
        far it is.
        """

        with self._lock:
            self.validate_complete()
            if service_id in self._runtime:
                runtime = self._runtime[service_id]
                health = self._health(runtime.spec)
                return self._service_snapshot(runtime, health)
            try:
                spec = self._specs[service_id]
            except KeyError:
                raise KeyError(f"Unknown managed service: {service_id}") from None
            for dependency in spec.dependencies:
                self.start(dependency, cancellation=cancellation, report=report)
            self._pending.pop(service_id, None)
            return self._start_one(spec, cancellation=cancellation, report=report)

    @staticmethod
    def _token_processes(ownership_token: str) -> list[psutil.Process]:
        """Return processes that prove membership in one managed launch.

        An inherited random token survives shell launchers and detached child
        processes.  Inspection failures are deliberately ignored: without a
        positive environment match, a process is never considered ours.
        """

        matches: list[psutil.Process] = []
        for candidate in psutil.process_iter():
            try:
                if candidate.environ().get("PANDRATOR_PROCESS_OWNERSHIP_TOKEN") == ownership_token:
                    matches.append(candidate)
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                continue
        return matches

    @classmethod
    def _token_process_for_pid(
        cls,
        ownership_token: str | None,
        pid: int,
    ) -> psutil.Process | None:
        if not ownership_token:
            return None
        return next(
            (process for process in cls._token_processes(ownership_token) if process.pid == pid),
            None,
        )

    def _token_process_for_identity(
        self,
        identity: ProcessIdentity,
    ) -> psutil.Process | None:
        return self._token_process_for_pid(identity.ownership_token, identity.pid)

    def _refresh_runtime_identity(
        self,
        runtime: _RuntimeProcess,
    ) -> psutil.Process | None:
        """Refresh a root identity after a token-proven in-place exec."""

        process = self._token_process_for_identity(runtime.identity)
        if process is None:
            return None
        try:
            runtime.identity = capture_identity(
                process,
                manager_instance_id=self.manager_instance_id,
                ownership_token=runtime.identity.ownership_token,
            )
        except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
            return None
        return process

    def _owned_family(
        self,
        runtime: _RuntimeProcess,
        parent: psutil.Process | None,
    ) -> list[psutil.Process]:
        """Build a deduplicated, positively owned process family.

        Modern launches are selected solely by their per-launch token, with
        the validated root included explicitly.  Legacy persisted identities
        have no token, so retain their previous root-and-descendants behavior
        only while the exact recorded root still validates.
        """

        by_pid: dict[int, psutil.Process] = {}
        if runtime.identity.ownership_token:
            for candidate in self._token_processes(runtime.identity.ownership_token):
                by_pid[candidate.pid] = candidate
            if parent is not None:
                by_pid[parent.pid] = parent
        elif parent is not None:
            try:
                for candidate in [*parent.children(recursive=True), parent]:
                    by_pid[candidate.pid] = candidate
            except (psutil.AccessDenied, psutil.NoSuchProcess):
                by_pid[parent.pid] = parent
        return list(by_pid.values())

    @staticmethod
    def _signal_processes(
        processes: list[psutil.Process],
        action: str,
    ) -> None:
        # Children first preserves the old shutdown ordering when the root is
        # still available, while token-only families remain safe unordered.
        for process in reversed(processes):
            try:
                getattr(process, action)()
            except (psutil.AccessDenied, psutil.NoSuchProcess, OSError):
                pass

    def _cleanup_owned_family(
        self,
        runtime: _RuntimeProcess,
        parent: psutil.Process | None,
    ) -> None:
        """Stop an owned service family, including escaped launcher children."""

        processes = self._owned_family(runtime, parent)
        self._signal_processes(processes, "terminate")
        if processes:
            psutil.wait_procs(
                processes,
                timeout=runtime.spec.shutdown_timeout_seconds,
            )

        # Scan again before and after escalation.  A wrapper can spawn a
        # child while it is being stopped, and the token lets us identify that
        # child without ever touching an arbitrary port listener.
        remaining = self._owned_family(runtime, parent)
        self._signal_processes(remaining, "kill")
        if remaining:
            psutil.wait_procs(remaining, timeout=5)
        late = self._owned_family(runtime, parent)
        self._signal_processes(late, "kill")
        if late:
            psutil.wait_procs(late, timeout=1)

    def _close_runtime_handles(self, runtime: _RuntimeProcess) -> None:
        if runtime.process is not None:
            try:
                runtime.process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired) as error:
                raise RuntimeError(
                    f"Could not confirm exit of managed PID {runtime.identity.pid}."
                ) from error
        if runtime.log_handle:
            runtime.log_handle.close()
            runtime.log_handle = None

    def _terminate(self, runtime: _RuntimeProcess) -> None:
        try:
            parent = validate_identity(runtime.identity)
        except IdentityMismatch as error:
            # An exec transition changes the executable at the same PID. It is
            # safe to accept only when that exact PID still carries this
            # launch's random token. If the root is gone but token-owned
            # descendants remain, clean those descendants without touching
            # the reused/unrelated PID.
            parent = self._refresh_runtime_identity(runtime)
            if parent is None:
                token = runtime.identity.ownership_token
                if not token or not self._token_processes(token):
                    raise RuntimeError(
                        f"Refusing to stop unverifiable PID {runtime.identity.pid}."
                    ) from error
        except IdentityInspectionFailed as error:
            raise RuntimeError(
                f"Refusing to stop unverifiable PID {runtime.identity.pid}."
            ) from error
        self._cleanup_owned_family(runtime, parent)
        self._close_runtime_handles(runtime)

    def stop(self, service_id: str) -> ManagedService:
        with self._lock:
            self._pending.pop(service_id, None)
            runtime = self._runtime.get(service_id)
            if runtime is None:
                existing = next(
                    (
                        service
                        for service in self.store.list_services()
                        if service.id == service_id
                    ),
                    ManagedService(
                        id=service_id,
                        component_id=self._specs.get(
                            service_id,
                            ManagedProcessSpec(
                                service_id=service_id,
                                component_id="unknown",
                                label=service_id,
                                executable="unknown",
                            ),
                        ).component_id,
                        service_key=service_id,
                    ),
                )
                existing.desired_running = False
                existing.health = HealthResult(
                    state=HealthState.STOPPED,
                    service_id=service_id,
                )
                existing.process = None
                self.store.save_service(existing)
                return existing
            self._terminate(runtime)
            self._runtime.pop(service_id, None)
            service = self._service_snapshot(
                runtime,
                HealthResult(
                    state=HealthState.STOPPED,
                    service_id=service_id,
                ),
                desired_running=False,
            )
            service.process = None
            self.store.save_service(service)
            self.context.event_sink.emit(
                "service.stopped",
                {"service_id": service_id},
                component_id=runtime.spec.component_id,
                service_id=service_id,
            )
            return service

    def restart(
        self,
        service_id: str,
        *,
        cancellation: CancellationSignal | None = None,
    ) -> ManagedService:
        with self._lock:
            self.stop(service_id)
            return self.start(service_id, cancellation=cancellation)

    def start_all(self) -> list[ManagedService]:
        self.validate_complete()
        return [self.start(service_id) for service_id in self._topological_order()]

    def restore_desired(
        self, *, cancellation: CancellationSignal | None = None
    ) -> dict[str, str]:
        """Restore persisted desired-running services after daemon startup.

        Surviving processes are adopted during registration, so this method
        starts only services whose last durable state requested them to run
        and which are no longer alive.  Failures are isolated per service so a
        broken optional backend cannot prevent the manager API from starting.
        """

        self.validate_complete()
        stored = {
            service.id: service
            for service in self.store.list_services()
            if service.desired_running
        }
        failures: dict[str, str] = {}
        for service_id in self._topological_order():
            if service_id not in stored or service_id in self._runtime:
                continue
            try:
                self.start(service_id, cancellation=cancellation)
            except CancellationRequested:
                break
            except Exception as error:
                message = str(error) or type(error).__name__
                failures[service_id] = message
                self.context.event_sink.emit(
                    "service.restore_failed",
                    {"service_id": service_id, "message": message},
                    component_id=self._specs[service_id].component_id,
                    service_id=service_id,
                )
        return failures

    def stop_all(self) -> list[ManagedService]:
        results = []
        for service_id in reversed(self._topological_order()):
            if service_id in self._runtime or service_id in self._pending:
                results.append(self.stop(service_id))
        return results

    def _topological_order(self) -> tuple[str, ...]:
        result: list[str] = []

        def visit(service_id: str) -> None:
            if service_id in result:
                return
            for dependency in self._specs[service_id].dependencies:
                visit(dependency)
            result.append(service_id)

        for service_id in self._specs:
            visit(service_id)
        return tuple(result)

    def snapshot(self, *, wait_seconds: float = -1) -> list[ManagedService]:
        """The state of every service, asked now.

        Starting a service holds the lock until it answers, half an hour when
        it installs its own packages first. A reader that gives
        ``wait_seconds`` gets the last recorded state after that long; what
        decides about services has to wait for the live one.
        """

        snapshots: list[ManagedService] = []
        live = self._lock.acquire(timeout=wait_seconds)
        try:
            stored = {service.id: service for service in self.store.list_services()}
            for service_id, spec in list(self._specs.items()):
                runtime = self._runtime.get(service_id) if live else None
                if runtime is None:
                    service = stored.get(service_id)
                    if service is None:
                        port = spec.ports[0] if spec.ports else None
                        service = ManagedService(
                            id=service_id,
                            component_id=spec.component_id,
                            service_key=service_id,
                            endpoint=(
                                f"http://127.0.0.1:{port}"
                                if port is not None
                                else None
                            ),
                            port=port,
                            health=HealthResult(
                                state=HealthState.STOPPED,
                                service_id=service_id,
                            ),
                        )
                    snapshots.append(
                        service
                    )
                else:
                    # Probing a silent service again would hold the lock for
                    # its whole timeout; the monitor's last answer will do.
                    health = (
                        runtime.degraded_health.model_copy(deep=True)
                        if runtime.degraded_health is not None
                        else self._health(spec)
                    )
                    snapshots.append(self._service_snapshot(runtime, health))
        finally:
            if live:
                self._lock.release()
        return snapshots

    def _component_slot_removal_safe_locked(self, component_id: str) -> bool:
        if any(
            runtime.spec.component_id == component_id
            for runtime in self._runtime.values()
        ) or any(
            pending.spec.component_id == component_id
            for pending in self._pending.values()
        ):
            return False

        for service in self.store.list_services():
            identity = service.process
            if service.component_id != component_id or identity is None:
                continue
            try:
                process = validate_identity(identity)
            except (IdentityMismatch, IdentityInspectionFailed):
                return False
            if process is not None:
                return False
            token = identity.ownership_token
            if token and self._token_processes(token):
                return False
        return True

    @contextmanager
    def component_slot_removal_guard(self, component_id: str):
        """Hold supervision stable while rollback removes component files.

        A live, pending, or unverifiable process may still execute from the
        active slot. The lock remains held across the caller's pointer update
        and filesystem deletion so a runtime start cannot race the removal.
        """

        with self._lock:
            if not self._component_slot_removal_safe_locked(component_id):
                raise RuntimeError(
                    f"Refusing to remove the {component_id} component slot while "
                    "its managed service is live or unverifiable. Stop the "
                    "service safely before retrying recovery."
                )
            yield

    def monitor_once(self) -> None:
        with self._lock:
            now = time.monotonic()
            for service_id, pending in list(self._pending.items()):
                if pending.due_monotonic > now:
                    continue
                self._pending.pop(service_id, None)
                try:
                    self._start_one(
                        pending.spec,
                        restart_count=pending.restart_count,
                        cancellation=DirectStartSignal(self._stop_event),
                    )
                except CancellationRequested:
                    return  # The Manager is closing.
                except Exception as error:
                    logging.exception("Managed service restart failed: %s", service_id)
                    self._schedule_restart(
                        pending.spec,
                        pending.restart_count,
                        reason=str(error),
                        cause=pending.cause,
                    )
                else:
                    self.context.event_sink.emit(
                        SERVICE_RESTARTED,
                        {
                            "service_id": service_id,
                            "restart_count": pending.restart_count,
                            "reason": pending.cause,
                        },
                        component_id=pending.spec.component_id,
                        service_id=service_id,
                    )

            for service_id, runtime in list(self._runtime.items()):
                try:
                    process = validate_identity(runtime.identity)
                except IdentityMismatch:
                    process = self._refresh_runtime_identity(runtime)
                    if process is None:
                        token = runtime.identity.ownership_token
                        # No positive token proof means this could be a PID
                        # reuse. Leave the runtime untouched and do not
                        # schedule a restart or signal an arbitrary process.
                        if not token or not self._token_processes(token):
                            logging.warning(
                                "Refusing to supervise unverifiable PID %s for %s.",
                                runtime.identity.pid,
                                service_id,
                            )
                            continue
                except IdentityInspectionFailed:
                    logging.warning(
                        "Refusing to supervise uninspectable PID %s for %s.",
                        runtime.identity.pid,
                        service_id,
                    )
                    continue
                exited = process is None
                if (
                    not exited
                    and runtime.degraded_health is not None
                    and time.monotonic() - runtime.probed_monotonic
                    < DEGRADED_PROBE_SECONDS
                ):
                    continue
                health = (
                    HealthResult(
                        state=HealthState.UNHEALTHY,
                        service_id=service_id,
                        message="Managed process exited.",
                    )
                    if exited
                    else self._health(runtime.spec)
                )
                returned = time.monotonic()
                runtime.degraded_health = None
                if not exited and health.state == HealthState.HEALTHY:
                    runtime.health_failures = 0
                    runtime.silent_since_at = ""
                    if (
                        now - runtime.started_monotonic
                        >= runtime.spec.restart.stable_after_seconds
                    ):
                        runtime.restart_count = 0
                    self._save_runtime_service(
                        runtime,
                        self._service_snapshot(runtime, health),
                    )
                    continue
                runtime.health_failures += 1
                if not runtime.silent_since_at:
                    runtime.silent_since_at = datetime.now(timezone.utc).isoformat()
                    runtime.silent_seconds = 0.0
                else:
                    runtime.silent_seconds += min(
                        returned - runtime.probed_monotonic, SILENCE_GAP_SECONDS
                    )
                runtime.probed_monotonic = returned
                reason = health.message
                if not exited and health.details.get("failure") == "timeout":
                    if runtime.silent_seconds < UNRESPONSIVE_RESTART_SECONDS:
                        # Only refused or wrong answers in a row count towards
                        # the threshold; the silence keeps its first moment.
                        runtime.health_failures = 0
                        runtime.degraded_health = HealthResult(
                            state=HealthState.DEGRADED,
                            service_id=service_id,
                            message="No answer yet; the process is running.",
                            details={
                                "failure": "timeout",
                                "since": runtime.silent_since_at,
                            },
                        )
                        self._save_runtime_service(
                            runtime,
                            self._service_snapshot(runtime, runtime.degraded_health),
                        )
                        continue
                    reason = f"No answer for {int(runtime.silent_seconds)} seconds."
                elif (
                    not exited
                    and runtime.health_failures
                    < runtime.spec.restart.health_failure_threshold
                ):
                    self._save_runtime_service(
                        runtime,
                        self._service_snapshot(runtime, health),
                        force=True,
                    )
                    continue
                if not exited:
                    self._terminate(runtime)
                else:
                    # The launcher can exit while leaving a server child
                    # behind.  Clean that positively token-matched family
                    # before the restart can contend with its port.
                    self._cleanup_owned_family(runtime, None)
                    self._close_runtime_handles(runtime)
                self._runtime.pop(service_id, None)
                self._schedule_restart(
                    runtime.spec,
                    runtime.restart_count,
                    reason=reason,
                    health_failures=runtime.health_failures,
                )
                if service_id in self._pending:
                    # Until the restart, readers get this: wanted, and not
                    # running. Saved last, so an error here cannot prevent it.
                    ended = self._service_snapshot(
                        runtime,
                        HealthResult(
                            state=HealthState.UNHEALTHY,
                            service_id=service_id,
                            message=reason,
                        ),
                    )
                    self.store.save_service(
                        ended.model_copy(update={"process": None})
                    )

    def _schedule_restart(
        self,
        spec: ManagedProcessSpec,
        previous_restart_count: int,
        *,
        reason: str = "",
        cause: str = "",
        health_failures: int = 0,
    ) -> None:
        next_count = previous_restart_count + 1
        if next_count > spec.restart.maximum_restarts:
            failed = ManagedService(
                id=spec.service_id,
                component_id=spec.component_id,
                service_key=spec.service_id,
                desired_running=True,
                port=spec.ports[0] if spec.ports else None,
                health=HealthResult(
                    state=HealthState.FAILED,
                    service_id=spec.service_id,
                    message="Restart circuit breaker is open.",
                ),
                restart_count=previous_restart_count,
            )
            self.store.save_service(failed)
            self.context.event_sink.emit(
                "service.failed",
                {
                    "service_id": spec.service_id,
                    "restart_count": previous_restart_count,
                    "reason": reason,
                    "health_failures": health_failures,
                },
                component_id=spec.component_id,
                service_id=spec.service_id,
            )
            return
        delay = min(
            spec.restart.maximum_backoff_seconds,
            spec.restart.base_backoff_seconds * (2 ** (next_count - 1)),
        )
        self._pending[spec.service_id] = _PendingRestart(
            spec=spec,
            restart_count=next_count,
            due_monotonic=time.monotonic() + delay,
            cause=cause or reason,
        )
        self.context.event_sink.emit(
            "service.restart_scheduled",
            {
                "service_id": spec.service_id,
                "restart_count": next_count,
                "delay_seconds": delay,
                "reason": reason,
                "health_failures": health_failures,
            },
            component_id=spec.component_id,
            service_id=spec.service_id,
        )

    def start_monitoring(self) -> None:
        if self._monitor_thread and self._monitor_thread.is_alive():
            return
        self._stop_event.clear()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            name="pandrator-manager-supervisor",
            daemon=True,
        )
        self._monitor_thread.start()

    def _monitor_loop(self) -> None:
        while not self._stop_event.wait(self.monitor_interval_seconds):
            try:
                self.monitor_once()
            except Exception:
                logging.exception("Supervisor monitor iteration failed")

    def shutdown(self, *, stop_children: bool = False) -> None:
        self._stop_event.set()
        if self._monitor_thread:
            self._monitor_thread.join(timeout=5)
        if stop_children:
            self.stop_all()
        else:
            # The OS duplicates the log handle into each child. Closing the
            # daemon's copy permits manager restart/adoption without stopping
            # the service or holding the log file open in the old instance.
            with self._lock:
                for runtime in self._runtime.values():
                    if runtime.log_handle:
                        runtime.log_handle.close()
                        runtime.log_handle = None
                    process = runtime.process
                    if process is not None and process.poll() is None:
                        # Ownership is intentionally handed to the next
                        # manager instance. Keep a waiter alive in this
                        # process so an eventual exit is reaped cleanly.
                        threading.Thread(
                            target=process.wait,
                            name=f"pandrator-service-reaper-{process.pid}",
                            daemon=True,
                        ).start()
                    runtime.process = None
