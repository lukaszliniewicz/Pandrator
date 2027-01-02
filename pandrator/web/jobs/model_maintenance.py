"""Keeps new work away from an engine while the Manager is changing it."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import quote

from pandrator.logic.tts_service_identity import service_display_name

AUDIO_CPP_COMPONENT_ID = "audio_cpp"
"""The component ID persisted by Manager plans for audio.cpp."""

# The next three are the Manager's (``pandrator_manager.model_maintenance``), which
# is another program. A test compares them.
PREPARING_KINDS = frozenset(
    {
        "preflight_operation",
        "ensure_runtime_tool",
        "stage_component",
        "stage_crispasr",
        "stage_audio_cpp",
        "stage_text_recognition",
        "verify_component",
        "verify_release",
        "download_release",
        "stage_release",
    }
)
"""The tasks of an operation that leave alone what is in use."""

SERVICE_KEYS = {
    "audio_cpp": "service:tts:audio_cpp",
    "chatterbox": "service:tts:chatterbox",
    "fish_speech": "service:tts:fishs2",
    "kokoro": "service:tts:kokoro",
    "magpie": "service:tts:magpie",
    "qwen_tts": "service:tts:kobold_qwen",
    "rvc": "service:rvc",
    "silero": "service:tts:silero",
    "voxcpm": "service:tts:voxcpm",
    "voxtral": "service:tts:voxtral",
    "xtts": "service:tts:xtts",
}
"""Under what name a job reserves the service of each engine."""

JOBS_WITHOUT_ENGINE = frozenset(
    {
        "audio.preview",
        "audio.waveform",
        "generation.assemble",
        "generation.repair-preview",
        "maintenance.session_purge",
        "maintenance.session_purge_preview",
        "media_edit.render",
        "output.mix_preview",
        "project.copy.current",
        "project.exports.bundle",
        "session.bundle.export",
        "session.bundle.import",
        "sound.mix",
        "source.download_url",
        "source.reuse",
        "video.preview",
    }
)
"""Work on files only. An export is not here: it can run audio.cpp's own program."""

MANAGER_TERMINAL_OPERATION_STATES = frozenset(
    {
        "succeeded",
        "failed",
        "cancelled",
        "recovery_required",
    }
)

_BUSY_TIMEOUT_MS = 1_000


def _sqlite_read_uri(path: Path) -> str:
    return f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"


def _descriptor_root(path: Path) -> Path | None:
    """Return the manager root only for a valid, co-located descriptor."""

    try:
        payload: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("workspace"), str):
        return None
    workspace = Path(payload["workspace"]).expanduser().resolve(strict=False)
    root = (workspace / "Pandrator").resolve(strict=False)
    if path.resolve(strict=False).parent != root / "state":
        return None
    return root


def managed_manager_database(
    database_path: str | os.PathLike[str],
    *,
    descriptor_path: str | os.PathLike[str] | None = None,
) -> Path | None:
    """Resolve the manager DB for a managed app database.

    Standalone Pandrator data roots intentionally return ``None``.  The path
    shape and state DB marker are both required so an arbitrary ``state``
    directory cannot make an app database manager-owned.  A configured
    descriptor is accepted only when it resolves to that same root.
    """

    database = Path(database_path).expanduser().resolve(strict=False)
    if database.name != "pandrator.sqlite3" or database.parent.name != "data":
        return None
    root = database.parent.parent
    manager_database = root / "state" / "manager.sqlite3"
    if not manager_database.exists():
        return None
    if not manager_database.is_file():
        raise ValueError("The managed Manager database path is not a regular file.")

    configured = descriptor_path or os.environ.get("PANDRATOR_MANAGER_DESCRIPTOR")
    if configured:
        descriptor_root = _descriptor_root(Path(configured).expanduser())
        if descriptor_root is not None and descriptor_root != root:
            raise ValueError(
                "The configured Manager descriptor does not match the app database root."
            )
    return manager_database


def _tasks(plan_json: str, *, operation_id: str) -> list[dict[str, Any]]:
    try:
        plan = json.loads(plan_json)
    except (TypeError, ValueError, json.JSONDecodeError) as error:
        raise ValueError(
            "The managed Manager database contains an invalid operation plan."
        ) from error
    if not isinstance(plan, dict) or not isinstance(plan.get("tasks"), list):
        raise ValueError("The managed Manager database contains a malformed operation plan.")
    for task in plan["tasks"]:
        if not isinstance(task, dict):
            raise ValueError(
                f"The managed Manager operation {operation_id} contains a malformed task."
            )
        component_id = task.get("component_id")
        if component_id is not None and not isinstance(component_id, str):
            raise ValueError(
                f"The managed Manager operation {operation_id} contains an invalid task owner."
            )
    return plan["tasks"]


def _waits_for_work(task: dict[str, Any]) -> bool:
    """Whether the Manager looks for work again before it stops this engine.

    One that does marks the task. An older one stops the engine before it
    downloads the new version, and only looks when the operation begins.
    """

    inputs = task.get("inputs")
    return task.get("kind") != "stop_service" or (
        isinstance(inputs, dict) and inputs.get("waits_for_work") is True
    )


def _has_begun(
    connection: sqlite3.Connection, operation_id: str, engines: list[dict[str, Any]]
) -> bool:
    """Whether the operation has begun to change an engine, by its journal.

    Until then it only downloads and unpacks. A change that has been undone no
    longer counts: Pandrator starts again, and its paused narration with it, while
    the rest of the operation is still being undone.
    """

    try:
        journal = {
            task_id: (state, attempt)
            for task_id, state, attempt in connection.execute(
                "SELECT task_id, state, attempt FROM operation_tasks WHERE operation_id=?",
                (operation_id,),
            )
        }
    except sqlite3.OperationalError as error:
        if "no such" not in str(error):
            raise
        return True
    states = [
        journal.get(task.get("id")) for task in engines if task.get("kind") not in PREPARING_KINDS
    ]
    return any(
        state is None
        or (state[0] != "rolled_back" and state not in {("pending", 0), ("skipped", 0)})
        for state in states
    )


def engines_being_changed(manager_database: str | os.PathLike[str]) -> dict[str, bool]:
    """Read from the Manager which engines it is changing now.

    The value says whether all work has to wait for that: an older Manager gives
    up an operation of audio.cpp that it resumes beside any work at all. This
    never creates or writes the Manager's database.
    """

    path = Path(manager_database).expanduser().resolve(strict=False)
    if not path.is_file():
        raise ValueError("The managed Manager database is unavailable.")
    connection: sqlite3.Connection | None = None
    changed: dict[str, bool] = {}
    try:
        connection = sqlite3.connect(
            _sqlite_read_uri(path),
            uri=True,
            timeout=_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        connection.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        connection.execute("BEGIN")
        rows = connection.execute(
            """
            SELECT o.operation_id, o.state, p.plan_json
            FROM operations AS o
            LEFT JOIN plans AS p ON p.plan_id = o.plan_id
            WHERE o.state IS NULL OR o.state NOT IN (?, ?, ?, ?)
            ORDER BY o.updated_at DESC
            """,
            tuple(sorted(MANAGER_TERMINAL_OPERATION_STATES)),
        ).fetchall()
        for operation_id, state, plan_json in rows:
            if not isinstance(operation_id, str) or not isinstance(state, str):
                raise ValueError("The managed Manager database contains invalid operation state.")
            engines = [
                task
                for task in _tasks(plan_json, operation_id=operation_id)
                if task.get("component_id") in SERVICE_KEYS
            ]
            older = not all(_waits_for_work(task) for task in engines)
            if older or _has_begun(connection, operation_id, engines):
                for task in engines:
                    engine = str(task["component_id"])
                    changed[engine] = older and engine == AUDIO_CPP_COMPONENT_ID
        connection.commit()
    except (sqlite3.DatabaseError, OSError, ValueError) as error:
        if isinstance(error, ValueError):
            raise
        raise ValueError(
            "The managed Manager database is unavailable or malformed; refusing to enqueue work."
        ) from error
    finally:
        if connection is not None:
            try:
                connection.rollback()
            except sqlite3.Error:
                pass
            connection.close()
    return changed


def ensure_app_job_allowed(
    database_path: str | os.PathLike[str],
    kind: str = "",
    resource_keys: Iterable[str] = (),
) -> None:
    """Refuse a job that needs an engine the Manager is changing at this moment.

    The caller holds the writer's lock of Pandrator's database. The Manager looks
    for work under the same lock after it has stored that it begins, so either it
    sees this job, or this job sees that the Manager has begun.
    """

    manager_database = managed_manager_database(database_path)
    if manager_database is None:
        return
    changed = engines_being_changed(manager_database)
    if not changed:
        return
    services = {key for key in resource_keys if key.startswith("service:")}
    # One that does not say what it needs may run a program of audio.cpp.
    unknown = not services and kind not in JOBS_WITHOUT_ENGINE
    refused = {
        engine
        for engine, everything in changed.items()
        if everything
        or SERVICE_KEYS[engine] in services
        # A narration that changes the voice afterwards names only the service that speaks.
        or (engine == "rvc" and any(key.startswith("service:tts:") for key in services))
        or (unknown and engine == AUDIO_CPP_COMPONENT_ID)
    }
    if refused:
        names = " and ".join(
            sorted(
                "RVC"
                if engine == "rvc"
                else service_display_name(SERVICE_KEYS[engine].rpartition(":")[2])
                for engine in refused
            )
        )
        raise ValueError(
            f"The Manager is changing {names} at the moment, so this cannot start yet. "
            "Try again in a few minutes."
        )
