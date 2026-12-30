"""Logs that programs write into for weeks, kept to two files of a sensible size."""

from __future__ import annotations

import logging
import os
import shutil
from pathlib import Path
from typing import BinaryIO

_AT_START = 10 * 1024 * 1024
_WHILE_RUNNING = 50 * 1024 * 1024


def _previous(path: Path) -> Path:
    return path.with_suffix(path.suffix + ".1")


def rotate_log(path: Path) -> None:
    """Begin a new file before a program is started, unless the old one is still short."""
    try:
        if path.stat().st_size >= _AT_START:
            os.replace(path, _previous(path))
    except FileNotFoundError:
        pass
    except OSError as error:
        # Windows does not rename a file that somebody reads. The program starts all the same.
        logging.warning("Kept writing to the long log %s: %s", path.name, error)


def limit_log(path: Path, handle: BinaryIO | None) -> None:
    """Empty the log of a running program when it is long, after copying it.

    The program keeps the file open. ``handle`` is the one it was started with; without it,
    a program on Windows would go on writing at the old place.
    """
    try:
        if path.stat().st_size < _WHILE_RUNNING or (handle is None and os.name == "nt"):
            return
        shutil.copyfile(path, _previous(path))
        if handle is not None:
            handle.seek(0)
            handle.truncate()
        else:
            os.truncate(path, 0)
    except OSError as error:
        logging.warning("Could not shorten the log %s: %s", path.name, error)
