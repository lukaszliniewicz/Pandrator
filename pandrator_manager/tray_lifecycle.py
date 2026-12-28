"""Workspace tray process identity and shutdown, independent of the desktop UI."""

from __future__ import annotations

import json
import logging
import math
import os
import subprocess
import sys
from pathlib import Path

import psutil

from .context import WorkspaceLayout


def _tray_instance_path(layout: WorkspaceLayout) -> Path:
    return layout.state / "tray.pid"



def _command_is_workspace_tray(layout: WorkspaceLayout, command: list[str]) -> bool:
    normalized = [str(argument).casefold() for argument in command]
    workspace = str(layout.workspace).casefold()
    is_tray = "tray" in normalized or "pandrator_manager.tray" in normalized
    has_workspace = any(argument == workspace for argument in normalized)
    return is_tray and has_workspace


def process_is_workspace_tray(
    layout: WorkspaceLayout,
    process: psutil.Process,
) -> bool:
    """Whether a process is a tray of this workspace, by its command line."""

    try:
        command = process.cmdline()
    except (OSError, psutil.Error):
        return False
    return _command_is_workspace_tray(layout, command)


def _inspect_tray_process(
    layout: WorkspaceLayout,
) -> tuple[psutil.Process | None, str, bool]:
    """Return the workspace tray process, an error, and whether its record is stale."""

    path = _tray_instance_path(layout)
    try:
        raw_identity = path.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return None, "", False
    except OSError as error:
        return None, f"The tray process identity could not be inspected: {error}", False
    try:
        decoded = json.loads(raw_identity)
        if isinstance(decoded, dict):
            pid = int(decoded["pid"])
            expected_create_time = float(decoded["create_time"])
        else:
            pid = int(decoded)
            expected_create_time = None
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None, "The tray process identity file is invalid.", False

    try:
        process = psutil.Process(pid)
        actual_create_time = process.create_time()
        command = process.cmdline()
    except psutil.NoSuchProcess:
        return None, "", True
    except (OSError, psutil.Error) as error:
        return None, f"The tray process identity could not be inspected: {error}", False

    if (
        expected_create_time is not None
        and abs(actual_create_time - expected_create_time) > 1e-3
    ):
        return None, "The tray process identity no longer matches.", False
    if not _command_is_workspace_tray(layout, command):
        return None, "The tray process command no longer matches this workspace.", False
    return process, "", False


def tray_process_running(layout: WorkspaceLayout) -> bool:
    """Whether this workspace's tray process is alive and matches its record."""

    process, error, _stale = _inspect_tray_process(layout)
    return process is not None and not error


def _user_service(pid: int | str) -> str | None:
    """The systemd service that a process of this user runs in, if any."""

    try:
        groups = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8")
    except OSError:
        return None
    named = None
    for line in groups.splitlines():
        unit = line.rpartition("/")[2]
        if not unit.endswith(".service"):
            continue
        if line.startswith("0::"):
            return unit
        if line.split(":", 2)[1:2] == ["name=systemd"]:
            named = unit
    return named


def tray_ends_with_this_process(layout: WorkspaceLayout) -> bool:
    """Whether stopping the tray would make systemd stop this process too.

    A desktop starts the tray at login as a service, and a Manager that the
    tray started belongs to it. Before version 250 systemd stops everything in
    a service when its first process ends.
    """

    if not sys.platform.startswith("linux"):
        return False
    process, _error, _stale = _inspect_tray_process(layout)
    if process is None:
        return False
    unit = _user_service(process.pid)
    if unit is None or unit != _user_service("self"):
        return False
    try:
        answer = subprocess.run(
            ["systemctl", "--user", "show", unit, "--property=ExitType", "--value"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    return answer.stdout.strip() != "cgroup"


def _starter(process: psutil.Process) -> list[psutil.Process]:
    """The packaged program's first process, which waits for the tray to end."""

    try:
        parent = process.parent()
        if (
            parent is not None
            and parent.pid != os.getpid()
            and parent.exe() == process.exe()
        ):
            return [parent]
    except (OSError, psutil.Error):
        pass
    return []


def stop_tray_background(
    layout: WorkspaceLayout,
    *,
    timeout_seconds: float = 10,
) -> tuple[bool, str]:
    """Stop this workspace's tray without risking an unrelated reused PID."""

    path = _tray_instance_path(layout)
    process, error, stale = _inspect_tray_process(layout)
    if error:
        return False, error
    if process is None:
        if stale:
            path.unlink(missing_ok=True)
        return False, ""

    starter: list[psutil.Process] = []
    try:
        starter = _starter(process)
        process.terminate()
        _gone, alive = psutil.wait_procs(
            [process],
            timeout=max(0.1, timeout_seconds),
        )
        for remaining in alive:
            remaining.kill()
        if alive:
            _gone, still_alive = psutil.wait_procs(
                alive,
                timeout=max(0.1, timeout_seconds),
            )
            if still_alive:
                return False, "The desktop tray did not exit before uninstall."
    except psutil.NoSuchProcess:
        pass
    except (OSError, psutil.Error) as error:
        return False, f"The desktop tray could not be stopped: {error}"
    try:
        # Windows does not let go of the launcher's file before this one ends.
        psutil.wait_procs(starter, timeout=max(0.1, timeout_seconds))
    except Exception as error:
        logging.warning(
            "The desktop tray stopped, but waiting for its launcher failed: %s",
            error,
        )
    path.unlink(missing_ok=True)
    return True, ""



def _claim_tray_instance(layout: WorkspaceLayout) -> Path | None:
    layout.state.mkdir(parents=True, exist_ok=True)
    path = _tray_instance_path(layout)
    for _attempt in range(2):
        try:
            descriptor = os.open(
                path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
        except FileExistsError:
            decoded = None
            try:
                raw_identity = path.read_text(encoding="ascii").strip()
                decoded = json.loads(raw_identity)
                pid = (
                    int(decoded["pid"])
                    if isinstance(decoded, dict)
                    else int(decoded)
                )
            except (KeyError, OSError, TypeError, ValueError, json.JSONDecodeError):
                pid = 0
            if pid > 0 and psutil.pid_exists(pid):
                # Modern identity records distinguish a live tray from a PID
                # reused after the original process exited. Legacy PID-only
                # records and inaccessible processes remain conservative.
                if not isinstance(decoded, dict):
                    return None
                try:
                    expected_create_time = float(decoded["create_time"])
                    actual_create_time = psutil.Process(pid).create_time()
                except psutil.NoSuchProcess:
                    pass
                except (KeyError, TypeError, ValueError, OverflowError, OSError, psutil.Error):
                    return None
                else:
                    if (
                        not math.isfinite(expected_create_time)
                        or abs(actual_create_time - expected_create_time) <= 1e-3
                    ):
                        return None
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            continue
        with os.fdopen(descriptor, "w", encoding="ascii") as handle:
            handle.write(
                json.dumps(
                    {
                        "pid": os.getpid(),
                        "create_time": psutil.Process().create_time(),
                    },
                    sort_keys=True,
                )
            )
        return path
    return None
