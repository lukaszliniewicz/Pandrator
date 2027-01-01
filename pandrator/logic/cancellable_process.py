"""Small subprocess runner with cooperative cancellation for worker-owned tools."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any, BinaryIO

from .child_output import ChildOutput

logger = logging.getLogger(__name__)


class ProcessCancelled(RuntimeError):
    """Raised when a worker cancellation stops a child process."""


def _stop_process(process: subprocess.Popen[bytes] | subprocess.Popen[str]) -> None:
    """Terminate only the child process tree created for this invocation."""

    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            # On Windows a converter can spawn children of its own; terminate
            # the whole tree, not just the direct child.
            taskkill = os.path.join(
                os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe"
            )
            subprocess.run(
                [taskkill, "/T", "/F", "/PID", str(process.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10.0,
                # Without it a console window opens where Pandrator has none.
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            process.wait(timeout=10.0)
            return
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=2.0)
        return
    except (OSError, ProcessLookupError, subprocess.TimeoutExpired):
        pass
    try:
        if os.name == "nt":
            process.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(timeout=2.0)
    except (OSError, ProcessLookupError, subprocess.TimeoutExpired):
        pass


class _Listener:
    """Hands on what a child writes. Its own errors never reach the child's run."""

    def __init__(self, output: BinaryIO, on_line: Callable[[str], None]) -> None:
        self._output = ChildOutput(output)
        self._on_line = on_line
        self._told = False

    def hear(self, *, final: bool = False) -> None:
        try:
            lines = self._output.lines(final=final)
        except Exception as error:
            self._tell(error)
            return
        for line in lines:
            try:
                self._on_line(line)
            except Exception as error:
                self._tell(error)

    def close(self) -> None:
        self._output.close()

    def _tell(self, error: Exception) -> None:
        if not self._told:
            logger.warning("Could not follow the output of a program", exc_info=error)
            self._told = True


def run_cancellable(
    command: Sequence[str | os.PathLike[str]],
    *,
    cancel_event: threading.Event | None = None,
    check: bool = False,
    capture_output: bool = False,
    text: bool = False,
    timeout: float | None = None,
    on_stderr: Callable[[str], None] | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """Run a child in its own process group and stop it when cancellation is requested.

    With ``timeout`` the child is stopped once it has run that many seconds
    and ``subprocess.TimeoutExpired`` is raised, as ``subprocess.run`` does;
    cancellation still raises ``ProcessCancelled``.

    ``on_stderr`` is given each whole line of the child's messages soon after it
    was written, and the rest at the end. An error in it is logged once.
    """

    if cancel_event is None and on_stderr is not None:
        cancel_event = threading.Event()
    if cancel_event is None:
        return subprocess.run(
            command,
            check=check,
            capture_output=capture_output,
            text=text,
            timeout=timeout,
            **kwargs,
        )
    if cancel_event.is_set():
        raise ProcessCancelled("Process was canceled.")

    normalized = [os.fspath(value) for value in command]
    creationflags = int(kwargs.pop("creationflags", 0))
    if os.name == "nt":
        creationflags |= getattr(subprocess, "CREATE_NO_WINDOW", 0)
        creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    start_new_session = bool(kwargs.pop("start_new_session", os.name != "nt"))

    with (
        tempfile.TemporaryFile() as stdout_file,
        tempfile.TemporaryFile() as stderr_file,
    ):
        process = subprocess.Popen(
            normalized,
            stdin=kwargs.pop("stdin", subprocess.DEVNULL),
            stdout=stdout_file if capture_output else kwargs.pop("stdout", subprocess.DEVNULL),
            stderr=stderr_file
            if capture_output or on_stderr is not None
            else kwargs.pop("stderr", subprocess.DEVNULL),
            creationflags=creationflags,
            start_new_session=start_new_session,
            **kwargs,
        )
        deadline = None if timeout is None else time.monotonic() + timeout
        listener = None
        try:
            if on_stderr is not None:
                listener = _Listener(stderr_file, on_stderr)
            while process.poll() is None:
                if listener is not None:
                    listener.hear()
                if cancel_event.wait(0.1):
                    _stop_process(process)
                    raise ProcessCancelled("Process was canceled.")
                if timeout is not None and deadline is not None and time.monotonic() >= deadline:
                    # A child that finished during the wait is not timed out,
                    # and a cancellation that arrived meanwhile wins.
                    if process.poll() is not None:
                        break
                    _stop_process(process)
                    if cancel_event.is_set():
                        raise ProcessCancelled("Process was canceled.")
                    raise subprocess.TimeoutExpired(normalized, timeout)
            if listener is not None:
                listener.hear(final=True)
        except BaseException:
            _stop_process(process)
            raise
        finally:
            if listener is not None:
                listener.close()

        stdout: str | bytes | None = None
        stderr: str | bytes | None = None
        if capture_output:
            stdout_file.seek(0)
            stderr_file.seek(0)
            stdout_bytes = stdout_file.read()
            stderr_bytes = stderr_file.read()
            if text:
                stdout = stdout_bytes.decode("utf-8", errors="replace")
                stderr = stderr_bytes.decode("utf-8", errors="replace")
            else:
                stdout = stdout_bytes
                stderr = stderr_bytes
        completed = subprocess.CompletedProcess(
            normalized,
            int(process.returncode or 0),
            stdout=stdout,
            stderr=stderr,
        )
        if check and completed.returncode:
            raise subprocess.CalledProcessError(
                completed.returncode,
                normalized,
                output=stdout,
                stderr=stderr,
            )
        return completed
