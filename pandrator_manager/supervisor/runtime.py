"""Typed process supervision with durable identity and bounded restart policy."""

from __future__ import annotations

import errno
import logging
import os
import secrets
import shutil
import signal
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

import psutil

from ..components.audiocpp_server_options import sync_server_options
from ..context import CancellationSignal, CancellationToken, DirectStartSignal, ManagerContext
from ..control_files import detached_process_options
from ..errors import CancellationRequested
from ..failures import ServiceFailure, log_last_words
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
from ..processes.written_bytes import (
    INSTALLING_BYTES as INSTALLING_BYTES,
)
from ..processes.written_bytes import (
    INSTALLING_STALL_SECONDS as INSTALLING_STALL_SECONDS,
)
from ..processes.written_bytes import (
    WRITTEN_SAMPLE_SECONDS as WRITTEN_SAMPLE_SECONDS,
)
from ..processes.written_bytes import WrittenBytes as _WrittenBytes
from ..redaction import DiagnosticRedactor
from ..state import ManagerStore
from ..state.store import SERVICE_RESTARTED
from .health import probe_health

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
STARTUP_LIMIT_FACTOR = 6
# From this much on, a start is reported as an installation.
INSTALLING_REPORT_BYTES = 20_000_000
# How long a starting service may produce nothing for before the page says so.
START_SILENCE_SECONDS = 20.0
START_SILENCE_MINUTE_SECONDS = 60.0
# A service without a readiness probe must live this long before it counts as healthy.
NO_PROBE_SURVIVAL_SECONDS = 2.0
# After a check of one service fails, wait this long before trying it again.
CHECK_FAILURE_PAUSE_SECONDS = 5.0



# Exit statuses Windows programs return, as people find them on the web.
_WINDOWS_STOP_WORDS = {
    0xC0000135: "a file it needs is missing",
    0xC0000005: "it crashed",
    0xC000007B: "it is not made for this computer",
    0xC000001D: "this processor lacks an instruction it needs",
}
_SIGNAL_STOP_WORDS = {
    "SIGILL": "this processor lacks an instruction it needs",
    "SIGSEGV": "it crashed",
    "SIGKILL": "the system ended it, often because memory ran out",
}


def _duration_words(seconds: float) -> str:
    if seconds < 1:
        return f"{seconds:g} seconds"
    total = int(round(seconds))
    if total >= 60:
        minutes, rest = divmod(total, 60)
        minute_words = f"{minutes} minute" + ("" if minutes == 1 else "s")
        if rest == 0:
            return minute_words
        return f"{minute_words} {rest} second" + ("" if rest == 1 else "s")
    return f"{total} second" + ("" if total == 1 else "s")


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
    # How the process ended, and why in words for a person.
    exit_code: int | None = None
    exit_signal: str | None = None
    failure: str | None = None


@dataclass(slots=True)
class _PendingRestart:
    spec: ManagedProcessSpec
    restart_count: int
    due_monotonic: float
    # Why the service was ended or found ended, kept over failed attempts to start it.
    cause: str = ""


class _StartCancellation:
    """Ends one start on its caller's wish, a stop request or Manager shutdown."""

    def __init__(
        self,
        external: CancellationSignal | None,
        local: CancellationToken,
        closing: threading.Event,
    ) -> None:
        self._external = external
        self._local = local
        self._closing = closing

    @property
    def requested(self) -> bool:
        return (
            self._closing.is_set()
            or self._local.requested
            or (self._external is not None and self._external.requested)
        )

    def raise_if_requested(self) -> None:
        if self.requested:
            raise CancellationRequested()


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
        self._starting_lock = threading.Lock()
        # One signal for each start that is under way or waits for its turn, with
        # the names of its service and component, so that stop() can end the wait
        # before it asks for the supervisor lock.
        self._starting: list[tuple[CancellationToken, str, str]] = []
        self._check_retry_until: dict[str, float] = {}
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

    def _store_stopped_service(self, existing: ManagedService) -> None:
        stopped = existing.model_copy(deep=True)
        stopped.process = None
        stopped.exit_code = None
        stopped.exit_signal = None
        stopped.failure = None
        stopped.health = HealthResult(
            state=HealthState.STOPPED,
            service_id=existing.id,
        )
        self.store.save_service(stopped)

    def _adopt_if_owned(self, spec: ManagedProcessSpec) -> None:
        existing = next(
            (
                service
                for service in self.store.list_services()
                if service.id == spec.service_id
            ),
            None,
        )
        if existing is None:
            return
        if existing.process is None:
            if existing.health is not None and existing.health.state in {
                HealthState.HEALTHY,
                HealthState.DEGRADED,
                HealthState.STARTING,
            }:
                self._store_stopped_service(existing)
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
                    self._store_stopped_service(existing)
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
                self._store_stopped_service(existing)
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
            exit_code=runtime.exit_code,
            exit_signal=runtime.exit_signal,
            failure=runtime.failure,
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

    @staticmethod
    def _exit_status(process: subprocess.Popen | None) -> tuple[int | None, str | None]:
        """The exit code or signal name of a process that has ended."""

        if process is None:
            return None, None
        code = process.poll()
        if code is None:
            return None, None
        if code < 0:
            try:
                name = signal.Signals(-code).name
            except ValueError:
                name = f"SIG{-code}"
            return None, name
        return int(code), None

    @staticmethod
    def _program_name(executable: str) -> str:
        return executable.replace("\\", "/").rsplit("/", 1)[-1] or executable

    @staticmethod
    def _product_name(spec: ManagedProcessSpec) -> str:
        return {
            "audio_cpp": "audio.cpp",
            "pandrator": "Pandrator",
        }.get(spec.component_id, spec.label)

    @staticmethod
    def _file_size(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def _log_path(self, spec: ManagedProcessSpec) -> Path:
        return self.context.layout.logs / "services" / f"{spec.service_id}.log"

    def _log_words(self, log_path: Path | None) -> str:
        if log_path is None:
            return ""
        return log_last_words(
            log_path,
            redact=DiagnosticRedactor(self.context.layout.workspace).text,
        )

    def _stopped_sentence(
        self,
        spec: ManagedProcessSpec,
        *,
        during_start: bool,
        exit_code: int | None,
        exit_signal: str | None,
        log_path: Path | None,
    ) -> str:
        if exit_code is not None:
            if 0xC0000000 <= exit_code <= 0xFFFFFFFF:
                status = f"exit code 0x{exit_code:08X}"
                words = _WINDOWS_STOP_WORDS.get(exit_code)
                if words is not None:
                    status += f": {words}"
            else:
                status = f"exit code {exit_code}"
        elif exit_signal is not None:
            status = exit_signal
            words = _SIGNAL_STOP_WORDS.get(exit_signal)
            if words is not None:
                status += f": {words}"
        else:
            status = None
        if status is not None:
            where = "during its start" if during_start else "while it was running"
            sentence = f"{spec.label} stopped {where} ({status})."
        elif during_start:
            sentence = (
                f"{spec.label} did not answer within "
                f"{_duration_words(spec.startup_timeout_seconds)} of its start."
            )
        else:
            sentence = f"{spec.label} stopped for an unknown reason."
        words = self._log_words(log_path)
        if words:
            sentence += f" It says: {words}"
        elif log_path is not None:
            sentence += f" See {log_path}."
        return sentence

    def _launch_sentence(
        self,
        spec: ManagedProcessSpec,
        error: BaseException,
        log_path: Path,
    ) -> str:
        program = self._program_name(spec.executable)
        product = self._product_name(spec)
        error_number = getattr(error, "errno", None)
        if isinstance(error, FileNotFoundError) or error_number == errno.ENOENT:
            return (
                f"{program} is missing. An antivirus program may have removed it. "
                f"Repair {product} on the Manager's page."
            )
        if isinstance(error, PermissionError) or error_number in {
            errno.EACCES,
            errno.EPERM,
        }:
            return (
                f"{program} cannot be started because another program blocks it. "
                "An antivirus program may be the cause. "
                f"Repair {product} on the Manager's page."
            )
        return f"{program} could not be started: {error}. See {log_path}."

    def _save_failed_start(
        self,
        spec: ManagedProcessSpec,
        *,
        failure: str,
        desired_running: bool,
        exit_code: int | None = None,
        exit_signal: str | None = None,
        health_state: HealthState = HealthState.FAILED,
    ) -> None:
        port = spec.ports[0] if spec.ports else None
        service = ManagedService(
            id=spec.service_id,
            component_id=spec.component_id,
            service_key=spec.service_id,
            desired_running=desired_running,
            endpoint=f"http://127.0.0.1:{port}" if port is not None else None,
            port=port,
            health=HealthResult(
                state=health_state,
                service_id=spec.service_id,
                message=failure,
            ),
            process=None,
            exit_code=exit_code,
            exit_signal=exit_signal,
            failure=failure,
        )
        try:
            self.store.save_service(service)
        except Exception:
            logging.exception(
                "Could not record the failed start of managed service %s",
                spec.service_id,
            )

    def request_stop(self, service_ids: Iterable[str] = ()) -> None:
        """Ask the services that are starting now to end their start."""

        selected = {str(value) for value in service_ids}
        with self._starting_lock:
            for token, service_id, component_id in self._starting:
                if not selected or service_id in selected or component_id in selected:
                    token.request()

    def starting_names(self) -> set[str]:
        """The service and component names of starts that are under way."""

        with self._starting_lock:
            names: set[str] = set()
            for _token, service_id, component_id in self._starting:
                names.add(service_id)
                names.add(component_id)
            return names

    @contextmanager
    def _within_reach_of_stop(
        self, service_id: str, component_id: str, stoppable: bool
    ) -> Iterator[CancellationToken]:
        """Give one start a signal that stop() finds until the start has ended."""

        token = CancellationToken()
        if stoppable:
            with self._starting_lock:
                self._starting.append((token, service_id, component_id))
        try:
            yield token
        finally:
            if stoppable:
                with self._starting_lock:
                    self._starting[:] = [
                        entry for entry in self._starting if entry[0] is not token
                    ]

    def _start_one(
        self,
        spec: ManagedProcessSpec,
        *,
        restart_count: int = 0,
        cancellation: CancellationSignal | None = None,
        report: Callable[[str, int], None] | None = None,
        stoppable: bool = True,
    ) -> ManagedService:
        with self._within_reach_of_stop(
            spec.service_id, spec.component_id, stoppable
        ) as local:
            return self._start_one_tracked(
                spec,
                restart_count=restart_count,
                cancellation=_StartCancellation(cancellation, local, self._stop_event),
                report=report,
            )

    def _start_one_tracked(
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
        log_path = self._log_path(spec)
        try:
            self._check_ports(spec)
        except RuntimeError as error:
            failure = str(error)
            self._save_failed_start(
                spec,
                failure=failure,
                desired_running=prior_desired_running,
                health_state=HealthState.STOPPED,
            )
            raise ServiceFailure(failure) from error
        self._update_server_options(spec)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        self._rotate_log(log_path)
        log_handle = log_path.open("ab", buffering=0)
        if cancellation is not None:
            if cancellation.requested:
                log_handle.close()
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
                **detached_process_options(),
            )
            child = psutil.Process(process.pid)
            identity = capture_identity(
                child,
                manager_instance_id=self.manager_instance_id,
                ownership_token=ownership_token,
            )
        except (OSError, psutil.Error) as error:
            if process is not None and process.poll() is None:
                CommandRunner.terminate_tree(process)
            log_handle.close()
            exit_code, exit_signal = self._exit_status(process)
            if isinstance(error, psutil.Error) and (
                exit_code is not None or exit_signal is not None
            ):
                failure = self._stopped_sentence(
                    spec,
                    during_start=True,
                    exit_code=exit_code,
                    exit_signal=exit_signal,
                    log_path=log_path,
                )
            else:
                failure = self._launch_sentence(spec, error, log_path)
            self._save_failed_start(
                spec,
                failure=failure,
                desired_running=prior_desired_running,
                exit_code=exit_code,
                exit_signal=exit_signal,
            )
            raise ServiceFailure(failure) from error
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
        last_tick = started
        elapsed = 0.0
        last_growth_elapsed = 0.0
        written = _WrittenBytes(
            child,
            started,
            sample_seconds=WRITTEN_SAMPLE_SECONDS,
        )
        log_size = self._file_size(log_path)
        written_seen = 0
        last_silence_text = ""
        install_detail = ""
        exit_code: int | None = None
        exit_signal: str | None = None
        while True:
            real_now = time.monotonic()
            # Time asleep counts as one capped step, not as hours of waiting.
            step = min(max(real_now - last_tick, 0.0), SILENCE_GAP_SECONDS)
            last_tick = real_now
            elapsed += step
            logical_now = started + elapsed
            sampled = written.sample(logical_now)
            grew = False
            if written.total > written_seen:
                written_seen = written.total
                grew = True
            current_log_size = self._file_size(log_path)
            if current_log_size != log_size:
                log_size = current_log_size
                grew = True
            if grew:
                last_growth_elapsed = elapsed
            name = "Pandrator" if spec.component_id == "pandrator" else spec.label
            if (
                sampled
                and report is not None
                and written.total >= INSTALLING_REPORT_BYTES
            ):
                install_detail = (
                    f"{name} is setting itself up at its first start: "
                    f"{written.total / 1e6:,.0f} MB written so far"
                )
                report(install_detail, written.total)
            if report is not None:
                silent = elapsed - last_growth_elapsed
                if silent >= START_SILENCE_SECONDS:
                    if written.total >= INSTALLING_REPORT_BYTES:
                        if silent >= START_SILENCE_MINUTE_SECONDS:
                            silence_text = "Nothing has arrived for a minute."
                        else:
                            seconds = max(20, int(silent // 10) * 10)
                            silence_text = f"Nothing has arrived for {seconds} seconds."
                    elif silent >= START_SILENCE_MINUTE_SECONDS:
                        silence_text = (
                            f"{name} is still starting. "
                            "Loading a large model can take a few minutes."
                        )
                    else:
                        silence_text = f"{name} is starting"
                    if silence_text != last_silence_text:
                        report(silence_text, written.total)
                        last_silence_text = silence_text
                elif last_silence_text:
                    report(install_detail or f"{name} is starting", written.total)
                    last_silence_text = ""
            if elapsed >= spec.startup_timeout_seconds and (
                not written.going_on(logical_now)
                or elapsed >= spec.startup_timeout_seconds * STARTUP_LIMIT_FACTOR
            ):
                break
            if cancellation is not None and cancellation.requested:
                break
            if process.poll() is not None:
                exit_code, exit_signal = self._exit_status(process)
                break
            if (
                spec.readiness.kind == "none"
                and elapsed < NO_PROBE_SURVIVAL_SECONDS
            ):
                time.sleep(0.2)
                continue
            health = probe_health(spec)
            if cancellation is not None and cancellation.requested:
                break  # It came while the service was being asked.
            if health.state == HealthState.HEALTHY:
                # Readiness can be reached only after a shell launcher has
                # exec'd the real server. Refresh the durable identity before
                # publishing it so later monitoring/adoption sees the same
                # executable that is actually serving traffic.
                self._refresh_runtime_identity(runtime)
                runtime.failure = None
                runtime.exit_code = None
                runtime.exit_signal = None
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
        cancelled = cancellation is not None and cancellation.requested
        self._terminate(runtime)
        self._empty_temporary(spec)
        self._runtime.pop(spec.service_id, None)
        if cancelled:
            runtime.failure = None
            runtime.exit_code = None
            runtime.exit_signal = None
            failure = ""
        else:
            failure = self._stopped_sentence(
                spec,
                during_start=True,
                exit_code=exit_code,
                exit_signal=exit_signal,
                log_path=log_path,
            )
            runtime.failure = failure
            runtime.exit_code = exit_code
            runtime.exit_signal = exit_signal
        service = self._service_snapshot(
            runtime,
            HealthResult(
                state=HealthState.FAILED,
                service_id=spec.service_id,
                message=failure,
            ),
            desired_running=prior_desired_running,
        )
        service.process = None
        self._save_runtime_service(runtime, service, force=True)
        if cancellation is not None:
            cancellation.raise_if_requested()
        raise ServiceFailure(failure)

    def start(
        self,
        service_id: str,
        *,
        cancellation: CancellationSignal | None = None,
        report: Callable[[str, int], None] | None = None,
        stoppable: bool = True,
    ) -> ManagedService:
        """Start a service and its dependencies, and wait until it answers.

        ``cancellation`` ends the wait and the process; the first start of an
        engine can install packages for half an hour, and tells ``report`` how
        far it is.
        """

        known = self._specs.get(service_id)
        # The signal is there before the start lock is asked for: a start that
        # waits for another service can be stopped too.
        with (
            self._within_reach_of_stop(
                service_id,
                known.component_id if known is not None else service_id,
                stoppable,
            ) as local,
            self._lock,
        ):
            self.validate_complete()
            if service_id in self._runtime:
                runtime = self._runtime[service_id]
                health = probe_health(runtime.spec)
                return self._service_snapshot(runtime, health)
            try:
                spec = self._specs[service_id]
            except KeyError:
                raise KeyError(f"Unknown managed service: {service_id}") from None
            nested: CancellationSignal | None = cancellation
            if stoppable:
                nested = _StartCancellation(cancellation, local, self._stop_event)
                nested.raise_if_requested()
            for dependency in spec.dependencies:
                self.start(
                    dependency,
                    cancellation=nested,
                    report=report,
                    stoppable=stoppable,
                )
            self._pending.pop(service_id, None)
            return self._start_one(
                spec,
                cancellation=nested,
                report=report,
                stoppable=stoppable,
            )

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
        self.request_stop((service_id,))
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
        stoppable: bool = True,
    ) -> ManagedService:
        with self._lock:
            self.stop(service_id)
            return self.start(
                service_id,
                cancellation=cancellation,
                stoppable=stoppable,
            )

    def restore_desired(
        self,
        *,
        cancellation: CancellationSignal | None = None,
        lifecycle_lock: Any = None,
    ) -> dict[str, str]:
        """Restore persisted desired-running services after daemon startup.

        Surviving processes are adopted during registration, so this method
        starts only services whose last durable state requested them to run
        and which are no longer alive.  Failures are isolated per service so a
        broken optional backend cannot prevent the manager API from starting.
        ``lifecycle_lock`` is taken for each service's own start, so another
        service can open or stop between them.
        """

        self.validate_complete()
        failures: dict[str, str] = {}
        for service_id in self._topological_order():
            if cancellation is not None and cancellation.requested:
                break
            try:
                if lifecycle_lock is None:
                    if not self._restore_is_wanted(service_id):
                        continue
                    self.start(
                        service_id,
                        cancellation=cancellation,
                        stoppable=True,
                    )
                else:
                    with lifecycle_lock:
                        if cancellation is not None and cancellation.requested:
                            break
                        if not self._restore_is_wanted(service_id):
                            continue
                        self.start(
                            service_id,
                            cancellation=cancellation,
                            stoppable=True,
                        )
            except CancellationRequested:
                if cancellation is not None and cancellation.requested:
                    break
                continue
            except Exception as error:
                message = str(error) or type(error).__name__
                failures[service_id] = message
                spec = self._specs.get(service_id)
                self.context.event_sink.emit(
                    "service.restore_failed",
                    {"service_id": service_id, "message": message},
                    component_id=spec.component_id if spec is not None else None,
                    service_id=service_id,
                )
        return failures

    def _restore_is_wanted(self, service_id: str) -> bool:
        """Whether a service still deserves its restored start, read now."""

        if service_id not in self._specs or service_id in self._runtime:
            return False
        return any(
            service.id == service_id and service.desired_running
            for service in self.store.list_services()
        )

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

    def service_process_status(self, service_id: str) -> str:
        """Whether a service runs, will be started again, or has ended.

        Returns ``"running"``, ``"restarting"``, ``"ended"`` or ``"unknown"``.
        A process registered in the runtime is checked directly, so a process
        that ended before the monitor noticed still reports ``"restarting"``
        while its restart policy allows another try and ``"ended"`` once the
        circuit breaker is open.
        """
        with self._lock:
            runtime = self._runtime.get(service_id)
            if runtime is not None:
                try:
                    process = psutil.Process(runtime.identity.pid)
                    alive = process.is_running() and abs(
                        process.create_time() - runtime.identity.create_time
                    ) <= 0.01
                except psutil.NoSuchProcess:
                    alive = False
                except (psutil.AccessDenied, OSError):
                    return "running"
                if alive:
                    return "running"
                if runtime.restart_count < runtime.spec.restart.maximum_restarts:
                    return "restarting"
                return "ended"
            if service_id in self._pending:
                return "restarting"
            stored = next(
                (service for service in self.store.list_services() if service.id == service_id),
                None,
            )
            if stored is None:
                return "unknown"
            if stored.process is not None:
                try:
                    process = psutil.Process(stored.process.pid)
                    alive = process.is_running() and abs(
                        process.create_time() - stored.process.create_time
                    ) <= 0.01
                except psutil.NoSuchProcess:
                    alive = False
                except (psutil.AccessDenied, OSError):
                    return "running"
                if alive:
                    return "running"
                return "ended"
            if not stored.desired_running:
                return "ended"
            if stored.health is not None and stored.health.state == HealthState.FAILED:
                return "ended"
            return "restarting"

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
                        else probe_health(spec)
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
                spec = self._specs.get(service_id)
                if spec is None:
                    continue
                try:
                    self._start_one(
                        spec,
                        restart_count=pending.restart_count,
                        cancellation=DirectStartSignal(self._stop_event),
                    )
                except CancellationRequested:
                    if self._stop_event.is_set():
                        return  # The Manager is closing.
                    continue  # Someone stopped this service while it restarted.
                except Exception as error:
                    logging.exception("Managed service restart failed: %s", service_id)
                    self._schedule_restart(
                        spec,
                        pending.restart_count,
                        reason=str(error),
                        cause=pending.cause,
                        failure=str(error),
                    )
                else:
                    self.context.event_sink.emit(
                        SERVICE_RESTARTED,
                        {
                            "service_id": service_id,
                            "restart_count": pending.restart_count,
                            "reason": pending.cause,
                        },
                        component_id=spec.component_id,
                        service_id=service_id,
                    )

            first_error: Exception | None = None
            for service_id, runtime in list(self._runtime.items()):
                if self._check_retry_until.get(service_id, 0.0) > time.monotonic():
                    continue
                try:
                    self._check_one(service_id, runtime)
                except Exception as error:
                    logging.exception("Supervisor check failed for %s", service_id)
                    self._check_retry_until[service_id] = (
                        time.monotonic() + CHECK_FAILURE_PAUSE_SECONDS
                    )
                    if first_error is None:
                        first_error = error
                else:
                    self._check_retry_until.pop(service_id, None)
            for service_id in list(self._check_retry_until):
                if service_id not in self._runtime:
                    self._check_retry_until.pop(service_id, None)
            if first_error is not None:
                raise first_error

    def _check_one(self, service_id: str, runtime: _RuntimeProcess) -> None:
        now = time.monotonic()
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
                    return
        except IdentityInspectionFailed:
            logging.warning(
                "Refusing to supervise uninspectable PID %s for %s.",
                runtime.identity.pid,
                service_id,
            )
            return
        exited = process is None
        exit_code: int | None = None
        exit_signal: str | None = None
        exited_message = ""
        if exited:
            exit_code, exit_signal = self._exit_status(runtime.process)
            if exit_code is not None:
                exited_message = f"Managed process exited (exit code {exit_code})."
            elif exit_signal is not None:
                exited_message = f"Managed process exited ({exit_signal})."
            else:
                exited_message = "Managed process exited."
        if (
            not exited
            and runtime.degraded_health is not None
            and time.monotonic() - runtime.probed_monotonic
            < DEGRADED_PROBE_SECONDS
        ):
            return
        health = (
            HealthResult(
                state=HealthState.UNHEALTHY,
                service_id=service_id,
                message=exited_message,
            )
            if exited
            else probe_health(runtime.spec)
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
            return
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
                return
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
            return
        if not exited:
            self._terminate(runtime)
        else:
            # The launcher can exit while leaving a server child
            # behind.  Clean that positively token-matched family
            # before the restart can contend with its port.
            self._cleanup_owned_family(runtime, None)
            self._close_runtime_handles(runtime)
        self._runtime.pop(service_id, None)
        failure = ""
        if exited:
            failure = self._stopped_sentence(
                runtime.spec,
                during_start=False,
                exit_code=exit_code,
                exit_signal=exit_signal,
                log_path=self._log_path(runtime.spec),
            )
            runtime.exit_code = exit_code
            runtime.exit_signal = exit_signal
            runtime.failure = failure
        self._schedule_restart(
            runtime.spec,
            runtime.restart_count,
            reason=reason,
            failure=failure,
            exit_code=exit_code,
            exit_signal=exit_signal,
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
            self.store.save_service(ended.model_copy(update={"process": None}))

    def _schedule_restart(
        self,
        spec: ManagedProcessSpec,
        previous_restart_count: int,
        *,
        reason: str = "",
        cause: str = "",
        failure: str = "",
        exit_code: int | None = None,
        exit_signal: str | None = None,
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
                exit_code=exit_code,
                exit_signal=exit_signal,
                failure=failure or reason or None,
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
