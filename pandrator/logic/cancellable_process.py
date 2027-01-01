"""Small subprocess runner with cooperative cancellation for worker-owned tools."""

from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Sequence
from typing import Any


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


def run_cancellable(
    command: Sequence[str | os.PathLike[str]],
    *,
    cancel_event: threading.Event | None = None,
    check: bool = False,
    capture_output: bool = False,
    text: bool = False,
    timeout: float | None = None,
    **kwargs: Any,
) -> subprocess.CompletedProcess[Any]:
    """Run a child in its own process group and stop it when cancellation is requested.

    With ``timeout`` the child is stopped once it has run that many seconds
    and ``subprocess.TimeoutExpired`` is raised, as ``subprocess.run`` does;
    cancellation still raises ``ProcessCancelled``.
    """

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
            stderr=stderr_file if capture_output else kwargs.pop("stderr", subprocess.DEVNULL),
            creationflags=creationflags,
            start_new_session=start_new_session,
            **kwargs,
        )
        deadline = None if timeout is None else time.monotonic() + timeout
        try:
            while process.poll() is None:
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
        except BaseException:
            _stop_process(process)
            raise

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
