"""How changes of the Manager and the work of Pandrator keep out of each other's way.

An operation first prepares: it downloads and unpacks beside what is in use. From
its first change on, nothing else starts or stops programs, and Pandrator takes no
new work for the engines that are changed. Both read that from the journal of the
operation: no task that changes something has begun, or one has.
"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Collection, Iterable
from pathlib import Path
from urllib.parse import quote

from .context import WorkspaceLayout
from .errors import ManagerError
from .models import (
    PREPARING_KINDS,
    OperationRecord,
    OperationState,
    OperationTaskRecord,
    TaskState,
)
from .runtime_specs import PANDRATOR_WORKER_SERVICES
from .state import ManagerStore

AUDIO_CPP_COMPONENT_ID = "audio_cpp"
# What a person can do about an operation that could not be undone to the end.
FINISH_UNDO = "finish_undo"
# Under what name Pandrator's jobs reserve the service of an engine.
# ``pandrator.web.jobs.model_maintenance`` has the same list.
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
# Work on files only. A job that names no service and is not here may need any engine:
# an export, for one, can run audio.cpp's own program. That module has this list too.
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
_JOBS_IN_WORDS = {
    "dubbing.transcribe": ("transcription", "transcriptions"),
    "generation.admit": ("narration", "narrations"),
    "generation.repair-existing": ("timing repair", "timing repairs"),
    "generation.run": ("narration", "narrations"),
    "rvc.convert": ("voice conversion", "voice conversions"),
    "sound.generate": ("sound", "sounds"),
    "sound.resolve": ("sound", "sounds"),
    "transcription.quick": ("transcription", "transcriptions"),
    "tts.preview": ("voice preview", "voice previews"),
    "voice.transcribe": ("transcription", "transcriptions"),
    "workflow.continue": ("run of several stages", "runs of several stages"),
}
_OTHER_JOBS = ("other job", "other jobs")
APP_ACTIVE_JOB_STATES = frozenset({"queued", "running", "cancel_requested"})
APP_ACTIVE_GENERATION_STATES = frozenset(
    {"queued", "running", "pausing", "pause_requested", "cancel_requested"}
)
_BUSY_TIMEOUT_MS = 1_000


def _sqlite_rw_uri(path: Path) -> str:
    # ``mode=rw`` prevents an initial-install check from creating a database.
    return f"file:{quote(path.as_posix(), safe='/:')}?mode=rw"


def plan_touches_audio_cpp(plan) -> bool:
    """Return whether a typed Manager plan owns an audio.cpp task."""

    return any(task.component_id == AUDIO_CPP_COMPONENT_ID for task in plan.tasks)


def has_begun(records: Iterable[OperationTaskRecord]) -> bool:
    """Whether an operation has begun to change what is in use, by its journal."""

    return any(
        record.task.kind not in PREPARING_KINDS
        and (record.attempt > 0 or record.state not in {TaskState.PENDING, TaskState.SKIPPED})
        for record in records
    )


def can_undo(store: ManagerStore, operation: OperationRecord) -> bool:
    """Whether an operation that was undone in part can be undone to the end.

    Once a later one has changed the same components, going back to what was
    there before the first would take away the second.
    """

    def changed(operation_id: str) -> set[str | None]:
        return {
            record.task.component_id
            for record in store.operation_tasks(operation_id)
            if has_begun((record,)) and record.state != TaskState.ROLLED_BACK
        }

    if operation.state != OperationState.RECOVERY_REQUIRED or FINISH_UNDO not in (
        operation.recovery.get("actions") or ()
    ):
        return False
    mine = {record.task.component_id for record in store.operation_tasks(operation.id)}
    return not any(mine & changed(other.id) for other in store.operations_after(operation))


def operation_that_changes(store: ManagerStore) -> OperationRecord | None:
    """The unfinished operation that has begun to change what is in use, if any."""

    for operation in store.list_operations(active_only=True, limit=500):
        if operation.state not in {OperationState.QUEUED, OperationState.RUNNING} or has_begun(
            store.operation_tasks(operation.id)
        ):
            return operation
    return None


def application_works(store: ManagerStore) -> bool:
    """Whether Pandrator, as the Manager started it, is there to work on its jobs.

    Only a worker does that. Without one nothing uses an engine, and a job in the
    queue would be waited for in vain: no worker starts while the engine changes.
    """

    return any(
        service.id in PANDRATOR_WORKER_SERVICES and service.process is not None
        for service in store.list_services()
    )


def _needs(component_ids: Collection[str], kind: str, keys: object) -> bool:
    """Whether a job needs one of these engines; yes if it does not say what it needs."""

    try:
        named = {str(key) for key in json.loads(str(keys))}
    except (TypeError, ValueError):
        named = set()
    services = {key for key in named if key.startswith("service:")}
    if not services:
        return kind not in JOBS_WITHOUT_ENGINE
    if services.intersection(SERVICE_KEYS.get(item, "") for item in component_ids):
        return True
    # A narration that changes the voice afterwards names only the service that speaks.
    return "rvc" in component_ids and any(key.startswith("service:tts:") for key in services)


def work_in_the_way(
    layout: WorkspaceLayout,
    component_ids: Collection[str],
    *,
    final: bool,
) -> Counter[str]:
    """The jobs of a running Pandrator that need one of these engines, by their kind.

    The ``final`` look takes the writer's lock of Pandrator's database: a job that
    was admitted before the operation closed the way for new ones is seen then.
    """

    database = layout.data / "pandrator.sqlite3"
    if not database.is_file():
        return Counter()
    marks = ",".join("?" for _ in APP_ACTIVE_JOB_STATES)
    run_marks = ",".join("?" for _ in APP_ACTIVE_GENERATION_STATES)
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            _sqlite_rw_uri(database),
            uri=True,
            timeout=_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        connection.execute("BEGIN IMMEDIATE" if final else "BEGIN")
        found = Counter(
            str(kind)
            for kind, keys in connection.execute(
                f"SELECT kind, resource_keys_json FROM jobs WHERE status IN ({marks})",
                tuple(APP_ACTIVE_JOB_STATES),
            )
            if _needs(component_ids, str(kind), keys)
        )
        # A narration between two of its jobs does not say what it needs.
        found["generation.run"] += connection.execute(
            f"""
            SELECT COUNT(*) FROM generation_runs
            WHERE status IN ({run_marks}) AND (
                job_id IS NULL
                OR job_id NOT IN (SELECT id FROM jobs WHERE status IN ({marks}))
            )
            """,
            (*APP_ACTIVE_GENERATION_STATES, *APP_ACTIVE_JOB_STATES),
        ).fetchone()[0]
    except (sqlite3.DatabaseError, OSError) as error:
        raise ManagerError(
            "application_database_unavailable",
            "What Pandrator is working on could not be read from its database.",
            {"database": str(database)},
            503,
        ) from error
    finally:
        if connection is not None:
            connection.close()
    return +found


def waiting_for(work: Counter[str]) -> str:
    """What an operation waits for, in words."""

    named: Counter[tuple[str, str]] = Counter()
    for kind, number in work.items():
        named[_JOBS_IN_WORDS.get(kind, _OTHER_JOBS)] += number
    jobs = ", ".join(
        f"{number} {words[0] if number == 1 else words[1]}"
        for words, number in sorted(named.items(), key=lambda item: (item[0] == _OTHER_JOBS, item))
    )
    return f"Waiting until the running work has finished: {jobs}"


def _active_application_row(connection: sqlite3.Connection):
    job_states = tuple(sorted(APP_ACTIVE_JOB_STATES))
    generation_states = tuple(sorted(APP_ACTIVE_GENERATION_STATES))
    job_placeholders = ",".join("?" for _ in job_states)
    generation_placeholders = ",".join("?" for _ in generation_states)
    job = connection.execute(
        f"""
        SELECT id, kind, status
        FROM jobs
        WHERE status IN ({job_placeholders})
        ORDER BY created_at, id
        LIMIT 1
        """,
        job_states,
    ).fetchone()
    if job is not None:
        return "job", job
    generation = connection.execute(
        f"""
        SELECT id, status
        FROM generation_runs
        WHERE status IN ({generation_placeholders})
        ORDER BY created_at, id
        LIMIT 1
        """,
        generation_states,
    ).fetchone()
    if generation is not None:
        return "generation_run", generation
    return None


def ensure_application_quiescent_for_model_maintenance(
    layout: WorkspaceLayout,
) -> None:
    """Take a short app writer lock and fail if mutable app work exists."""

    application_database = layout.data / "pandrator.sqlite3"
    if not application_database.is_file():
        # A manager can install the app before the app has ever initialized its
        # database.  There is no app transaction to coordinate in that case.
        return

    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            _sqlite_rw_uri(application_database),
            uri=True,
            timeout=_BUSY_TIMEOUT_MS / 1000,
            isolation_level=None,
        )
        connection.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        connection.execute("BEGIN IMMEDIATE")
        active = _active_application_row(connection)
        if active is not None:
            kind, row = active
            if kind == "job":
                identifier = str(row[0])
                status = str(row[2])
                raise ManagerError(
                    "application_busy",
                    "Cannot change audio.cpp models while Pandrator work is active.",
                    {"job_id": identifier, "job_kind": str(row[1]), "status": status},
                    409,
                )
            raise ManagerError(
                "application_busy",
                "Cannot change audio.cpp models while a Pandrator generation is active.",
                {"generation_run_id": str(row[0]), "status": str(row[1])},
                409,
            )
        connection.commit()
    except ManagerError:
        raise
    except (sqlite3.DatabaseError, OSError) as error:
        raise ManagerError(
            "application_database_unavailable",
            "Could not verify Pandrator activity before changing audio.cpp models; refusing to continue.",
            {"database": str(application_database)},
            503,
        ) from error
    finally:
        if connection is not None:
            try:
                connection.rollback()
            except sqlite3.Error:
                pass
            connection.close()
