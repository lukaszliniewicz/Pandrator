"""Bounded, resumable chunk uploads suitable for Waitress request buffering."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import shutil
import stat
import threading
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, timedelta
from pathlib import Path
from typing import IO

from sqlalchemy import select
from sqlalchemy.orm import Session
from werkzeug.utils import secure_filename

from pandrator.runtime import DataPaths

from ..access.contracts import ProjectAction
from ..access.upload_policy import (
    require_upload_creation_access,
    require_upload_lookup_workspace,
    require_upload_maintenance_access,
)
from ..db.database import Database
from ..db.models import UploadSessionRecord, utcnow
from ..http.change_feed import note_changed_session
from ..ownership.upload_identity import (
    upload_creation_ownership,
    upload_ownership,
    validate_upload_result,
)
from ..sources.source_library import SourceLibraryService
from .artifacts import ArtifactService
from .media_types import media_type
from .upload_activity import (
    InsufficientStorage,
    UploadBusy,
    require_writable_upload_owner,
    upload_activity,
)

DEFAULT_CHUNK_SIZE = 8 * 1024 * 1024
MAX_CHUNK_SIZE = 16 * 1024 * 1024
DEFAULT_MAX_UPLOAD_SIZE = 100 * 1024 * 1024 * 1024
# What an upload must leave free for the database and running jobs.
UPLOAD_FREE_SPACE_MARGIN = 256 * 1024 * 1024
UPLOAD_LIFETIME = timedelta(hours=24)
_ASSEMBLED_NAME = "assembled.part"
UPLOAD_STEM_MAX_BYTES = 100
_UPLOAD_SUFFIX = re.compile(r"[A-Za-z0-9]{1,16}")
_UPLOAD_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_UPLOAD_UUID_PREFIX = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}-"
)
_RESERVED_UPLOAD_STEMS = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³"),
    }
)

logger = logging.getLogger(__name__)


def upload_display_name(original: str) -> str:
    """Return a client-facing base name without paths or control characters."""
    name = str(original or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = _UPLOAD_CONTROL.sub("", name).strip()
    return name if name not in {"", ".", ".."} else "upload"


def safe_upload_filename(original: str) -> str:
    """Return a bounded ASCII file name with the original's safe suffix."""
    display = upload_display_name(original)
    suffix = ""
    stem_source = display
    dot = display.rfind(".")
    if dot > 0:
        candidate = display[dot + 1 :]
        if _UPLOAD_SUFFIX.fullmatch(candidate):
            suffix = f".{candidate}"
            stem_source = display[:dot]
    stem = secure_filename(stem_source) or "upload"
    stem = stem.encode("utf-8")[:UPLOAD_STEM_MAX_BYTES].decode("utf-8", "ignore")
    stem = stem.rstrip("._-") or "upload"
    if stem.upper() in _RESERVED_UPLOAD_STEMS:
        stem = "upload"
    return f"{stem}{suffix}"


def strip_upload_uuid_prefix(filename: str) -> str:
    """Remove one storage UUID prefix left by an earlier export or import."""
    return _UPLOAD_UUID_PREFIX.sub("", filename, count=1)


@dataclass(frozen=True, slots=True)
class _OwnedUploadDirectory:
    path: Path
    device: int
    inode: int


def cleanup_initialized_directories(directories: list[_OwnedUploadDirectory]) -> None:
    """Remove only directories created by this initialization attempt."""
    for owned in directories:
        try:
            visible = owned.path.lstat()
            if (visible.st_dev, visible.st_ino) == (owned.device, owned.inode):
                shutil.rmtree(owned.path)
        except FileNotFoundError:
            pass
        except Exception:
            logger.warning("Could not remove failed upload directory %s", owned.path, exc_info=True)


def managed_upload_directory(paths: DataPaths, upload_id: str, relative: str) -> Path:
    """Accept only the upload's canonical directory, without following symlinks."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", upload_id):
        raise ValueError("Upload ID is not a safe directory name.")
    directory = paths.temporary / "uploads" / upload_id
    expected = directory.relative_to(paths.root).as_posix()
    if relative != expected:
        raise ValueError("Upload temporary path is not its canonical directory.")
    current = paths.root
    for part in Path(relative).parts:
        current /= part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise ValueError("Upload temporary path contains a symlink or non-directory.")
    return directory


def _regular_upload_file(path: Path) -> Path:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return path
    if not stat.S_ISREG(mode):
        raise ValueError("Upload contains a symlink or nonregular file.")
    return path


def _require_free_space(directory: Path, size_bytes: int) -> None:
    free = shutil.disk_usage(directory).free
    needed = size_bytes + UPLOAD_FREE_SPACE_MARGIN
    if needed > free:
        raise InsufficientStorage(
            f"There is not enough free space for this file. It needs {_size(needed)} "
            f"and only {_size(free)} is free. Free some space and try again."
        )


def _size(value: int) -> str:
    if value >= 1024**3:
        return f"{value / 1024**3:.1f} GB"
    return f"{math.ceil(value / 1024**2)} MB"


def _chunk_length(record: UploadSessionRecord, index: int) -> int:
    if index < record.chunk_count - 1:
        return record.chunk_size
    return record.size_bytes - record.chunk_size * (record.chunk_count - 1)


def _part_path(directory: Path, index: int) -> Path:
    return _regular_upload_file(directory / f"{index:08d}.part")


class _ChunksLost(ValueError):
    """Chunks that were received are no longer on disk and must be sent again."""

    def __init__(self, indexes: list[int]):
        super().__init__(f"Upload is incomplete; missing {len(indexes)} chunk(s).")
        self.indexes = indexes


def _join_parts(directory: Path, record: UploadSessionRecord) -> str:
    """Join the chunks into one file, using no more space than the file itself.

    A part is deleted once its bytes are on disk in the joined file, so a join
    that was interrupted goes on from there: each chunk is taken from the joined
    file when its checksum is right, and from its part otherwise.
    """
    received = record.received_json or {}
    # Earlier versions joined under a new name each time and kept the parts.
    for stale in directory.glob("assembled-*.part"):
        stale.unlink(missing_ok=True)
    assembled = _regular_upload_file(directory / _ASSEMBLED_NAME)
    digest = hashlib.sha256()

    def is_joined(output: IO[bytes], index: int) -> bytes | None:
        """The chunk as the joined file holds it, where it holds it whole."""
        length = _chunk_length(record, index)
        output.seek(index * record.chunk_size)
        joined = output.read(length)
        whole = len(joined) == length and hashlib.sha256(joined).hexdigest() == received.get(
            str(index)
        )
        return joined if whole else None

    def lost_from(output: IO[bytes], start: int) -> list[int]:
        return [
            index
            for index in range(start, record.chunk_count)
            if not _part_path(directory, index).exists() and is_joined(output, index) is None
        ]

    with assembled.open("r+b" if assembled.exists() else "x+b") as output:
        for index in range(record.chunk_count):
            part = _part_path(directory, index)
            data = is_joined(output, index)
            if data is None:
                # Checked before it is written: the chunks after this one may
                # be in the joined file only.
                if not part.exists():
                    raise _ChunksLost(lost_from(output, index))
                data = part.read_bytes()
                if len(data) != _chunk_length(record, index) or hashlib.sha256(
                    data
                ).hexdigest() != received.get(str(index)):
                    part.unlink()
                    raise _ChunksLost(lost_from(output, index))
                output.seek(index * record.chunk_size)
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            digest.update(data)
            # Windows may hold the part open for a moment; it goes with the folder.
            with suppress(PermissionError):
                part.unlink(missing_ok=True)
        output.seek(record.size_bytes)
        output.truncate()
    return digest.hexdigest()


class _PartsReader:
    """Read a fully received upload as one file, without joining it on disk."""

    def __init__(self, directory: Path, record: UploadSessionRecord):
        self._directory = directory
        self._chunk_size = record.chunk_size
        self._size = record.size_bytes
        self._position = 0

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        base = {os.SEEK_SET: 0, os.SEEK_CUR: self._position, os.SEEK_END: self._size}[whence]
        self._position = base + offset
        return self._position

    def tell(self) -> int:
        return self._position

    def read(self, size: int) -> bytes:
        remaining = self._size - self._position
        if size <= 0 or remaining <= 0:
            return b""
        index, offset = divmod(self._position, self._chunk_size)
        with _part_path(self._directory, index).open("rb") as part:
            part.seek(offset)
            data = part.read(min(size, remaining, self._chunk_size - offset))
        self._position += len(data)
        return data


@dataclass(frozen=True, slots=True)
class ReceivedFile:
    filename: str
    stream: _PartsReader


class ChunkUploadService:
    def __init__(
        self,
        database: Database,
        paths: DataPaths,
        artifacts: ArtifactService,
        sources: SourceLibraryService,
    ):
        self.database = database
        self.paths = paths
        self.artifacts = artifacts
        self.sources = sources
        self._lock = threading.RLock()

    def initialize(
        self,
        *,
        filename: str,
        size_bytes: int,
        mime_type: str | None = None,
        session_id: str | None = None,
        attach_to_session: bool = True,
        workspace_id: str | None = None,
        expected_hash: str | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_size: int = DEFAULT_MAX_UPLOAD_SIZE,
    ) -> dict:
        created_directories: list[_OwnedUploadDirectory] = []
        try:
            with self._lock, self.database.immediate_session() as session:
                record = self.initialize_in_session(
                    session,
                    filename=filename,
                    size_bytes=size_bytes,
                    mime_type=mime_type,
                    session_id=session_id,
                    attach_to_session=attach_to_session,
                    workspace_id=workspace_id,
                    expected_hash=expected_hash,
                    chunk_size=chunk_size,
                    max_size=max_size,
                    created_directories=created_directories,
                )
                result = self.status_payload(record)
        except Exception:
            cleanup_initialized_directories(created_directories)
            raise
        return result

    def initialize_in_session(
        self,
        db_session: Session,
        *,
        filename: str,
        size_bytes: int,
        mime_type: str | None = None,
        session_id: str | None = None,
        attach_to_session: bool = True,
        workspace_id: str | None = None,
        expected_hash: str | None = None,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        max_size: int = DEFAULT_MAX_UPLOAD_SIZE,
        upload_id: str | None = None,
        created_directories: list[_OwnedUploadDirectory] | None = None,
    ) -> UploadSessionRecord:
        if type(attach_to_session) is not bool or (not attach_to_session and session_id is None):
            raise ValueError(
                "Staged uploads require an explicit session and a strict boolean flag."
            )
        display_name = upload_display_name(filename)
        size_bytes = int(size_bytes)
        chunk_size = max(1024 * 1024, min(int(chunk_size), MAX_CHUNK_SIZE))
        if size_bytes <= 0 or size_bytes > max_size:
            raise ValueError(f"Upload size must be between 1 byte and {max_size} bytes.")
        if expected_hash and (
            len(expected_hash) != 64
            or any(char not in "0123456789abcdefABCDEF" for char in expected_hash)
        ):
            raise ValueError("Expected SHA-256 is invalid.")
        upload_id = str(upload_id or uuid.uuid4())
        ownership = require_upload_creation_access(
            db_session, session_id=session_id, workspace_id=workspace_id
        )
        if not attach_to_session and ownership.project_id is None:
            raise ValueError("Staged uploads require an existing project.")
        self._writable_owner(db_session, session_id)
        _require_free_space(self.paths.root, size_bytes)
        relative = (
            (self.paths.temporary / "uploads" / upload_id).relative_to(self.paths.root).as_posix()
        )
        directory = managed_upload_directory(self.paths, upload_id, relative)
        directory.mkdir(parents=True, exist_ok=False)
        visible = directory.lstat()
        owned = _OwnedUploadDirectory(directory, visible.st_dev, visible.st_ino)
        if created_directories is not None:
            created_directories.append(owned)
        try:
            record = UploadSessionRecord(
                id=upload_id,
                session_id=session_id,
                attach_to_session=attach_to_session,
                workspace_id=ownership.workspace_id,
                project_id=ownership.project_id,
                filename=display_name,
                mime_type=mime_type,
                size_bytes=size_bytes,
                chunk_size=chunk_size,
                chunk_count=math.ceil(size_bytes / chunk_size),
                received_json={},
                expected_hash=expected_hash.lower() if expected_hash else None,
                temporary_relative_path=relative,
                expires_at=utcnow() + UPLOAD_LIFETIME,
            )
            db_session.add(record)
            db_session.flush()
        except Exception:
            cleanup_initialized_directories([owned])
            raise
        return record

    @staticmethod
    def _writable_owner(session: Session, session_id: str | None) -> None:
        require_writable_upload_owner(session, session_id)

    @staticmethod
    def _selected_workspace(session: Session, workspace_id: str | None) -> str:
        return upload_creation_ownership(session, workspace_id=workspace_id).workspace_id

    @classmethod
    def _scoped_record(
        cls,
        session: Session,
        upload_id: str,
        *,
        workspace_id: str | None,
        validate_result: bool = False,
        action: ProjectAction = ProjectAction.READ,
    ) -> UploadSessionRecord:
        selected_workspace_id = require_upload_lookup_workspace(
            session, upload_id, action, workspace_id=workspace_id
        )
        if selected_workspace_id is None:
            selected_workspace_id = cls._selected_workspace(session, workspace_id)
        with session.no_autoflush:
            record = session.scalar(
                select(UploadSessionRecord)
                .where(
                    UploadSessionRecord.id == upload_id,
                    UploadSessionRecord.workspace_id == selected_workspace_id,
                )
                .limit(1)
            )
            if record is None:
                raise KeyError(upload_id)
            upload_ownership(session, record, workspace_id=selected_workspace_id)
            if validate_result:
                validate_upload_result(session, record, workspace_id=selected_workspace_id)
        return record

    @classmethod
    def _maintenance_record(cls, session: Session, upload_id: str) -> UploadSessionRecord | None:
        with session.no_autoflush:
            record = session.get(UploadSessionRecord, upload_id)
            if record is not None:
                upload_ownership(session, record, allow_archived=True)
        return record

    def _current(
        self,
        session: Session,
        upload_id: str,
        *,
        workspace_id: str | None = None,
        replay: bool = False,
    ) -> UploadSessionRecord:
        record = self._scoped_record(
            session, upload_id, workspace_id=workspace_id, action=ProjectAction.EDIT
        )
        self._writable_owner(session, record.session_id)
        if replay and record.state == "completed":
            validate_upload_result(session, record, workspace_id=record.workspace_id)
            return record
        expires_at = record.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        if record.state != "open" or expires_at <= utcnow():
            raise ValueError("Upload is not open.")
        return record

    def _record(
        self,
        upload_id: str,
        *,
        workspace_id: str | None = None,
        validate_result: bool = False,
        action: ProjectAction = ProjectAction.READ,
    ) -> UploadSessionRecord:
        with self.database.session() as session:
            record = self._scoped_record(
                session,
                upload_id,
                workspace_id=workspace_id,
                validate_result=validate_result,
                action=action,
            )
            session.expunge(record)
            return record

    def status(self, upload_id: str, *, workspace_id: str | None = None) -> dict:
        record = self._record(upload_id, workspace_id=workspace_id, validate_result=True)
        return self.status_payload(record)

    @staticmethod
    def status_payload(record: UploadSessionRecord) -> dict:
        # SQLite gives the time back without its zone, and a browser would read it as local.
        expires_at = record.expires_at
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=UTC)
        return {
            "id": record.id,
            "session_id": record.session_id,
            "filename": record.filename,
            "mime_type": record.mime_type,
            "size_bytes": record.size_bytes,
            "chunk_size": record.chunk_size,
            "chunk_count": record.chunk_count,
            "received": sorted(int(index) for index in (record.received_json or {})),
            "state": record.state,
            "result": dict(record.result_json or {}) or None,
            "expires_at": expires_at.isoformat(),
        }

    @staticmethod
    def _same_owner(initial: UploadSessionRecord, current: UploadSessionRecord) -> None:
        if (
            current.workspace_id != initial.workspace_id
            or current.project_id != initial.project_id
            or current.attach_to_session != initial.attach_to_session
            or current.session_id != initial.session_id
            or current.temporary_relative_path != initial.temporary_relative_path
        ):
            raise ValueError("Upload ownership or temporary path changed.")

    def _locked_record(
        self,
        initial: UploadSessionRecord,
        *,
        workspace_id: str | None = None,
        replay: bool = False,
    ) -> UploadSessionRecord:
        with self.database.session() as session:
            current = self._current(
                session,
                initial.id,
                workspace_id=workspace_id,
                replay=replay,
            )
            self._same_owner(initial, current)
            session.expunge(current)
            return current

    def write_chunk(
        self,
        upload_id: str,
        index: int,
        stream: IO[bytes],
        *,
        supplied_hash: str | None = None,
        workspace_id: str | None = None,
    ) -> dict:
        initial = self._record(upload_id, workspace_id=workspace_id, action=ProjectAction.EDIT)
        with upload_activity(self.paths, session_id=initial.session_id, upload_id=upload_id):
            record = self._locked_record(initial, workspace_id=workspace_id)
            index = int(index)
            if index < 0 or index >= record.chunk_count:
                raise ValueError("Chunk index is outside the upload.")
            expected_size = _chunk_length(record, index)
            directory = managed_upload_directory(
                self.paths, record.id, record.temporary_relative_path
            )
            destination = _regular_upload_file(directory / f"{index:08d}.part")
            temporary = directory / f"{index:08d}-{uuid.uuid4()}.tmp"
            digest = hashlib.sha256()
            written = 0
            try:
                # The potentially slow request stream never holds a SQLite writer.
                with temporary.open("xb") as output:
                    while chunk := stream.read(1024 * 1024):
                        written += len(chunk)
                        if written > expected_size:
                            raise ValueError("Chunk is larger than expected.")
                        output.write(chunk)
                        digest.update(chunk)
                if written != expected_size:
                    raise ValueError(
                        f"Chunk size mismatch: expected {expected_size}, received {written}."
                    )
                actual_hash = digest.hexdigest()
                if supplied_hash and supplied_hash.lower() != actual_hash:
                    raise ValueError("Chunk SHA-256 mismatch.")
                with self.database.immediate_session() as session:
                    current = self._current(session, upload_id, workspace_id=workspace_id)
                    self._same_owner(record, current)
                    managed_upload_directory(
                        self.paths, current.id, current.temporary_relative_path
                    )
                    _regular_upload_file(destination)
                    os.replace(temporary, destination)
                    received = dict(current.received_json or {})
                    received[str(index)] = actual_hash
                    current.received_json = received
                    current.updated_at = utcnow()
                    # An upload that is still being sent does not expire.
                    current.expires_at = utcnow() + UPLOAD_LIFETIME
                return {"index": index, "size_bytes": written, "sha256": actual_hash}
            finally:
                temporary.unlink(missing_ok=True)

    def complete(self, upload_id: str, *, workspace_id: str | None = None) -> dict:
        initial = self._record(upload_id, workspace_id=workspace_id, action=ProjectAction.EDIT)
        with upload_activity(self.paths, session_id=initial.session_id, upload_id=upload_id):
            record = self._locked_record(initial, workspace_id=workspace_id, replay=True)
            if record.state == "completed":
                if record.result_json:
                    return dict(record.result_json)
                raise ValueError("The completed upload has no replayable result.")
            received = record.received_json or {}
            missing = [index for index in range(record.chunk_count) if str(index) not in received]
            if missing:
                raise ValueError(f"Upload is incomplete; missing {len(missing)} chunk(s).")
            directory = managed_upload_directory(
                self.paths, record.id, record.temporary_relative_path
            )
            assembled = directory / _ASSEMBLED_NAME
            safe_name = safe_upload_filename(record.filename)
            # Named after the upload, so that an interrupted publication is found again.
            destination = self._destination(record)
            size = record.size_bytes
            cover_path = None
            try:
                if destination.exists() and not assembled.exists():
                    os.replace(destination, assembled)
                actual_hash = _join_parts(directory, record)
                if record.expected_hash and record.expected_hash != actual_hash:
                    assembled.unlink(missing_ok=True)
                    self._forget_chunks(upload_id, range(record.chunk_count), workspace_id)
                    raise ValueError("Assembled upload SHA-256 mismatch.")
                from pandrator.logic.text_reading import validate_text_source

                text_read = validate_text_source(assembled, record.filename)
                epub_metadata = {}
                cover_path = None
                if safe_name.lower().endswith(".epub"):
                    from .epub_source_metadata import prepare_epub_book_metadata

                    epub_metadata, cover_path = prepare_epub_book_metadata(assembled, self.paths)
                prepared = replace(
                    self.artifacts.prepare_registration(assembled, calculate_hash=False),
                    relative_path=destination.relative_to(self.paths.root).as_posix(),
                    mime_type=media_type(destination.name),
                )
                with self.database.immediate_session() as session:
                    current = self._current(session, upload_id, workspace_id=workspace_id)
                    self._same_owner(record, current)
                    managed_upload_directory(
                        self.paths, current.id, current.temporary_relative_path
                    )
                    os.replace(assembled, destination)
                    artifact = self.artifacts.register_in_session(
                        session,
                        destination,
                        kind="source",
                        role="upload",
                        workspace_id=current.workspace_id,
                        project_id=current.project_id,
                        session_id=current.session_id,
                        calculate_hash=False,
                        metadata={
                            "original_filename": current.filename,
                            "upload_id": current.id,
                            **text_read.report,
                        },
                        _prepared=prepared,
                    )
                    artifact.content_hash = actual_hash
                    if epub_metadata:
                        from .epub_source_metadata import attach_prepared_epub_metadata

                        attach_prepared_epub_metadata(
                            session, self.artifacts, artifact, epub_metadata, cover_path
                        )
                    asset = self.sources.ensure_for_artifact_in_session(
                        session,
                        artifact.id,
                        display_name=current.filename,
                        kind=Path(safe_name).suffix.lower().lstrip(".") or "file",
                        workspace_id=current.workspace_id,
                    )
                    attachment = (
                        self.sources.attach(current.session_id, asset.id, db_session=session)
                        if current.session_id and current.attach_to_session
                        else None
                    )
                    result = {
                        "upload_id": upload_id,
                        "artifact_id": artifact.id,
                        "source_asset_id": asset.id,
                        "attachment": attachment,
                        "filename": current.filename,
                        "size_bytes": size,
                        "sha256": actual_hash,
                    }
                    current.state = "completed"
                    current.result_json = result
                    current.updated_at = utcnow()
            except _ChunksLost as lost:
                self._forget_chunks(upload_id, lost.indexes, workspace_id)
                raise
            except Exception:
                if cover_path is not None:
                    cover_path.unlink(missing_ok=True)
                # The joined file is now the only copy: keep it for another attempt.
                if destination.exists():
                    os.replace(destination, assembled)
                raise
            note_changed_session(record.session_id)
            # Registration has committed. Cleanup failures must preserve its artifact.
            with self.database.session() as session:
                try:
                    current = self._maintenance_record(session, upload_id)
                except (KeyError, ValueError):
                    return result
                if current is None:
                    return result
                self._same_owner(record, current)
                if current.state != "completed":
                    return result
                directory = managed_upload_directory(
                    self.paths, current.id, current.temporary_relative_path
                )
            shutil.rmtree(directory, ignore_errors=True)
            return result

    def _destination(self, record: UploadSessionRecord) -> Path:
        return self.paths.uploads / f"{record.id}-{safe_upload_filename(record.filename)}"

    def _discard_files(self, record: UploadSessionRecord, directory: Path) -> None:
        """Remove what an upload that will never be completed left on disk."""
        if directory.exists():
            shutil.rmtree(directory)
        # Only an interrupted completion leaves a file here before it commits.
        self._destination(record).unlink(missing_ok=True)

    def _forget_chunks(self, upload_id: str, indexes, workspace_id: str | None) -> None:
        with self.database.immediate_session() as session:
            current = self._current(session, upload_id, workspace_id=workspace_id)
            lost = {str(index) for index in indexes}
            current.received_json = {
                key: value
                for key, value in (current.received_json or {}).items()
                if key not in lost
            }
            current.updated_at = utcnow()

    @contextmanager
    def received_files(
        self, upload_ids: list[str], *, workspace_id: str | None = None
    ) -> Iterator[list[ReceivedFile]]:
        """Hold uploads whose chunks have all arrived, to be read where they are.

        For files that belong to no project and are handed on to a service, not
        kept: they are never completed. Cancel them once they have been used.
        """
        if len(set(upload_ids)) != len(upload_ids):
            raise ValueError("Each upload may be given only once.")
        with ExitStack() as held:
            files = []
            for upload_id in upload_ids:
                initial = self._record(
                    upload_id, workspace_id=workspace_id, action=ProjectAction.EDIT
                )
                if initial.session_id is not None:
                    raise ValueError("Start these uploads without a project.")
                held.enter_context(upload_activity(self.paths, upload_id=upload_id))
                record = self._locked_record(initial, workspace_id=workspace_id)
                directory = managed_upload_directory(
                    self.paths, record.id, record.temporary_relative_path
                )
                received = record.received_json or {}
                # A part of the wrong length is as lost as an absent one. Its
                # contents are not read for this: a model is gigabytes.
                missing = [
                    index
                    for index in range(record.chunk_count)
                    if str(index) not in received
                    or not _part_path(directory, index).exists()
                    or _part_path(directory, index).stat().st_size != _chunk_length(record, index)
                ]
                if missing:
                    # So that the status asks for them again.
                    self._forget_chunks(upload_id, missing, workspace_id)
                    raise _ChunksLost(missing)
                reader = _PartsReader(directory, record)
                if record.expected_hash:
                    digest = hashlib.sha256()
                    while data := reader.read(1024 * 1024):
                        digest.update(data)
                    if digest.hexdigest() != record.expected_hash:
                        self._forget_chunks(upload_id, range(record.chunk_count), workspace_id)
                        raise ValueError("Assembled upload SHA-256 mismatch.")
                    reader.seek(0)
                files.append(ReceivedFile(record.filename, reader))
            yield files

    def cancel(self, upload_id: str, *, workspace_id: str | None = None) -> None:
        initial = self._record(upload_id, workspace_id=workspace_id, action=ProjectAction.EDIT)
        with upload_activity(self.paths, session_id=initial.session_id, upload_id=upload_id):
            record = self._locked_record(initial, workspace_id=workspace_id)
            directory = managed_upload_directory(
                self.paths, record.id, record.temporary_relative_path
            )
            self._discard_files(record, directory)
            with self.database.immediate_session() as session:
                current = self._current(session, upload_id, workspace_id=workspace_id)
                self._same_owner(record, current)
                current.state = "canceled"
                current.updated_at = utcnow()

    def cleanup_expired(self) -> int:
        removed = 0
        with self.database.session() as session:
            require_upload_maintenance_access(session)
            identifiers = list(
                session.scalars(
                    select(UploadSessionRecord.id).where(
                        UploadSessionRecord.expires_at <= utcnow(),
                        UploadSessionRecord.state == "open",
                    )
                ).all()
            )
        for identifier in identifiers:
            try:
                with self.database.session() as session:
                    initial = self._maintenance_record(session, identifier)
                    if initial is None:
                        continue
                    session.expunge(initial)
                with upload_activity(
                    self.paths, session_id=initial.session_id, upload_id=identifier
                ):
                    with self.database.session() as session:
                        current = self._maintenance_record(session, identifier)
                        if current is None or current.state != "open":
                            continue
                        self._same_owner(initial, current)
                        self._writable_owner(session, current.session_id)
                        expires_at = current.expires_at
                        if expires_at.tzinfo is None:
                            expires_at = expires_at.replace(tzinfo=UTC)
                        if expires_at > utcnow():
                            continue
                        directory = managed_upload_directory(
                            self.paths, current.id, current.temporary_relative_path
                        )
                    self._discard_files(initial, directory)
                    with self.database.immediate_session() as session:
                        current = self._maintenance_record(session, identifier)
                        if current is None or current.state != "open":
                            continue
                        self._same_owner(initial, current)
                        self._writable_owner(session, current.session_id)
                        current.state = "expired"
                        current.updated_at = utcnow()
                    removed += 1
            except (KeyError, UploadBusy):
                continue
            except ValueError:
                # Trashed owners remain retryable through their purge journal.
                continue
        return removed
