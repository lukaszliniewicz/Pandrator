"""Durable PID identity validation for manager-owned processes."""

from __future__ import annotations

import os

import psutil

from ..control_files import start_mark
from ..models import ProcessIdentity


class IdentityMismatch(RuntimeError):
    pass


class IdentityInspectionFailed(RuntimeError):
    pass


def normalized_executable(value: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(os.fspath(value))))


def capture_identity(
    process: psutil.Process,
    *,
    manager_instance_id: str,
    ownership_token: str | None = None,
) -> ProcessIdentity:
    process_group_id: int | None = None
    session_id: int | None = None
    if os.name != "nt":
        try:
            process_group_id = os.getpgid(process.pid)
            session_id = os.getsid(process.pid)
        except OSError:
            # Identity validation remains PID/create-time/executable based;
            # group metadata is only a helpful diagnostic and must not make a
            # successful launch fail on a short-lived wrapper.
            pass
    return ProcessIdentity(
        pid=process.pid,
        create_time=float(process.create_time()),
        executable=str(process.exe()),
        manager_instance_id=manager_instance_id,
        ownership_token=ownership_token,
        process_group_id=process_group_id,
        session_id=session_id,
    )


def validate_identity(
    identity: ProcessIdentity, *, mark: str | None = None
) -> psutil.Process | None:
    """The recorded process, or None when it has ended.

    ``mark`` is its ``start_mark``, where one was recorded. Without it the
    creation time is compared first: the program of another person's process
    cannot always be read, and need not be when the times already differ.
    """

    mismatch = f"PID {identity.pid} no longer identifies the recorded process."
    try:
        process = psutil.Process(identity.pid)
        current = start_mark(identity.pid) if mark else None
        if current is not None:
            if current != mark:
                raise IdentityMismatch(mismatch)
            return None if process.status() == psutil.STATUS_ZOMBIE else process
        if abs(float(process.create_time()) - identity.create_time) > 0.01:
            raise IdentityMismatch(mismatch)
        executable = str(process.exe())
    except psutil.NoSuchProcess:
        return None
    except (psutil.AccessDenied, OSError) as error:
        raise IdentityInspectionFailed(f"Could not inspect process PID {identity.pid}.") from error
    if normalized_executable(executable) != normalized_executable(identity.executable):
        raise IdentityMismatch(mismatch)
    return process
