"""There is one Manager for each workspace, whatever the clock and a crash leave behind."""

from __future__ import annotations

import errno
import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psutil
import pytest

from pandrator_manager import daemon, file_lock, uninstall
from pandrator_manager.auth import ensure_client_secret
from pandrator_manager.client import ManagerClient
from pandrator_manager.context import WorkspaceLayout
from pandrator_manager.daemon import ManagerAlreadyRunning, ManagerInstanceLock
from pandrator_manager.models import ConnectionDescriptor
from pandrator_manager.releases import handoff

HOLD = """
import sys
from pathlib import Path
from pandrator_manager.daemon import ManagerInstanceLock
lock = ManagerInstanceLock(Path(sys.argv[1]))
identity = lock.acquire()
print(identity.model_dump_json(), flush=True)
sys.stdin.readline()
lock.release()
"""


@pytest.fixture
def layout(tmp_path):
    selected = WorkspaceLayout.from_value(tmp_path / "workspace")
    selected.state.mkdir(parents=True)
    return selected


@pytest.fixture
def holder(layout):
    """Another process that is the Manager of this workspace."""

    process = subprocess.Popen(
        [sys.executable, "-c", HOLD, str(layout.instance_lock)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        process.identity = json.loads(process.stdout.readline())  # type: ignore[attr-defined]
        yield process
    finally:
        process.kill()
        process.communicate()


@pytest.fixture
def moved_clock():
    """What a corrected clock does to the creation time of every process."""

    if not sys.platform.startswith("linux"):
        pytest.skip("only Linux reckons the creation time from the clock")
    import psutil._pslinux as linux

    original = linux.boot_time
    with mock.patch.object(linux, "boot_time", lambda: original() + 3600.0):
        yield


def _end(holder):
    """End the Manager itself: on Windows an environment's Python only starts another."""

    psutil.Process(holder.identity["pid"]).kill()


def _describe(layout, identity):
    descriptor = ConnectionDescriptor(
        manager_version="0.9.46",
        workspace=str(layout.workspace),
        base_url="http://127.0.0.1:9",
        instance_id=identity["manager_instance_id"],
        pid=identity["pid"],
        process_create_time=identity["create_time"],
        executable=identity["executable"],
    )
    layout.descriptor.write_text(descriptor.model_dump_json(), encoding="utf-8")
    ensure_client_secret(layout.credential)


def _older_record(identity):
    """What a Manager up to 0.9.45 writes."""

    keys = (
        "pid",
        "create_time",
        "executable",
        "manager_instance_id",
        "ownership_token",
        "process_group_id",
        "session_id",
    )
    return {**{key: identity.get(key) for key in keys}, "created_at": time.time()}


def _own_identity(**changes):
    process = psutil.Process()
    return {
        "pid": process.pid,
        "create_time": process.create_time(),
        "executable": process.exe(),
        "manager_instance_id": "an-older-manager",
        **changes,
    }


def test_a_corrected_clock_does_not_let_a_second_manager_in(layout, holder, moved_clock):
    with pytest.raises(ManagerAlreadyRunning, match=str(holder.identity["pid"])):
        ManagerInstanceLock(layout.instance_lock).acquire()


def test_a_client_still_knows_the_manager_after_the_clock_was_corrected(
    layout, holder, moved_clock
):
    _describe(layout, holder.identity)
    client = ManagerClient.discover(layout.workspace)
    assert client.descriptor.pid == holder.identity["pid"]
    assert daemon._recorded_manager_alive(layout)
    assert not client._wait_for_shutdown_confirmation(timeout_seconds=0.2)
    # Its record goes first, and the client still waits for the process itself.
    layout.instance_lock.unlink()
    assert not client._wait_for_shutdown_confirmation(timeout_seconds=0.2)
    _end(holder)
    # Nobody has waited for it yet, so it is still listed, as a process that has ended.
    assert client._wait_for_shutdown_confirmation(timeout_seconds=10)


@pytest.mark.parametrize("helper", [handoff, uninstall])
def test_a_helper_waits_for_the_manager_after_the_clock_was_corrected(
    layout, holder, moved_clock, helper
):
    retiring = SimpleNamespace(
        workspace=str(layout.workspace),
        old_pid=holder.identity["pid"],
        old_create_time=holder.identity["create_time"],
        old_python=holder.identity["executable"],
    )
    with pytest.raises(TimeoutError, match="did not exit"):
        helper._wait_for_old_manager(retiring, 0.5)
    _end(holder)
    helper._wait_for_old_manager(retiring, 30)


def test_a_manager_that_was_killed_keeps_nobody_out(layout, holder):
    _end(holder)
    holder.wait()
    assert layout.instance_lock.is_file()
    lock = ManagerInstanceLock(layout.instance_lock)
    lock.acquire()
    lock.release()
    assert not layout.instance_lock.exists()
    assert not list(layout.state.glob("*lock*"))


@pytest.fixture
def unreadable():
    """A live process whose program the system does not name, like one of another person."""

    other = psutil.Process(psutil.Process().ppid())
    real = psutil.Process.exe

    def exe(process):
        if process.pid == other.pid:
            raise psutil.AccessDenied(other.pid)
        return real(process)

    with mock.patch.object(psutil.Process, "exe", exe):
        yield other


def test_a_left_record_with_the_number_of_a_process_that_cannot_be_read(layout, unreadable):
    record = _own_identity(pid=unreadable.pid, create_time=1.0)
    layout.instance_lock.write_text(json.dumps(record), encoding="utf-8")
    lock = ManagerInstanceLock(layout.instance_lock)
    lock.acquire()
    lock.release()


def test_a_live_process_that_cannot_be_read_is_not_taken_for_one_that_ended(layout, unreadable):
    record = _own_identity(pid=unreadable.pid, create_time=unreadable.create_time())
    layout.instance_lock.write_text(json.dumps(record), encoding="utf-8")
    with pytest.raises(ManagerAlreadyRunning, match="safely"):
        ManagerInstanceLock(layout.instance_lock).acquire()


def _start_together(locks):
    """Let every lock be taken at the same moment; those that were refused."""

    together = threading.Barrier(len(locks))
    refused = []

    def start(lock):
        together.wait(30)
        try:
            lock.acquire()
        except ManagerAlreadyRunning:
            refused.append(lock)

    threads = [threading.Thread(target=start, args=(lock,)) for lock in locks]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    return refused


@pytest.mark.parametrize("left", [None, "stale", "empty"])
def test_of_many_that_start_at_once_one_remains(layout, left):
    for _round in range(5):
        if left == "stale":
            layout.instance_lock.write_text(
                json.dumps(_own_identity(create_time=1.0)), encoding="utf-8"
            )
        elif left == "empty":
            layout.instance_lock.touch()
        locks = [ManagerInstanceLock(layout.instance_lock) for _ in range(6)]
        refused = _start_together(locks)
        owners = [lock for lock in locks if lock.acquired]
        assert len(owners) == 1
        assert len(refused) == len(locks) - 1
        recorded = json.loads(layout.instance_lock.read_text(encoding="utf-8"))
        assert recorded["manager_instance_id"] == owners[0].instance_id
        owners[0].release()


def test_an_older_manager_that_still_runs_keeps_this_one_out(layout):
    """It holds no lock of the system: its record alone says that it is there."""

    record = json.dumps(_older_record(_own_identity()))
    layout.instance_lock.write_text(record, encoding="utf-8")
    with pytest.raises(ManagerAlreadyRunning, match=str(os.getpid())):
        ManagerInstanceLock(layout.instance_lock).acquire()
    assert layout.instance_lock.read_text(encoding="utf-8") == record


def test_an_older_manager_that_is_just_writing_its_record_keeps_this_one_out(layout):
    layout.instance_lock.touch()

    def write():
        time.sleep(0.3)
        layout.instance_lock.write_text(
            json.dumps(_older_record(_own_identity())), encoding="utf-8"
        )

    writer = threading.Thread(target=write)
    writer.start()
    try:
        with pytest.raises(ManagerAlreadyRunning, match=str(os.getpid())):
            ManagerInstanceLock(layout.instance_lock).acquire()
    finally:
        writer.join()


def test_an_older_manager_is_known_by_its_command_when_the_clock_was_corrected(layout):
    older = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdin.readline()",
            "daemon",
            "--workspace",
            str(layout.workspace),
        ],
        stdin=subprocess.PIPE,
    )
    try:
        process = psutil.Process(older.pid)
        # On a busy Linux a process that has just started has no command line yet.
        deadline = time.monotonic() + 30
        while "daemon" not in process.cmdline() and time.monotonic() < deadline:
            time.sleep(0.01)
        record = _older_record(
            _own_identity(pid=older.pid, create_time=process.create_time() - 2.0)
        )
        layout.instance_lock.write_text(json.dumps(record), encoding="utf-8")
        with pytest.raises(ManagerAlreadyRunning, match=str(older.pid)):
            ManagerInstanceLock(layout.instance_lock).acquire()
    finally:
        older.kill()
        older.communicate()


def test_the_record_keeps_what_an_older_manager_reads(layout):
    lock = ManagerInstanceLock(layout.instance_lock)
    identity = lock.acquire()
    try:
        record = json.loads(layout.instance_lock.read_text(encoding="utf-8"))
        for key in ("pid", "create_time", "executable", "manager_instance_id"):
            assert record[key] == getattr(identity, key)
    finally:
        lock.release()


def test_a_drive_without_locks_is_named_and_one_manager_remains(layout, caplog):
    def refuse(_descriptor):
        raise OSError(errno.ENOLCK, "No locks available")

    with (
        mock.patch.object(file_lock, "_lock", refuse),
        caplog.at_level(logging.WARNING),
    ):
        first = ManagerInstanceLock(layout.instance_lock)
        first.acquire()
        assert "no file locks" in caplog.text
        with pytest.raises(ManagerAlreadyRunning):
            ManagerInstanceLock(layout.instance_lock).acquire()
        assert not file_lock.is_locked(Path(first._system.path))
        first.release()
        again = ManagerInstanceLock(layout.instance_lock)
        again.acquire()
        again.release()


def test_the_lock_goes_when_the_record_cannot_be_written(layout):
    with (
        mock.patch.object(daemon.ManagerInstanceLock, "_publish", side_effect=OSError("full")),
        pytest.raises(OSError, match="full"),
    ):
        ManagerInstanceLock(layout.instance_lock).acquire()
    lock = ManagerInstanceLock(layout.instance_lock)
    lock.acquire()
    lock.release()
