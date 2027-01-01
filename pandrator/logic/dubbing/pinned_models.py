"""Model files with a fixed address and hash, fetched once and checked once.

Checking a file means reading all of it, which takes a while for gigabytes. A file that
was found right is remembered until its size or one of its times changes.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import stat
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.request import Request, urlopen

from pandrator.runtime.file_locks import file_lock

from ..cancellable_process import ProcessCancelled
from ..model_acquisition import require_model_acquisition

logger = logging.getLogger(__name__)

_CHUNK_BYTES = 1024 * 1024
_RESERVED_DISK_BYTES = 64 * 1024 * 1024

# What a download reports: "download", the bytes so far, all bytes.
Progress = Callable[[str, int, int], None]


@dataclass(frozen=True)
class PinnedModel:
    #: How an error calls it.
    name: str
    url: str
    size: int
    sha256: str
    #: Whether a Hugging Face token from the environment is sent along.
    with_token: bool = False


class PinnedModelError(ValueError):
    """What arrived is not the pinned file."""


class NoSpaceForModelError(PinnedModelError):
    """The disk has no room for the file."""


_verified: set[tuple[str, int, int, int, str]] = set()
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _check_cancelled(event: threading.Event | None) -> None:
    if event is not None and event.is_set():
        raise ProcessCancelled("The model download was canceled.")


def _pause(event: threading.Event | None) -> None:
    (event or threading.Event()).wait(0.1)
    _check_cancelled(event)


def _identity(path: Path, model: PinnedModel) -> tuple[str, int, int, int, str] | None:
    """What a check is remembered by, or None where no file of this size is."""
    try:
        found = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    if not stat.S_ISREG(found.st_mode) or found.st_size != model.size:
        return None
    return (
        str(path.resolve()),
        found.st_size,
        found.st_mtime_ns,
        found.st_ctime_ns,
        model.sha256,
    )


def cached(
    model: PinnedModel, path: Path, cancel_event: threading.Event | None = None
) -> Path | None:
    """The file if it is there and is the right one. Nothing is fetched or written."""
    identity = _identity(path, model)
    if identity is None:
        return None
    if identity in _verified:
        return path
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(_CHUNK_BYTES):
            _check_cancelled(cancel_event)
            digest.update(chunk)
    if digest.hexdigest() != model.sha256:
        return None
    _verified.add(identity)
    return path


@contextmanager
def _one_at_a_time(path: Path, event: threading.Event | None) -> Iterator[None]:
    """Keep other threads and other processes from fetching the same file."""
    with _locks_guard:
        lock = _locks.setdefault(str(path), threading.Lock())
    while not lock.acquire(timeout=0.1):
        _check_cancelled(event)
    try:
        _check_cancelled(event)
        with file_lock(path.with_suffix(".lock"), lambda: _pause(event)):
            yield
    finally:
        lock.release()


def ensure(
    model: PinnedModel,
    path: Path,
    cancel_event: threading.Event | None = None,
    progress: Progress | None = None,
    *,
    opener: Callable[..., Any] = urlopen,
) -> Path:
    """The checked file, fetched first if it is missing and may be fetched."""
    _check_cancelled(cancel_event)
    if cached(model, path, cancel_event) is not None:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    with _one_at_a_time(path, cancel_event):
        # Another run may have fetched it while this one waited.
        if cached(model, path, cancel_event) is not None:
            return path
        require_model_acquisition()
        free = shutil.disk_usage(path.parent).free
        if free < model.size + _RESERVED_DISK_BYTES:
            raise NoSpaceForModelError(
                f"Not enough free space: the file takes {model.size / 1e9:.2f} GB, "
                f"and {free / 1e9:.2f} GB are free."
            )
        _download(model, path, cancel_event, progress, opener)
        identity = _identity(path, model)
        if identity is not None:
            _verified.add(identity)
    return path


def _download(
    model: PinnedModel,
    path: Path,
    cancel_event: threading.Event | None,
    progress: Progress | None,
    opener: Callable[..., Any],
) -> None:
    """Write into a file beside the final one, which only ever holds what was checked."""
    headers = {"Accept": "application/octet-stream", "User-Agent": "Pandrator"}
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    if token and model.with_token:
        headers["Authorization"] = f"Bearer {token}"
    logger.info("Downloading %s (%d bytes).", path.name, model.size)
    temporary: Path | None = None
    try:
        with (
            opener(Request(model.url, headers=headers), timeout=60) as response,
            tempfile.NamedTemporaryFile(
                mode="wb", prefix=f"{path.name}.part-", dir=path.parent, delete=False
            ) as output,
        ):
            temporary = Path(output.name)
            digest = hashlib.sha256()
            size = 0
            while True:
                _check_cancelled(cancel_event)
                chunk = response.read(_CHUNK_BYTES)
                if not chunk:
                    break
                size += len(chunk)
                if size > model.size:
                    raise PinnedModelError(f"{model.name} exceeded its pinned size.")
                output.write(chunk)
                digest.update(chunk)
                if progress is not None:
                    progress("download", size, model.size)
            output.flush()
            os.fsync(output.fileno())
        _check_cancelled(cancel_event)
        if size != model.size or digest.hexdigest() != model.sha256:
            raise PinnedModelError(f"{model.name} failed its pinned size/SHA-256 verification.")
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
