"""Paths, atomic records, locks and process helpers for manager handoffs."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import hmac
import ipaddress
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, TypedDict

import psutil

from .errors import ManagerError

OPERATION_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$"

# A folder in OneDrive is a reparse point too, but no way to another place.
_JUNCTION_TAG = 0xA0000003


class DetachedProcessOptions(TypedDict, total=False):
    creationflags: int
    start_new_session: bool


def is_loopback(value: str | None) -> bool:
    candidate = str(value or "").split("%", 1)[0]
    try:
        address = ipaddress.ip_address(candidate)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(address.is_loopback or (mapped and mapped.is_loopback))


def is_link_or_junction(path: Path) -> bool:
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    # Path.is_junction asks the same, but only from Python 3.12 on.
    return getattr(info, "st_reparse_tag", 0) == _JUNCTION_TAG


def _durable_replace_windows(source: Path, destination: Path) -> None:
    """Replace a path with write-through semantics on Windows."""

    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    move_file_ex = kernel32.MoveFileExW
    move_file_ex.argtypes = (
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
    )
    move_file_ex.restype = wintypes.BOOL
    flags = 0x00000001 | 0x00000008  # REPLACE_EXISTING | WRITE_THROUGH
    if not move_file_ex(str(source), str(destination), flags):
        error = ctypes.get_last_error()
        # The number as winerror, so that this is a PermissionError when another
        # program has the file open, and is explained to the person as one.
        raise OSError(
            None,
            ctypes.FormatError(error).strip(),
            str(source),
            error,
            str(destination),
        )


def _durable_replace_posix(source: Path, destination: Path) -> None:
    """Replace a path and persist each affected parent directory on POSIX."""

    os.replace(source, destination)
    flags = os.O_RDONLY
    for flag_name in ("O_DIRECTORY", "O_NOFOLLOW", "O_CLOEXEC"):
        flags |= getattr(os, flag_name, 0)
    seen: set[str] = set()
    for parent in (source.parent, destination.parent):
        real_parent = os.path.realpath(parent)
        if real_parent in seen:
            continue
        seen.add(real_parent)
        descriptor = os.open(real_parent, flags)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def durable_replace(source: Path, destination: Path) -> None:
    """Replace a path and make the rename durable before returning."""

    if os.name == "nt":
        _durable_replace_windows(source, destination)
    else:
        _durable_replace_posix(source, destination)


def protect_path(path: Path, *, directory: bool = False) -> None:
    """Restrict a state path to the owning user without broad ACL grants."""
    if os.name != "nt":
        path.chmod(0o700 if directory else 0o600)
        return

    from .auth.windows_acl import protect_windows_path

    try:
        protect_windows_path(path, directory=directory)
    except OSError as error:
        raise RuntimeError(
            f"Could not protect manager state path {path}: {error}. "
            "Windows permissions must allow the account running Manager to "
            "update this path. Previously damaged permissions may need "
            "targeted recovery; no broad access was granted."
        ) from error


def make_private_directory(path: Path) -> None:
    """Make a folder that only the person running the Manager may open.

    On Windows a mode of 0o700 alone names the *owner*, and what a program makes
    while it runs as administrator belongs to the group of administrators. The
    same person's next ordinary start could then not open the folder. One that
    could not be given to the person is not left behind, as the next attempt
    would take it for a finished one.
    """

    try:
        path.mkdir(parents=True, mode=0o700)
    except FileExistsError:
        if not path.is_dir():
            raise
        return
    try:
        protect_path(path, directory=True)
    except BaseException:
        with contextlib.suppress(OSError):
            path.rmdir()
        raise


def atomic_write(path: Path, text: str, *, protect: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if protect:
        protect_path(path.parent, directory=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
        text=True,
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if protect:
            protect_path(temporary)
        durable_replace(temporary, path)
        if protect:
            protect_path(path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def atomic_json(
    path: Path,
    payload: Mapping[str, Any],
    *,
    protect: bool = False,
) -> None:
    atomic_write(
        path,
        json.dumps(dict(payload), ensure_ascii=False, sort_keys=True, indent=2),
        protect=protect,
    )


def write_secret(path: Path, secret: str) -> None:
    atomic_write(path, secret, protect=True)


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def authentication(payload: Mapping[str, Any], secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"),
        canonical_json(dict(payload)),
        hashlib.sha256,
    ).hexdigest()


def verify_authentication(
    payload: Mapping[str, Any],
    expected: str,
    secret: str,
) -> bool:
    return hmac.compare_digest(authentication(payload, secret), expected)


def write_authenticated_json(
    path: Path,
    payload: Mapping[str, Any],
    secret: str,
) -> None:
    raw_payload = dict(payload)
    atomic_json(
        path,
        {
            "payload": raw_payload,
            "authentication": authentication(raw_payload, secret),
        },
        protect=True,
    )


def detached_process_options() -> DetachedProcessOptions:
    if os.name == "nt":
        return {
            "creationflags": (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW)
        }
    return {"start_new_session": True}


def manager_child_command(
    *,
    python: str,
    runtime_mode: str,
    workspace: str,
    operation_id: str,
) -> list[str]:
    if runtime_mode == "native_launcher":
        return [
            python,
            "daemon",
            "--workspace",
            workspace,
            "--handoff-child",
            operation_id,
        ]
    return [
        python,
        "-m",
        "pandrator_manager.daemon",
        "--workspace",
        workspace,
        "--handoff-child",
        operation_id,
    ]


def restart_previous_manager(
    *,
    python: str,
    runtime_mode: str,
    workspace: str,
    operation_id: str,
    cwd: str,
) -> subprocess.Popen:
    return subprocess.Popen(
        manager_child_command(
            python=python,
            runtime_mode=runtime_mode,
            workspace=workspace,
            operation_id=operation_id,
        ),
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        shell=False,
        **detached_process_options(),
    )


def start_mark(pid: int) -> str | None:
    """When a process began, in numbers that the clock does not move.

    On Linux psutil adds the kernel's count since the start of the computer to
    the time of that start, and that time moves with every correction of the
    clock. The count does not, and the boot ID says which start it belongs to.
    Elsewhere the system keeps the creation time itself.
    """

    if not sys.platform.startswith("linux"):
        return None
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        # The name of the program comes second and may contain anything.
        fields = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()
        return f"{boot}:{int(fields[19])}"
    except (OSError, ValueError, IndexError):
        return None


def _create_owner_record_directly(path: Path, payload: bytes) -> int:
    descriptor = os.open(
        path,
        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        0o600,
    )
    try:
        os.write(descriptor, payload)
        os.fsync(descriptor)
        protect_path(path)
    except Exception:
        os.close(descriptor)
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        raise
    return descriptor


def create_owner_record(path: Path, payload: bytes) -> int | None:
    """Make a record appear with its owner already written; None if there is one."""

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary = Path(temporary_name)
    try:
        try:
            os.write(descriptor, payload)
            os.fsync(descriptor)
        finally:
            # Windows deletes neither name of a file that is open.
            os.close(descriptor)
        protect_path(temporary)
        try:
            os.link(temporary, path)
        except FileExistsError:
            return None
        except OSError:
            # Some filesystems have no hard links; use the old exclusive create.
            try:
                return _create_owner_record_directly(path, payload)
            except FileExistsError:
                return None
    finally:
        temporary.unlink(missing_ok=True)
    return os.open(path, os.O_RDWR)


def record_owner_alive(path: Path) -> bool:
    """Whether the process that a record names is still there."""

    try:
        owner = json.loads(path.read_text(encoding="ascii").strip())
        pid = int(owner["pid"])
        created = float(owner["create_time"])
        process = psutil.Process(pid)
        # The record of an older version has no mark.
        mark = start_mark(pid) if owner.get("start_mark") else None
        if mark is not None:
            return mark == owner["start_mark"]
        return abs(process.create_time() - created) <= 0.01
    except psutil.NoSuchProcess:
        return False
    except psutil.AccessDenied:
        return True
    except (AttributeError, OSError, KeyError, TypeError, ValueError):
        return False


def acquire_handoff_lock(path: Path) -> int | None:
    owner_payload = json.dumps(
        {
            "pid": os.getpid(),
            "create_time": psutil.Process().create_time(),
            "start_mark": start_mark(os.getpid()),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("ascii")
    for _attempt in range(2):
        descriptor = create_owner_record(path, owner_payload)
        if descriptor is not None:
            return descriptor
        if record_owner_alive(path):
            return None
        path.unlink(missing_ok=True)
    return None


def held_by_another_program(error: OSError) -> bool:
    return os.name == "nt" and (
        error.errno in {errno.EACCES, errno.EPERM}
        or getattr(error, "winerror", None) in {5, 32, 145}
    )


def move_path(
    source: Path,
    destination: Path,
    *,
    attempts: int = 40,
    durable: bool = False,
) -> None:
    """Move a path, waiting for a program that still has it open on Windows."""

    for attempt in range(1, max(1, attempts) + 1):
        try:
            if durable:
                durable_replace(source, destination)
            else:
                os.replace(source, destination)
            return
        except OSError as error:
            if attempt == attempts or not held_by_another_program(error):
                raise
            time.sleep(0.5)


def remove_tree(path: Path, *, attempts: int = 30) -> None:
    """Remove a tree, waiting for a program that still has a file of it open."""

    deletion_path = path
    if os.name == "nt":
        # A folder moved aside for removal has a longer path, and the files in it
        # can cross the old limit of 260 characters. The extended form of a path
        # has no limit, whatever this computer is set to. The path is not
        # resolved: a link is refused by rmtree instead of followed.
        absolute = os.path.abspath(path)
        if not absolute.startswith("\\\\?\\"):
            absolute = (
                "\\\\?\\UNC\\" + absolute[2:]
                if absolute.startswith("\\\\")
                else "\\\\?\\" + absolute
            )
        deletion_path = Path(absolute)
    for attempt in range(max(1, attempts)):
        if not os.path.lexists(deletion_path):
            return
        try:
            shutil.rmtree(deletion_path)
            return
        except FileNotFoundError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(min(0.5, 0.05 * (attempt + 1)))
            continue
        except OSError as error:
            retryable = bool(error.errno == errno.ENOTEMPTY or held_by_another_program(error))
            if not retryable or attempt + 1 >= attempts:
                raise
            time.sleep(min(0.5, 0.05 * (attempt + 1)))


def safe_control_directory(
    path: Path,
    *,
    create: bool = False,
    error_code: str,
    label: str,
) -> Path:
    if os.path.lexists(path):
        if is_link_or_junction(path) or not path.is_dir():
            raise ManagerError(
                error_code,
                f"The {label} path is not a real directory.",
                {"path": str(path)},
                409,
            )
        if path.resolve(strict=True) != path:
            raise ManagerError(
                error_code,
                f"The {label} directory resolves unexpectedly.",
                {"path": str(path)},
                409,
            )
    elif create:
        try:
            path.mkdir(mode=0o700)
        except FileExistsError:
            return safe_control_directory(
                path,
                create=False,
                error_code=error_code,
                label=label,
            )
    if create:
        protect_path(path, directory=True)
    return path


def require_regular_file(
    path: Path,
    *,
    description: str,
    error_code: str,
) -> None:
    if os.path.lexists(path) and (is_link_or_junction(path) or not path.is_file()):
        raise ManagerError(
            error_code,
            f"The {description} is not a regular file.",
            {"path": str(path)},
            409,
        )
