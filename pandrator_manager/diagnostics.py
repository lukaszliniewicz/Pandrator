"""Bounded, redacted support bundles for installation troubleshooting."""

from __future__ import annotations

import io
import json
import os
import platform
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ._version import __version__
from .launcher_runtime import launcher_metadata_path
from .network import load_network_configuration
from .redaction import DiagnosticRedactor
from .supervisor import READ_WAIT_SECONDS
from .tls import select_ca_bundle

if TYPE_CHECKING:
    from .application import ManagerApplication
    from .supervisor import ProcessSupervisor

_MAX_MANAGER_LOG_BYTES = 1024 * 1024
_MAX_ROTATED_MANAGER_LOG_BYTES = 256 * 1024
_MAX_SERVICE_LOG_BYTES = 256 * 1024
_MAX_SERVICE_GROUP_BYTES = 4 * 1024 * 1024
_MAX_MANAGER_GROUP_BYTES = 2 * 1024 * 1024
_MAX_TRAY_LOG_BYTES_TOTAL = 1024 * 1024
_MAX_JSON_FILE_BYTES = 128 * 1024
_FAILED_JOB_LIMIT = 30
_FAILED_JOB_TIMEOUT_SECONDS = 2
_FAILED_JOB_MESSAGE_CHARACTERS = 300


@dataclass(frozen=True, slots=True)
class DiagnosticBundle:
    filename: str
    payload: bytes


def _tail(path: Path, maximum_bytes: int) -> str:
    try:
        if path.is_symlink():
            return ""
        size = path.stat().st_size
        with path.open("rb") as handle:
            handle.seek(max(0, size - maximum_bytes))
            payload = handle.read(maximum_bytes)
    except (FileNotFoundError, OSError):
        return ""
    return payload.decode("utf-8", errors="replace")


def _bounded_json(path: Path) -> dict[str, Any] | None:
    try:
        if (
            not path.is_file()
            or path.is_symlink()
            or path.stat().st_size > _MAX_JSON_FILE_BYTES
        ):
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _operation_payload(application: ManagerApplication) -> list[dict[str, Any]]:
    operations: list[dict[str, Any]] = []
    for operation in application.store.list_operations(limit=25):
        tasks = application.store.operation_tasks(operation.id)
        operations.append(
            {
                "id": operation.id,
                "plan_id": operation.plan_id,
                "kind": operation.kind.value,
                "state": operation.state.value,
                "progress": operation.progress,
                "current_task_id": operation.current_task_id,
                "error_code": operation.error_code,
                "error_message": operation.error_message,
                "recovery": operation.recovery,
                "created_at": operation.created_at.isoformat(),
                "updated_at": operation.updated_at.isoformat(),
                "finished_at": (
                    operation.finished_at.isoformat()
                    if operation.finished_at
                    else None
                ),
                "tasks": [
                    {
                        "id": task.task.id,
                        "kind": task.task.kind,
                        "label": task.task.label,
                        "component_id": task.task.component_id,
                        "state": task.state.value,
                        "attempt": task.attempt,
                        "error": task.error,
                        "started_at": (
                            task.started_at.isoformat()
                            if task.started_at
                            else None
                        ),
                        "finished_at": (
                            task.finished_at.isoformat()
                            if task.finished_at
                            else None
                        ),
                    }
                    for task in tasks
                ],
            }
        )
    return operations


def _component_payload(application: ManagerApplication) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for component_id, (desired, inspection) in sorted(
        application.store.component_records().items()
    ):
        result.append(
            {
                "id": component_id,
                "desired": (
                    desired.model_dump(mode="json")
                    if desired is not None
                    else None
                ),
                "inspection": inspection.model_dump(mode="json"),
            }
        )
    return result


def _release_payload(application: ManagerApplication) -> dict[str, Any]:
    layout = application.context.layout
    return {
        "accepted": {
            product: application.store.accepted_release(product)
            for product in ("pandrator", "pandrator-manager")
        },
        "active_pointers": {
            "pandrator": _bounded_json(
                layout.root / "app" / "current.json"
            ),
            "pandrator-manager": _bounded_json(
                layout.root / "manager" / "current.json"
            ),
        },
        "launcher": _bounded_json(launcher_metadata_path(layout)),
    }


def _log_files(layout) -> list[tuple[str, Path, int, str]]:
    """Service logs first, then Manager logs, then tray logs with their own budgets."""

    selected: list[tuple[str, Path, int, str]] = []
    service_root = layout.logs / "services"
    service_logs: list[Path] = []
    if not service_root.is_symlink():
        try:

            def recency(path: Path) -> tuple[int, int, str]:
                try:
                    modified = path.stat().st_mtime_ns
                except OSError:
                    modified = 0
                return (
                    -modified,
                    0 if path.name.endswith(".log") else 1,
                    path.name,
                )

            service_logs = sorted(
                (*service_root.glob("*.log"), *service_root.glob("*.log.1")),
                key=recency,
            )[:40]
        except OSError:
            service_logs = []
    for path in service_logs:
        if path.is_symlink():
            continue
        selected.append(
            (
                f"logs/services/{path.name}",
                path,
                _MAX_SERVICE_LOG_BYTES,
                "services",
            )
        )
    for name in (
        "manager.log",
        "manager.log.1",
        "manager.log.2",
        "manager.log.3",
        "manager-launch.log",
        "manager-launch.log.1",
    ):
        limit = (
            _MAX_MANAGER_LOG_BYTES
            if name in {"manager.log", "manager-launch.log"}
            else _MAX_ROTATED_MANAGER_LOG_BYTES
        )
        selected.append((f"logs/{name}", layout.logs / name, limit, "manager"))
    for name in (
        "tray.log",
        "tray.log.1",
        "tray.log.2",
        "tray.log.3",
    ):
        selected.append(
            (f"logs/{name}", layout.logs / name, _MAX_MANAGER_LOG_BYTES, "tray")
        )
    return selected


def _read_only_job_data(
    path: Path,
    redact: Callable[[str], str],
) -> dict[str, Any]:
    """Last failed jobs and queue counts, read only with a two-second limit."""

    if not path.is_file():
        return {
            "available": False,
            "reason": "missing",
            "queue": {},
            "failed_jobs": [],
        }
    uri = path.resolve(strict=False).as_uri() + "?mode=ro"
    deadline = time.monotonic() + _FAILED_JOB_TIMEOUT_SECONDS
    try:
        with closing(
            sqlite3.connect(uri, uri=True, timeout=_FAILED_JOB_TIMEOUT_SECONDS)
        ) as connection:
            connection.set_progress_handler(
                lambda: 1 if time.monotonic() >= deadline else 0,
                10_000,
            )
            columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(jobs)").fetchall()
            }
            if not columns:
                return {
                    "available": False,
                    "reason": "no_jobs_table",
                    "queue": {},
                    "failed_jobs": [],
                }
            fields = [
                field
                for field in (
                    "kind",
                    "status",
                    "error_code",
                    "error_message",
                    "created_at",
                    "started_at",
                    "finished_at",
                )
                if field in columns
            ]
            order = (
                "finished_at DESC"
                if "finished_at" in fields
                else "created_at DESC"
            )
            rows = connection.execute(
                "SELECT "
                + ", ".join(fields)
                + f" FROM jobs WHERE status = 'failed' ORDER BY {order} LIMIT ?",
                (_FAILED_JOB_LIMIT,),
            ).fetchall()
            queue = {
                str(status): int(count)
                for status, count in connection.execute(
                    "SELECT status, COUNT(*) FROM jobs GROUP BY status"
                ).fetchall()
            }
    except (OSError, sqlite3.Error) as error:
        return {
            "available": False,
            "error_type": type(error).__name__,
            "queue": {},
            "failed_jobs": [],
        }
    jobs: list[dict[str, Any]] = []
    for row in rows:
        item = dict(zip(fields, row, strict=False))
        message = item.get("error_message")
        jobs.append(
            {
                "kind": item.get("kind"),
                "code": item.get("error_code"),
                "created_at": item.get("created_at"),
                "started_at": item.get("started_at"),
                "finished_at": item.get("finished_at"),
                "message": (
                    redact(str(message))[:_FAILED_JOB_MESSAGE_CHARACTERS]
                    if message is not None
                    else None
                ),
            }
        )
    return {"available": True, "queue": queue, "failed_jobs": jobs}


def _database_revision(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"available": False, "reason": "missing"}
    uri = path.resolve(strict=False).as_uri() + "?mode=ro"
    deadline = time.monotonic() + _FAILED_JOB_TIMEOUT_SECONDS
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as connection:
            connection.set_progress_handler(
                lambda: 1 if time.monotonic() >= deadline else 0,
                10_000,
            )
            row = connection.execute(
                "SELECT version_num FROM alembic_version LIMIT 1"
            ).fetchone()
    except (OSError, sqlite3.Error) as error:
        return {
            "available": False,
            "error_type": type(error).__name__,
        }
    return {
        "available": True,
        "alembic_revision": str(row[0] or "") if row is not None else None,
    }


def _ffmpeg_version(layout) -> dict[str, Any]:
    """The FFmpeg in Pandrator's environment, or the one on PATH if there is none."""

    from .runtime_specs import runtime_python

    configured = str(os.environ.get("PANDRATOR_FFMPEG_EXE") or "").strip()
    if configured:
        executable, source = configured, "environment"
    else:
        candidates: list[tuple[Path, str]] = []
        python = runtime_python(layout)
        if python.is_file():
            candidates.append(
                (
                    python.parent
                    / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg"),
                    "pandrator",
                )
            )
        executable = None
        source = None
        for candidate, label in candidates:
            if candidate.is_file():
                executable, source = str(candidate), label
                break
        if executable is None:
            on_path = shutil.which("ffmpeg")
            if on_path is not None:
                executable, source = on_path, "path"
    if executable is None:
        return {"available": False, "reason": "missing"}
    try:
        result = subprocess.run(
            [executable, "-version"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return {
            "available": False,
            "source": source,
            "error_type": type(error).__name__,
        }
    first = (result.stdout or result.stderr).splitlines()
    return {
        "available": True,
        "source": source,
        "path": executable,
        "version": first[0][:200] if first else None,
    }


def build_diagnostic_bundle(
    application: ManagerApplication,
    supervisor: ProcessSupervisor,
    *,
    stop: threading.Event | None = None,
) -> DiagnosticBundle:
    """Build a support ZIP in memory; no diagnostic copy is retained on disk."""

    generated_at = datetime.now(timezone.utc)
    layout = application.context.layout
    redactor = DiagnosticRedactor(layout.workspace)

    # Leave a little room for writing the ZIP inside the ten-second promise.
    deadline = time.monotonic() + 9.5

    def section(name: str, read: Callable[[], Any]) -> Any:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {
                "error": "This section was skipped to keep the download under ten seconds.",
            }
        outcome: list[Any] = []
        done = threading.Event()

        def run() -> None:
            try:
                outcome.append(read())
            except Exception as error:
                outcome.append(
                    {
                        "error": (
                            "This section could not be read: "
                            f"{type(error).__name__}"
                        ),
                    }
                )
            finally:
                done.set()

        threading.Thread(
            target=run,
            name=f"pandrator-bundle-{name}",
            daemon=True,
        ).start()
        if not done.wait(remaining):
            return {
                "error": "This section took too long and was skipped.",
            }
        return outcome[0]

    summary: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": generated_at.isoformat(),
        "workspace": "$WORKSPACE",
    }
    for name, read in (
        (
            "manager",
            lambda: {
                "version": __version__,
                "instance_id": application.instance_id,
                "frozen": bool(getattr(sys, "frozen", False)),
                "python": platform.python_version(),
            },
        ),
        (
            "platform",
            lambda: {
                "system": platform.system(),
                "release": platform.release(),
                "version": platform.version(),
                "machine": platform.machine(),
            },
        ),
        (
            "tls",
            lambda: select_ca_bundle(
                application.context.environment
            ).diagnostic_payload(),
        ),
        (
            "network",
            lambda: load_network_configuration(layout).model_dump(mode="json"),
        ),
        (
            "doctor",
            lambda: application.doctor(
                supervisor=supervisor, stop=stop
            ).model_dump(mode="json"),
        ),
        ("library_check", lambda: application.library_check_status()),
        ("components", lambda: _component_payload(application)),
        (
            "services",
            lambda: [
                service.model_dump(mode="json")
                for service in supervisor.snapshot(
                    wait_seconds=READ_WAIT_SECONDS
                )
            ],
        ),
        ("operations", lambda: _operation_payload(application)),
        ("releases", lambda: _release_payload(application)),
        (
            "jobs",
            lambda: _read_only_job_data(
                layout.data / "pandrator.sqlite3", redactor.text
            ),
        ),
        (
            "database_revision",
            lambda: _database_revision(layout.data / "pandrator.sqlite3"),
        ),
        ("ffmpeg", lambda: _ffmpeg_version(layout)),
        ("computer", lambda: application.computer.describe(layout.root)),
    ):
        summary[name] = section(name, read)
    output = io.BytesIO()
    with zipfile.ZipFile(
        output,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as archive:
        archive.writestr(
            "README.txt",
            (
                "Pandrator Manager diagnostic bundle\n\n"
                "This bundle is generated on demand for issue reports. It "
                "contains bounded log tails and a redacted system summary. "
                "Manager databases, browser sessions, credential files, and "
                "raw environment variables are not included. Known sensitive "
                "fields, credentials and local paths are redacted, file names "
                "under the data folders are reduced to their extension, and "
                "host names in the network section are replaced by aliases. "
                "Log text can still contain other details from your work, "
                "such as titles in messages, and paths outside the data "
                "folders. Review the files before sharing them.\n"
            ),
        )
        archive.writestr(
            "summary.json",
            json.dumps(
                redactor.value(summary),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            + "\n",
        )
        budgets = {
            "services": _MAX_SERVICE_GROUP_BYTES,
            "manager": _MAX_MANAGER_GROUP_BYTES,
            "tray": _MAX_TRAY_LOG_BYTES_TOTAL,
        }
        for archive_name, path, maximum, group in _log_files(layout):
            if budgets[group] <= 0:
                continue
            limit = min(maximum, budgets[group])
            content = _tail(path, limit)
            if not content:
                continue
            encoded = redactor.text(content).encode(
                "utf-8",
                errors="replace",
            )
            spent = min(limit, len(encoded))
            budgets[group] -= spent
            archive.writestr(archive_name, encoded)
    filename = (
        "pandrator-diagnostics-"
        f"{generated_at.strftime('%Y%m%dT%H%M%SZ')}.zip"
    )
    return DiagnosticBundle(filename=filename, payload=output.getvalue())
