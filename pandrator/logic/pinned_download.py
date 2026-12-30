"""Large pinned files, downloaded in as many pieces as the connection allows.

What has arrived stays beside the finished file under a name of its own. The next
attempt asks only for the rest, also after a cancellation or a new start of the
program. The caller holds the lock of the model.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request

_USER_AGENT = "Pandrator-AudioCpp-Assets"
# Attempts one after another that brought nothing new, and the pauses before them.
_PAUSES_SECONDS = (2.0, 10.0, 30.0)
_KEPT_SECONDS = 7 * 24 * 3600


class PinnedDownloadError(RuntimeError):
    """The file could not be downloaded; the text is for the person."""


class _Interrupted(Exception):
    """The connection ended early. Another attempt can go on from here."""


def unfinished_path(destination: Path, sha256: str) -> Path:
    return destination.with_name(f".{destination.name}.{sha256[:12]}.part")


def remove_other_remains(destination: Path, model_id: str, sha256: str) -> None:
    """What earlier versions of the program, or of this file, began and never finished."""
    own = unfinished_path(destination, sha256)
    for pattern in (f".{model_id}-download-*", f".{destination.name}.*.part"):
        for path in destination.parent.glob(pattern):
            if path != own:
                path.unlink(missing_ok=True)


def remove_old_remains(root: Path) -> int:
    """Downloads that nobody has gone on with for a week."""
    before = time.time() - _KEPT_SECONDS
    old = [
        path
        for pattern in (".*.part", ".*-download-*")
        for path in root.rglob(pattern)
        if path.is_file() and path.stat().st_mtime < before
    ]
    for path in old:
        path.unlink(missing_ok=True)
    return len(old)


def download(
    url: str,
    destination: Path,
    *,
    label: str,
    size_bytes: int,
    sha256: str,
    opener: Callable,
    check_cancelled: Callable[[], None],
    cancel_event: threading.Event | None = None,
    report: Callable[[int], None] = lambda _size: None,
) -> Path:
    """Fetch what is missing of the file. The caller checks its digest and moves it."""
    part = unfinished_path(destination, sha256)
    in_vain = 0
    while (have := _size(part)) != size_bytes:
        if have > size_bytes:
            part.unlink()
            raise PinnedDownloadError(f"The download of {label} exceeded its expected size.")
        try:
            _fetch(url, part, have, size_bytes, opener, check_cancelled, report)
            reason = "the connection ended early"
        except _Interrupted as interruption:
            reason = str(interruption.__cause__ or interruption)
        arrived = _size(part)
        if arrived == size_bytes:
            break
        in_vain = 0 if arrived > have else in_vain + 1
        if in_vain > len(_PAUSES_SECONDS):
            raise PinnedDownloadError(
                f"The download of {label} was interrupted at "
                f"{100 * arrived // size_bytes} % ({reason}). What has arrived is kept, "
                "so try again to go on from there."
            )
        if in_vain:
            (cancel_event or threading.Event()).wait(_PAUSES_SECONDS[in_vain - 1])
        check_cancelled()
    return part


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0


def _fetch(
    url: str,
    part: Path,
    have: int,
    size_bytes: int,
    opener: Callable,
    check_cancelled: Callable[[], None],
    report: Callable[[int], None],
) -> None:
    headers = {"User-Agent": _USER_AGENT}
    if have:
        headers["Range"] = f"bytes={have}-"
    check_cancelled()
    try:
        response = opener(Request(url, headers=headers), timeout=30)
    except HTTPError as error:
        if error.code < 500 and error.code not in (408, 429):
            raise PinnedDownloadError(
                f"The server refused the download (HTTP {error.code})."
            ) from error
        raise _Interrupted from error
    except (OSError, HTTPException) as error:
        raise _Interrupted from error
    with response:
        # A server that does not know ranges sends the file from its beginning.
        goes_on = have > 0 and getattr(response, "status", 200) == 206
        size = have if goes_on else 0
        report(size)
        with part.open("ab" if goes_on else "wb") as output:
            while True:
                check_cancelled()
                try:
                    chunk = response.read(1024 * 1024)
                except (OSError, HTTPException) as error:
                    raise _Interrupted from error
                if not chunk:
                    break
                size += len(chunk)
                output.write(chunk)
                if size > size_bytes:
                    break
                report(size)
            output.flush()
            os.fsync(output.fileno())
