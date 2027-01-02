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
            "pid": os.getpid(),
            "create_time": born,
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


@pytest.mark.parametrize("command", ["tray", "another program"])
def test_a_tray_is_known_by_its_command_when_the_clock_was_corrected(tmp_path, command):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    layout.state.mkdir(parents=True)
    other = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdin.readline()",
            command,
            "--workspace",
            str(layout.workspace),
        ],
        stdin=subprocess.PIPE,
    )
    path = layout.state / "tray.pid"
    try:
        born = psutil.Process(other.pid).create_time()
        path.write_text(json.dumps({"pid": other.pid, "create_time": born - 3600}), "ascii")
        if command == "tray":
            assert tray_lifecycle._claim_tray_instance(layout) is None
            assert tray_lifecycle.tray_process_running(layout)
            assert tray_lifecycle.stop_tray_background(layout) == (True, "")
            other.wait(30)
        else:
            # Another program has its number now, so there is no tray to stop.
            assert not tray_lifecycle.tray_process_running(layout)
            assert tray_lifecycle.stop_tray_background(layout) == (False, "")
            assert other.poll() is None
        assert not path.exists()
    finally:
        other.kill()
        other.communicate()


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

    def components(self, *, summary=False):
        return []

    def services(self):
        return []

    def application(self, action=None, *, idempotency_key=None):
        return {"installed": self.installed}

    def launch(self, *, idempotency_key=None):
        return "http://127.0.0.1:8097/"

    def recovery_url(self, *, idempotency_key=None):
        return "http://127.0.0.1:8098/recovery"


def test_tray_refresh_rediscovers_a_manager_on_another_port_once(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    old = _TrayClient(layout, fail=True)
    fresh = _TrayClient(layout)
    application = tray.TrayApplication(old)
    with mock.patch.object(tray.ManagerClient, "discover", return_value=fresh) as discover:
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

    def fail(action=None, *, idempotency_key=None):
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
        assert opened.wait(30)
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

    def wait(_seconds):
        # After the second look the loop is told to end.
        if icon.menu_updates:
            application._menu_refresh_stop.set()

    with mock.patch.object(application._menu_refresh_now, "wait", side_effect=wait):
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
        assert "tray logged this" in (layout.logs / "tray.log").read_text(encoding="utf-8")
    finally:
        for handler in list(root.handlers):
            if handler not in before:
                root.removeHandler(handler)
                handler.close()
        root.setLevel(level)


def test_stop_tray_succeeds_when_waiting_for_its_starter_fails(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    layout.state.mkdir(parents=True)
    process = subprocess.Popen(
        [
            sys.executable,
            "-S",
            "-c",
            "import time; time.sleep(60)",
            "tray",
            "--workspace",
            str(layout.workspace),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 30
        while "tray" not in psutil.Process(process.pid).cmdline():
            # The system knows a new program a moment before its command line.
            assert time.monotonic() < deadline
            time.sleep(0.01)
        (layout.state / "tray.pid").write_text(
            json.dumps(
                {
                    "pid": process.pid,
                    "create_time": psutil.Process(process.pid).create_time(),
                }
            ),
            encoding="ascii",
        )
        real_wait = psutil.wait_procs
        calls = []

        def wait(procs, timeout=None):
            calls.append(procs)
            if len(calls) == 1:
                return real_wait(procs, timeout=timeout)
            raise OSError(24, "Too many open files")

        with (
            mock.patch.object(tray_lifecycle, "_starter", return_value=[mock.Mock()]),
            mock.patch.object(tray_lifecycle.psutil, "wait_procs", side_effect=wait),
            mock.patch.object(tray_lifecycle.logging, "warning") as warning,
        ):
            stopped, reason = tray_lifecycle.stop_tray_background(layout)
        assert (stopped, reason) == (True, "")
        process.wait(timeout=5)
        assert not (layout.state / "tray.pid").exists()
        warning.assert_called_once()
        assert "Too many open files" in str(warning.call_args)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def test_cgroup_v1_and_hybrid_systemd_records_name_the_service():
    cases = [
        (
            "1:name=systemd:/user.slice/user-1000.slice/user@1000.service/app.slice/tray.service\n",
            "tray.service",
        ),
        (
            "1:name=systemd:/slice/legacy.service\n0::/slice/unified.service\n",
            "unified.service",
        ),
        (
            "0::/slice/unified.service\n1:name=systemd:/slice/legacy.service\n",
            "unified.service",
        ),
        ("0::/user.slice/session-2.scope\n", None),
    ]
    for content, expected in cases:
        with mock.patch.object(tray_lifecycle.Path, "read_text", return_value=content):
            assert tray_lifecycle._user_service(1234) == expected


def test_tray_ends_with_this_process_accepts_a_v1_service(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    process = mock.Mock(pid=4321)
    groups = "1:name=systemd:/user.slice/user-1000.slice/user@1000.service/tray.service\n"

    def read_text(self, encoding=None):
        return groups

    answer = subprocess.CompletedProcess([], 0, stdout="main\n")
    with (
        mock.patch.object(tray_lifecycle.sys, "platform", "linux"),
        mock.patch.object(
            tray_lifecycle,
            "_inspect_tray_process",
            return_value=(process, "", False),
        ),
        mock.patch.object(tray_lifecycle.Path, "read_text", read_text),
        mock.patch.object(tray_lifecycle.subprocess, "run", return_value=answer) as run,
    ):
        assert tray_lifecycle.tray_ends_with_this_process(layout) is True
    run.assert_called_once()


def test_tray_retry_after_rediscovery_reuses_the_action_key(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")

    class KeyedClient:
        def __init__(self, *, fail_start=False, fail_launch=False, fail_runtime=False):
            self.layout = layout
            self.descriptor = None
            self.fail_start = fail_start
            self.fail_launch = fail_launch
            self.fail_runtime = fail_runtime
            self.keys = []
            self.action = threading.Event()

        def application(self, action=None, *, idempotency_key=None):
            if action is None:
                return {"installed": True}
            self.keys.append((action, idempotency_key))
            if action == "start" and self.fail_start:
                self.fail_start = False
                raise requests.ConnectionError("lost")
            if action == "start":
                self.action.set()
            return {}

        def launch(self, *, idempotency_key=None):
            self.keys.append(("launch", idempotency_key))
            if self.fail_launch:
                self.fail_launch = False
                raise requests.ConnectionError("lost")
            self.action.set()
            return "http://127.0.0.1:8097/"

        def runtime(self, action, service_ids=(), *, idempotency_key=None):
            self.keys.append((action, idempotency_key))
            if self.fail_runtime:
                self.fail_runtime = False
                raise requests.ConnectionError("lost")
            self.action.set()
            return []

        def recovery_url(self, *, idempotency_key=None):
            return "http://127.0.0.1:8098/recovery"

    old = KeyedClient(fail_start=True)
    fresh = KeyedClient()
    application = tray.TrayApplication(old)
    with mock.patch.object(tray.ManagerClient, "discover", return_value=fresh):
        application._start_pandrator()
    assert old.keys[0][1] is not None
    assert old.keys[0][1] == fresh.keys[0][1]

    old = KeyedClient(fail_launch=True)
    fresh = KeyedClient()
    application = tray.TrayApplication(old)
    opened = []
    with (
        mock.patch.object(tray.ManagerClient, "discover", return_value=fresh),
        mock.patch.object(tray, "open_desktop_url", opened.append),
    ):
        application._open_pandrator()
    assert old.keys[0][1] is not None
    assert old.keys[0][1] == fresh.keys[0][1]
    assert opened == ["http://127.0.0.1:8097/"]

    old = KeyedClient(fail_runtime=True)
    fresh = KeyedClient()
    application = tray.TrayApplication(old)
    with (
        mock.patch.object(tray.ManagerClient, "discover", return_value=fresh),
        mock.patch.object(application, "engine_snapshot"),
        mock.patch.object(application, "_update_icon"),
    ):
        application._run_engine_action("tts.kokoro", "start")
    assert old.keys[0][1] is not None
    assert old.keys[0][1] == fresh.keys[0][1]


def test_stop_reaches_a_pending_start_and_two_stops_stay_one(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")

    class Actions:
        def __init__(self):
            self.layout = layout
            self.descriptor = None
            self.start_entered = threading.Event()
            self.start_release = threading.Event()
            self.stop_entered = threading.Event()
            self.stop_release = threading.Event()
            self.stop_calls = 0

        def running_work(self):
            return []

        def application(self, action=None, *, idempotency_key=None):
            if action is None:
                return {"installed": True}
            if action == "start":
                self.start_entered.set()
                assert self.start_release.wait(120)
            elif action == "stop":
                self.stop_calls += 1
                self.stop_entered.set()
                assert self.stop_release.wait(120)
            return {}

    client = Actions()
    application = tray.TrayApplication(client)
    application.start_pandrator()
    assert client.start_entered.wait(30)
    application.stop_pandrator()
    assert client.stop_entered.wait(30)
    application.stop_pandrator()
    assert client.stop_calls == 1
    client.stop_release.set()
    client.start_release.set()
    deadline = time.monotonic() + 5
    while application._busy and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not application._busy


@pytest.mark.parametrize("pauses", [True, False])
def test_the_tray_does_not_break_off_work_without_a_question(tmp_path, pauses):
    work = {"label": "Export", "project": "Film", "progress": 0.5, "pauses": pauses}
    client = mock.Mock(layout=WorkspaceLayout.from_value(tmp_path / "workspace"))
    client.running_work.return_value = [work]
    application = tray.TrayApplication(client)
    with (
        mock.patch.object(application, "notify") as notify,
        mock.patch.object(application, "_open_recovery_now") as open_manager,
    ):
        application._stop_pandrator()
    if pauses:
        client.application.assert_called_once()
        open_manager.assert_not_called()
        assert "after the present passage" in notify.call_args_list[0].args[1]
    else:
        client.application.assert_not_called()
        open_manager.assert_called_once_with()
        assert "Export of “Film” (50 %)" in notify.call_args_list[0].args[1]


def test_a_thread_that_cannot_start_does_not_leave_the_tray_busy(tmp_path):
    layout = WorkspaceLayout.from_value(tmp_path / "workspace")
    application = tray.TrayApplication(_TrayClient(layout))
    with mock.patch.object(tray.threading, "Thread", side_effect=RuntimeError("no threads")):
        with pytest.raises(RuntimeError, match="no threads"):
            application._in_background("failed", lambda: None, service="pandrator")
    assert "pandrator" not in application._busy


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
                    waiter.join(timeout=30)
                    assert not waiter.is_alive()
        finally:
            if process.returncode is None:
                process.kill()
            process.wait(timeout=5)
