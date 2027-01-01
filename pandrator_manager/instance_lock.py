"""One Manager for each workspace, whatever the clock does.

The daemon holds a lock of the operating system for as long as it lives, and
that lock decides. The record beside it, ``manager.lock``, says which process
it is. It keeps the form it had when it decided alone, because a Manager of an
older version reads nothing else: one that is still there is found by it, and
one that is started again after going back finds this one by it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Any

import psutil

from .auth import protect_path
from .context import WorkspaceLayout
from .control_files import create_owner_record, start_mark
from .file_lock import FileLock, is_locked
from .models import ConnectionDescriptor, ProcessIdentity
from .processes.identity import (
    IdentityInspectionFailed,
    IdentityMismatch,
    capture_identity,
    validate_identity,
)

# A Manager that has just ended may keep its lock for a moment, and one that
# has just begun has not written its record yet.
_LOCK_SECONDS = 5.0
# An older Manager creates its record first and writes into it then.
_WRITING_SECONDS = 2.0
# Two that find the same left record may both remove it; the later one wins.
_REPLACED_SECONDS = 0.5

_IDENTITY_KEYS = ("pid", "create_time", "executable", "manager_instance_id")


class ManagerAlreadyRunning(RuntimeError):
    pass


def _system_lock_path(record: Path) -> Path:
    return record.with_name("manager-running.lock")


def manager_holds_lock(layout: WorkspaceLayout) -> bool:
    """Whether a Manager of this version or a later one holds the workspace."""

    return is_locked(_system_lock_path(layout.instance_lock))


def _read_record(path: Path) -> dict[str, Any]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def manager_process(
    layout: WorkspaceLayout, descriptor: ConnectionDescriptor
) -> tuple[psutil.Process | None, str | None]:
    """The process that a connection descriptor names, and its start mark.

    The descriptor has no field for the mark, since an older client refuses
    one that it does not know. The record of the same Manager has it.
    """

    record = _read_record(layout.instance_lock)
    mark = None
    if record.get("manager_instance_id") == descriptor.instance_id:
        mark = str(record.get("start_mark") or "") or None
    identity = ProcessIdentity(
        pid=descriptor.pid,
        create_time=descriptor.process_create_time,
        executable=descriptor.executable,
        manager_instance_id=descriptor.instance_id,
    )
    return validate_identity(identity, mark=mark), mark


class ManagerInstanceLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.instance_id = str(uuid.uuid4())
        self.acquired = False
        self.identity: ProcessIdentity | None = None
        self._system = FileLock(_system_lock_path(path))

    def acquire(self) -> ProcessIdentity:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        protect_path(self.path.parent, directory=True)
        self._take_system_lock()
        try:
            self.identity = self._publish()
        except BaseException:
            self._system.release()
            raise
        self.acquired = True
        return self.identity

    def _take_system_lock(self) -> None:
        deadline = time.monotonic() + _LOCK_SECONDS
        while not self._system.acquire():
            if self._system.unsupported:
                logging.warning(
                    "The drive of this folder has no file locks. Pandrator can only tell by "
                    "its own record whether a Manager already runs here, so do not open this "
                    "folder on two computers at once."
                )
                return
            self._refuse_living_owner(_read_record(self.path))
            if time.monotonic() >= deadline:
                raise ManagerAlreadyRunning("Workspace is already managed by another Manager.")
            time.sleep(0.05)

    def _refuse_living_owner(self, record: dict[str, Any]) -> None:
        """Raise when the process that a record names is, or may be, still there."""

        try:
            identity = ProcessIdentity.model_validate(
                {key: record.get(key) for key in _IDENTITY_KEYS}
            )
        except ValueError:
            try:
                raw_pid = int(record.get("pid") or 0)
            except (TypeError, ValueError):
                raw_pid = 0
            if raw_pid > 0 and psutil.pid_exists(raw_pid):
                raise ManagerAlreadyRunning(
                    "A live legacy manager lock cannot be verified safely."
                ) from None
            return
        mark = str(record.get("start_mark") or "") or None
        try:
            owner = validate_identity(identity, mark=mark)
        except IdentityMismatch:
            # Without a mark the clock may have moved under an older Manager.
            if mark is not None or not self._runs_this_workspace(identity.pid):
                return
        except IdentityInspectionFailed as error:
            raise ManagerAlreadyRunning(
                "Could not safely inspect the existing manager owner."
            ) from error
        else:
            if owner is None:
                return
        raise ManagerAlreadyRunning(f"Workspace is already managed by PID {identity.pid}.")

    def _runs_this_workspace(self, pid: int) -> bool:
        """Whether a process was started as the Manager of this workspace."""

        try:
            command = psutil.Process(pid).cmdline()
        except (OSError, psutil.Error):
            return False
        # <workspace>/Pandrator/state/manager.lock
        workspace = str(self.path.parents[2]) if len(self.path.parents) > 2 else ""
        return workspace in command and not {"daemon", "pandrator_manager.daemon"}.isdisjoint(
            command
        )

    def _remove_left_record(self) -> bool:
        """Remove the record of a Manager that has ended; whether there was one."""

        deadline = time.monotonic() + _WRITING_SECONDS
        while os.path.lexists(self.path):
            record = _read_record(self.path)
            late = time.monotonic() >= deadline
            if record or late:
                self._refuse_living_owner(record)
                try:
                    self.path.unlink(missing_ok=True)
                    return True
                except PermissionError:
                    # Windows deletes no file that a client is just reading.
                    if late:
                        raise
            time.sleep(0.05)
        return False

    def _publish(self) -> ProcessIdentity:
        identity = capture_identity(
            psutil.Process(os.getpid()),
            manager_instance_id=self.instance_id,
        )
        payload = json.dumps(
            {
                **identity.model_dump(mode="json"),
                "created_at": time.time(),
                "start_mark": start_mark(identity.pid),
            },
            sort_keys=True,
        ).encode("utf-8")
        for _attempt in range(2):
            replaced = self._remove_left_record()
            descriptor = create_owner_record(self.path, payload)
            if descriptor is None:
                continue
            os.close(descriptor)
            if replaced:
                time.sleep(_REPLACED_SECONDS)
                if _read_record(self.path).get("manager_instance_id") != self.instance_id:
                    raise ManagerAlreadyRunning("Another Manager started at the same moment.")
            return identity
        raise ManagerAlreadyRunning("Could not acquire the manager instance lock.")

    def release(self) -> None:
        if not self.acquired:
            return
        if _read_record(self.path).get("manager_instance_id") == self.instance_id:
            # A client on Windows may be reading it. What stays names a process
            # that has ended, and the next Manager removes it.
            with contextlib.suppress(OSError):
                self.path.unlink()
        self._system.release()
        self.acquired = False
