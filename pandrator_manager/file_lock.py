"""A lock on a file, which ends with the process that holds it.

The operating system keeps the lock, so there is no record of an owner to
write, to read half written or to judge as left behind.
"""

from __future__ import annotations

import contextlib
import errno
import os
import sys
import time
from pathlib import Path

if sys.platform == "win32":
    import msvcrt

    def _lock(descriptor: int) -> None:
        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)

else:
    import fcntl

    def _lock(descriptor: int) -> None:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)


# What the system answers about a lock that another process holds. Any other
# answer comes from a drive that has no locks, as some network drives.
_HELD = {errno.EACCES, errno.EAGAIN, errno.EDEADLK, errno.EWOULDBLOCK}


class FileLock:
    """Hold ``path`` for this process alone, until ``release`` or its end."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.unsupported = False
        self._descriptor: int | None = None

    def acquire(self, *, timeout: float = 0.0) -> bool:
        """Take the lock, waiting up to ``timeout`` seconds for its holder."""

        deadline = time.monotonic() + timeout
        while True:
            descriptor = self._try_to_open_and_lock()
            if descriptor is not None:
                self._descriptor = descriptor
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _try_to_open_and_lock(self) -> int | None:
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
        except PermissionError:
            if os.name == "nt":
                # The last holder's file is just being deleted.
                return None
            raise
        try:
            _lock(descriptor)
            # The last holder may have deleted the file between the two steps,
            # and a lock on a file without a name keeps nobody out. Windows
            # does not delete an open file.
            if os.name == "nt" or os.path.samestat(os.fstat(descriptor), os.stat(self.path)):
                return descriptor
        except FileNotFoundError:
            pass
        except OSError as error:
            self.unsupported = error.errno not in _HELD
        os.close(descriptor)
        return None

    def release(self) -> None:
        if self._descriptor is None:
            return
        if os.name != "nt":
            with contextlib.suppress(OSError):
                self.path.unlink()
        os.close(self._descriptor)
        self._descriptor = None
        if os.name == "nt":
            # Windows deletes no open file, so another holder's stays.
            with contextlib.suppress(OSError):
                self.path.unlink()


def is_locked(path: Path) -> bool:
    """Whether a process holds this lock. Leaves the file as it is.

    On a drive without locks nobody does, so the caller needs another sign.
    """

    try:
        descriptor = os.open(path, os.O_RDWR)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        _lock(descriptor)
    except OSError as error:
        return error.errno in _HELD
    finally:
        os.close(descriptor)
    return False
