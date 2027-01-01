"""What a local speech engine says: how far it has come, and why it gave up."""

from __future__ import annotations

import logging
import math
import re
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from ..audio_cpp_processing import _redact_native_text

logger = logging.getLogger(__name__)

Report = Callable[[float, str | None], None]

RECOGNITION_TEXT = "Running speech recognition"

# CrispASR prints this after each piece. The bars of the small models that it runs on the
# way look a little different, and say nothing about the recording.
_PROGRESS = re.compile(r"^crispasr: progress =\s*(\d{1,3})%")
# These lines repeat what somebody said.
_SPOKEN = re.compile(r"transcript='|\btokens: \"")
_CAUSES = (
    "failed to open",
    "failed to load",
    "out of memory",
    "no space",
    "not found",
    "unsupported",
)
_ERRORS = (
    *_CAUSES,
    "error",
    "failed",
    "missing",
    "invalid",
    "unknown",
    "fatal",
    "unable",
    "cannot",
    "no speech detected",
)
_SHORTENED_PATH = re.compile(r"\.\.\./[^/\r\n'\"]*/(?=\S)")


class Bar:
    """The bar of one transcription. Each step begins where the one before it ended."""

    def __init__(self, report: Report) -> None:
        self._report = report
        self._reached = 0.0

    def show(self, value: float, text: str | None = None) -> None:
        self._reached = max(self._reached, min(1.0, value))
        self._report(self._reached, text)

    def say(self, text: str) -> None:
        self._report(self._reached, text)

    def step(self, end: float) -> Report:
        start = self._reached
        return lambda value, text=None: self.show(start + (end - start) * value, text)


def recognition_listener(
    report: Report, *, clock: Callable[[], float] = time.monotonic
) -> Callable[[str], None]:
    """Report the percentages among the lines of the engine, at most one each second."""
    shown, not_before = -1, -math.inf

    def listen(line: str) -> None:
        nonlocal shown, not_before
        match = _PROGRESS.match(line)
        if match is None:
            return
        percent, now = min(100, int(match.group(1))), clock()
        if percent <= shown or now < not_before:
            return
        shown, not_before = percent, now + 1.0
        report(percent / 100, f"{RECOGNITION_TEXT}, {percent} %")

    return listen


def engine_log(ended: object, stream: str = "stderr") -> str:
    """All that the engine wrote before it ended, from its result or its error."""
    raw = getattr(ended, stream, None) or b""
    return raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)


def redacted(log: str) -> str:
    """A whole log as it may be kept: without secrets and the names of folders."""
    return _redact_native_text(log.strip())


def error_reason(log: str, *, max_chars: int = 600) -> str:
    """The line that names the cause, or the last three, without folders and spoken text."""
    lines = [
        line.strip()
        for line in log.splitlines()
        if line.strip() and not _PROGRESS.match(line) and not _SPOKEN.search(line)
    ]

    def last(names: tuple[str, ...], among: list[str]) -> list[str]:
        named = [line for line in among if any(name in line.lower() for name in names)]
        return named[-1:]

    # The very last line often says only that there is no result.
    chosen = last(_CAUSES, lines[-10:]) or last(_ERRORS, lines) or lines[-3:]
    reason = _SHORTENED_PATH.sub(".../", _redact_native_text("; ".join(chosen)))
    return reason if len(reason) <= max_chars else f"{reason[: max_chars - 3]}..."


def failure_reason(what: str, error: BaseException, *, level: int = logging.ERROR) -> str:
    """Why the engine gave up, in short. All that it said goes to the log."""
    log = engine_log(error)
    logger.log(level, "%s failed (%s). %s", what, type(error).__name__, redacted(log))
    if reason := error_reason(log):
        return reason
    if isinstance(error, subprocess.CalledProcessError):
        program = error.cmd[0] if isinstance(error.cmd, (list, tuple)) else error.cmd
        return f"{Path(str(program)).name} ended with code {error.returncode}"
    return error_reason(str(error)) or type(error).__name__
