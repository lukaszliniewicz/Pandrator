"""What a starting server is doing, for a progress page and for workers.

A server reads and migrates the whole database before it listens, which on a
large installation takes minutes. This record says where that work stands: in
memory for the process itself, and in a file in the data folder for the
workers that wait for it. Reporting is inactive until :func:`activate`, and a
failure to write the file never fails a start.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .paths import DataPaths

try:
    import psutil
except ImportError:  # pragma: no cover - psutil is a core dependency
    psutil = None

logger = logging.getLogger(__name__)

SCHEMA = 1
PREPARING = "preparing"
BACKUP = "backup"
MIGRATING = "migrating"
COMPACTING = "compacting"
STARTING = "starting"
READY = "ready"
FAILED = "failed"

# Guards the record and every write of it. No thread of its own.
_lock = threading.Lock()
_record: dict[str, Any] | None = None
_path: Path | None = None


def activate(paths: DataPaths) -> None:
    """Begin reporting for this process; a second call while active does nothing."""

    global _record, _path
    with _lock:
        if _record is not None:
            return
        _path = paths.startup_status
        _record = {
            "schema": SCHEMA,
            "pid": os.getpid(),
            "process_created_at": _process_created_at(),
            "started_at": time.time(),
            "updated_at": time.time(),
            "phase": PREPARING,
            "step": None,
            "step_index": None,
            "step_count": None,
            "detail": None,
            "error": None,
        }
        _write()


def report(
    phase: str,
    *,
    step: str | None = None,
    step_index: int | None = None,
    step_count: int | None = None,
    detail: str | None = None,
) -> None:
    """Record a phase, and whichever of its details the caller knows."""

    with _lock:
        if _record is None:
            return
        if _record["phase"] != phase:
            # A new phase keeps none of the old phase's details.
            for name in ("step", "step_index", "step_count", "detail"):
                _record[name] = None
        elif step is not None and step != _record["step"]:
            # Nor a new step the old step's progress line.
            _record["detail"] = None
        _record["phase"] = phase
        for name, value in (
            ("step", step),
            ("step_index", step_index),
            ("step_count", step_count),
            ("detail", detail),
        ):
            if value is not None:
                _record[name] = value
        _write()


def fail(error: str) -> None:
    """Record why the preparation failed; the step it reached stays readable."""

    with _lock:
        if _record is None:
            return
        _record["phase"] = FAILED
        _record["error"] = error
        _write()


def finish() -> None:
    """Record that the process is ready, then stop reporting."""

    global _record, _path
    with _lock:
        if _record is None:
            return
        _record["phase"] = READY
        _write()
        _record = None
        _path = None


def current() -> dict[str, Any] | None:
    """A copy of this process's record, or ``None`` when nothing reports."""

    with _lock:
        return dict(_record) if _record is not None else None


def _reset() -> None:
    """Forget the record and the file it belongs to; only tests need this."""

    global _record, _path
    with _lock:
        _record = None
        _path = None


def read(paths: DataPaths) -> dict[str, Any] | None:
    """The record in the data folder, or ``None`` when it is unusable."""

    try:
        payload = json.loads(Path(paths.startup_status).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        return None
    return payload


def server_preparing(paths: DataPaths) -> dict[str, Any] | None:
    """The record of a server that is still preparing, if one is alive.

    A record left behind by a killed or finished process names a process that
    is gone, or a different process that now holds its PID, so it is ignored.
    """

    record = read(paths)
    if record is None or record.get("phase") == READY:
        return None
    if not _is_its_process(record):
        return None
    return record


def wait_while_server_prepares(
    paths: DataPaths,
    *,
    poll_s: float = 2.0,
    say: Callable[[str], None] | None = None,
) -> None:
    """Wait for a server that is preparing this data folder to finish.

    A worker that opened the database itself would run the same upgrade and
    queue on the server's write lock, so it waits instead. A failed record
    waits too: going on would run that same upgrade again.
    """

    announce = say if say is not None else _say_to_stderr
    next_say = 0.0
    while True:
        record = server_preparing(paths)
        if record is None:
            return
        now = time.monotonic()
        if now >= next_say:
            announce(_waiting_message(record))
            next_say = now + 60.0
        time.sleep(poll_s)


def _waiting_message(record: dict[str, Any]) -> str:
    message = (
        f"Waiting for the Pandrator server (PID {record.get('pid')}) "
        f"to finish getting ready: {record.get('phase')}"
    )
    step_index = record.get("step_index")
    step_count = record.get("step_count")
    if isinstance(step_index, int) and isinstance(step_count, int):
        message += f", step {step_index} of {step_count}"
    return message + "."


def _say_to_stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _process_created_at() -> float | None:
    if psutil is None:  # pragma: no cover - psutil is a core dependency
        return None
    try:
        return psutil.Process().create_time()
    except psutil.Error:  # pragma: no cover - the process cannot lose itself
        return None


def _is_its_process(record: dict[str, Any]) -> bool:
    """Whether the record's PID is alive and is still the process that wrote it."""

    if psutil is None:  # pragma: no cover - psutil is a core dependency
        return False
    try:
        pid = int(record.get("pid") or 0)
        created_at = record.get("process_created_at")
        if pid <= 0 or created_at is None:
            return False
        return abs(psutil.Process(pid).create_time() - float(created_at)) <= 0.01
    except (TypeError, ValueError, psutil.Error):
        return False


def _write() -> None:
    """Write the record atomically; a failure to write is never a start failure."""

    if _record is None or _path is None:  # pragma: no cover - guarded by callers
        return
    _record["updated_at"] = time.time()
    temporary: str | None = None
    try:
        _path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(
            prefix=f"{_path.name}.", suffix=".tmp", dir=_path.parent
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(_record, handle, ensure_ascii=False, sort_keys=True)
        os.replace(temporary, _path)
        temporary = None
    except (OSError, TypeError, ValueError) as error:
        logger.debug("Could not write the startup status %s: %s", _path, error)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
