"""Temporary folders of packaged Manager and tray processes, inside the installation."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import time
import uuid
from pathlib import Path

import psutil

from ..context import WorkspaceLayout
from ..control_files import atomic_write, make_private_directory, protect_path
from ..desktop import HOST_TEMP_MARKER, host_process_environment

# Longer than a start takes to name the new process as the owner of its folder.
_SETTLED_SECONDS = 120


def temporary_root(layout: WorkspaceLayout) -> Path:
    return layout.state / "temp"


def platform_temp_variables(system_name: str | None = None) -> tuple[str, ...]:
    """The environment variables the packaged program's temp path reads."""

    selected = os.name if system_name is None else system_name
    return ("TMP", "TEMP") if selected == "nt" else ("TMPDIR",)


def _identity_path(folder: Path) -> Path:
    return folder / "process.json"


def _write_identity(folder: Path, pid: int, create_time: float) -> None:
    try:
        atomic_write(
            _identity_path(folder),
            json.dumps({"pid": int(pid), "create_time": float(create_time)}),
        )
    except OSError:
        pass


def _process_identity(folder: Path) -> tuple[int, float] | None:
    try:
        payload = json.loads(_identity_path(folder).read_text(encoding="utf-8"))
        return int(payload["pid"]), float(payload["create_time"])
    except (OSError, KeyError, TypeError, ValueError):
        return None


def _process_alive(pid: int, create_time: float) -> bool:
    try:
        process = psutil.Process(pid)
        return abs(process.create_time() - create_time) < 1.0 and process.is_running()
    except (psutil.Error, OSError):
        return False


def _folder_in_use(folder: Path) -> bool:
    """Whether a running process still works in a folder, whatever our record says."""

    # A packaged program that ends normally removes what it has unpacked here,
    # and to look through every process of a computer takes Windows seconds.
    if not any(folder.glob("_MEI*")):
        return False
    needle = str(folder.resolve(strict=False))
    for process in psutil.process_iter():
        try:
            if needle in str(process.cwd()) or any(
                needle in argument for argument in process.cmdline()
            ):
                return True
        except (psutil.Error, OSError):
            continue
    try:
        for process in psutil.process_iter():
            try:
                for mapping in process.memory_maps():
                    if needle in str(mapping.path):
                        return True
            except (psutil.Error, OSError):
                continue
    except psutil.Error:
        pass
    return False


def cleanup_process_temporaries(layout: WorkspaceLayout) -> list[Path]:
    """Remove the temporary folders of processes that no longer live.

    A folder is recorded first for the process that starts another one and
    then for the new one. The starter can end before it writes that down, so
    neither a young folder nor one that a process works in is removed.
    """

    root = temporary_root(layout)
    if not root.is_dir():
        return []
    removed: list[Path] = []
    try:
        children = list(root.iterdir())
    except OSError:
        # Whoever may not look into it is told what to do when a folder is made there.
        return []
    for child in children:
        if child.is_symlink() or not child.is_dir():
            continue
        try:
            settled = time.time() - child.stat().st_mtime >= _SETTLED_SECONDS
        except OSError:
            continue
        identity = _process_identity(child)
        if (
            not settled
            or (identity is not None and _process_alive(*identity))
            or _folder_in_use(child)
        ):
            continue
        try:
            shutil.rmtree(child)
        except OSError:
            continue
        removed.append(child)
    return removed


def _open_to_this_person(root: Path) -> None:
    """Mend a folder that a Manager made while it ran as administrator.

    Only such a Manager may change the folder, or whoever it belongs to.
    """

    with contextlib.suppress(RuntimeError, OSError):
        protect_path(root, directory=True)


def _new_process_folder(layout: WorkspaceLayout) -> Path:
    root = temporary_root(layout)
    make_private_directory(root)
    _open_to_this_person(root)
    folder = root / f"process-{uuid.uuid4().hex}"
    try:
        make_private_directory(folder)
    except PermissionError as error:
        raise PermissionError(
            error.errno,
            "You may not write in this folder of Pandrator Manager, probably because the "
            "Manager once ran as administrator. Start the Manager once with 'Run as "
            "administrator', which mends it, or delete the folder",
            str(root),
        ) from error
    try:
        current = psutil.Process(os.getpid())
        _write_identity(folder, current.pid, current.create_time())
    except (psutil.Error, OSError):
        pass
    return folder


def packaged_process_environment(
    layout: WorkspaceLayout,
    base_environment: dict[str, str] | None = None,
) -> tuple[dict[str, str], Path | None]:
    """Give a packaged child its own temp folder in the installation state.

    The original host value is carried in a marker that
    ``host_process_environment`` restores for services and host tools.
    """

    cleanup_process_temporaries(layout)
    environment = dict(host_process_environment() if base_environment is None else base_environment)
    if not bool(getattr(sys, "frozen", False)):
        return environment, None
    folder = _new_process_folder(layout)
    variables = platform_temp_variables()
    original = {variable: environment.get(variable) for variable in variables}
    for variable in variables:
        environment[variable] = str(folder)
    environment[HOST_TEMP_MARKER] = json.dumps(original)
    return environment, folder


def claim_process_temporary(
    folder: Path | None,
    process: object,
) -> None:
    """Record the started child as the owner of its temp folder."""

    if folder is None:
        return
    pid = getattr(process, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return
    try:
        child = psutil.Process(pid)
        _write_identity(folder, child.pid, child.create_time())
    except (psutil.Error, OSError):
        pass


def discard_process_temporary(folder: Path | None) -> None:
    if folder is None:
        return
    try:
        shutil.rmtree(folder)
    except OSError:
        pass
