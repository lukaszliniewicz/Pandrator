"""What happened to a failed job, in words for the person who started it.

Only causes that are certain are put into other words, and the new sentence
always says at least as much as the old one did. Whatever a provider gave as
its reason stays as it is. The job's log keeps the original text and trace.
"""

from __future__ import annotations

import errno
import re
import subprocess
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import PureWindowsPath

_MAX_CHAIN = 20
_REASON_LINES = 6
_FFMPEG_PROGRAMS = frozenset({"ffmpeg", "ffprobe"})
_SPEECH_SERVICE = re.compile(r"Speech generation failed \((?P<service>[^,/)]+)")
# A service that answered with an error may quote somebody else's failed connection.
_SPEECH_ANSWERED = re.compile(r"Speech generation failed \([^)]*\bHTTP \d{3}\b")
_CONNECTION_POOL = re.compile(
    r"HTTPS?ConnectionPool\(host='(?P<host>[^']+)', port=(?P<port>\d+)\)"
)
_NO_ANSWER = re.compile(
    r"Failed to establish a new connection|Connection refused|actively refused"
    r"|NameResolutionError|Failed to resolve|getaddrinfo failed"
    r"|Name or service not known|Temporary failure in name resolution"
    r"|Network is unreachable|No route to host|ConnectTimeoutError",
    re.IGNORECASE,
)
_NO_AUDIO_STREAM = re.compile(
    r"Output file (?:#\d+ )?does not contain any stream"
    r"|Stream map '[^']*:a[^']*' matches no streams"
    # FFmpeg 8.1 names the map only here.
    r"|Failed to set value '[^']*:a[^']*' for option 'map'",
    re.IGNORECASE,
)
_FFMPEG_BANNER = re.compile(
    r"^(?:ff(?:mpeg|probe) version .*|\s+built with .*|\s+configuration: .*"
    r"|\s+lib\w+\s+\d+\.\s*\d+\.\s*\d+ / .*)(?:\r?\n|$)",
    re.MULTILINE,
)


@dataclass(frozen=True)
class JobFailure:
    code: str
    message: str


NO_AUDIO_TRACK = JobFailure(
    "no_audio_track",
    "This file has no sound track. Choose a recording with sound, or add a subtitle "
    "file if only the text is needed.",
)
_FFMPEG_MISSING = JobFailure(
    "ffmpeg_missing",
    "FFmpeg was not found. Pandrator needs it to read and write audio and video. "
    "Repair Pandrator in the Pandrator Manager, or install FFmpeg, then try again.",
)
_BROKEN_ARCHIVE = JobFailure(
    "document_unreadable",
    "The file could not be opened: it is damaged, or it is not what its name says "
    "(an EPUB or a Word document, for example). Open it in another program and save "
    "it again, or choose another copy.",
)
_BROKEN_PDF = JobFailure(
    "document_unreadable",
    "The PDF could not be opened: it is damaged, or it is not a PDF. Open it in "
    "another program and save it again, or choose another copy.",
)
_DISK_FULL = JobFailure(
    "disk_full",
    "There is no space left on the disk. Free some space, then try again. What was "
    "finished before is kept.",
)


def without_ffmpeg_banner(text: str) -> str:
    """FFmpeg's own words without the lines on how it was built."""

    return _FFMPEG_BANNER.sub("", text).strip()


def _chain(error: BaseException) -> Iterator[BaseException]:
    """The error and what it was raised from, not what was handled before it."""

    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(seen) < _MAX_CHAIN:
        seen.add(id(current))
        yield current
        current = current.__cause__


def _unreachable(text: str) -> JobFailure | None:
    pool = _CONNECTION_POOL.search(text)
    if pool is None or not _NO_ANSWER.search(text) or _SPEECH_ANSWERED.match(text):
        return None
    host, port = pool["host"], int(pool["port"])
    speech = _SPEECH_SERVICE.match(text)
    service = speech["service"].strip() if speech else "The service this job needs"
    if host in {"localhost", "::1"} or host.startswith("127."):
        message = (
            f"{service} does not answer at {host}:{port}. Start it, or check its address "
            "in Providers & services, then try again."
        )
    else:
        message = (
            f"{service} could not be reached at {host}. Check the internet connection and "
            "the address in Providers & services, then try again."
        )
    return JobFailure("service_unreachable", message)


def _ffmpeg_failed(error: subprocess.CalledProcessError) -> JobFailure | None:
    """FFmpeg's reason, where only the command it was given would be shown."""

    command = error.cmd if isinstance(error.cmd, (list, tuple)) else [error.cmd]
    if not command or _program(command[0]) not in _FFMPEG_PROGRAMS:
        return None
    lines = without_ffmpeg_banner(_output(error)).splitlines()
    reason = "\n".join(line.strip() for line in lines[-_REASON_LINES:] if line.strip())
    if not reason:
        return None
    return JobFailure("ffmpeg_failed", f"FFmpeg stopped with an error:\n{reason}")


def _output(error: subprocess.CalledProcessError) -> str:
    output = error.stderr or ""
    return output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)


def _program(path: object) -> str:
    return PureWindowsPath(str(path or "")).stem.casefold()


def explain_job_failure(error: BaseException) -> JobFailure | None:
    """The sentence for a known cause, or None to keep what was raised."""

    for item in _chain(error):
        if isinstance(item, OSError) and (
            item.errno == errno.ENOSPC or getattr(item, "winerror", None) == 112
        ):
            return _DISK_FULL
        if (
            isinstance(item, FileNotFoundError)
            and _program(item.filename) in _FFMPEG_PROGRAMS
        ):
            return _FFMPEG_MISSING
        if isinstance(item, zipfile.BadZipFile):
            return _BROKEN_ARCHIVE
        kind = type(item)
        if kind.__module__.partition(".")[0] in {"pymupdf", "fitz"} and kind.__name__ in {
            "FileDataError",
            "EmptyFileError",
        }:
            return _BROKEN_PDF
        text = str(item)
        if _NO_AUDIO_STREAM.search(text):
            return NO_AUDIO_TRACK
        if (known := _unreachable(text)) is not None:
            return known
        if isinstance(item, subprocess.CalledProcessError):
            if _NO_AUDIO_STREAM.search(_output(item)):
                return NO_AUDIO_TRACK
            # Only where nobody wrote a sentence of their own around it.
            return _ffmpeg_failed(item) if item is error else None
    return None
