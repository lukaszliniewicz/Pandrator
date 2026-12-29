"""What made an operation or a download fail: retry it, and say it in words.

Errors arrive wrapped, so every question here walks ``__cause__`` and
``__context__``.  A failed child process carries its reason on stderr rather
than in its message, so that is read too.
"""

from __future__ import annotations

import errno
import re
import shutil
import socket
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import requests

from .errors import CancellationRequested

# Waits before the second and third attempt at a download whose connection dropped.
RETRY_DELAYS: tuple[float, ...] = (5.0, 20.0)
# Below this, SQLite's vague answers mean the disk is full.
_NEARLY_FULL_BYTES = 200 * 1024 * 1024
_SUBJECT = "pandrator_download_subject"


class IncompleteDownload(ValueError):
    """The connection ended before the whole file had arrived."""


class CommandStalled(subprocess.TimeoutExpired):
    """A command that downloads wrote nothing new for too long."""


class ServiceFailure(RuntimeError):
    """A managed service could not be started or stopped; the text is the sentence."""


@dataclass(frozen=True, slots=True)
class Failure:
    explanation: str
    retry: bool = True


_NO_CONNECTION = re.compile(
    r"name or service not known|temporary failure in name resolution|getaddrinfo failed"
    r"|nameresolutionerror|failed to resolve '|failed to establish a new connection"
    r"|network is unreachable|no route to host|nodename nor servname|no address associated"
    r"|connection refused|actively refused",
    re.IGNORECASE,
)
_DROPPED = re.compile(
    r"connection reset|connectionreseterror|connection aborted|remotedisconnected"
    r"|remote end closed|incompleteread|incomplete read|connection broken|broken pipe"
    r"|timed out|timeouterror|downloaded size mismatch|unexpected_eof|eof occurred"
    r"|forcibly closed|HTTP(?: Error)?:? 5\d\d|accessible: \S+ \(5\d\d\)",
    re.IGNORECASE,
)
_DISK_FULL = re.compile(
    r"no space left on device|\[errno 28\]|\[winerror 112\]|not enough space on the disk",
    re.IGNORECASE,
)
_BLOCKED = re.compile(
    r"permissionerror|\[errno 13\]|\[winerror (?:5|32)\]|being used by another process",
    re.IGNORECASE,
)
_DAMAGED = re.compile(r"sha-?256 verification|checksum mismatch", re.IGNORECASE)


def name_download(error: BaseException, subject: str) -> None:
    """Remember what was being downloaded, for the sentence shown to a person."""

    setattr(error, _SUBJECT, subject)


def log_last_words(
    path: Path,
    *,
    redact: Callable[[str], str],
    maximum_characters: int = 300,
    maximum_bytes: int = 8192,
) -> str:
    """The log's own last words, redacted and bounded for a sentence."""

    try:
        if path.is_symlink():
            return ""
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - maximum_bytes))
            payload = handle.read(maximum_bytes)
    except (FileNotFoundError, OSError):
        return ""
    text = payload.decode("utf-8", errors="replace")
    words = " ".join(redact(text).split())
    if len(words) <= maximum_characters:
        return words
    bounded = words[-maximum_characters:]
    if " " in bounded:
        bounded = bounded.split(" ", 1)[1]
    return bounded.strip()


def _chain(error: BaseException) -> Iterator[BaseException]:
    pending = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending += [
            linked for linked in (current.__cause__, current.__context__) if linked is not None
        ]


def _text(error: BaseException) -> str:
    parts = [f"{type(error).__name__}: {error}"]
    if isinstance(error, subprocess.CalledProcessError):
        for stream in (error.stderr, error.output):
            if isinstance(stream, bytes):
                stream = stream.decode("utf-8", errors="replace")
            parts.append(str(stream or "")[-4000:])
    return "\n".join(parts)


def _connection_problem(error: BaseException) -> str | None:
    """``none`` when nothing answered, ``dropped`` when an answer broke off."""

    text = _text(error)
    if "certificate" in text.casefold():
        return None
    if isinstance(error, (IncompleteDownload, CommandStalled)):
        return "dropped"
    if isinstance(error, requests.HTTPError):
        response = error.response
        return "dropped" if response is not None and response.status_code >= 500 else None
    if isinstance(error, socket.gaierror) or _NO_CONNECTION.search(text):
        return "none"
    if isinstance(
        error,
        (
            requests.ConnectionError,
            requests.Timeout,
            requests.exceptions.ChunkedEncodingError,
            ConnectionError,
            TimeoutError,
        ),
    ):
        return "dropped"
    return "dropped" if _DROPPED.search(text) else None


def is_transient(error: BaseException) -> bool:
    """Whether the same download is worth trying again at once."""

    return any(_connection_problem(item) is not None for item in _chain(error))


def _host(errors: list[BaseException]) -> str:
    for error in errors:
        request = getattr(error, "request", None)
        url = str(getattr(request, "url", "") or "")
        found = re.search(r"https?://([^/:]+)", url) or re.search(
            r"host='([^']+)'|https?://([^/\s:'\"]+)", _text(error)
        )
        if found:
            return next(group for group in found.groups() if group)
    return "the download server"


def _free_bytes(folder: Path) -> int | None:
    for candidate in (folder, *folder.parents):
        try:
            return shutil.disk_usage(candidate).free
        except OSError:
            continue
    return None


def _disk_full(error: BaseException, folder: Path) -> bool:
    if isinstance(error, OSError) and (
        error.errno == errno.ENOSPC or getattr(error, "winerror", None) == 112
    ):
        return True
    text = _text(error)
    if _DISK_FULL.search(text):
        return True
    if isinstance(error, sqlite3.Error) or "sqlite" in text.casefold():
        if re.search(r"unable to open database file|database or disk is full", text):
            free = _free_bytes(folder)
            return free is not None and free < _NEARLY_FULL_BYTES
    return False


def _blocked(error: BaseException) -> bool:
    return (
        isinstance(error, OSError)
        and (
            error.errno in {errno.EACCES, errno.EPERM}
            or getattr(error, "winerror", None) in {5, 32}
        )
    ) or bool(_BLOCKED.search(_text(error)))


def explain_uninstall(error: BaseException) -> Failure | None:
    """The same for a removal, which was undone when it met an open file."""

    if not any(_blocked(item) for item in _chain(error)):
        return None
    return Failure(
        "Another program is using a file in Pandrator's folder, such as an Explorer "
        "window, a player or a virus scanner. Everything was put back. Close that "
        "program, then uninstall again."
    )


def explain(error: BaseException, *, folder: Path) -> Failure | None:
    """One or two sentences for a person, or None when the cause is unknown."""

    errors = list(_chain(error))
    service_failure = next(
        (item for item in errors if isinstance(item, ServiceFailure)),
        None,
    )
    if service_failure is not None:
        return Failure(str(service_failure))
    if any(isinstance(item, CancellationRequested) for item in errors):
        return Failure(
            "This was stopped before it finished. You can start it again; "
            "what has been downloaded is kept, except for models, which start again."
        )
    if any(_disk_full(item, folder) for item in errors):
        return Failure(f"The disk is full. Free up some space in {folder}, then try again.")
    if any(_DAMAGED.search(_text(item)) for item in errors):
        return Failure("The download arrived damaged. Try again; it will be downloaded again.")
    problems = [_connection_problem(item) for item in errors]
    if "none" in problems:
        return Failure(
            f"There is no connection to {_host(errors)}. Check your internet "
            "connection, then try again."
        )
    if "dropped" in problems:
        subject = next(
            (str(getattr(item, _SUBJECT)) for item in errors if hasattr(item, _SUBJECT)),
            "a file",
        )
        return Failure(
            f"The download of {subject} stopped. Try again; what has been downloaded "
            "is kept, except for models, which start again."
        )
    if any(_blocked(item) for item in errors):
        return Failure(
            "A file could not be written because another program is using it or a "
            "virus scanner blocks it. Close other programs, then try again."
        )
    return None
