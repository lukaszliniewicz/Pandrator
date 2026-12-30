"""What belongs to a library, and the list that lies beside a copy of it."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePath
from typing import NamedTuple

from pandrator.runtime import DataPaths
from pandrator.runtime.work_folders import is_work_folder

DATABASE = "pandrator.sqlite3"
FOLDERS = (
    "sessions",
    "artifacts",
    "uploads",
    "voices",
    "sounds",
    "quick-transcriptions",
    "models",
)
FILES = ("migration-web-v1.json",)
KEYS = ("secrets.json", "secrets")
#: Of use only to this installation, or made anew when it is needed. ``test_library_backup.py``
#: fails when the program puts something into its folder that stands in none of these lists.
LEFT_OUT = (
    "tmp",
    "logs",
    "backups",
    "cache",
    "runtime",
    "worker-liveness",
    "audit-pending",
    "restore",
    ".flask-secret",
    "pandrator.startup.json",
    # What versions before 0.10 wrote was taken into the database.
    "migration-web-v1.importing",
    "pandrator_state.sqlite3",
    "Outputs",
    "Pandrator",
    "config.json",
    "global_settings.json",
)
_PREVIEWS = ("artifacts/audio-previews/", "artifacts/tts-previews/", "artifacts/waveforms/")

LIST = "pandrator-library.json"
COPY = "library"
_FORMAT = 1
CHUNK = 4 * 1024**2

#: What is being done, how many bytes of it are done, and how many there are.
Report = Callable[[str, int, int], None]


class LibraryCopyError(RuntimeError):
    """Something a person can do something about, in words for them."""


class Stopped(Exception):
    """Somebody asked for it to stop."""


class Entry(NamedTuple):
    size: int
    modified: int
    sha256: str


@dataclass(slots=True)
class Contents:
    """The list of a copied library. ``modified`` is the time the file had in the library."""

    library_id: str
    created_at: str
    version: str
    schema: str
    projects: int
    work_only: bool
    keys: bool
    files: dict[str, Entry]
    #: Named in the database, but gone from the library.
    missing: int = 0
    #: Files of the copy before this one, to be removed once this one is complete.
    remove: list[str] = field(default_factory=list)

    @property
    def bytes(self) -> int:
        return sum(entry.size for entry in self.files.values())

    def write(self, path: Path) -> None:
        part = path.with_name(f"{path.name}.part")
        with part.open("w", encoding="utf-8") as handle:
            json.dump({"format": _FORMAT, **asdict(self)}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(part, path)


def read_contents(path: Path) -> Contents | None:
    """The list of a copy, or None where there is none."""
    try:
        with extended(path).open(encoding="utf-8") as handle:
            stored = json.load(handle)
        if stored.pop("format") > _FORMAT:
            raise LibraryCopyError(
                "This backup was made by a newer Pandrator. Update Pandrator, then try again."
            )
        files = {name: Entry(*entry) for name, entry in stored.pop("files").items()}
        contents = Contents(files=files, **stored)
        if not all(map(_belongs_to_a_library, (*contents.files, *contents.remove))):
            raise ValueError("The list names something that no library has.")
        return contents
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise LibraryCopyError(f"The list of this backup, {path}, cannot be read.") from error


def _belongs_to_a_library(name: str) -> bool:
    """Whether this is a name that a backup writes: a file below one of the library's folders."""
    path = PurePath(name)
    return (
        not path.is_absolute()
        and not path.drive
        and ".." not in path.parts
        and path.parts[:1] in {(top,) for top in (DATABASE, *FOLDERS, *FILES, *KEYS)}
    )


def extended(path: Path) -> Path:
    """The path as Windows accepts it beyond 260 characters."""
    text = str(path)
    if sys.platform != "win32" or len(text) < 240 or text.startswith("\\\\"):
        return path
    return Path(f"\\\\?\\{text}")


def library_files(paths: DataPaths, *, keys: bool) -> dict[str, os.stat_result]:
    """The files of the library beside its database, by their path in it."""
    found: dict[str, os.stat_result] = {}
    for name in (*FOLDERS, *FILES, *(KEYS if keys else ())):
        # A person may have put one of these folders on another disk and linked it.
        top = paths.root / name
        if top.is_dir():
            for path in _files_below(top):
                try:
                    details = extended(path).stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                found[path.relative_to(paths.root).as_posix()] = details
        elif top.is_file():
            found[name] = top.stat()
    return found


def _files_below(folder: Path) -> Iterator[Path]:
    for directory, names, files in os.walk(folder):
        names[:] = [name for name in names if not is_work_folder(name)]
        for name in files:
            path = Path(directory, name)
            if not path.is_symlink():
                yield path


def is_preview(path: str) -> bool:
    return path.startswith(_PREVIEWS)


def copy_file(
    source: Path,
    target: Path,
    *,
    stop: threading.Event,
    copied: Callable[[int], None],
    private: bool = False,
) -> Entry:
    """Copy one file and hash it on the way. Under its name there is only ever the whole of it."""
    target = extended(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.parent / ".part"
    digest = hashlib.sha256()
    size = 0
    try:
        with extended(source).open("rb") as incoming:
            details = os.fstat(incoming.fileno())
            with part.open("wb") as outgoing:
                while chunk := incoming.read(CHUNK):
                    if stop.is_set():
                        raise Stopped()
                    outgoing.write(chunk)
                    digest.update(chunk)
                    size += len(chunk)
                    copied(len(chunk))
                if sys.platform == "win32":
                    # There is no os.sync() for all of them at the end.
                    outgoing.flush()
                    os.fsync(outgoing.fileno())
        os.chmod(part, 0o600 if private else details.st_mode & 0o777)
        os.utime(part, ns=(details.st_mtime_ns, details.st_mtime_ns))
        os.replace(part, target)
    except BaseException:
        with suppress(OSError):
            part.unlink(missing_ok=True)
        raise
    return Entry(size, details.st_mtime_ns, digest.hexdigest())


def in_words(error: OSError, folder: Path) -> str:
    if error.errno == errno.ENOSPC:
        return f"The disk of {folder} is full."
    if error.errno == errno.EFBIG:
        return (
            f"The disk of {folder} cannot hold files this large, as with FAT32. Use one with "
            "exFAT, NTFS or a file system of Linux."
        )
    return f"{error.strerror or error}: {error.filename or folder}"
