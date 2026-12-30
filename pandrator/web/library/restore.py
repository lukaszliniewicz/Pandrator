"""Put a backup in place of the present library.

First the backup is copied into ``restore`` and every file is checked, while people go on working.
At the next start, before anything is open, the folders change places: that is a matter of names,
takes no time, and goes on where it was if it is interrupted. The library that was there stays
beside the new one until somebody deletes it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import threading
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select, update

from pandrator.runtime import DataPaths

from ..artifacts.artifacts import ArtifactService
from ..artifacts.project_space import made_from_the_rest
from ..db.database import Database, is_sqlite_busy, revision_known
from ..db.models import (
    AppSetting,
    Artifact,
    GenerationRun,
    Job,
    SessionRecord,
    SourceAsset,
    utcnow,
)
from ..jobs.jobs import JobQueue
from ..settings.trash_policy import trash_days
from .backup import LAST_BACKUP, finish_interrupted
from .contents import (
    COPY,
    DATABASE,
    FILES,
    FOLDERS,
    KEYS,
    LIST,
    Contents,
    LibraryCopyError,
    Report,
    Stopped,
    copy_file,
    extended,
    in_words,
    read_contents,
)

logger = logging.getLogger(__name__)

_FOLDER = "restore"
_READY = "ready.json"
_PLACED = "placed.json"
_REPLACED = re.compile(r"replaced-\d{8}-\d{6}")
_RESERVE = 1024**3
_ENDED = ("succeeded", "failed", "canceled")


def look_at_backup(chosen: str) -> tuple[Path, Contents]:
    """The backup in a folder, or in the folder that Pandrator made in it."""
    folder = Path(chosen.strip()).expanduser()
    if not chosen.strip() or not folder.is_absolute():
        raise LibraryCopyError("Give the whole path of the folder with the backup.")
    for place in (folder, folder / "Pandrator backup"):
        try:
            finish_interrupted(place)
            contents = read_contents(place / LIST)
        except OSError as error:
            raise LibraryCopyError(in_words(error, place)) from error
        if contents is not None:
            if not revision_known(contents.schema):
                raise LibraryCopyError(
                    f"This backup was made by Pandrator {contents.version}, which is newer than "
                    "this one. Update Pandrator, then try again."
                )
            return place, contents
    raise LibraryCopyError(f"There is no complete backup of Pandrator in {folder}.")


def about(folder: Path, contents: Contents) -> dict[str, Any]:
    return {
        "folder": str(folder),
        "created_at": contents.created_at,
        "version": contents.version,
        "projects": contents.projects,
        "bytes": contents.bytes,
        "files": len(contents.files),
        "missing": contents.missing,
        "work_only": contents.work_only,
        "keys": contents.keys,
    }


def prepare_restore(
    paths: DataPaths,
    chosen: str,
    *,
    report: Report = lambda stage, done, total: None,
    stop: threading.Event | None = None,
) -> dict[str, Any]:
    """Copy a backup beside the library and check it. The next start puts it in place."""
    stop = stop or threading.Event()
    report("counting", 0, 0)
    folder, contents = look_at_backup(chosen)
    if folder.is_relative_to(paths.root):
        raise LibraryCopyError("This folder lies in the library itself.")
    staging = paths.root / _FOLDER
    if (staging / _PLACED).exists():
        raise LibraryCopyError("A restored library is still being opened. Restart Pandrator.")
    give_up_restore(paths)
    try:
        free = shutil.disk_usage(paths.root).free
        if free < contents.bytes + _RESERVE:
            raise LibraryCopyError(
                f"The backup needs {(contents.bytes + _RESERVE) / 1024**3:.1f} GB on the disk of "
                f"the library, and {free / 1024**3:.1f} GB are free. The present library stays "
                "beside it until you delete it."
            )
        staging.mkdir(mode=0o700)
        _copy_checked(folder / COPY, staging / COPY, contents, report, stop)
        entry = {**about(folder, contents), "error": None}
        _write(staging / _READY, entry)
    except OSError as error:
        shutil.rmtree(staging, ignore_errors=True)
        raise LibraryCopyError(in_words(error, Path(error.filename or folder))) from error
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return entry


def _copy_checked(
    source: Path, target: Path, contents: Contents, report: Report, stop: threading.Event
) -> None:
    done, total = 0, contents.bytes
    same_file: dict[tuple[int, int], Path] = {}

    def advance(size: int) -> None:
        nonlocal done
        done += size
        report("files", done, total)

    for name, entry in contents.files.items():
        if stop.is_set():
            raise Stopped()
        path = source / name
        try:
            details = extended(path).stat()
        except FileNotFoundError:
            raise LibraryCopyError(f"The backup is incomplete: {name} is not in it.") from None
        file = (details.st_dev, details.st_ino)
        if details.st_nlink > 1 and details.st_ino and file in same_file:
            new = extended(target / name)
            new.parent.mkdir(parents=True, exist_ok=True)
            os.link(extended(same_file[file]), new)
            advance(details.st_size)
            continue
        copy = copy_file(
            path, target / name, stop=stop, copied=advance, private=name.startswith(KEYS)
        )
        if (copy.size, copy.sha256) != (entry.size, entry.sha256):
            raise LibraryCopyError(f"The backup is damaged: {name} is not as it was saved.")
        if details.st_nlink > 1:
            same_file[file] = target / name
    if not (target / DATABASE).is_file():
        raise LibraryCopyError("The backup is incomplete: it has no database.")


def waiting_restore(paths: DataPaths) -> dict[str, Any] | None:
    """The backup that takes its place at the next start."""
    return _read(paths.root / _FOLDER / _READY)


def give_up_restore(paths: DataPaths) -> None:
    staging = paths.root / _FOLDER
    if (staging / _PLACED).exists():
        return
    # Without this file, the next start does not touch the rest.
    (staging / _READY).unlink(missing_ok=True)
    shutil.rmtree(staging, ignore_errors=True)


def put_in_place(paths: DataPaths) -> bool:
    """Exchange the library for the one that waits. Nothing may have the library open.

    What cannot be done now is tried again at the next start, and the reason is kept.
    """
    staging = paths.root / _FOLDER
    ready = _read(staging / _READY)
    if ready is None:
        return False
    if "aside" not in ready:
        if is_open(paths.database):
            ready["error"] = "Another program still had the library open."
            _write(staging / _READY, ready)
            logger.warning("The restore waits: the library is open in another program")
            return False
        names = [f"{DATABASE}{end}" for end in ("", "-wal", "-shm")]
        names += [*FOLDERS, *FILES, *(KEYS if ready["keys"] else ())]
        # Written down before the first move: afterwards nobody can tell the old from the new.
        ready["present"] = [name for name in names if (paths.root / name).exists()]
        ready["new"] = [name for name in names if (staging / COPY / name).exists()]
        ready["aside"] = f"replaced-{utcnow():%Y%m%d-%H%M%S}"
        _write(staging / _READY, ready)
    aside = paths.root / ready["aside"]
    aside.mkdir(mode=0o700, exist_ok=True)
    for name in dict.fromkeys((*ready["present"], *ready["new"])):
        present, before, new = paths.root / name, aside / name, staging / COPY / name
        if name in ready["present"] and not before.exists():
            os.replace(present, before)
        if name in ready["new"] and new.exists():
            if present.is_dir():
                # An empty folder, made by the start that goes on with this.
                present.rmdir()
            os.replace(new, present)
    paths.ensure()
    os.replace(staging / _READY, staging / _PLACED)
    logger.info(
        "The library of %s is in place; the one before is in %s", ready["created_at"], aside
    )
    return True


def is_open(database: Path) -> bool:
    """Whether a program has it open. If none has, everything is in the one file afterwards."""
    if not database.is_file():
        return False
    try:
        with closing(sqlite3.connect(database, timeout=5, isolation_level=None)) as connection:
            mode = connection.execute("PRAGMA journal_mode = DELETE").fetchone()
            return str(mode[0]).lower() == "wal"
    except sqlite3.Error as error:
        # A damaged one is why somebody restores another.
        return is_sqlite_busy(error)


def settle_restored_library(database: Database, paths: DataPaths) -> bool:
    """After the first opening: nothing that was under way in it goes on by itself."""
    staging = paths.root / _FOLDER
    placed = _read(staging / _PLACED)
    if placed is None:
        return False
    now = utcnow()
    queue = JobQueue(database)
    with database.immediate_session() as session:
        # Each of them could ask a paid service again for what may long be finished.
        for job_id in session.scalars(select(Job.id).where(Job.status.not_in(_ENDED))).all():
            try:
                queue.request_cancel_in_session(session, job_id)
            except ValueError as error:
                logger.info("The job %s goes on: %s", job_id, error)
        session.execute(
            update(GenerationRun)
            .where(GenerationRun.resume_source_on_completion.is_(True))
            .values(resume_source_on_completion=False)
        )
        _keep_the_trash(session, now)
        last = session.get(AppSetting, LAST_BACKUP)
        if last is not None:
            session.delete(last)
    if placed["work_only"]:
        _retire_what_was_left_out(database, paths)
    shutil.rmtree(staging, ignore_errors=True)
    (staging / _PLACED).unlink(missing_ok=True)
    return True


def _keep_the_trash(session: Any, now: Any) -> None:
    """The days in the trash begin again, or the first hour would delete what is old in it."""
    days = trash_days(session)
    if days is None:
        return
    after = now + timedelta(days=days)
    session.execute(
        update(SessionRecord)
        .where(SessionRecord.purge_after.is_not(None))
        .values(purge_after=after)
    )
    for source in session.scalars(select(SourceAsset).where(SourceAsset.state == "trashed")):
        if "purge_after" in (source.metadata_json or {}):
            source.metadata_json = {**source.metadata_json, "purge_after": after.isoformat()}


def _retire_what_was_left_out(database: Database, paths: DataPaths) -> None:
    artifacts = ArtifactService(database, paths)
    with database.snapshot_session() as session:
        absent = {
            artifact_id
            for artifact_id, path in made_from_the_rest(session).items()
            if not (paths.root / path).is_file()
        }
        projects = {
            artifact_id: str(project)
            for artifact_id, project in session.execute(select(Artifact.id, Artifact.session_id))
            if artifact_id in absent
        }
    for artifact_id, project in projects.items():
        try:
            artifacts.remove_output(project, artifact_id)
        except (KeyError, ValueError, OSError):
            with database.immediate_session() as session:
                artifact = session.get(Artifact, artifact_id)
                if artifact is not None:
                    artifact.state = "deleted"
                    artifact.updated_at = utcnow()


def replaced_libraries(paths: DataPaths) -> list[str]:
    """The folders of the libraries that a restore has put aside."""
    return [
        folder.name
        for folder in sorted(paths.root.glob("replaced-*"))
        if _REPLACED.fullmatch(folder.name) and folder.is_dir()
    ]


def size_of(folder: Path) -> int:
    total = 0
    for directory, _names, files in os.walk(folder):
        for name in files:
            try:
                total += extended(Path(directory, name)).stat(follow_symlinks=False).st_size
            except OSError:
                continue
    return total


def delete_replaced(paths: DataPaths, name: str) -> None:
    folder = paths.root / name
    if not _REPLACED.fullmatch(name) or not folder.is_dir() or folder.is_symlink():
        raise KeyError(name)
    if (paths.root / _FOLDER / _PLACED).exists() or name == (waiting_restore(paths) or {}).get(
        "aside"
    ):
        raise LibraryCopyError("The restored library has not been opened yet.")
    shutil.rmtree(folder)


def _read(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _write(path: Path, content: dict[str, Any]) -> None:
    part = path.with_name(f"{path.name}.part")
    with part.open("w", encoding="utf-8") as handle:
        json.dump(content, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(part, path)
