"""Per-workspace Pandrator Manager daemon."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Protocol, cast

import psutil
from waitress import wasyncore
from waitress.channel import HTTPChannel
from waitress.proxy_headers import PROXY_HEADERS, clear_untrusted_headers
from waitress.server import create_server as _create_server

from ._version import __version__
from .api import create_api
from .application import ManagerApplication, create_application
from .auth import ensure_client_secret, protect_path
from .autostart import autostart_adapter
from .components.kept_downloads import tidy as tidy_kept_downloads
from .components.slots import active_component_path
from .context import DirectStartSignal, WorkspaceLayout
from .control_files import atomic_write, is_loopback
from .desktop import host_process_environment
from .launcher_runtime import (
    _launcher_is_running,
    _newer_than,
    _recorded_version,
    refresh_stable_launcher,
)
from .models import (
    ConnectionDescriptor,
    DesiredComponentState,
    ManagedProcessSpec,
    ProcessIdentity,
)
from .network import (
    EndpointExposure,
    load_network_configuration,
)
from .operations import OperationEngine
from .processes.identity import (
    IdentityInspectionFailed,
    IdentityMismatch,
    capture_identity,
    validate_identity,
)
from .releases.handoff import (
    ManagerHandoffCoordinator,
    cleanup_manager_helpers,
    pending_handoffs,
    run_handoff,
)
from .runtime_specs import (
    component_runtime_spec,
    pandrator_runtime_specs,
    silero_runtime_spec,
)
from .supervisor import ProcessSupervisor
from .uninstall import (
    UninstallHandoffCoordinator,
    pending_uninstalls,
    uninstall_control_root,
    uninstall_helper_command,
)


class _ApiTrigger(Protocol):
    def pull_trigger(self, thunk: Callable[[], None] | None = None) -> None:
        del thunk
        raise NotImplementedError


class _ApiTaskDispatcher(Protocol):
    def shutdown(self, cancel_pending: bool = True, timeout: float = 5) -> bool:
        del cancel_pending, timeout
        raise NotImplementedError


class _ApiServer(Protocol):
    @property
    def _map(self) -> dict[int, wasyncore.dispatcher]: ...

    @property
    def trigger(self) -> _ApiTrigger: ...

    @property
    def effective_port(self) -> str | int: ...

    @property
    def task_dispatcher(self) -> _ApiTaskDispatcher: ...

    def run(self) -> None: ...

    def close(self) -> None: ...


FORWARDED_HEADERS = tuple(sorted(PROXY_HEADERS))


# bind_host is a validated numeric IP with one listener; installed stubs omit
# consumed server fields and the dispatcher's supported float timeout.
create_server = cast(Callable[..., _ApiServer], _create_server)


class ManagerAlreadyRunning(RuntimeError):
    pass


def _close_api_connections(channels: dict[int, wasyncore.dispatcher]) -> None:
    # HTTPChannel.close() does not wake writers waiting on the output condition.
    # Notify them before closing the remaining listener/trigger descriptors.
    for channel in list(channels.values()):
        if isinstance(channel, HTTPChannel):
            channel.handle_close()
    # Waitress's stubs describe sockets here; its native map holds dispatchers.
    close_all = cast(Callable[[dict[int, wasyncore.dispatcher]], None], wasyncore.close_all)
    close_all(channels)


class ManagerInstanceLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.instance_id = str(uuid.uuid4())
        self.acquired = False
        self.identity: ProcessIdentity | None = None

    def acquire(self) -> ProcessIdentity:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        protect_path(self.path.parent, directory=True)
        identity = capture_identity(
            psutil.Process(os.getpid()),
            manager_instance_id=self.instance_id,
        )
        payload = {
            **identity.model_dump(mode="json"),
            "created_at": time.time(),
        }
        for _attempt in range(2):
            try:
                descriptor = os.open(
                    self.path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                    0o600,
                )
            except FileExistsError:
                try:
                    current = json.loads(self.path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    current = {}
                raw_pid = 0
                try:
                    raw_pid = int(current.get("pid") or 0)
                except (AttributeError, TypeError, ValueError):
                    pass
                try:
                    existing_identity = ProcessIdentity.model_validate(
                        {
                            key: current.get(key)
                            for key in (
                                "pid",
                                "create_time",
                                "executable",
                                "manager_instance_id",
                            )
                        }
                    )
                    identity_complete = True
                    owner = validate_identity(existing_identity)
                except ValueError:
                    identity_complete = False
                    owner = None
                except IdentityMismatch:
                    identity_complete = True
                    owner = None
                except IdentityInspectionFailed as error:
                    raise ManagerAlreadyRunning(
                        "Could not safely inspect the existing manager owner."
                    ) from error
                if owner is not None:
                    raise ManagerAlreadyRunning(
                        f"Workspace is already managed by PID {owner.pid}."
                    ) from None
                if (
                    not identity_complete
                    and raw_pid > 0
                    and psutil.pid_exists(raw_pid)
                ):
                    raise ManagerAlreadyRunning(
                        "A live legacy manager lock cannot be verified safely."
                    ) from None
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                continue
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            protect_path(self.path)
            self.acquired = True
            self.identity = identity
            return identity
        raise ManagerAlreadyRunning("Could not acquire the manager instance lock.")

    def release(self) -> None:
        if not self.acquired:
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        if payload.get("manager_instance_id") == self.instance_id:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
        self.acquired = False


def _remove_descriptor(path: Path, instance_id: str) -> None:
    try:
        descriptor = ConnectionDescriptor.model_validate_json(
            path.read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return
    if descriptor.instance_id == instance_id:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def installed_component_runtime_specs(
    application: ManagerApplication,
    layout: WorkspaceLayout,
) -> tuple[ManagedProcessSpec, ...]:
    """Build launch specs only for active, manager-qualified component slots."""

    stored = application.store.component_records()
    specs: list[ManagedProcessSpec] = []
    for definition in application.registry.definitions():
        if not definition.service_key:
            continue
        if active_component_path(layout, definition.id) is None:
            continue
        desired = stored.get(definition.id, (None, None))[0]
        if desired is None:
            desired = DesiredComponentState()
        if not desired.present:
            continue
        try:
            resolved = application.registry.driver(definition.id).resolve(
                application.context,
                definition,
                desired,
            )
            spec = component_runtime_spec(layout, definition.id, resolved)
        except Exception:
            logging.exception(
                "Could not resolve managed runtime for %s",
                definition.id,
            )
            continue
        if spec is not None:
            specs.append(spec)
    return tuple(specs)


def keep_loopback_proxy_headers(application: Any) -> Any:
    """Pass forwarded headers on only from a reverse proxy on this computer.

    With ``proxy_hops`` the API reads ``X-Forwarded-*`` through ProxyFix, but
    waitress clears those headers from every peer it was not told to trust, so a
    visitor through a local proxy looked like plain HTTP from 127.0.0.1. This
    trusts any loopback peer (IPv4, IPv6 or mapped) and clears the headers from
    every other, as waitress does.
    """

    def application_behind_loopback_proxy(environ: dict[str, Any], start_response: Any) -> Any:
        if not is_loopback(environ.get("REMOTE_ADDR")):
            clear_untrusted_headers(environ, FORWARDED_HEADERS)
        return application(environ, start_response)

    return application_behind_loopback_proxy


class _RenewalClock(Protocol):
    def monotonic(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class _SystemRenewalClock:
    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


_SYSTEM_RENEWAL_CLOCK = _SystemRenewalClock()
_LAUNCHER_IDLE_TIMEOUT_SECONDS = 600.0
_LAUNCHER_IDLE_POLL_SECONDS = 2.0
_LAUNCHER_RELEASE_TIMEOUT_SECONDS = 15.0
_LAUNCHER_RELEASE_POLL_SECONDS = 0.5
_TRAY_SETTLE_SECONDS = 5.0
_RENEWAL_SHUTDOWN_TIMEOUT_SECONDS = 20.0


def _launcher_renewal_needed(layout: WorkspaceLayout) -> bool:
    if not bool(getattr(sys, "frozen", False)):
        return False
    recorded = _recorded_version(layout)
    return recorded is not None and _newer_than(__version__, recorded)


def _launcher_workspace_idle(layout: WorkspaceLayout, store: Any) -> bool:
    if store.list_operations(active_only=True, limit=1):
        return False
    if pending_handoffs(layout):
        return False
    return not _launcher_is_running(layout, include_tray=False)


def _wait_for_launcher_idle(
    layout: WorkspaceLayout,
    store: Any,
    shutdown: threading.Event,
    clock: _RenewalClock,
    timeout: float,
) -> bool:
    deadline = clock.monotonic() + timeout
    while not shutdown.is_set():
        if _launcher_workspace_idle(layout, store):
            return True
        if clock.monotonic() >= deadline:
            return False
        clock.sleep(_LAUNCHER_IDLE_POLL_SECONDS)
    return False


def _wait_for_launcher_release(
    layout: WorkspaceLayout,
    clock: _RenewalClock,
    timeout: float,
    shutdown: threading.Event | None = None,
) -> None:
    deadline = clock.monotonic() + timeout
    while True:
        if shutdown is not None and shutdown.is_set():
            return
        if not _launcher_is_running(layout):
            return
        if clock.monotonic() >= deadline:
            return
        clock.sleep(_LAUNCHER_RELEASE_POLL_SECONDS)


def _restart_tray(layout: WorkspaceLayout, clock: _RenewalClock) -> None:
    from .tray import launch_tray_background
    from .tray_lifecycle import tray_process_running

    reason = "it could not be started"
    for _attempt in range(2):
        started, reason = launch_tray_background(layout)
        if started:
            clock.sleep(_TRAY_SETTLE_SECONDS)
            if tray_process_running(layout):
                return
            reason = "it did not keep running"
        elif not reason:
            reason = "it could not be started"
    logging.warning(
        "The desktop tray could not be started again after the launcher renewal: %s",
        reason,
    )


def _refresh_launcher_and_entry(layout: WorkspaceLayout) -> bool:
    """Refresh the stable launcher and write the menu entry with it.

    The entry is written only when a packaged newer Manager really replaced
    the launcher, so an entry deleted by somebody does not come back at every
    start.  Writing the entry is best effort and never stops the Manager.
    """

    refreshed = refresh_stable_launcher(layout)
    if refreshed is None:
        return False
    try:
        from .desktop_entry import install_desktop_entry

        install_desktop_entry(layout, refreshed.executable)
    except Exception as error:
        logging.warning(
            "Could not write the application menu entry: %s",
            error,
        )
    return True


def _renew_launcher_and_tray(
    layout: WorkspaceLayout,
    store: Any,
    shutdown: threading.Event,
    *,
    clock: _RenewalClock = _SYSTEM_RENEWAL_CLOCK,
    idle_timeout: float = _LAUNCHER_IDLE_TIMEOUT_SECONDS,
    release_timeout: float = _LAUNCHER_RELEASE_TIMEOUT_SECONDS,
) -> bool:
    """Renew bin's launcher once, stopping and restarting its tray if needed."""

    try:
        if not _launcher_renewal_needed(layout):
            return False
        if not _wait_for_launcher_idle(
            layout,
            store,
            shutdown,
            clock,
            idle_timeout,
        ):
            return False
        from .tray import tray_available
        from .tray_lifecycle import (
            stop_tray_background,
            tray_ends_with_this_process,
            tray_process_running,
        )

        tray_running = tray_process_running(layout)
        if tray_running:
            available, reason = tray_available()
            if not available:
                logging.info(
                    "The stable launcher was not renewed because the running tray "
                    "cannot be restarted: %s",
                    reason,
                )
                return False
            if tray_ends_with_this_process(layout):
                logging.info(
                    "The stable launcher was not renewed because the system "
                    "would stop the Manager together with its tray."
                )
                return False
        stopped_tray = False
        if tray_running:
            stopped, reason = stop_tray_background(layout)
            if reason:
                logging.warning(
                    "The stable launcher was not renewed because the tray could "
                    "not be stopped: %s",
                    reason,
                )
                return False
            stopped_tray = stopped
            _wait_for_launcher_release(
                layout,
                clock,
                release_timeout,
                shutdown,
            )
        if stopped_tray:
            try:
                return _refresh_launcher_and_entry(layout)
            finally:
                _restart_tray(layout, clock)
        return _refresh_launcher_and_entry(layout)
    except Exception as error:
        logging.warning("The stable launcher renewal stopped: %s", error)
        return False


def create_manager_server(api: Any, exposure: EndpointExposure) -> _ApiServer:
    """The waitress server that serves the Manager's API on ``exposure``."""

    application: Any = api
    options: dict[str, Any] = {}
    if exposure.proxy_hops:
        application = keep_loopback_proxy_headers(api)
        options["clear_untrusted_proxy_headers"] = False
    return create_server(
        application,
        host=exposure.bind_host,
        port=exposure.port,
        threads=8,
        channel_timeout=120,
        **options,
    )


def run_daemon(
    workspace: str | Path,
    *,
    port: int | None = None,
    register_silero: bool = True,
    handoff_child: str | None = None,
) -> int:
    layout = WorkspaceLayout.from_value(workspace)
    if handoff_child is None:
        manager_pending = pending_handoffs(layout)
        uninstall_pending = pending_uninstalls(layout)
        if len(manager_pending) + len(uninstall_pending) > 1:
            raise RuntimeError(
                "More than one pending external handoff requires recovery."
            )
        if uninstall_pending:
            command = uninstall_helper_command(
                layout,
                uninstall_pending[0],
            )
            return subprocess.run(
                command,
                cwd=uninstall_control_root(layout),
                env=host_process_environment(),
                stdin=subprocess.DEVNULL,
                shell=False,
                check=False,
            ).returncode
        if manager_pending:
            return run_handoff(layout.workspace, manager_pending[0])
    layout.ensure_base_directories()
    protect_path(layout.state, directory=True)
    network = load_network_configuration(layout)
    manager_exposure = network.manager
    if port is not None:
        manager_exposure = EndpointExposure.model_validate(
            {
                **manager_exposure.model_dump(mode="python"),
                "port": int(port),
            }
        )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            RotatingFileHandler(
                layout.logs / "manager.log",
                maxBytes=5 * 1024 * 1024,
                backupCount=3,
                encoding="utf-8",
            ),
            logging.StreamHandler(),
        ],
    )
    if handoff_child is None:
        _refresh_launcher_and_entry(layout)
        if not pending_handoffs(layout):
            cleanup_manager_helpers(layout)
        try:
            autostart_adapter(layout).refresh_existing()
        except Exception:
            logging.warning(
                "Could not update the per-user Manager autostart entry",
                exc_info=True,
            )
    lock = ManagerInstanceLock(layout.instance_lock)
    identity = lock.acquire()
    server = None
    supervisor = None
    operation_engine = None
    restoration_thread: threading.Thread | None = None
    renewal_thread: threading.Thread | None = None
    api_shutdown = threading.Event()
    try:
        secret = ensure_client_secret(layout.credential)
        ensure_client_secret(layout.mcp_credential)
        owner_password = str(
            os.environ.pop("PANDRATOR_OWNER_PASSWORD", "") or ""
        )
        application_environment = (
            {"PANDRATOR_OWNER_PASSWORD": owner_password}
            if owner_password
            else {}
        )
        application = create_application(layout.workspace)
        application.instance_id = lock.instance_id
        supervisor = ProcessSupervisor(
            application.context,
            application.store,
            manager_instance_id=lock.instance_id,
        )
        supervisor.register_many(
            pandrator_runtime_specs(
                layout,
                exposure=network.application,
                preferences={
                    **application.pandrator_runtime_environment(),
                    **application_environment,
                },
            )
        )
        installed_specs = installed_component_runtime_specs(application, layout)
        supervisor.register_many(installed_specs)
        registered_services = {spec.service_id for spec in installed_specs}
        if (
            register_silero
            and "tts.silero" not in registered_services
            and (layout.root / "silero-fastapi" / "pyproject.toml").is_file()
        ):
            supervisor.register(silero_runtime_spec(layout))
        supervisor.validate_complete()
        supervisor.start_monitoring()
        shutdown_started = threading.Event()

        def request_shutdown() -> None:
            selected = server
            if selected is not None and not shutdown_started.is_set():
                shutdown_started.set()
                api_shutdown.set()

                def close_server() -> None:
                    # Let the stop response flush, then close keep-alive
                    # channels from inside Waitress's asyncore thread. Closing
                    # its wakeup descriptor from this request thread races the
                    # active poll and produces a false EBADF traceback.
                    time.sleep(0.2)

                    def close_in_event_loop() -> None:
                        _close_api_connections(selected._map)

                    try:
                        selected.trigger.pull_trigger(close_in_event_loop)
                    except OSError:
                        logging.debug(
                            "Manager API shutdown trigger was already closed."
                        )

                threading.Thread(
                    target=close_server,
                    name="manager-shutdown",
                    daemon=True,
                ).start()

        manager_handoff = ManagerHandoffCoordinator(
            layout,
            shutdown_callback=request_shutdown,
        )
        uninstall_handoff = UninstallHandoffCoordinator(
            layout,
            shutdown_callback=request_shutdown,
        )

        def coordinate_handoff(execution, result) -> None:
            if result.get("handoff_kind") == "uninstall":
                uninstall_handoff(execution, result)
            else:
                manager_handoff(execution, result)

        operation_engine = OperationEngine(
            application.context,
            application.store,
            application.registry,
            supervisor=supervisor,
            lifecycle_lock=application.lifecycle_lock,
            release_authority=application.release_authority,
            manager_handoff_callback=coordinate_handoff,
            service_spec_factory=(
                lambda component_id, resolved: component_runtime_spec(
                    layout,
                    component_id,
                    resolved,
                )
            ),
        )
        application.attach_operation_queue(operation_engine)
        # Before the operations: one that is resumed may use what is kept.
        tidy_kept_downloads(layout, installed=False)
        operation_engine.start()
        # Looked for now, so the first page does not have to wait.
        application.computer.start()

        api = create_api(
            application,
            supervisor,
            client_secret=secret,
            shutdown_callback=request_shutdown,
            shutdown_event=api_shutdown,
            manager_exposure=manager_exposure,
            application_exposure=network.application,
            application_environment=application_environment,
        )
        owner_password = ""
        server = create_manager_server(api, manager_exposure)
        effective_port = int(server.effective_port)
        descriptor_host = (
            "[::1]" if ":" in manager_exposure.probe_host else "127.0.0.1"
        )
        descriptor = ConnectionDescriptor(
            manager_version=__version__,
            workspace=str(layout.workspace),
            base_url=f"http://{descriptor_host}:{effective_port}",
            public_url=manager_exposure.public_url,
            instance_id=lock.instance_id,
            pid=identity.pid,
            process_create_time=identity.create_time,
            executable=identity.executable,
        )
        atomic_write(
            layout.descriptor,
            descriptor.model_dump_json(indent=2),
            protect=True,
        )

        def restore_desired_services() -> None:
            # Restoration reads durable running intent and can spawn services.
            # Keep that snapshot/start sequence outside complete maintenance
            # operations, including their rollback and finalization.
            with application.lifecycle_lock:
                if api_shutdown.is_set():
                    return
                failures = supervisor.restore_desired(
                    cancellation=DirectStartSignal(api_shutdown)
                )
                for service_id, message in failures.items():
                    logging.error(
                        "Could not restore desired managed service %s: %s",
                        service_id,
                        message,
                    )

        restoration_thread = threading.Thread(
            target=restore_desired_services,
            name="manager-restore-desired-services",
            daemon=True,
        )
        restoration_thread.start()

        def signal_shutdown(_signum, _frame) -> None:
            request_shutdown()

        for signal_name in ("SIGINT", "SIGTERM"):
            selected_signal = getattr(signal, signal_name, None)
            if selected_signal is not None:
                signal.signal(selected_signal, signal_shutdown)
        logging.info(
            "Pandrator Manager %s listening locally on %s%s",
            __version__,
            descriptor.base_url,
            (
                f" and exposed as {manager_exposure.public_url}"
                if manager_exposure.remote_enabled
                else ""
            ),
        )
        # The instance lock above already keeps a second Manager from doing
        # the same renewal at once.
        renewal_thread = threading.Thread(
            target=_renew_launcher_and_tray,
            args=(layout, application.store, api_shutdown),
            name="manager-launcher-renewal",
            daemon=True,
        )
        renewal_thread.start()
        server.run()
        return 0
    finally:
        api_shutdown.set()
        if server is not None:
            # The event loop has returned, including on errors or interrupts.
            # Disconnect clients and wake output writers before draining tasks.
            _close_api_connections(server._map)
        if operation_engine is not None:
            # The worker can still be executing tasks, rollback or finalization.
            # Keep its supervisor and workspace ownership until it has finished.
            operation_engine.shutdown(timeout=None)
        if restoration_thread is not None and restoration_thread.ident is not None:
            restoration_thread.join()
        if server is not None:
            # Waitress polls its deadline and does not accept timeout=None.
            # A finite wait can report success with live request handlers; they
            # still own the application/store/supervisor until they return.
            # If draining fails, retain ownership instead of retiring resources.
            server.task_dispatcher.shutdown(
                cancel_pending=True,
                timeout=float("inf"),
            )
            try:
                server.close()
            except Exception:
                logging.exception("Could not close manager API server")
        if supervisor is not None:
            supervisor.shutdown(stop_children=False)
        if renewal_thread is not None and renewal_thread.ident is not None:
            renewal_thread.join(timeout=_RENEWAL_SHUTDOWN_TIMEOUT_SECONDS)
            if renewal_thread.is_alive():
                logging.warning(
                    "The launcher renewal did not finish before the Manager exited."
                )
        _remove_descriptor(layout.descriptor, lock.instance_id)
        lock.release()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pandrator-manager-daemon")
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--port", type=int)
    parser.add_argument("--no-silero", action="store_true")
    parser.add_argument("--handoff-child")
    args = parser.parse_args(argv)
    try:
        return run_daemon(
            args.workspace,
            port=args.port,
            register_silero=not args.no_silero,
            handoff_child=args.handoff_child,
        )
    except ManagerAlreadyRunning as error:
        print(str(error), file=sys.stderr)
        return 3
    except Exception:
        logging.exception("Pandrator Manager failed")
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
