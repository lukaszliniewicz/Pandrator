"""Copy the library into a folder, on another disk for example, while people go on working in it.

A second copy into the same folder takes only what is new, and until it is complete the one before
stays whole: a file that is new lies beside the others, where the old list does not name it; one
that was changed waits in ``incoming``. What an interrupted copy had is written down line by line,
so the next one goes on from there.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from pandrator.runtime import DataPaths
from pandrator.runtime.file_locks import try_lock, unlock
from pandrator.version import PANDRATOR_VERSION

from ..artifacts.project_space import made_from_the_rest
from ..db.database import SCHEMA_HEAD, Database
from ..db.models import AppSetting, SessionRecord, new_id, utcnow
from .contents import (
    CHUNK,
    COPY,
    DATABASE,
    KEYS,
    LIST,
    Contents,
    Entry,
    LibraryCopyError,
    Report,
    Stopped,
    copy_file,
    extended,
    in_words,
    is_preview,
    library_files,
    read_contents,
)

#: The folder the last copy went to, and what came of it.
LAST_BACKUP = "library.backup"
_LIBRARY_ID = "library.id"
_OWN_FOLDER = "Pandrator backup"
_NEXT = "pandrator-library.next.json"
_SO_FAR = "pandrator-library.partial.jsonl"
_INCOMING = "incoming"
_LOCK = ".in-use"
_RESERVE = 256 * 1024**2
_PAGES = 4096


def back_up_library(
    database: Database,
    paths: DataPaths,
    chosen: str,
    *,
    work_only: bool = False,
    keys: bool = False,
    report: Report = lambda stage, done, total: None,
    stop: threading.Event | None = None,
) -> dict[str, Any]:
    """Copy the library into a folder and return what the settings page shows about it.

    ``work_only`` leaves out what can be made again: exports, joined narration, soundtracks and
    previews. ``keys`` takes the file with the keys of the services along.
    """
    folder = backup_folder(paths, chosen)
    _expect_the_last_one(database, folder)
    try:
        folder.mkdir(mode=0o700, exist_ok=True)
        with _alone(folder):
            finish_interrupted(folder)
            contents = _Backup(
                database, paths, folder, work_only, keys, report, stop or threading.Event()
            ).run()
    except OSError as error:
        raise LibraryCopyError(in_words(error, folder)) from error
    result = {
        "folder": str(folder),
        "finished_at": contents.created_at,
        "bytes": contents.bytes,
        "files": len(contents.files),
        "missing": contents.missing,
        "work_only": work_only,
        "keys": keys,
    }
    _remember(database, result)
    return result


def backup_folder(paths: DataPaths, chosen: str) -> Path:
    """The folder itself if it is new, empty or has a backup; otherwise one of its own in it."""
    if not chosen.strip():
        raise LibraryCopyError("Choose a folder for the backup.")
    folder = Path(chosen.strip()).expanduser()
    if not folder.is_absolute():
        raise LibraryCopyError("Give the whole path of the folder, beginning with its disk.")
    folder = folder.resolve()
    if folder.is_dir():
        inside = {entry.name for entry in folder.iterdir()} - {_LOCK}
        if inside and not inside & {LIST, _NEXT, _SO_FAR}:
            folder /= _OWN_FOLDER
    elif not folder.parent.is_dir():
        raise LibraryCopyError(f"There is no folder {folder.parent}. Is its disk connected?")
    if folder.is_relative_to(paths.root):
        raise LibraryCopyError(
            "This folder lies in the library itself. Choose one outside, best on another disk."
        )
    return folder


def _expect_the_last_one(database: Database, folder: Path) -> None:
    """Without its disk, the place where it is usually found can be an empty folder."""
    if any((folder / name).is_file() for name in (LIST, _NEXT, _SO_FAR)):
        return
    with database.immediate_session() as session:
        last = session.get(AppSetting, LAST_BACKUP)
        if last is None or last.value_json.get("folder") != str(folder):
            return
        # Asked again, it starts a new one.
        session.delete(last)
    raise LibraryCopyError(
        f"The backup that was in {folder} is no longer there. Is its disk connected? "
        "If you want a new backup in this place, start it again."
    )


def _remember(database: Database, result: dict[str, Any]) -> None:
    with database.immediate_session() as session:
        row = session.get(AppSetting, LAST_BACKUP)
        if row is None:
            session.add(AppSetting(key=LAST_BACKUP, value_json=result))
        else:
            row.value_json = result


def _library_id(database: Database) -> str:
    with database.immediate_session() as session:
        row = session.get(AppSetting, _LIBRARY_ID)
        if row is None:
            row = AppSetting(key=_LIBRARY_ID, value_json={"id": new_id()})
            session.add(row)
        return str(row.value_json["id"])


@contextmanager
def _alone(folder: Path) -> Iterator[None]:
    """Nobody else may write a backup into this folder meanwhile."""
    lock = os.open(folder / _LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    held = False
    try:
        try:
            held = try_lock(lock)
        except OSError:
            # Some network folders have no locks.
            yield
            return
        if not held:
            raise LibraryCopyError("Another backup is being written into this folder.")
        yield
    finally:
        if held:
            unlock(lock)
        os.close(lock)
        (folder / _LOCK).unlink(missing_ok=True)


def finish_interrupted(folder: Path) -> None:
    """Put the new copy in place of the one before, or go on with that."""
    contents = read_contents(folder / _NEXT)
    if contents is None:
        return
    incoming, copy = folder / _INCOMING, folder / COPY
    top = copy.resolve()
    looked_at: set[Path] = set()

    def in_the_copy(path: Path) -> Path:
        """The path, unless a link among its folders leads out of the backup."""
        if path.parent not in looked_at:
            if not path.parent.resolve().is_relative_to(top):
                raise LibraryCopyError(f"A link in this backup leads out of it: {path.parent}")
            looked_at.add(path.parent)
        return extended(path)

    if incoming.is_dir():
        for directory, _names, files in os.walk(incoming):
            for name in files:
                source = Path(directory, name)
                target = in_the_copy(copy / source.relative_to(incoming))
                target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(extended(source), target)
    gone, contents.remove = contents.remove, []
    contents.write(folder / LIST)
    for name in gone:
        path = in_the_copy(copy / name)
        path.unlink(missing_ok=True)
        _remove_empty(path.parent, copy)
    shutil.rmtree(incoming, ignore_errors=True)
    (folder / _SO_FAR).unlink(missing_ok=True)
    (folder / _NEXT).unlink()


def _remove_empty(folder: Path, top: Path) -> None:
    top = extended(top)
    while folder != top:
        try:
            folder.rmdir()
        except OSError:
            return
        folder = folder.parent


class _Backup:
    def __init__(
        self,
        database: Database,
        paths: DataPaths,
        folder: Path,
        work_only: bool,
        keys: bool,
        report: Report,
        stop: threading.Event,
    ):
        self.database, self.paths, self.folder = database, paths, folder
        self.work_only, self.keys = work_only, keys
        self.report, self.stop = report, stop
        self.library_id = _library_id(database)
        self.before = read_contents(folder / LIST)
        if self.before is not None and self.before.library_id != self.library_id:
            raise LibraryCopyError(
                "This folder has the backup of another library. Choose another folder."
            )
        self.earlier = self.before.files if self.before else {}
        self.so_far = self._read_so_far()
        self.files: dict[str, Entry] = {}
        self.same_file: dict[tuple[int, int], Path] = {}
        self.done = self.total = 0

    def _read_so_far(self) -> dict[str, Entry]:
        found: dict[str, Entry] = {}
        try:
            with (self.folder / _SO_FAR).open(encoding="utf-8") as handle:
                for line in handle:
                    name, *entry = json.loads(line)
                    found[name] = Entry(*entry)
        except FileNotFoundError:
            pass
        except (ValueError, TypeError):
            # The line that was being written. The files after it are copied again.
            pass
        return found

    def run(self) -> Contents:
        self.report("counting", 0, 0)
        self._copy_what_is_new()
        self._copy_database()
        # What came while the others were copied, so that no file of the database's is absent.
        self._copy_what_is_new()
        missing = self._keep_what_is_missing()
        if self.stop.is_set():
            raise Stopped()
        self.report("finishing", self.total, self.total)
        self._clear_incoming()
        with self.database.snapshot_session() as session:
            projects = session.scalar(select(func.count()).select_from(SessionRecord)) or 0
        contents = Contents(
            library_id=self.library_id,
            created_at=utcnow().isoformat(),
            version=PANDRATOR_VERSION,
            schema=SCHEMA_HEAD,
            projects=projects,
            work_only=self.work_only,
            keys=self.keys,
            files=self.files,
            missing=missing,
            remove=sorted({*self.earlier, *self.so_far} - set(self.files)),
        )
        if hasattr(os, "sync"):
            # The list must not reach the disk before the files it names.
            os.sync()
        contents.write(self.folder / _NEXT)
        finish_interrupted(self.folder)
        return contents

    def _copy_what_is_new(self) -> None:
        found = library_files(self.paths, keys=self.keys)
        if self.work_only:
            with self.database.snapshot_session() as session:
                left_out = set(made_from_the_rest(session).values())
            found = {
                name: details
                for name, details in found.items()
                if name not in left_out and not is_preview(name)
            }
        # A file that has gone since the first look has been deleted by somebody.
        self.files = {
            name: entry for name, entry in self.files.items() if name in found or name == DATABASE
        }
        new = []
        for name, details in found.items():
            known = self._known(name, details)
            if known is None:
                new.append((name, details))
            else:
                self.files[name] = known
                self._note_links(name, details)
        size = sum(details.st_size for _name, details in new)
        if DATABASE not in self.files:
            size += self.paths.database.stat().st_size
        free = shutil.disk_usage(self.folder).free
        if free < size + _RESERVE:
            raise LibraryCopyError(
                f"The backup needs {_gigabytes(size + _RESERVE)} more on the disk of "
                f"{self.folder}, and {_gigabytes(free)} are free."
            )
        self.total = self.done + size
        with (self.folder / _SO_FAR).open("a", encoding="utf-8") as notes:
            for name, details in new:
                self._copy(name, details, notes)

    def _known(self, name: str, details: os.stat_result) -> Entry | None:
        """What a copy of this file is listed as, if there is one and it is as large as it says."""
        for entry, place in ((self.so_far.get(name), None), (self.earlier.get(name), COPY)):
            if entry is None or entry[:2] != (details.st_size, details.st_mtime_ns):
                continue
            path = self.folder / place / name if place else self._place(name)
            try:
                if extended(path).stat().st_size == entry.size:
                    return entry
            except OSError:
                continue
        return None

    def _place(self, name: str) -> Path:
        """A file that the list before names has to stay as it is until the end."""
        return self.folder / (_INCOMING if name in self.earlier else COPY) / name

    def _note_links(self, name: str, details: os.stat_result) -> None:
        if details.st_nlink > 1 and details.st_ino:
            in_place = self.earlier.get(name) == self.files[name] and name not in self.so_far
            path = self.folder / COPY / name if in_place else self._place(name)
            self.same_file.setdefault((details.st_dev, details.st_ino), path)

    def _copy(self, name: str, details: os.stat_result, notes: Any) -> None:
        if self.stop.is_set():
            raise Stopped()
        target = self._place(name)
        entry = self._link(name, details, target)
        if entry is None:
            try:
                entry = copy_file(
                    self.paths.root / name,
                    target,
                    stop=self.stop,
                    copied=self._advance,
                    private=name.startswith(KEYS),
                )
            except FileNotFoundError:
                if (self.paths.root / name).exists():
                    # It is the other side that has gone, with its disk.
                    raise
                # Deleted since it was seen.
                self.total -= details.st_size
                return
        self.files[name] = self.so_far[name] = entry
        self._note_links(name, details)
        notes.write(json.dumps([name, *entry]) + "\n")
        notes.flush()

    def _link(self, name: str, details: os.stat_result, target: Path) -> Entry | None:
        """Two names of one file in the library stay two names of one file."""
        other = self.same_file.get((details.st_dev, details.st_ino))
        if other is None or details.st_nlink < 2:
            return None
        listed = other.relative_to(self.folder).as_posix().partition("/")[2]
        entry = self.files.get(listed)
        if entry is None or entry[:2] != (details.st_size, details.st_mtime_ns):
            return None
        target = extended(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.unlink(missing_ok=True)
            os.link(extended(other), target)
        except OSError:
            return None
        self._advance(details.st_size)
        return entry

    def _advance(self, size: int) -> None:
        self.done += size
        self.report("files", self.done, max(self.total, self.done))

    def _copy_database(self) -> None:
        target = self.folder / _INCOMING / DATABASE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        before, size = self.done, self.paths.database.stat().st_size

        def progress(_status: int, remaining: int, pages: int) -> None:
            if self.stop.is_set():
                raise Stopped()
            self.done = before + int(size * (pages - remaining) / max(pages, 1))
            self.report("database", self.done, max(self.total, self.done))

        try:
            with (
                closing(sqlite3.connect(self.paths.database, timeout=30)) as source,
                closing(sqlite3.connect(target)) as copy,
            ):
                # One moment of the library: what others write meanwhile would make it start anew.
                source.execute("BEGIN")
                source.execute("SELECT count(*) FROM sqlite_schema").fetchone()
                source.backup(copy, pages=_PAGES, progress=progress)
        except sqlite3.DatabaseError as error:
            raise LibraryCopyError(f"The database could not be copied: {error}") from error
        digest = hashlib.sha256()
        with target.open("rb+") as handle:
            while chunk := handle.read(CHUNK):
                if self.stop.is_set():
                    raise Stopped()
                digest.update(chunk)
            os.fsync(handle.fileno())
        self.files[DATABASE] = Entry(target.stat().st_size, 0, digest.hexdigest())

    def _keep_what_is_missing(self) -> int:
        """Files that the database names and the library has lost: an earlier copy may have them."""
        with closing(sqlite3.connect(self.folder / _INCOMING / DATABASE)) as copy:
            named = {
                str(path)
                for (path,) in copy.execute(
                    "SELECT relative_path FROM artifacts WHERE state <> 'deleted'"
                )
            }
        if self.work_only:
            with self.database.snapshot_session() as session:
                named -= set(made_from_the_rest(session).values())
        lost = named - set(self.files)
        for name in lost:
            entry = self.earlier.get(name)
            if entry is not None and extended(self.folder / COPY / name).is_file():
                self.files[name] = entry
        return len(lost)

    def _clear_incoming(self) -> None:
        """Whatever waits there goes over the file before it. Remove what is no longer wanted."""
        incoming = self.folder / _INCOMING
        for directory, _names, files in os.walk(incoming):
            for name in files:
                path = Path(directory, name)
                listed = path.relative_to(incoming).as_posix()
                entry = self.files.get(listed)
                if listed != DATABASE and (entry is None or entry != self.so_far.get(listed)):
                    extended(path).unlink()


def _gigabytes(size: int) -> str:
    return f"{size / 1024**3:.1f} GB"
