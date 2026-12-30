"""Folders for work in progress.

They lie in the library, where the finished file goes, so that it only has to be moved. A program
that is ended from outside cannot tidy up after itself. Each folder is therefore locked for as long
as somebody works in it, and ``abandoned`` finds the others.
"""

from __future__ import annotations

import os
import re
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from .file_locks import try_lock, unlock

_LOCK = ".in-use"
_RANDOM = r"[a-z0-9_]{8}"
# Folders without a lock: those of versions before 0.23.1, and those that become the finished
# folder by a new name, where a lock file would stay behind.
_UNLOCKED = re.compile(
    r"\.(?:delivery|assembly|sync|book-video|pdf-edit|bundle-stage)-.+"
    r"|\.fork-preparation-[0-9a-f-]{32,36}"
    rf"|\..+-video-{_RANDOM}"
    rf"|(?:comparison-export|sound-book-audio|sound-mix|sound-resolution|cloud-stt)-{_RANDOM}"
    rf"|pandrator-(?:moss-ctc|bundle)-{_RANDOM}"
    rf"|attempt-{_RANDOM}"
)
_QUIET_SECONDS = 24 * 3600


class WorkFolder(tempfile.TemporaryDirectory[str]):
    """A ``TemporaryDirectory`` that can be told from one whose program was ended."""

    def __init__(self, purpose: str, parent: Path):
        super().__init__(prefix=f".work-{purpose}-", dir=parent)
        self._lock: int | None = None
        try:
            self._lock = os.open(Path(self.name) / _LOCK, os.O_RDWR | os.O_CREAT, 0o600)
            try_lock(self._lock)
        except OSError:
            self.cleanup()
            raise

    def cleanup(self) -> None:
        if self._lock is not None:
            # Windows cannot delete a file that is open.
            unlock(self._lock)
            os.close(self._lock)
            self._lock = None
        super().cleanup()


def is_work_folder(name: str) -> bool:
    return name.startswith(".work-") or _UNLOCKED.fullmatch(name) is not None


def abandoned(root: Path) -> Iterator[Path]:
    """The folders for work in progress below ``root`` in which nobody works any more."""
    for directory, names, _files in os.walk(root):
        inside = []
        for name in names:
            folder = Path(directory, name)
            if not is_work_folder(name):
                inside.append(name)
            elif not folder.is_symlink() and _is_free(folder):
                yield folder
        names[:] = inside


def _is_free(folder: Path) -> bool:
    try:
        lock = os.open(folder / _LOCK, os.O_RDWR)
    except FileNotFoundError:
        return _is_quiet(folder)
    except OSError:
        return False
    try:
        free = try_lock(lock)
        if free:
            unlock(lock)
        return free
    finally:
        os.close(lock)


def _is_quiet(folder: Path) -> bool:
    """Whether nothing in a folder has changed for a day: it says of itself whether it is in use."""
    since = time.time() - _QUIET_SECONDS
    try:
        return folder.stat().st_mtime < since and all(
            path.lstat().st_mtime < since for path in folder.rglob("*")
        )
    except OSError:
        return False
