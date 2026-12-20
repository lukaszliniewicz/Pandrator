"""Worker presence, liveness, and process-identity records for the queue."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

try:
    import psutil
except ImportError:  # pragma: no cover - psutil is a core dependency
    psutil = None


def _read_record(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        # ValueError covers malformed JSON and bytes that are not UTF-8.
        return {}
    return payload if isinstance(payload, dict) else {}


_LIVENESS_DIRECTORY_NAME = "worker-liveness"


def worker_liveness_dir(database_path: Path) -> Path:
    """Return the directory holding one liveness record per running worker.

    It sits beside the database so the reaper can read proof of a worker's life
    without waiting for the single SQLite writer.
    """
    return Path(database_path).parent / _LIVENESS_DIRECTORY_NAME


def _worker_digest(worker_id: str) -> str:
    return hashlib.sha256(str(worker_id).encode("utf-8")).hexdigest()[:32]


def _liveness_record(directory: Path, worker_id: str, pid: int) -> Path:
    """One record per process serving a worker id.

    A second process under the same id can neither overwrite nor remove the
    first one's record, and a starting worker can tell a live namesake from
    a dead predecessor.
    """
    return directory / f"{_worker_digest(worker_id)}-{int(pid)}.json"


def _process_is_current(payload: dict[str, Any]) -> bool:
    """Return whether a marker still identifies the same live process."""
    try:
        pid = int(payload.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if psutil is not None:
        try:
            if not psutil.pid_exists(pid):
                return False
            expected_create_time = payload.get("process_create_time")
            if expected_create_time is None:
                return True
            actual_create_time = psutil.Process(pid).create_time()
            return abs(float(expected_create_time) - float(actual_create_time)) <= 0.01
        except (OSError, TypeError, ValueError, psutil.Error):
            return False
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class WorkerPresence:
    """Own an advisory worker marker or report the live process that owns it.

    Queue operations are safe across workers. The marker remains advisory so an
    operator can distinguish intentional scaling from an accidental duplicate
    launch without changing launch semantics.
    """

    def __init__(self, path: str | os.PathLike[str], worker_id: str):
        self.path = Path(path)
        self.worker_id = str(worker_id)
        self.token = uuid.uuid4().hex
        self.acquired = False
        self.conflict: dict[str, Any] | None = None

    def _payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "token": self.token,
            "worker_id": self.worker_id,
            "pid": os.getpid(),
            "created_at": time.time(),
        }
        if psutil is not None:
            try:
                process = psutil.Process(os.getpid())
                payload["process_create_time"] = process.create_time()
                payload["executable"] = process.exe()
            except (OSError, psutil.Error):
                pass
        return payload

    @staticmethod
    def _read(path: Path) -> dict[str, Any]:
        return _read_record(path)

    def acquire(self) -> dict[str, Any] | None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = self._payload()
        for _attempt in range(2):
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                current = self._read(self.path)
                if _process_is_current(current):
                    self.conflict = current
                    return current
                try:
                    self.path.unlink()
                except FileNotFoundError:
                    pass
                except OSError as error:
                    logger.warning("Could not replace stale worker presence record %s: %s", self.path, error)
                    return None
                continue
            except OSError as error:
                logger.warning("Could not create worker presence record %s: %s", self.path, error)
                return None
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
                handle.flush()
                os.fsync(handle.fileno())
            self.acquired = True
            return None
        return None

    def release(self) -> None:
        if not self.acquired:
            return
        current = self._read(self.path)
        if current.get("token") == self.token:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            except OSError as error:
                logger.warning("Could not remove worker presence record %s: %s", self.path, error)
        self.acquired = False

    def __enter__(self) -> "WorkerPresence":
        self.acquire()
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback) -> None:
        self.release()


class WorkerLiveness:
    """Own this worker process's liveness record while it serves the queue.

    The record lives beside the database rather than inside it, so a long
    write elsewhere cannot hide a live worker from the stale-job reaper. A
    record that cannot be written, or one a killed process leaves behind,
    proves nothing: its owner is reaped exactly as a worker with no record.
    """

    def __init__(self, directory: str | os.PathLike[str], worker_id: str):
        self.directory = Path(directory)
        self.worker_id = str(worker_id)
        self.token = uuid.uuid4().hex
        self.path = _liveness_record(self.directory, self.worker_id, os.getpid())
        self.acquired = False

    def _payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "token": self.token,
            "worker_id": self.worker_id,
            "host": socket.gethostname(),
            "pid": os.getpid(),
        }
        if psutil is not None:
            try:
                created = psutil.Process(os.getpid()).create_time()
                payload["process_create_time"] = created
                payload["process_started_after_boot"] = created - psutil.boot_time()
            except (OSError, psutil.Error):
                pass
            boot_id = _boot_id()
            if boot_id is not None:
                payload["boot_id"] = boot_id
        return payload

    def acquire(self) -> bool:
        """Write the record atomically, replacing an earlier one by this id."""
        payload = self._payload()
        temporary = ""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(
                dir=self.directory,
                prefix=f".{self.path.stem}.",
                suffix=".tmp",
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            self._sweep()
        except OSError as error:
            logger.warning(
                "Could not write worker liveness record %s: %s", self.path, error
            )
            if temporary:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
                except OSError:
                    pass
            return False
        self.acquired = True
        return True

    def _sweep(self) -> None:
        """Remove records that killed workers on this host left behind."""
        host = socket.gethostname()
        try:
            records = list(self.directory.glob("*.json"))
        except OSError:
            return
        for record in records:
            if record == self.path:
                continue
            payload = _read_record(record)
            if payload.get("host") == host and not _liveness_process_is_current(payload):
                try:
                    record.unlink()
                except OSError:
                    pass

    def release(self) -> None:
        if not self.acquired:
            return
        if _read_record(self.path).get("token") == self.token:
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass
            except OSError as error:
                logger.warning(
                    "Could not remove worker liveness record %s: %s", self.path, error
                )
        self.acquired = False

    def __enter__(self) -> "WorkerLiveness":
        self.acquire()
        return self

    def __exit__(self, _exc_type, _exc_value, _traceback) -> None:
        self.release()


# Seconds of disagreement allowed between a recorded and a measured start.
_START_TOLERANCE_SECONDS = 2.0
_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")


def _boot_id() -> str | None:
    """This boot's identity, where the system publishes one (Linux)."""
    try:
        return _BOOT_ID_PATH.read_text(encoding="ascii").strip() or None
    except OSError:
        return None


def _liveness_process_is_current(payload: dict[str, Any]) -> bool:
    """Whether a liveness record still names the same running process.

    A process's start time can move when the wall clock is stepped (resume
    from suspend, an NTP step): on Linux psutil derives it from the boot time,
    which moves with the clock, and on Windows the boot time moves instead.
    The record keeps both the absolute start and the start measured from
    boot, and either one matching proves the same process; a reused pid
    matches neither. The start measured from boot counts only within the
    boot that recorded it, since after a restart another process can start
    at the same offset. A process that has exited but not yet been reaped
    keeps its pid and start time, and is not alive.
    """
    recorded = payload.get("process_create_time")
    if psutil is None or recorded is None:
        # Without a start identity a reused pid could pass for the worker.
        return False
    try:
        pid = int(payload.get("pid") or 0)
        if pid <= 0 or not psutil.pid_exists(pid):
            return False
        process = psutil.Process(pid)
        if process.status() == psutil.STATUS_ZOMBIE:
            return False
        created = process.create_time()
        boot_id = _boot_id()
        recorded_boot = payload.get("boot_id")
        if boot_id is not None and recorded_boot is not None and recorded_boot != boot_id:
            # Written in an earlier boot: its process is gone, whatever start
            # time a pid reused since happens to have.
            return False
        if abs(float(recorded) - created) <= _START_TOLERANCE_SECONDS:
            return True
        since_boot = payload.get("process_started_after_boot")
        return (
            since_boot is not None
            and boot_id is not None
            and recorded_boot == boot_id
            and abs(float(since_boot) - (created - psutil.boot_time()))
            <= _START_TOLERANCE_SECONDS
        )
    except (OSError, TypeError, ValueError, psutil.Error):
        return False


def worker_is_alive(
    directory: str | os.PathLike[str],
    worker_id: str,
    *,
    excluding_pid: int | None = None,
) -> bool:
    """Report whether a record proves a process serving this worker id runs.

    Only a record written for this worker id on this host, whose process is
    still the same one, counts. Anything else is not proof of life.
    ``excluding_pid`` ignores one process, so a starting worker can ask
    whether another process under its id is still alive.
    """
    host = socket.gethostname()
    try:
        records = list(Path(directory).glob(f"{_worker_digest(worker_id)}-*.json"))
    except OSError:
        return False
    for record in records:
        try:
            payload = _read_record(record)
            if (
                payload
                and str(payload.get("worker_id") or "") == str(worker_id)
                and str(payload.get("host") or "") == host
                and (excluding_pid is None or int(payload.get("pid") or 0) != excluding_pid)
                and _liveness_process_is_current(payload)
            ):
                return True
        except (OSError, TypeError, ValueError):
            continue
    return False
