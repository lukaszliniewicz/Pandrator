"""The tray, the launcher and the helpers after an update from inside the Manager."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psutil
import pytest

from pandrator_manager import client as client_module
from pandrator_manager import launcher, launcher_runtime, tray, tray_lifecycle
from pandrator_manager.client import ManagerClient, ManagerUnavailable
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.launcher_runtime import (
    install_stable_launcher,
    installed_launcher,
    launcher_metadata_path,
    refresh_stable_launcher,
    stable_launcher_path,
)
from pandrator_manager.releases.handoff import manager_helper_launcher
from pandrator_manager.tray import restart
from pandrator_manager.tray.menu import EngineMenuSnapshot

REPOSITORY = Path(__file__).resolve().parents[1]
OPERATION = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def layout(tmp_path):
    selected = WorkspaceLayout.from_value(tmp_path / "workspace")
    selected.ensure_base_directories()
    return selected


@pytest.fixture
def started():
    processes: list[subprocess.Popen] = []
    yield processes
    for process in processes:
        try:
            family = [*psutil.Process(process.pid).children(recursive=True), process]
        except psutil.NoSuchProcess:
            family = [process]
        for member in family:
            try:
                member.kill()
            except (psutil.NoSuchProcess, ProcessLookupError):
                pass
        process.wait(timeout=10)


def _install(layout, version, content):
    source = layout.workspace / "download"
    source.write_bytes(content)
    with mock.patch.object(launcher_runtime, "__version__", version):
        return install_stable_launcher(layout, source=source)


def _packaged(version):
    """This process as the packaged Manager or tray of a version."""

    return (
        mock.patch.object(launcher_runtime.sys, "frozen", True, create=True),
        mock.patch.object(launcher_runtime, "__version__", version),
        mock.patch.object(restart, "__version__", version),
    )


class _Client:
    def __init__(self, layout, version, *, busy=False):
        self.layout = layout
        self.descriptor = SimpleNamespace(
            manager_version=version, base_url="http://127.0.0.1:1", instance_id="one"
        )
        self.busy = busy

    def status(self):
        return {"active_operation_id": "operation" if self.busy else None}

    def components(self, *, summary=False):
        return []

    def services(self):
        return []


# --- When the tray starts again ---------------------------------------------


def test_the_tray_waits_for_an_idle_newer_manager():
    now = [0.0]
    watch = restart.NewerManagerWatch(clock=lambda: now[0])
    with mock.patch.object(restart, "__version__", "1.0.0"):
        assert not watch.due("1.0.1", idle=True)
        now[0] += restart.PATIENCE_SECONDS - 1
        assert not watch.due("1.0.1", idle=True)
        # An installation begins: the wait starts anew after it.
        assert not watch.due("1.0.1", idle=False)
        now[0] += 2
        assert not watch.due("1.0.1", idle=True)
        now[0] += restart.PATIENCE_SECONDS
        assert watch.due("1.0.1", idle=True)
        for version in ("1.0.0", "0.9.9", None, "unreadable"):
            assert not watch.due(version, idle=True)
            now[0] += restart.PATIENCE_SECONDS
            assert not watch.due(version, idle=True)


def test_the_tray_starts_again_once_for_a_manager():
    now = [0.0]
    watch = restart.NewerManagerWatch("1.0.1", clock=lambda: now[0])
    with mock.patch.object(restart, "__version__", "1.0.0"):
        for version, due in (("1.0.1", False), ("1.0.2", True)):
            watch.due(version, idle=True)
            now[0] += restart.PATIENCE_SECONDS
            assert watch.due(version, idle=True) is due


@pytest.mark.parametrize("hindrance", ["operation", "handoff", "action", None])
def test_the_tray_stays_while_something_runs(layout, hindrance):
    application = tray.TrayApplication(
        _Client(layout, "999.0.0", busy=hindrance == "operation")  # type: ignore[arg-type]
    )
    if hindrance == "action":
        application._busy.add("pandrator")
    pending = (OPERATION,) if hindrance == "handoff" else ()
    with (
        mock.patch.object(restart, "PATIENCE_SECONDS", 0),
        mock.patch.object(tray, "pending_handoffs", return_value=pending),
        mock.patch.object(tray, "newer_tray_command", return_value=("new", "tray")),
    ):
        assert application.engine_snapshot().available
    assert application.successor == ((("new", "tray"), "999.0.0") if hindrance is None else None)


def test_a_failing_look_is_logged_once_and_keeps_the_icon(layout):
    application = tray.TrayApplication(_Client(layout, "999.0.0"))  # type: ignore[arg-type]
    with (
        mock.patch.object(tray, "pending_handoffs", side_effect=OSError("no access")),
        mock.patch.object(tray._LOGGER, "warning") as warning,
    ):
        for _ in range(3):
            assert application.engine_snapshot().available
    warning.assert_called_once()


def test_both_kinds_of_icon_make_room(layout):
    application = tray.TrayApplication(_Client(layout, "1.0.1"))  # type: ignore[arg-type]
    application.successor = (("new",), "1.0.1")
    icon = mock.Mock()
    with mock.patch.object(application, "engine_snapshot"):
        application._refresh_pystray_menu(icon)
    icon.stop.assert_called_once_with()

    notifier = pytest.importorskip("pandrator_manager.tray.status_notifier")

    async def serve():
        quit_event = asyncio.Event()
        await asyncio.wait_for(
            notifier._poll_engine_status(
                EngineMenuSnapshot,
                mock.Mock(),
                mock.Mock(),
                quit_event,
                asyncio.Event(),
                lambda: True,
            ),
            10,
        )
        return quit_event.is_set()

    assert asyncio.run(serve())


# --- Which program it starts ------------------------------------------------


def test_the_new_tray_comes_from_the_launcher_or_from_the_manager_itself(layout):
    workspace = ("tray", "--workspace", str(layout.workspace))
    program = layout.manager_versions / "1.0.1" / "manager"
    bundle = SimpleNamespace(
        metadata=SimpleNamespace(version="1.0.1", runtime_kind="native_launcher"), python=program
    )
    _install(layout, "1.0.0", b"old launcher")
    frozen, *versions = _packaged("1.0.0")
    with frozen, versions[0], versions[1]:
        with mock.patch.object(restart, "active_manager_bundle", return_value=bundle):
            # The launcher is as old as this tray, which keeps it in use.
            assert restart.newer_tray_command(layout, "1.0.1") == (str(program), *workspace)
            assert restart.newer_tray_command(layout, "1.0.2") is None
            _install(layout, "1.0.1", b"new launcher")
            assert restart.newer_tray_command(layout, "1.0.1") == (
                str(stable_launcher_path(layout)),
                *workspace,
            )
        with mock.patch.object(restart, "active_manager_bundle", return_value=None):
            assert restart.newer_tray_command(layout, "1.0.2") is None


OLD_TRAY = """
import sys, threading
from types import SimpleNamespace
from unittest import mock
from pandrator_manager import tray
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.tray import restart

workspace, *successor = sys.argv[sys.argv.index("--workspace") + 1:]
layout = WorkspaceLayout.from_value(workspace)
client = SimpleNamespace(
    layout=layout,
    descriptor=SimpleNamespace(manager_version="999.0.0"),
    status=lambda: {"active_operation_id": None},
    components=lambda *, summary=False: [],
    services=lambda: [],
)

def icon(actions, *, engine_provider, finished, **_options):
    while not finished():
        engine_provider()

restart.PATIENCE_SECONDS = 0
with (
    mock.patch.object(tray, "tray_available", return_value=(True, "")),
    mock.patch.object(tray.ManagerClient, "ensure_running", return_value=client),
    mock.patch.object(tray, "newer_tray_command", return_value=tuple(successor)),
    mock.patch.object(tray.sys, "platform", "linux"),
    mock.patch.dict("os.environ", {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/nowhere"}),
    mock.patch.dict(
        "sys.modules",
        {"pandrator_manager.tray.status_notifier": SimpleNamespace(run_status_notifier=icon)},
    ),
):
    sys.exit(tray.main(["--workspace", workspace]))
"""

NEW_TRAY = """
import json, os, sys
from pathlib import Path
workspace = Path(sys.argv[1])
Path(sys.argv[2]).write_text(json.dumps({
    "pid": os.getpid(),
    "for": os.environ.get("PANDRATOR_TRAY_RESTARTED_FOR"),
    "record": (workspace / "state" / "tray.pid").exists(),
}))
"""


def test_the_tray_makes_room_for_the_newer_one(layout, tmp_path, started):
    """A real process, without a desktop: the icon is a stand-in."""

    answer = tmp_path / "answer.json"
    successor = [sys.executable, "-c", NEW_TRAY, str(layout.root), str(answer)]
    process = subprocess.Popen(
        [sys.executable, "-c", OLD_TRAY, "tray", "--workspace", str(layout.workspace), *successor],
        env={**os.environ, "PYTHONPATH": str(REPOSITORY)},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    started.append(process)
    output, _ = process.communicate(timeout=60)
    assert process.returncode == 0, output
    deadline = time.monotonic() + 30
    while not answer.exists() or not answer.read_text():
        assert time.monotonic() < deadline, output
        time.sleep(0.05)
    new = json.loads(answer.read_text())
    assert new["for"] == "999.0.0"
    assert new["record"] is False
    if os.name != "nt":
        # The system ends the tray's service with its first process.
        assert new["pid"] == process.pid


def test_a_tray_that_cannot_start_again_stays(layout):
    shown = []

    def show(application):
        shown.append(application)
        if len(shown) == 1:
            application.successor = (("missing",), "999.0.0")
        return 0

    with (
        mock.patch.object(tray, "tray_available", return_value=(True, "")),
        mock.patch.object(
            tray.ManagerClient, "ensure_running", return_value=_Client(layout, "999.0.0")
        ),
        mock.patch.object(tray, "_show", side_effect=show),
        mock.patch.object(tray, "start_again", return_value=False) as again,
        mock.patch.object(tray, "finish_launcher_renewal"),
        mock.patch.dict(os.environ),
    ):
        assert tray.main(["--workspace", str(layout.workspace)]) == 0
    assert len(shown) == 2
    again.assert_called_once()
    assert not shown[1]._newer_manager.due("999.0.0", idle=True)
    assert restart.RESTARTED_FOR not in os.environ


@pytest.mark.skipif(os.name == "nt", reason="Windows starts the new tray beside the old one")
def test_a_missing_program_is_no_successor(layout, monkeypatch):
    monkeypatch.chdir(layout.workspace)
    options, folder = tray._tray_process_options(layout)
    missing = (str(layout.root / "missing"), "tray")
    assert not restart.start_again(missing, "1.0.1", options, folder)


# --- The launcher -----------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="a copied python.exe does not start")
def test_a_tray_that_moved_on_frees_the_launcher(layout, started, tmp_path):
    """The first process of a packaged tray stays and only waits for the other."""

    python = Path(sys.executable).resolve()
    _install(layout, "1.0.0", python.read_bytes())
    bin_launcher = stable_launcher_path(layout)
    moved_on = tmp_path / "manager"
    shutil.copy2(python, moved_on)
    waiting = textwrap.dedent(
        """
        import subprocess, sys
        if sys.argv[1] != "-":
            subprocess.run([sys.argv[1], "-S", "-c", "import time; time.sleep(120)", *sys.argv[2:]])
        """
    )
    environment = {
        **os.environ,
        "PYTHONHOME": sys.base_prefix,
        "LD_LIBRARY_PATH": str(Path(sys.base_prefix) / "lib"),
    }

    def tray_running(program):
        process = subprocess.Popen(
            [
                str(bin_launcher),
                "-S",
                "-c",
                waiting,
                str(program),
                "tray",
                "--workspace",
                str(layout.workspace),
            ],
            env=environment,
        )
        started.append(process)
        deadline = time.monotonic() + 20
        while not any(
            str(program) in child.cmdline()[:1] for child in psutil.Process(process.pid).children()
        ):
            assert time.monotonic() < deadline
            time.sleep(0.05)
        return process

    ordinary = tray_running(bin_launcher)
    assert launcher_runtime._launcher_is_running(layout)
    for member in [*psutil.Process(ordinary.pid).children(), ordinary]:
        member.kill()
    ordinary.wait(10)
    tray_running(moved_on)
    assert not launcher_runtime._launcher_is_running(layout)
    newer = tmp_path / "newer"
    newer.write_bytes(b"new launcher")
    with mock.patch.object(launcher_runtime, "__version__", "1.0.1"):
        assert refresh_stable_launcher(layout, source=newer) is not None
    assert bin_launcher.read_bytes() == b"new launcher"


@pytest.mark.parametrize("interrupted", ["binary first", "moved aside", "no record"])
def test_an_interrupted_renewal_is_completed(layout, interrupted):
    _install(layout, "1.0.0", b"old launcher")
    bin_launcher = stable_launcher_path(layout)
    version = "1.0.1"
    if interrupted == "binary first":
        bin_launcher.write_bytes(b"new launcher")
    elif interrupted == "moved aside":
        # The running version had been set up once more.
        version = "1.0.0"
        bin_launcher.rename(bin_launcher.with_name(f".{bin_launcher.name}.1.old"))
    else:
        launcher_metadata_path(layout).unlink()
    newer = layout.workspace / "newer"
    newer.write_bytes(b"new launcher")
    with mock.patch.object(launcher_runtime, "__version__", version):
        assert refresh_stable_launcher(layout, source=newer) is not None
        assert refresh_stable_launcher(layout, source=newer) is None
    runtime = installed_launcher(layout, strict=True)
    assert runtime is not None
    assert runtime.version == version
    assert bin_launcher.read_bytes() == b"new launcher"
    assert not list(layout.bin.glob("*.old")) and not list(layout.bin.glob(".*.old"))


def test_a_record_of_an_unknown_kind_is_left_alone(layout):
    _install(layout, "1.0.0", b"launcher of a later version")
    launcher_metadata_path(layout).write_text('{"schema_version": 9}', encoding="utf-8")
    newer = layout.workspace / "newer"
    newer.write_bytes(b"this version")
    assert refresh_stable_launcher(layout, source=newer) is None
    assert stable_launcher_path(layout).read_bytes() == b"launcher of a later version"


def test_the_tray_in_its_place_renews_the_launcher(layout):
    _install(layout, "1.0.0", b"old launcher")
    program = layout.workspace / "manager"
    program.write_bytes(b"new launcher")
    frozen, *versions = _packaged("1.0.1")
    with (
        frozen,
        versions[0],
        versions[1],
        mock.patch.object(launcher_runtime.sys, "executable", str(program)),
        mock.patch("pandrator_manager.desktop_entry.install_desktop_entry") as entry,
    ):
        restart.finish_launcher_renewal(layout)
        restart.finish_launcher_renewal(layout)
    assert stable_launcher_path(layout).read_bytes() == b"new launcher"
    entry.assert_called_once()


def test_the_renewal_waits_until_the_tray_before_has_gone(layout):
    _install(layout, "1.0.0", b"old launcher")
    program = layout.workspace / "manager"
    program.write_bytes(b"new launcher")
    frozen, *versions = _packaged("1.0.1")
    with (
        frozen,
        versions[0],
        versions[1],
        mock.patch.object(launcher_runtime.sys, "executable", str(program)),
        mock.patch.object(
            launcher_runtime, "_launcher_is_running", side_effect=[True, True, False]
        ),
        mock.patch.object(restart.time, "sleep") as waited,
        mock.patch("pandrator_manager.desktop_entry.install_desktop_entry"),
    ):
        restart.finish_launcher_renewal(layout)
    assert stable_launcher_path(layout).read_bytes() == b"new launcher"
    assert waited.call_count == 2


def test_a_tray_that_leaves_starts_nothing_any_more(layout):
    application = tray.TrayApplication(_Client(layout, "999.0.0"))  # type: ignore[arg-type]
    done = mock.Mock()
    with mock.patch.object(application, "notify") as said:
        application.successor = (("tray",), "999.0.0")
        application._in_background("Pandrator could not be opened", done)
    done.assert_not_called()
    assert "Try again in a few seconds" in said.call_args.args[1]
    assert not application._busy


# --- The helpers and the setup ----------------------------------------------


def test_a_broken_off_update_goes_on_with_its_own_copy(layout):
    _install(layout, "0.9.0", b"old launcher")
    helper = manager_helper_launcher(layout, OPERATION)
    commands = []

    def start(command, **_options):
        commands.append(command)
        return mock.Mock(pid=1)

    with (
        mock.patch.object(client_module, "pending_handoffs", return_value=(OPERATION,)),
        mock.patch.object(client_module, "handoff_operation_waiting", return_value=True),
        mock.patch.object(client_module.subprocess, "Popen", side_effect=start),
        mock.patch.object(client_module.threading, "Thread"),
    ):
        ManagerClient.start_daemon(layout.workspace)
        helper.parent.mkdir(parents=True)
        helper.write_bytes(b"the retiring Manager")
        ManagerClient.start_daemon(layout.workspace)
    assert [command[:2] for command in commands] == [
        [str(stable_launcher_path(layout)), "handoff"],
        [str(helper), "handoff"],
    ]


@pytest.mark.parametrize(
    ("manager", "stopped"),
    [("in another service", True), ("idle", True), ("busy", False), ("none", True)],
)
def test_the_setup_does_not_break_off_a_manager_with_its_tray(layout, manager, stopped):
    """Where the system ends the Manager together with the tray."""

    running = [manager != "none"]

    def discover(_workspace):
        if not running[0]:
            raise ManagerUnavailable("gone")
        return SimpleNamespace(descriptor=SimpleNamespace(pid=4321))

    def stop_older(_workspace, *, than):
        running[0] = manager == "busy"

    together = manager in {"idle", "busy"}
    with (
        mock.patch.object(launcher.ManagerClient, "discover", side_effect=discover),
        mock.patch.object(launcher.ManagerClient, "stop_older", side_effect=stop_older) as older,
        mock.patch.object(tray_lifecycle, "tray_ends_with", return_value=together),
        mock.patch.object(
            tray_lifecycle, "stop_tray_background", return_value=(True, "")
        ) as stop_tray,
    ):
        assert launcher._stop_tray_for_setup(layout) == (stopped, "")
    assert older.called is together
    assert stop_tray.called is stopped
