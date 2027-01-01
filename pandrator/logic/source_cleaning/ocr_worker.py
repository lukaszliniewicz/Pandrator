"""Reading the text on scanned pages with what the Manager installs as "Text recognition".

That component has a Python and a program of its own. This module starts the
program once for a document, hands it one page after another and ends it with
the document, or as soon as the job is cancelled. The program describes what
goes in and out of it (``pandrator_manager/text_recognition/worker.py``).
"""

from __future__ import annotations

import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from ..cancellable_process import _stop_process

COMPONENT = "text_recognition"
PROTOCOL = 1
# A picture of 400 dpi on a slow computer takes a minute or two. What says
# nothing for this long does not come back.
_ANSWER_LIMIT_SECONDS = 15 * 60.0
_LOOK_SECONDS = 0.1
INSTALL_HINT = "Install Text recognition in the Manager, under Local components."
_REPAIR_HINT = "Repair Text recognition in the Manager, under Local components."


class RecognitionFailed(RuntimeError):
    """One page could not be read."""


class RecognitionUnavailable(RecognitionFailed):
    """It is installed but does not start, so no page can be read."""


def component_folder() -> Path | None:
    """The folder in use, or None while the component is not installed."""
    workspace = os.environ.get("PANDRATOR_WORKSPACE", "")
    if not workspace:
        return None
    pointer = Path(workspace) / "Pandrator" / "services" / COMPONENT / "current.json"
    try:
        content = pointer.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        return Path(json.loads(content)["path"])
    except (ValueError, KeyError, TypeError) as error:
        raise RecognitionUnavailable(f"Text recognition is damaged. {_REPAIR_HINT}") from error


class TextRecognitionWorker:
    """One process that reads the pages of one document."""

    def __init__(self, folder: Path, stop_event: Any | None = None) -> None:
        self._folder = folder
        self._stop_event = stop_event
        self._process: subprocess.Popen[bytes] | None = None
        self._answers: queue.Queue[bytes | None] = queue.Queue()
        self._errors: Any | None = None
        self._writer: threading.Thread | None = None

    def read(
        self, *, page: int, width: int, height: int, picture: bytes, language: str
    ) -> dict[str, Any]:
        """The program's answer for one page: its ``lines`` and the ``model``."""
        if self._process is None:
            self._start()
        request = {"page": page, "width": width, "height": height, "language": language}
        answer = self._ask(json.dumps(request).encode("utf-8") + b"\n" + picture)
        if answer.get("page") != page:
            self.close()
            raise RecognitionFailed("Text recognition answered for another page.")
        if answer.get("error"):
            raise RecognitionFailed(str(answer["error"]))
        return answer

    def close(self) -> None:
        """End the program and everything it has started."""
        process, self._process = self._process, None
        if process is not None:
            _stop_process(process)
            # With the program gone, a write that still waits for it fails.
            writer, self._writer = self._writer, None
            if writer is not None:
                writer.join(timeout=10)
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
        errors, self._errors = self._errors, None
        if errors is not None:
            errors.close()

    def _start(self) -> None:
        try:
            receipt = json.loads((self._folder / "install.json").read_text(encoding="utf-8"))
            command = [
                str(self._folder / receipt["python"]),
                *("-E", "-s", "-X", "utf8"),
                str(self._folder / receipt["worker"]),
            ]
            protocol = receipt["protocol"]
        except (OSError, ValueError, KeyError, TypeError) as error:
            raise RecognitionUnavailable(f"Text recognition is damaged. {_REPAIR_HINT}") from error
        if protocol != PROTOCOL:
            raise RecognitionUnavailable(
                "This Pandrator and the installed Text recognition do not fit together. "
                "Update both in the Manager."
            )
        self._answers = queue.Queue()
        self._errors = tempfile.TemporaryFile()
        try:
            self._process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=self._errors,
                cwd=self._folder,
                creationflags=(
                    getattr(subprocess, "CREATE_NO_WINDOW", 0)
                    | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                ),
                start_new_session=os.name != "nt",
            )
        except OSError as error:
            self.close()
            raise RecognitionUnavailable(
                f"Text recognition could not be started: {error}. {_REPAIR_HINT}"
            ) from error
        threading.Thread(
            target=_collect,
            args=(self._process.stdout, self._answers),
            name="text-recognition-answers",
            daemon=True,
        ).start()
        try:
            self._next_answer()
        except RecognitionFailed as error:
            raise RecognitionUnavailable(f"{error} {_REPAIR_HINT}") from error

    def _ask(self, request: bytes) -> dict[str, Any]:
        assert self._process is not None and self._process.stdin is not None
        # A program that takes no more would hold the write, and with it Stop.
        self._writer = threading.Thread(
            target=_send,
            args=(self._process.stdin, request),
            name="text-recognition-pictures",
            daemon=True,
        )
        self._writer.start()
        return self._next_answer()

    def _next_answer(self) -> dict[str, Any]:
        deadline = time.monotonic() + _ANSWER_LIMIT_SECONDS
        while True:
            if self._stop_event is not None and self._stop_event.is_set():
                self.close()
                raise InterruptedError("PDF extraction was canceled.")
            try:
                line = self._answers.get(timeout=_LOOK_SECONDS)
            except queue.Empty:
                if time.monotonic() < deadline:
                    continue
                self.close()
                raise RecognitionFailed(
                    "Text recognition gave no answer for "
                    f"{_ANSWER_LIMIT_SECONDS / 60:.0f} minutes and was stopped."
                ) from None
            if line is None:
                said = self._last_words()
                self.close()
                raise RecognitionFailed(f"Text recognition ended unexpectedly{said}.")
            try:
                answer = json.loads(line)
            except ValueError as error:
                self.close()
                raise RecognitionFailed("Text recognition gave an unreadable answer.") from error
            return answer

    def _last_words(self) -> str:
        if self._process is None or self._errors is None:
            return ""
        try:
            code = self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            return ""
        self._errors.seek(0, os.SEEK_END)
        self._errors.seek(max(0, self._errors.tell() - 4096))
        lines = self._errors.read().decode("utf-8", errors="replace").strip().splitlines()
        return f" (code {code}){': ' + lines[-1][:300] if lines else ''}"


def _send(stream: Any, request: bytes) -> None:
    try:
        stream.write(request)
        stream.flush()
    except (OSError, ValueError):
        # It has ended; what it said last explains why.
        pass


def _collect(stream: Any, answers: queue.Queue[bytes | None]) -> None:
    """Pass on each line, and None when there will be no more."""
    try:
        for line in stream:
            answers.put(line)
    except (OSError, ValueError):
        pass
    finally:
        answers.put(None)
