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
from datetime import datetime, timezone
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
from .control_files import (
    atomic_write,
    is_loopback,
    move_path,
    remove_tree,
    safe_control_directory,
)
from .desktop import host_process_environment
from .errors import ManagerError
from .launcher_runtime import (
    _launcher_is_running,
    _newer_than,
    _recorded_version,
    refresh_stable_launcher,
)
from .model_maintenance import operation_that_changes
from .models import (
    ConnectionDescriptor,
    DesiredComponentState,
    ManagedProcessSpec,
    OperationState,
    ProcessIdentity,
)
from .network import (
    EndpointExposure,
    load_network_configuration,
)
from .operations import OperationEngine
from .operations.service_tasks import journalled_launch_contracts
from .operations.tidy import remove, set_aside
from .processes.identity import (
    IdentityInspectionFailed,
    IdentityMismatch,
    capture_identity,
    validate_identity,
)
from .releases.handoff import (
    ManagerHandoffCoordinator,
    _handoff_helper_alive,
    _mark_handoff_failed,
    cleanup_manager_helpers,
    handoff_descriptor_path,
    manager_handoff_is_waiting,
    pending_handoffs,
    read_handoff,
    restore_manager_pointer,
    run_handoff,
    set_aside_handoff_descriptor,
    set_aside_handoff_directory,
    set_aside_handoff_reason,
)
from .releases.slots import _restore_sqlite
from .runtime_specs import (
    component_runtime_spec,
    pandrator_runtime_specs,
    silero_runtime_spec,
)
from .state import ManagerStore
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
                if not identity_complete and raw_pid > 0 and psutil.pid_exists(raw_pid):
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
        descriptor = ConnectionDescriptor.model_validate_json(path.read_text(encoding="utf-8"))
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
    """Build launch specs only for active, manager-qualified component slots.

    Where an operation was interrupted, its journal says how the service starts.
    """

    held = journalled_launch_contracts(layout, application.store)
    stored = application.store.component_records()
    specs: list[ManagedProcessSpec] = []
    for definition in application.registry.definitions():
        if not definition.service_key:
            continue
        if definition.id in held:
            specs.extend(held[definition.id])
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
                    "The stable launcher was not renewed because the tray could not be stopped: %s",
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


def _recorded_manager_alive(layout: WorkspaceLayout) -> bool:
    try:
        descriptor = ConnectionDescriptor.model_validate_json(
            layout.descriptor.read_text(encoding="utf-8")
        )
        if Path(descriptor.workspace).resolve(strict=False) != layout.workspace:
            return False
        process = psutil.Process(descriptor.pid)
        return abs(process.create_time() - descriptor.process_create_time) <= 0.01
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True
    except (OSError, ValueError):
        return False


def _set_aside_manager_handoff(
    layout: WorkspaceLayout,
    operation_id: str,
    reason: str,
    payload: Any = None,
) -> None:
    descriptor = handoff_descriptor_path(layout, operation_id)
    try:
        safe_control_directory(
            layout.state / "handoffs",
            create=True,
            error_code="unsafe_manager_handoff",
            label="manager handoff",
        )
        directory = set_aside_handoff_directory(layout)
        safe_control_directory(
            directory,
            create=True,
            error_code="unsafe_manager_handoff",
            label="manager handoff set-aside",
        )
        if os.path.lexists(descriptor):
            move_path(
                descriptor,
                set_aside_handoff_descriptor(layout, operation_id),
                attempts=5,
            )
        lines = [reason]
        if payload is not None:
            lines.append(f"Version: {payload.version}")
            lines.append(f"Slot: {payload.slot_path}")
        atomic_write(
            set_aside_handoff_reason(layout, operation_id),
            "\n".join(lines) + "\n",
            protect=True,
        )
    except (OSError, ManagerError) as error:
        logging.warning(
            "Could not set aside the manager handoff %s: %s",
            operation_id,
            error,
        )


def _tidy_old_versions(layout: WorkspaceLayout, store: ManagerStore) -> None:
    """What the last operations could not remove yet, and what earlier Managers left."""
    try:
        doomed = set_aside(layout, store, starting=True)
    except Exception:
        logging.exception("Could not look for old versions")
        return
    # Tens of thousands of files: the page does not wait for it.
    threading.Thread(
        target=remove, args=(layout, doomed), name="manager-old-versions", daemon=True
    ).start()


def _tidy_failed_manager_slot(
    layout: WorkspaceLayout,
    slot_path: str,
    operation: Any = None,
) -> None:
    if operation is not None and operation.state == OperationState.SUCCEEDED:
        return
    try:
        slot = layout.require_within(slot_path, roots=(layout.manager_versions,))
        pointer = layout.root / "manager" / "current.json"
        try:
            current = json.loads(pointer.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            current = None
        if (
            isinstance(current, dict)
            and isinstance(current.get("path"), str)
            and Path(current["path"]).resolve(strict=False) == slot.resolve(strict=False)
        ):
            return
        if slot.is_dir():
            remove_tree(slot, attempts=5)
    except (OSError, ManagerError, ValueError) as error:
        logging.warning(
            "Could not tidy the failed update's Manager slot %s: %s",
            slot_path,
            error,
        )


def _note_failed_manager_handoff(
    store: ManagerStore | None,
    operation_id: str,
) -> None:
    if store is None:
        return
    try:
        operation = store.get_operation(operation_id)
    except Exception:
        return
    if operation.state in {OperationState.SUCCEEDED, OperationState.CANCELLED}:
        return
    failure = operation.recovery.get("failure")
    if isinstance(failure, dict) and failure.get("explanation"):
        return
    operation.recovery = {
        **operation.recovery,
        "failure": {
            "explanation": ("The Manager update did not finish, so the Manager was started again."),
            "retry": True,
        },
    }
    operation.updated_at = datetime.now(timezone.utc)
    try:
        store.update_operation(operation)
    except Exception:
        logging.warning(
            "Could not record the failed Manager update %s",
            operation_id,
            exc_info=True,
        )


def _pending_manager_handoffs_oldest_first(layout: WorkspaceLayout) -> list[str]:
    ordered: list[tuple[float, str]] = []
    for operation_id in pending_handoffs(layout):
        descriptor = handoff_descriptor_path(layout, operation_id)
        created: float | None = None
        try:
            envelope, _ = read_handoff(layout, operation_id)
            created = envelope.payload.created_at.timestamp()
        except Exception:
            try:
                created = descriptor.stat().st_mtime
            except OSError:
                created = 0.0
        if created is None:
            created = 0.0
        ordered.append((created, operation_id))
    ordered.sort(key=lambda item: (item[0], item[1]))
    return [operation_id for _created, operation_id in ordered]


def _restore_migrated_manager_database(
    layout: WorkspaceLayout,
    operation_id: str,
    payload: Any,
) -> tuple[ManagerStore | None, Any, str]:
    """Put back the snapshot of a Manager database migrated by a newer one."""
    backup = layout.require_within(
        layout.backups / operation_id / "manager-handoff" / "manager.sqlite3",
        roots=(layout.backups,),
    )
    if not backup.is_file():
        return None, None, ""
    try:
        _restore_sqlite(backup, layout.database)
        restore_manager_pointer(layout, payload)
        store = ManagerStore(layout.database)
        _mark_handoff_failed(
            store,
            operation_id,
            RuntimeError(
                "The Manager update did not finish, so the previous Manager database was restored."
            ),
        )
        operation = store.get_operation(operation_id)
    except Exception as error:
        logging.warning(
            "Could not restore the Manager database for %s: %s",
            operation_id,
            error,
        )
        return None, None, str(error) or type(error).__name__
    return store, operation, ""


def _resolve_manager_handoff(
    layout: WorkspaceLayout,
    operation_id: str,
) -> int | None:
    """Decide what one pending handoff descriptor means before anything starts.

    Returns an exit code when the start is handled here: the helper runs
    again, or another Manager is alive. Returns None when the descriptor was
    set aside and this Manager should start normally.
    """
    descriptor = handoff_descriptor_path(layout, operation_id)
    if not descriptor.is_file():
        return run_handoff(layout.workspace, operation_id)
    if _handoff_helper_alive(layout, operation_id):
        return run_handoff(layout.workspace, operation_id)
    payload = None
    read_error = ""
    try:
        envelope, _ = read_handoff(layout, operation_id)
        payload = envelope.payload
    except Exception as error:
        read_error = str(error) or type(error).__name__
    store: ManagerStore | None = None
    operation = None
    store_error = ""
    if payload is not None:
        try:
            store = ManagerStore(layout.database)
            operation = store.get_operation(operation_id)
        except Exception as error:
            store_error = str(error) or type(error).__name__
    if _recorded_manager_alive(layout):
        if operation is not None and operation.state == OperationState.SUCCEEDED:
            return run_handoff(layout.workspace, operation_id)
        return 0
    if (
        payload is not None
        and store is None
        and store_error
        and "made by a newer Manager" in store_error
        and payload.version != __version__
    ):
        store, operation, restore_error = _restore_migrated_manager_database(
            layout,
            operation_id,
            payload,
        )
        if store is not None:
            store_error = ""
        elif restore_error:
            store_error = restore_error
    if (
        payload is not None
        and operation is not None
        and operation.state == OperationState.HANDOFF_PENDING
    ):
        return run_handoff(layout.workspace, operation_id)
    if payload is None:
        reason = f"The manager handoff descriptor could not be read: {read_error}."
    elif operation is not None:
        reason = (
            "The Manager update did not finish and the operation was not waiting "
            f"for the handoff (state: {operation.state.value})."
        )
    else:
        reason = "The Manager update did not finish and its operation could not be read" + (
            f": {store_error}." if store_error else "."
        )
    _set_aside_manager_handoff(layout, operation_id, reason, payload)
    if payload is not None:
        _tidy_failed_manager_slot(layout, payload.slot_path, operation)
        _note_failed_manager_handoff(store, operation_id)
    return None


def run_daemon(
    workspace: str | Path,
    *,
    port: int | None = None,
    register_silero: bool = True,
    handoff_child: str | None = None,
) -> int:
    layout = WorkspaceLayout.from_value(workspace)
    if handoff_child is None:
        manager_pending = _pending_manager_handoffs_oldest_first(layout)
        uninstall_pending = pending_uninstalls(layout)
        if uninstall_pending and any(
            manager_handoff_is_waiting(layout, operation_id) for operation_id in manager_pending
        ):
            raise RuntimeError("More than one pending external handoff requires recovery.")
        if uninstall_pending:
            for operation_id in manager_pending:
                _resolve_manager_handoff(layout, operation_id)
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
        handled: int | None = None
        waiting: list[str] = []
        for operation_id in manager_pending:
            if manager_handoff_is_waiting(layout, operation_id):
                waiting.append(operation_id)
                continue
            resolved = _resolve_manager_handoff(layout, operation_id)
            if resolved is not None and handled is None:
                handled = resolved
        if waiting:
            resolved = _resolve_manager_handoff(layout, waiting[0])
            if resolved is not None:
                return resolved
        if handled is not None:
            return handled
    layout.ensure_base_directories()
    from .tls import refresh_ca_bundle

    refresh_ca_bundle(layout.state, force=True)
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
            # Without a terminal this is manager-launch.log, a second copy without an end.
            *([logging.StreamHandler()] if sys.stderr and sys.stderr.isatty() else []),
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
        owner_password = str(os.environ.pop("PANDRATOR_OWNER_PASSWORD", "") or "")
        application_environment = (
            {"PANDRATOR_OWNER_PASSWORD": owner_password} if owner_password else {}
        )
        application = create_application(layout.workspace)
        application.instance_id = lock.instance_id
        supervisor = ProcessSupervisor(
            application.context,
            application.store,
            manager_instance_id=lock.instance_id,
        )
        # An operation that was interrupted in its changes says itself how the
        # programs it holds start; it goes on with them, or puts the old ones back.
        supervisor.register_many(
            journalled_launch_contracts(layout, application.store).get("pandrator")
            or pandrator_runtime_specs(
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
                        logging.debug("Manager API shutdown trigger was already closed.")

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
        _tidy_old_versions(layout, application.store)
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
        descriptor_host = "[::1]" if ":" in manager_exposure.probe_host else "127.0.0.1"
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

        def programs_may_start() -> bool:
            # An operation that was interrupted in its changes finishes first,
            # and starts what has to run then. A handoff only waits for this Manager.
            operation = operation_that_changes(application.store)
            return operation is None or operation.state == OperationState.HANDOFF_PENDING

        def restore_desired_services() -> None:
            # Restoration reads durable running intent and can spawn services.
            # Each service takes the lifecycle lock of its own, so a person
            # can open or stop while the next service waits its turn.
            if api_shutdown.is_set():
                return
            failures = supervisor.restore_desired(
                cancellation=DirectStartSignal(api_shutdown),
                lifecycle_lock=application.lifecycle_lock,
                may_start=programs_may_start,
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
                logging.warning("The launcher renewal did not finish before the Manager exited.")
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
