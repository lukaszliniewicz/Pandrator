"""Tray launch options and owned-child retirement without a desktop session."""

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path
from unittest import mock

import psutil
import pytest
import requests

from pandrator_manager import tray, tray_lifecycle
from pandrator_manager.client import ManagerUnavailable
from pandrator_manager.context import WorkspaceLayout


@pytest.mark.parametrize("stale", [False, True])
def test_tray_claim_checks_native_process_birth_time(tmp_path, stale):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    layout.state.mkdir(parents=True)
    path = layout.state / "tray.pid"
    born = psutil.Process().create_time()
    identity = json.dumps({"pid": os.getpid(), "create_time": born - 3600 if stale else born})
    path.write_text(identity, encoding="ascii")
    claimed = tray_lifecycle._claim_tray_instance(layout)
    if stale:
        assert claimed == path
        assert json.loads(path.read_text(encoding="ascii")) == {
            "pid": os.getpid(), "create_time": born,
        }
    else:
        assert claimed is None
        assert path.read_text(encoding="ascii") == identity
    assert psutil.Process().is_running()


def test_tray_claim_keeps_legacy_live_pid_and_uninspectable_identity(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    layout.state.mkdir(parents=True)
    path = layout.state / "tray.pid"
    for identity in (
        json.dumps(os.getpid()),
        json.dumps({"pid": os.getpid(), "create_time": psutil.Process().create_time()}),
    ):
        path.write_text(identity, encoding="ascii")
        with mock.patch.object(tray_lifecycle.psutil, "Process", side_effect=psutil.AccessDenied):
            assert tray_lifecycle._claim_tray_instance(layout) is None
        assert path.read_text(encoding="ascii") == identity


@pytest.mark.parametrize("birth_time", ["nan", "inf", 10**400, None, "invalid"])
def test_tray_claim_keeps_live_pid_when_birth_time_is_invalid(tmp_path, birth_time):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    layout.state.mkdir(parents=True)
    path = layout.state / "tray.pid"
    identity = json.dumps({"pid": os.getpid(), "create_time": birth_time})
    path.write_text(identity, encoding="ascii")
    assert tray_lifecycle._claim_tray_instance(layout) is None
    assert path.read_text(encoding="ascii") == identity


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_tray_launch_preserves_platform_options_and_keeps_a_waiter(platform):
    process = mock.Mock(pid=123)
    environment = {"PATH": "/host/tools"}
    command = ("launcher", "tray", "--workspace", "/workspace")
    with (
        mock.patch.object(tray, "tray_available", return_value=(True, "")),
        mock.patch.object(tray, "_tray_command", return_value=command),
        mock.patch.object(tray, "host_process_environment", return_value=environment),
        mock.patch.object(tray.sys, "platform", platform),
        mock.patch.object(tray.subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, create=True),
        mock.patch.object(tray.subprocess, "DETACHED_PROCESS", 0x8, create=True),
        mock.patch.object(tray.subprocess, "CREATE_NO_WINDOW", 0x8000000, create=True),
        mock.patch.object(tray.subprocess, "Popen", return_value=process) as launch,
        mock.patch.object(tray.threading, "Thread") as thread,
    ):
        assert tray.launch_tray_background(WorkspaceLayout.from_value("/workspace")) == (True, "")
    expected = {
        "env": environment,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if platform == "win32":
        expected["creationflags"] = 0x8000208
    else:
        expected["start_new_session"] = True
    launch.assert_called_once_with(command, **expected)
    thread.assert_called_once_with(
        target=process.wait, name="pandrator-tray-reaper-123", daemon=True
    )
    thread.return_value.start.assert_called_once_with()


def test_unavailable_or_failed_tray_launch_does_not_create_a_waiter():
    layout = WorkspaceLayout.from_value("/workspace")
    with (
        mock.patch.object(tray, "tray_available", return_value=(False, "headless")),
        mock.patch.object(tray.subprocess, "Popen") as launch,
        mock.patch.object(tray.threading, "Thread") as thread,
    ):
        assert tray.launch_tray_background(layout) == (False, "headless")
        launch.assert_not_called()
        thread.assert_not_called()
    with (
        mock.patch.object(tray, "tray_available", return_value=(True, "")),
        mock.patch.object(tray, "_tray_command", return_value=("launcher",)),
        mock.patch.object(tray.subprocess, "Popen", side_effect=OSError("launch failed")),
        mock.patch.object(tray.threading, "Thread") as thread,
    ):
        assert tray.launch_tray_background(layout) == (False, "launch failed")
        thread.assert_not_called()


class _TrayClient:
    def __init__(self, layout, *, fail=False, installed=True):
        self.layout = layout
        self.descriptor = None
        self.fail = fail
        self.installed = installed
        self.status_calls = 0
        self.recovery_opened = threading.Event()

    def status(self):
        self.status_calls += 1
        if self.fail:
            raise requests.ConnectionError("Manager connection refused")
        return {"active_operation_id": None}

    def components(self):
        return []

    def services(self):
        return []

    def application(self, action=None):
        return {"installed": self.installed}

    def launch(self):
        return "http://127.0.0.1:8097/"

    def recovery_url(self):
        return "http://127.0.0.1:8098/recovery"


def test_tray_refresh_rediscovers_a_manager_on_another_port_once(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    old = _TrayClient(layout, fail=True)
    fresh = _TrayClient(layout)
    application = tray.TrayApplication(old)
    with mock.patch.object(
        tray.ManagerClient, "discover", return_value=fresh
    ) as discover:
        snapshot = application.engine_snapshot()
    discover.assert_called_once_with(layout.workspace)
    assert application.client is fresh
    assert snapshot.summary == "No optional engines installed"
    assert old.status_calls == 1
    assert fresh.status_calls == 1


def test_tray_refresh_logs_a_repeated_failure_once_until_it_changes(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    old = _TrayClient(layout, fail=True)
    application = tray.TrayApplication(old)
    with (
        mock.patch.object(
            tray.ManagerClient,
            "discover",
            side_effect=ManagerUnavailable("Manager process is not running."),
        ),
        mock.patch.object(tray._LOGGER, "warning") as warning,
    ):
        for _ in range(3):
            application.engine_snapshot()
        warning.assert_called_once()
    fresh = _TrayClient(layout)
    with mock.patch.object(tray.ManagerClient, "discover", return_value=fresh):
        assert application.engine_snapshot().summary == "No optional engines installed"
    with (
        mock.patch.object(
            tray.ManagerClient,
            "discover",
            side_effect=ManagerUnavailable("Manager process is not running."),
        ),
        mock.patch.object(tray._LOGGER, "warning") as warning,
    ):
        old.fail = True
        application.client = old
        application.engine_snapshot()
        warning.assert_called_once()


def test_a_failed_start_shows_a_notification_and_logs_one_line(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    client = _TrayClient(layout)

    def fail(action=None):
        if action is None:
            return {"installed": True}
        raise RuntimeError("Port 8097 is in use")

    client.application = fail
    application = tray.TrayApplication(client)
    notified = []
    opened = threading.Event()

    def notify(title, message):
        notified.append((title, message))
        return True

    def open_url(url):
        opened.set()
        return True

    with (
        mock.patch.object(tray, "notify_desktop", side_effect=notify),
        mock.patch.object(tray, "open_desktop_url", side_effect=open_url),
        mock.patch.object(tray._LOGGER, "warning") as warning,
    ):
        application.start_pandrator()
        assert opened.wait(5)
    assert notified == [("Pandrator could not be started", "Port 8097 is in use")]
    assert warning.call_count == 1
    assert "Traceback" not in str(warning.call_args)


def test_a_bad_title_does_not_end_the_refresh_loop(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    client = _TrayClient(layout)
    application = tray.TrayApplication(client)

    class _Icon:
        def __init__(self):
            self.visible = False
            self._title = ""
            self.fail_once = True
            self.menu_updates = 0

        @property
        def title(self):
            return self._title

        @title.setter
        def title(self, value):
            if self.fail_once:
                self.fail_once = False
                raise UnicodeEncodeError("latin-1", value, 0, 1, "bad title")
            self._title = value

        def update_menu(self):
            self.menu_updates += 1

    icon = _Icon()
    with mock.patch.object(
        application._menu_refresh_stop,
        "wait",
        side_effect=[False, True],
    ):
        application._refresh_pystray_menu(icon)
    assert icon.menu_updates == 1
    assert icon.title == "Pandrator Manager: No optional engines installed"


@pytest.mark.skipif(
    os.name != "posix" or shutil.which("xvfb-run") is None,
    reason="A disposable Xvfb is required",
)
def test_tray_title_is_set_through_python_xlib_without_an_error():
    script = r"""
from unittest import mock
from pandrator_manager.tray import TrayApplication
from pandrator_manager.tray.menu import EngineMenuSnapshot
import pystray._xorg as xorg

app = TrayApplication(mock.Mock())
app._engine_snapshot = EngineMenuSnapshot()
label = app._status_label()
assert label == "Pandrator Manager: No optional engines installed", label
icon = xorg.Icon("pandrator", app._image(), label)
icon._window.set_wm_name(label)
icon._window.destroy()
icon._display.close()
print("title-set")
"""
    result = subprocess.run(
        ["xvfb-run", "-a", sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "title-set" in result.stdout


def test_tray_log_rotates_in_its_own_file(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    root = logging.getLogger()
    before = list(root.handlers)
    level = root.level
    try:
        tray._configure_tray_logging(layout)
        handlers = [
            handler
            for handler in root.handlers
            if isinstance(handler, RotatingFileHandler)
            and Path(handler.baseFilename).resolve(strict=False)
            == (layout.logs / "tray.log").resolve(strict=False)
        ]
        assert len(handlers) == 1
        handler = handlers[0]
        assert handler.maxBytes == tray._TRAY_LOG_BYTES
        assert handler.backupCount == tray._TRAY_LOG_BACKUPS
        logging.getLogger("pandrator_manager.tray").warning("tray logged this")
        handler.flush()
        assert "tray logged this" in (layout.logs / "tray.log").read_text(
            encoding="utf-8"
        )
    finally:
        for handler in list(root.handlers):
            if handler not in before:
                root.removeHandler(handler)
                handler.close()
        root.setLevel(level)


def test_native_tray_child_is_reaped_after_exit():
    # Keep an actual Popen reference and observe returncode rather than poll(),
    # which would itself reap the child and hide the missing-waiter regression.
    processes = []
    original_popen = subprocess.Popen

    def capture(*args, **kwargs):
        process = original_popen(*args, **kwargs)
        processes.append(process)
        return process

    with tempfile.TemporaryDirectory(prefix="tray-reaper-") as directory:
        layout = WorkspaceLayout.from_value(Path(directory) / "workspace")
        with (
            mock.patch.object(tray, "tray_available", return_value=(True, "")),
            mock.patch.object(
                tray,
                "_tray_command",
                return_value=(sys.executable, "-c", "import time; time.sleep(0.1)"),
            ),
            mock.patch.object(tray.subprocess, "Popen", side_effect=capture),
        ):
            assert tray.launch_tray_background(layout) == (True, "")
        process = processes[0]
        try:
            deadline = time.monotonic() + 5
            while process.returncode is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert process.returncode == 0
            waiter_name = f"pandrator-tray-reaper-{process.pid}"
            for waiter in threading.enumerate():
                if waiter.name == waiter_name:
                    waiter.join(timeout=1)
                    assert not waiter.is_alive()
        finally:
            if process.returncode is None:
                process.kill()
            process.wait(timeout=5)
