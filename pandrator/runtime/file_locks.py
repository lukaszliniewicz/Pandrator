"""Locks between programs, each on the first byte of a file. The system frees them when their program ends."""

from __future__ import annotations

import errno
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

_HELD_ELSEWHERE = {errno.EACCES, errno.EAGAIN, errno.EDEADLK}


def try_lock(descriptor: int) -> bool:
    """Lock an open file, or answer that somebody else has it."""
    try:
        if sys.platform == "win32":
            import msvcrt

            # There has to be a byte. Whoever holds the lock keeps others from reading it.
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"0")
            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        if error.errno in _HELD_ELSEWHERE:
            return False
        raise
    return True


def unlock(descriptor: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(descriptor, 0, os.SEEK_SET)
        msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_UN)


@contextmanager
def file_lock(path: Path, wait: Callable[[], object]) -> Iterator[None]:
    """Hold the lock of a file.

    While somebody else has it, ``wait`` is called before each new attempt. It
    pauses, and raises to give up.
    """
    with path.open("a+b") as handle:
        while not try_lock(handle.fileno()):
            wait()
        try:
            yield
        finally:
            unlock(handle.fileno())
