"""Optional non-Qt tray client."""

from __future__ import annotations

import argparse
import functools
import json
import logging
import os
import subprocess
import sys
import threading
import uuid
from collections.abc import Callable
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import NotRequired, TypedDict, TypeVar

import requests

from ..application_work import in_words
from ..client import ManagerClient, ManagerUnavailable
from ..context import WorkspaceLayout
from ..desktop import host_process_environment, notify_desktop, open_desktop_url
from ..environments.temporary import (
    claim_process_temporary,
    discard_process_temporary,
    packaged_process_environment,
)
from ..releases.handoff import pending_handoffs
from ..tray_autostart import _tray_command as _tray_command
from ..tray_autostart import configure_tray_autostart as configure_tray_autostart
from ..tray_lifecycle import (
    _claim_tray_instance as _claim_tray_instance,
)
from ..tray_lifecycle import (
    stop_tray_background as stop_tray_background,
)
from ..user_scope import end_what_ends_with_the_tray
from ..workspace_selection import default_workspace
from .menu import (
    EngineMenuSnapshot,
    build_engine_menu_snapshot,
    unavailable_engine_snapshot,
)
from .restart import (
    RESTARTED_FOR,
    NewerManagerWatch,
    finish_launcher_renewal,
    newer_tray_command,
    start_again,
)

_LOGGER = logging.getLogger(__name__)
_ResultT = TypeVar("_ResultT")
_TRAY_LOG_BYTES = 1024 * 1024
_TRAY_LOG_BACKUPS = 3
_TRAY_HOST_WAIT_SECONDS = 30.0
# How often the menu looks at the engines while nobody uses it.
_MENU_REFRESH_SECONDS = 10.0
_LOST_CONNECTION = (
    ManagerUnavailable,
    requests.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
    ConnectionError,
)


def _configure_tray_logging(layout: WorkspaceLayout) -> None:
    """Write the tray's own rotating log beside the Manager's logs."""

    path = layout.logs / "tray.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        resolved = path.resolve(strict=False)
    except OSError:
        return
    root = logging.getLogger()
    for existing in root.handlers:
        if isinstance(existing, RotatingFileHandler):
            try:
                if Path(existing.baseFilename).resolve(strict=False) == resolved:
                    return
            except OSError:
                continue
    try:
        handler = RotatingFileHandler(
            path,
            maxBytes=_TRAY_LOG_BYTES,
            backupCount=_TRAY_LOG_BACKUPS,
            encoding="utf-8",
        )
    except OSError:
        return
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root.addHandler(handler)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)


def _windows_session() -> int | None:
    import ctypes

    session = ctypes.c_ulong()
    try:
        kernel32 = ctypes.windll.kernel32
        found = kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session))
    except (AttributeError, OSError):
        return None
    return session.value if found else None


def desktop_session_available() -> bool:
    """Whether this process has a graphical session the tray can use."""

    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    # Windows keeps session 0 for what runs in the background, a remote shell
    # for example. An icon that starts there is seen by nobody.
    return sys.platform != "win32" or _windows_session() != 0


def tray_available() -> tuple[bool, str]:
    if sys.platform.startswith("linux") and os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        try:
            from .status_notifier import run_status_notifier

            del run_status_notifier
            return True, ""
        except ImportError:
            pass
    # pystray selects and initializes its X11 backend during import.  Check
    # session availability first so a headless Linux host gets a normal
    # optional-feature result instead of an Xlib traceback.
    if not desktop_session_available():
        return False, "No graphical desktop session is available."
    try:
        import pystray
        from PIL import Image

        del pystray, Image
    except ImportError:
        return False, "Install the optional pandrator-manager[tray] extra."
    except Exception as error:
        return (
            False,
            f"The desktop tray backend could not initialize ({type(error).__name__}).",
        )
    return True, ""


class _TrayProcessOptions(TypedDict):
    env: dict[str, str]
    cwd: NotRequired[str]
    stdin: int
    stdout: int
    stderr: int
    close_fds: bool
    creationflags: NotRequired[int]
    start_new_session: NotRequired[bool]


def _tray_process_options(
    layout: WorkspaceLayout | None = None,
) -> tuple[_TrayProcessOptions, Path | None]:
    environment = host_process_environment()
    temporary_folder: Path | None = None
    if layout is not None:
        environment, temporary_folder = packaged_process_environment(
            layout,
            environment,
        )
        cwd = str(layout.root)
    else:
        cwd = None
    kwargs: _TrayProcessOptions = {
        "env": environment,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if cwd is not None and layout is not None and layout.root.is_dir():
        kwargs["cwd"] = cwd
    if sys.platform.startswith("win"):
        kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NO_WINDOW
        )
    else:
        kwargs["start_new_session"] = True
    return kwargs, temporary_folder


def launch_tray_background(layout: WorkspaceLayout) -> tuple[bool, str]:
    available, reason = tray_available()
    if not available:
        return False, reason
    kwargs, temporary_folder = _tray_process_options(layout)
    try:
        process = subprocess.Popen(_tray_command(layout), **kwargs)
    except OSError as error:
        discard_process_temporary(temporary_folder)
        return False, str(error)
    claim_process_temporary(temporary_folder, process)
    threading.Thread(
        target=process.wait,
        name=f"pandrator-tray-reaper-{process.pid}",
        daemon=True,
    ).start()
    return True, ""


class TrayApplication:
    def __init__(self, client: ManagerClient, *, restarted_for: str | None = None) -> None:
        self.client = client
        # The command and the Manager version to start again with, once it is time.
        self.successor: tuple[tuple[str, ...], str] | None = None
        self._newer_manager = NewerManagerWatch(restarted_for)
        self.icon = None
        self._engine_snapshot = unavailable_engine_snapshot("Loading engine status")
        self._menu_refresh_stop = threading.Event()
        self._menu_refresh_now = threading.Event()
        # Set by a menu that keeps its own time, to hear of a finished action.
        self._after_action: Callable[[], None] = self._menu_refresh_now.set
        self._busy_guard = threading.Lock()
        self._busy: set[str] = set()
        self._snapshot_failure_key: tuple | None = None
        self._icon_failure_key: tuple | None = None

    def _image(self):
        from .icon import load_tray_icon

        return load_tray_icon()

    def _status_label(self, _item=None) -> str:
        return f"Pandrator Manager: {self._engine_snapshot.summary}"

    @staticmethod
    def _failure_key(error: Exception, *extra: object) -> tuple:
        return (type(error).__name__, str(error), *extra)

    def _log_snapshot_failure(self, error: Exception) -> None:
        descriptor = getattr(self.client, "descriptor", None)
        key = self._failure_key(
            error,
            getattr(descriptor, "base_url", None) if descriptor is not None else None,
            getattr(descriptor, "instance_id", None) if descriptor is not None else None,
        )
        if key == self._snapshot_failure_key:
            return
        self._snapshot_failure_key = key
        _LOGGER.warning("Could not refresh desktop tray engine status: %s", error)

    def _log_icon_failure(self, label: str, error: Exception) -> None:
        key = self._failure_key(error, label)
        if key == self._icon_failure_key:
            return
        self._icon_failure_key = key
        _LOGGER.warning("Could not update the desktop tray icon: %s", error)

    def _with_reconnect(
        self,
        operation: Callable[[ManagerClient], _ResultT],
    ) -> _ResultT:
        try:
            return operation(self.client)
        except _LOST_CONNECTION:
            fresh = ManagerClient.discover(self.client.layout.workspace)
            self.client = fresh
            return operation(fresh)

    def _load_engine_snapshot(self) -> EngineMenuSnapshot:
        def load(client: ManagerClient) -> EngineMenuSnapshot:
            status = client.status()
            return build_engine_menu_snapshot(
                client.components(summary=True),
                client.services(),
                busy=bool(status.get("active_operation_id")),
            )

        return self._with_reconnect(load)

    def engine_snapshot(self) -> EngineMenuSnapshot:
        try:
            snapshot = self._load_engine_snapshot()
        except Exception as error:
            self._log_snapshot_failure(error)
            snapshot = unavailable_engine_snapshot()
        else:
            try:
                self._look_for_newer_manager(snapshot)
            except Exception as error:
                self._log_snapshot_failure(error)
            else:
                self._snapshot_failure_key = None
        self._engine_snapshot = snapshot
        return snapshot

    def _look_for_newer_manager(self, snapshot: EngineMenuSnapshot) -> None:
        version = getattr(getattr(self.client, "descriptor", None), "manager_version", None)
        layout = self.client.layout
        with self._busy_guard:
            idle = not self._busy
        # An update that is not finished can still go back to the Manager before.
        idle = idle and not snapshot.busy and not pending_handoffs(layout)
        if self._newer_manager.due(version, idle=idle) and version is not None:
            command = newer_tray_command(layout, version)
            if command is not None:
                with self._busy_guard:
                    # Something may have been chosen from the menu meanwhile.
                    if not self._busy:
                        self.successor = (command, version)

    def _engine_group_label(self, _item=None) -> str:
        snapshot = self._engine_snapshot
        if not snapshot.available or not snapshot.items:
            return "Speech engines"
        return f"Speech engines — {snapshot.running_count}/{len(snapshot.items)} running"

    def _mcp_group_label(self, _item=None) -> str:
        mcp = self._engine_snapshot.mcp
        return f"MCP server — {mcp.state_label}"

    def _update_icon(self, icon=None) -> None:
        selected = icon or self.icon
        if selected is None:
            return
        label = self._status_label()
        try:
            selected.title = label
            selected.update_menu()
        except Exception as error:
            self._log_icon_failure(label, error)
        else:
            self._icon_failure_key = None

    def _run_engine_action(
        self,
        service_id: str,
        action: str,
        icon=None,
    ) -> None:
        try:
            idempotency_key = str(uuid.uuid4())
            self._with_reconnect(
                lambda client: client.runtime(
                    action,
                    (service_id,),
                    idempotency_key=idempotency_key,
                )
            )
        finally:
            self.engine_snapshot()
            self._update_icon(icon)

    def control_engine(
        self,
        service_id: str,
        action: str,
        icon=None,
        _item=None,
    ) -> None:
        label = next(
            (item.label for item in self._engine_snapshot.items if item.service_id == service_id),
            service_id,
        )
        self._in_background(
            f"Could not {action} {label}",
            lambda: self._run_engine_action(service_id, action, icon),
            service=service_id,
        )

    def _pystray_engine_items(self):
        import pystray

        snapshot = self._engine_snapshot
        if not snapshot.available:
            return (
                pystray.MenuItem(
                    snapshot.message or "Engine status unavailable",
                    None,
                    enabled=False,
                ),
            )
        if not snapshot.items:
            return (
                pystray.MenuItem(
                    "No optional engines installed",
                    None,
                    enabled=False,
                ),
            )

        result = []
        for engine in snapshot.items:
            if engine.action is None:
                actions = pystray.Menu(
                    pystray.MenuItem(
                        engine.action_label,
                        None,
                        enabled=False,
                    )
                )
            else:
                callback = functools.partial(
                    self.control_engine,
                    engine.service_id,
                    engine.action,
                )
                actions = pystray.Menu(
                    pystray.MenuItem(
                        engine.action_label,
                        callback,
                        enabled=engine.enabled,
                    )
                )
            result.append(
                pystray.MenuItem(
                    f"{engine.label} — {engine.state_label}",
                    actions,
                )
            )
        return tuple(result)

    def _pystray_mcp_items(self):
        import pystray

        mcp = self._engine_snapshot.mcp
        callback = (
            functools.partial(
                self.control_engine,
                mcp.service_id,
                mcp.action,
            )
            if mcp.action is not None
            else None
        )
        return (
            pystray.MenuItem(
                mcp.action_label,
                callback,
                enabled=mcp.enabled,
            ),
        )

    def _pystray_menu_items(self):
        import pystray

        return (
            pystray.MenuItem(self._status_label, None, enabled=False),
            pystray.MenuItem(
                "Open Pandrator",
                self.open_pandrator,
                default=True,
            ),
            pystray.MenuItem(
                "Open setup / recovery",
                self.open_recovery,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Start Pandrator", self.start_pandrator),
            pystray.MenuItem("Stop Pandrator", self.stop_pandrator),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(
                self._mcp_group_label,
                pystray.Menu(self._pystray_mcp_items),
            ),
            pystray.MenuItem(
                self._engine_group_label,
                pystray.Menu(self._pystray_engine_items),
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit tray", self.quit_tray),
        )

    def _refresh_pystray_menu(self, icon) -> None:
        try:
            icon.visible = True
        except Exception as error:
            self._log_icon_failure("visible", error)
        while not self._menu_refresh_stop.is_set():
            self._menu_refresh_now.clear()
            self.engine_snapshot()
            if self.successor is not None:
                self.quit_tray(icon)
                break
            label = self._status_label()
            try:
                icon.title = label
                icon.update_menu()
            except Exception as error:
                self._log_icon_failure(label, error)
            else:
                self._icon_failure_key = None
            self._menu_refresh_now.wait(_MENU_REFRESH_SECONDS)

    def hears_actions(self, listener: Callable[[], None]) -> None:
        self._after_action = listener

    def open_pandrator(self, _icon=None, _item=None) -> None:
        self._in_background(
            "Pandrator could not be opened",
            self._open_pandrator,
            service="pandrator",
        )

    def _open_pandrator(self) -> None:
        """Start Pandrator if it is installed and stopped, then open it."""

        idempotency_key = str(uuid.uuid4())
        application = self._with_reconnect(lambda client: client.application())
        if not application.get("installed"):
            self._open_recovery_now()
            return
        open_desktop_url(
            self._with_reconnect(lambda client: client.launch(idempotency_key=idempotency_key))
        )

    def _in_background(
        self,
        failure: str,
        action: Callable[[], None],
        *,
        service: str = "tray",
    ) -> None:
        """Keep the menu answering while actions run, one at a time per service."""

        with self._busy_guard:
            leaving = self.successor is not None
            if service in self._busy:
                return
            if not leaving:
                self._busy.add(service)
        if leaving:
            # It would be cut off in the middle.
            self.notify(failure, "This icon is just being renewed. Try again in a few seconds.")
            return

        def run() -> None:
            try:
                action()
            except Exception as error:
                _LOGGER.warning("Desktop tray: %s: %s", failure, error)
                self.notify(failure, str(error))
                try:
                    self._open_recovery_now()
                except Exception as recovery_error:
                    _LOGGER.warning("Desktop tray could not open the Manager: %s", recovery_error)
            finally:
                with self._busy_guard:
                    self._busy.discard(service)
                self._after_action()

        try:
            threading.Thread(
                target=run,
                name=f"pandrator-tray-action-{service}",
                daemon=True,
            ).start()
        except Exception:
            with self._busy_guard:
                self._busy.discard(service)
            raise

    def notify(self, title: str, message: str) -> None:
        # pystray shows notifications itself where its backend can.
        if self.icon is not None and getattr(self.icon, "HAS_NOTIFICATION", False):
            try:
                self.icon.notify(message, title)
                return
            except Exception as error:
                _LOGGER.warning("Desktop tray could not show a notification: %s", error)
        notify_desktop(title, message)

    def open_recovery(self, _icon=None, _item=None) -> None:
        self._in_background(
            "The Manager could not be opened",
            self._open_recovery_now,
            service="manager",
        )

    def _open_recovery_now(self) -> None:
        idempotency_key = str(uuid.uuid4())
        open_desktop_url(
            self._with_reconnect(
                lambda client: client.recovery_url(idempotency_key=idempotency_key)
            )
        )

    def start_pandrator(self, _icon=None, _item=None) -> None:
        self._in_background(
            "Pandrator could not be started",
            self._start_pandrator,
            service="pandrator",
        )

    def _start_pandrator(self) -> None:
        idempotency_key = str(uuid.uuid4())
        self._with_reconnect(
            lambda client: client.application(
                "start",
                idempotency_key=idempotency_key,
            )
        )

    def stop_pandrator(self, _icon=None, _item=None) -> None:
        self._in_background(
            "Pandrator could not be stopped",
            self._stop_pandrator,
            service="pandrator-stop",
        )

    def _stop_pandrator(self) -> None:
        work = self._with_reconnect(lambda client: client.running_work())
        lost = [in_words(item) for item in work if not item.get("pauses")]
        if lost:
            # A menu cannot ask, and this would have to be started again.
            self.notify(
                "Pandrator is busy",
                f"{', '.join(lost)}. Stop it in the Manager if this may be broken off.",
            )
            self._open_recovery_now()
            return
        if work:
            self.notify("Pandrator is stopping", "It ends after the present passage.")
        idempotency_key = str(uuid.uuid4())
        self._with_reconnect(
            lambda client: client.application(
                "stop",
                idempotency_key=idempotency_key,
            )
        )

    def quit_tray(self, icon=None, _item=None) -> None:
        self._menu_refresh_stop.set()
        self._menu_refresh_now.set()
        selected = icon or self.icon
        if selected is not None:
            selected.stop()

    def run(self) -> None:
        import pystray

        self.icon = pystray.Icon(
            "pandrator",
            self._image(),
            "Pandrator Manager",
            menu=pystray.Menu(self._pystray_menu_items),
        )
        self.icon.run(setup=self._refresh_pystray_menu)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pandrator-tray")
    parser.add_argument("--workspace", default=str(default_workspace()))
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--install-autostart", action="store_true")
    parser.add_argument("--remove-autostart", action="store_true")
    args = parser.parse_args(argv)
    layout = WorkspaceLayout.from_value(args.workspace)
    _configure_tray_logging(layout)
    if args.install_autostart:
        print(configure_tray_autostart(layout, enabled=True))
        return 0
    if args.remove_autostart:
        print(configure_tray_autostart(layout, enabled=False))
        return 0
    available, reason = tray_available()
    if args.check:
        print("available" if available else f"unavailable: {reason}")
        return 0 if available else 1
    if not available:
        print(f"Pandrator tray is unavailable: {reason}", file=sys.stderr)
        return 1
    instance = _claim_tray_instance(layout)
    if instance is None:
        return 0
    restarted_for = os.environ.pop(RESTARTED_FOR, None)
    if restarted_for:
        threading.Thread(
            target=finish_launcher_renewal,
            args=(layout,),
            name="pandrator-tray-launcher-renewal",
            daemon=True,
        ).start()
    try:
        application = TrayApplication(
            ManagerClient.ensure_running(layout.workspace, own_scope=True),
            restarted_for=restarted_for,
        )
        code = _show(application)
    finally:
        try:
            identity = json.loads(instance.read_text(encoding="ascii"))
            if isinstance(identity, dict) and int(identity.get("pid", 0)) == os.getpid():
                instance.unlink()
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            pass
    if application.successor is None:
        if code == 0:
            end_what_ends_with_the_tray(layout)
        return code
    command, version = application.successor
    if start_again(command, version, *_tray_process_options(layout)):
        return 0
    # An old tray is better than none, and it does not try again for this Manager.
    os.environ[RESTARTED_FOR] = version
    return main(argv)


def _show(application: TrayApplication) -> int:
    """Show the icon until somebody quits it or a newer tray takes its place."""

    if sys.platform.startswith("linux") and os.environ.get("DBUS_SESSION_BUS_ADDRESS"):
        only_native = bool(
            os.environ.get("WAYLAND_DISPLAY")
            or os.environ.get("XDG_SESSION_TYPE", "").casefold() == "wayland"
            or not os.environ.get("DISPLAY")
        )
        try:
            from .status_notifier import run_status_notifier

            run_status_notifier(
                {
                    "open_pandrator": application.open_pandrator,
                    "open_recovery": application.open_recovery,
                    "start_pandrator": application.start_pandrator,
                    "stop_pandrator": application.stop_pandrator,
                },
                engine_provider=application.engine_snapshot,
                engine_action=application.control_engine,
                engine_wake=application.hears_actions,
                finished=lambda: application.successor is not None,
                # At login the desktop's tray may come later than this one.
                # A small window manager on X11 never has one.
                host_wait_seconds=None if only_native else _TRAY_HOST_WAIT_SECONDS,
            )
            return 0
        except (ImportError, RuntimeError) as error:
            if only_native:
                print(
                    f"Pandrator native tray is unavailable: {error}",
                    file=sys.stderr,
                )
                return 1
    application.run()
    return 0
