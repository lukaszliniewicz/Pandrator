"""Side-by-side release activation with database and pointer rollback."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path

from ..context import WorkspaceLayout
from ..control_files import atomic_json as _atomic_json
from ..control_files import durable_replace as _durable_replace
from ..state import ManagerStore
from .trust import VerifiedReleaseManifest


class ReleaseActivationError(RuntimeError):
    pass


def _sqlite_identity_connection(
    connection: sqlite3.Connection,
) -> tuple[int, str | None]:
    pages = int(connection.execute("PRAGMA page_count").fetchone()[0])
    try:
        row = connection.execute(
            "SELECT version_num FROM alembic_version LIMIT 1"
        ).fetchone()
    except sqlite3.DatabaseError:
        row = None
    return pages, (str(row[0]) if row else None)


def _sqlite_file_identity(path: Path) -> tuple[int, str | None]:
    with closing(
        sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro&immutable=1",
            uri=True,
            timeout=5,
        )
    ) as connection:
        return _sqlite_identity_connection(connection)


def _unlink_sqlite_sidecars(path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        try:
            Path(f"{path}{suffix}").unlink(missing_ok=True)
        except OSError:
            pass


def _readable_sqlite_connection(
    source: Path, *, timeout: float = 30
) -> sqlite3.Connection:
    """Open a database for reading, letting SQLite recover a hot journal."""

    uri = source.resolve().as_uri()
    modes = (
        ("rw", "ro")
        if source.with_name(f"{source.name}-journal").is_file()
        else ("ro",)
    )
    for mode in modes:
        try:
            return sqlite3.connect(f"{uri}?mode={mode}", uri=True, timeout=timeout)
        except sqlite3.OperationalError as error:
            code = getattr(error, "sqlite_errorcode", None)
            if mode == "rw" and isinstance(code, int) and (
                code & 0xFF
            ) in {sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN}:
                continue
            raise
    raise AssertionError("unreachable")


def _database_schema_revision(database: Path) -> str | None:
    """The library's schema revision; empty without one, None if unknown."""
    if not database.is_file():
        return ""
    try:
        with closing(
            _readable_sqlite_connection(database, timeout=1)
        ) as connection:
            table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='alembic_version'"
            ).fetchone()
            if table is None:
                return ""
            row = connection.execute(
                "SELECT version_num FROM alembic_version LIMIT 1"
            ).fetchone()
    except (OSError, sqlite3.Error, ValueError):
        return None
    return str(row[0] or "") if row is not None else ""


def _database_upgrade_applied(journal: Mapping[str, object]) -> bool:
    if "database_revision" not in journal:
        return False
    database_value = journal.get("database")
    if not isinstance(database_value, str):
        return False
    before = journal.get("database_revision")
    if not isinstance(before, str):
        return True
    if not Path(database_value).is_file():
        return False
    after = _database_schema_revision(Path(database_value))
    return after is None or after != before


def _snapshot_sqlite(source: Path, destination: Path) -> bool:
    if not source.is_file():
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(f"{destination.name}.part")
    try:
        partial.unlink(missing_ok=True)
        with (
            closing(
                _readable_sqlite_connection(source, timeout=5)
            ) as incoming,
            closing(sqlite3.connect(partial)) as backup,
        ):
            original = _sqlite_identity_connection(incoming)
            incoming.backup(backup)
            copied = _sqlite_identity_connection(backup)
        _unlink_sqlite_sidecars(partial)
        if copied != original:
            raise ReleaseActivationError(
                "The database snapshot does not match the original."
            )
        os.replace(partial, destination)
    except BaseException:
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
        _unlink_sqlite_sidecars(partial)
        raise
    return True


def _restore_sqlite(snapshot: Path, destination: Path) -> None:
    if not snapshot.is_file():
        raise FileNotFoundError(snapshot)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(
        f".{destination.name}.restore-{secrets.token_hex(4)}.tmp"
    )
    try:
        shutil.copy2(snapshot, temporary)
        if temporary.stat().st_size != snapshot.stat().st_size:
            raise ReleaseActivationError("The restored database copy is incomplete.")
        if _sqlite_file_identity(temporary) != _sqlite_file_identity(snapshot):
            raise ReleaseActivationError(
                "The restored database copy does not match its snapshot."
            )
        for suffix in ("-wal", "-shm"):
            Path(f"{destination}{suffix}").unlink(missing_ok=True)
        os.replace(temporary, destination)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        _unlink_sqlite_sidecars(temporary)
        raise
    finally:
        _unlink_sqlite_sidecars(temporary)


class ReleaseSlotManager:
    def __init__(self, layout: WorkspaceLayout, store: ManagerStore) -> None:
        self.layout = layout
        self.store = store

    def _target(self, product: str) -> tuple[Path, Path]:
        if product == "pandrator":
            return self.layout.app_versions, self.layout.root / "app" / "current.json"
        if product == "pandrator-manager":
            return (
                self.layout.manager_versions,
                self.layout.root / "manager" / "current.json",
            )
        raise ValueError(f"Unsupported release product: {product}")

    def activation_journal(
        self,
        operation_id: str,
        product: str,
    ) -> Path:
        if product not in {"pandrator", "pandrator-manager"}:
            raise ValueError(f"Unsupported release product: {product}")
        path = self.layout.staging / operation_id / "release" / f"{product}-activation.json"
        return self.layout.require_within(
            path,
            roots=(self.layout.staging,),
        )

    def prepare_activation(
        self,
        manifest: VerifiedReleaseManifest,
        staged_directory: Path,
        *,
        operation_id: str,
        database: Path | None = None,
    ) -> dict:
        """Move a verified slot and publish its pointer with a crash journal."""

        versions, pointer = self._target(manifest.payload.product)
        staged = self.layout.require_within(
            staged_directory,
            roots=(self.layout.staging,),
        )
        versions.mkdir(parents=True, exist_ok=True)
        destination = versions / manifest.payload.version
        self.layout.require_within(destination, roots=(versions,))
        journal_path = self.activation_journal(
            operation_id,
            manifest.payload.product,
        )
        if journal_path.is_file():
            try:
                journal = json.loads(journal_path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                raise ReleaseActivationError("Release activation journal is invalid.") from error
            expected = {
                "product": manifest.payload.product,
                "version": manifest.payload.version,
                "manifest_digest": manifest.digest,
                "destination": str(destination),
            }
            if not isinstance(journal, dict) or any(
                journal.get(key) != value for key, value in expected.items()
            ):
                raise ReleaseActivationError(
                    "Release activation journal does not match the signed release."
                )
        else:
            if not staged.is_dir():
                raise ReleaseActivationError("Staged release directory is missing.")
            if destination.exists():
                raise ReleaseActivationError("The release version already has a staged slot.")
            try:
                previous = json.loads(pointer.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError, json.JSONDecodeError):
                previous = None
            backup = self.layout.backups / operation_id / "release" / "database.sqlite3"
            database_snapshotted = (
                _snapshot_sqlite(database, backup) if database is not None else False
            )
            journal = {
                "product": manifest.payload.product,
                "version": manifest.payload.version,
                "sequence": manifest.payload.sequence,
                "manifest_digest": manifest.digest,
                "destination": str(destination),
                "pointer": str(pointer),
                "previous_pointer": (previous if isinstance(previous, dict) else None),
                "database": str(database) if database is not None else None,
                "database_backup": str(backup),
                "database_snapshotted": database_snapshotted,
                "database_revision": (
                    _database_schema_revision(database)
                    if database is not None
                    else None
                ),
                "created_slot": True,
            }
            _atomic_json(journal_path, journal)
        if destination.is_dir():
            if staged.exists():
                raise ReleaseActivationError("Both release staging and its destination slot exist.")
        else:
            if not staged.is_dir():
                raise ReleaseActivationError(
                    "Neither release staging nor its destination slot exists."
                )
            _durable_replace(staged, destination)
        _atomic_json(
            pointer,
            {
                "product": manifest.payload.product,
                "version": manifest.payload.version,
                "path": str(destination),
                "manifest_digest": manifest.digest,
                "sequence": manifest.payload.sequence,
                "activated_by": operation_id,
            },
        )
        return dict(journal)

    def _activation_journal_for_rollback(
        self,
        operation_id: str,
        product: str,
        result: dict | None = None,
    ) -> dict | None:
        journal = dict(result or {})
        if not journal:
            path = self.activation_journal(operation_id, product)
            if not path.is_file():
                return None
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError, json.JSONDecodeError) as error:
                raise ReleaseActivationError(
                    "Release activation rollback journal is invalid."
                ) from error
            if not isinstance(loaded, dict):
                raise ReleaseActivationError("Release activation rollback journal is invalid.")
            journal = loaded
        if journal.get("product") != product:
            raise ReleaseActivationError("Release activation rollback journal has another product.")
        return journal

    def activation_keeps_upgrade(
        self,
        *,
        operation_id: str,
        product: str,
        result: dict | None = None,
    ) -> bool:
        """Whether a rollback must leave the release because the upgrade ran."""
        journal = self._activation_journal_for_rollback(operation_id, product, result)
        return journal is not None and _database_upgrade_applied(journal)

    def rollback_activation(
        self,
        *,
        operation_id: str,
        product: str,
        result: dict | None = None,
    ) -> bool:
        journal = self._activation_journal_for_rollback(operation_id, product, result)
        if journal is None:
            return False
        if _database_upgrade_applied(journal):
            # The new release has already changed the library; the old one
            # could not open it, so the release and its database stay.
            return False
        _, pointer = self._target(product)
        previous = journal.get("previous_pointer")
        if isinstance(previous, dict):
            _atomic_json(pointer, previous)
        else:
            try:
                pointer.unlink()
            except FileNotFoundError:
                pass
        database_value = journal.get("database")
        backup_value = journal.get("database_backup")
        if (
            journal.get("database_snapshotted")
            and isinstance(database_value, str)
            and isinstance(backup_value, str)
        ):
            database = Path(database_value).expanduser().resolve(strict=False)
            backup = self.layout.require_within(
                backup_value,
                roots=(self.layout.backups,),
            )
            _restore_sqlite(backup, database)
        if journal.get("created_slot") and isinstance(
            journal.get("destination"),
            str,
        ):
            versions, _ = self._target(product)
            destination = self.layout.require_within(
                journal["destination"],
                roots=(versions,),
            )
            if destination.exists():
                shutil.rmtree(destination)
        return True
