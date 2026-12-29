"""Conservative reconciliation of mutable data embedded in legacy installs.

Legacy Qt-era workspaces mixed source trees, environments, configuration,
databases, models, voices, and outputs.  The manager copies known mutable
paths into the dedicated data root while the application is stopped.  It
never overwrites an existing destination and never deletes a legacy source;
component removal or whole-product uninstall happens only after this task has
completed.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import stat
import tempfile
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .context import WorkspaceLayout
from .control_files import is_link_or_junction
from .errors import ManagerError

LEGACY_DATA_PATHS: tuple[tuple[str, str], ...] = (
    ("Outputs", "Outputs"),
    ("voices", "voices"),
    ("models", "models"),
    ("rvc_models", "models/rvc"),
    ("sessions", "sessions"),
    ("artifacts", "artifacts"),
    ("uploads", "uploads"),
    ("pandrator_state.sqlite3", "pandrator_state.sqlite3"),
    ("pandrator.sqlite3", "pandrator.sqlite3"),
    ("global_settings.json", "global_settings.json"),
    ("config.json", "config.json"),
    ("secrets.json", "secrets.json"),
    (".flask-secret", ".flask-secret"),
    ("migration-web-v1.json", "migration-web-v1.json"),
    ("tts_voices", "tts_voices"),
    ("pandrator_settings.json", "pandrator_settings.json"),
    ("xtts2_api/xtts_models", "models/xtts"),
)
# Folders inside a listed source that are downloaded again on demand, so they
# are not worth copying: the stock XTTS v2 model is about 2 GB.
LEGACY_DATA_EXCLUDED_NAMES: dict[str, frozenset[str]] = {
    "xtts2_api/xtts_models": frozenset(
        {"tts_models--multilingual--multi-dataset--xtts_v2"}
    ),
}
LEGACY_DATA_TOP_LEVEL_NAMES = frozenset(
    Path(source).parts[0] for source, _destination in LEGACY_DATA_PATHS
)
_SQLITE_NAMES = frozenset(
    {"pandrator_state.sqlite3", "pandrator.sqlite3"}
)


@dataclass(frozen=True, slots=True)
class LegacyDataItem:
    source: Path
    destination: Path
    origin: str
    relative_name: str
    size_bytes: int
    file_count: int
    revision_digest: str


@dataclass(frozen=True, slots=True)
class LegacyDataInventory:
    items: tuple[LegacyDataItem, ...]
    size_bytes: int
    file_count: int
    revision_digest: str
    links: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "size_bytes": self.size_bytes,
            "file_count": self.file_count,
            "revision_digest": self.revision_digest,
            "items": [
                {
                    "source": str(item.source),
                    "destination": str(item.destination),
                    "origin": item.origin,
                    "relative_name": item.relative_name,
                    "size_bytes": item.size_bytes,
                    "file_count": item.file_count,
                    "revision_digest": item.revision_digest,
                }
                for item in self.items
            ],
        }
        if self.links:
            result["links"] = list(self.links)
        return result


def _file_fingerprint(path: Path, relative: str) -> tuple[str, int]:
    try:
        metadata = path.stat(follow_symlinks=False)
    except OSError as error:
        raise ManagerError(
            "legacy_data_inspection_failed",
            "A legacy data file could not be inspected.",
            {
                "path": str(path),
                "error_type": type(error).__name__,
            },
            409,
        ) from error
    return (
        f"{relative}\0{metadata.st_size}\0{metadata.st_mtime_ns}\0"
        f"{metadata.st_ctime_ns}\0{stat_mode(metadata.st_mode)}\n",
        metadata.st_size,
    )


def _link_fingerprint(path: Path, relative: str) -> tuple[str, int]:
    try:
        size = path.lstat().st_size
    except OSError:
        size = 0
    digest = hashlib.sha256(f"link:{path}".encode("utf-8", errors="surrogatepass"))
    return (
        f"{relative}\0link\0{digest.hexdigest()}\n",
        size,
    )


def stat_mode(value: int) -> int:
    """Retain only portable type and user permission bits in revisions."""

    return value & 0o170700


@dataclass(frozen=True, slots=True)
class _LegacyFile:
    source: Path
    relative: Path
    fingerprint: str
    size: int
    skipped_link: bool = False


def _resolved(path: Path) -> Path:
    """Where a path leads; a link that only leads back to itself stays as it is."""

    try:
        return path.resolve(strict=False)
    except (OSError, RuntimeError):
        return path.absolute()


def _real_folders(root: Path) -> set[Path]:
    """Resolved real folders under ``root``, without descending into links."""

    folders = {root.resolve(strict=False)}
    for directory, names, _filenames in os.walk(root, followlinks=False):
        folders.add(Path(directory).resolve(strict=False))
        names[:] = [
            name
            for name in names
            if not is_link_or_junction(Path(directory) / name)
        ]
    return folders


def _iter_item_files(
    layout: WorkspaceLayout,
    item: LegacyDataItem,
    links: list[str] | None = None,
) -> Iterator[_LegacyFile]:
    """Yield the files one inventory item contributes, at their link's place.

    A link whose target lies inside the workspace but outside the data folder
    is followed, because a removal may take its target with it.  Resolved real
    folders already walked for the item guard against loops and against a
    second copy of a folder inside the item.  A file that is a link is copied
    as a file.  Links to outside the workspace or into the data folder are
    listed and left in place.
    """

    def followable(target: Path, owner: Path) -> bool:
        return (
            target.exists()
            and layout.contains(layout.root, target)
            and not layout.contains(layout.data, target)
            and not layout.contains(target, layout.data)
            and not layout.contains(target, layout.root)
            and not layout.contains(target, owner)
        )

    source = item.source
    item_root = _resolved(source)
    if is_link_or_junction(source):
        if links is not None:
            links.append(str(source))
        target = _resolved(source)
        if not followable(target, _resolved(source.parent)):
            fingerprint, size = _link_fingerprint(source, "")
            yield _LegacyFile(source, Path(), fingerprint, size, True)
            return
        if target.is_file():
            fingerprint, size = _file_fingerprint(target, source.name)
            yield _LegacyFile(source, Path(), fingerprint, size)
            return
        root = target
        real_folders = _real_folders(root)
    elif source.is_file():
        fingerprint, size = _file_fingerprint(source, source.name)
        yield _LegacyFile(source, Path(), fingerprint, size)
        return
    elif not source.is_dir():
        return
    else:
        root = source
        real_folders = _real_folders(root)

    seen_folders: set[Path] = set()
    excluded = LEGACY_DATA_EXCLUDED_NAMES.get(item.relative_name, frozenset())
    stack: list[tuple[Path, Path, bool]] = [(root, Path(), True)]
    while stack:
        folder, relative, is_item_root = stack.pop()
        if layout.contains(layout.data, folder):
            continue
        try:
            names = sorted(os.listdir(folder))
        except OSError as error:
            raise ManagerError(
                "legacy_data_inspection_failed",
                "A legacy data folder could not be inspected.",
                {
                    "path": str(folder),
                    "error_type": type(error).__name__,
                },
                409,
            ) from error
        deferred: list[tuple[Path, Path, bool]] = []
        for name in names:
            path = folder / name
            child_relative = relative / name
            child_fingerprint_name = child_relative.as_posix()
            if is_link_or_junction(path):
                if links is not None:
                    links.append(str(path))
                if is_item_root and name in excluded:
                    continue
                link_target = _resolved(path)
                if (
                    not followable(link_target, root)
                    or layout.contains(link_target, item_root)
                ):
                    fingerprint, size = _link_fingerprint(path, child_fingerprint_name)
                    yield _LegacyFile(path, child_relative, fingerprint, size, True)
                    continue
                if link_target.is_file():
                    fingerprint, size = _file_fingerprint(
                        link_target, child_fingerprint_name
                    )
                    yield _LegacyFile(path, child_relative, fingerprint, size)
                    continue
                if link_target.is_dir():
                    if link_target in seen_folders or link_target in real_folders:
                        continue
                    seen_folders.add(link_target)
                    deferred.append((link_target, child_relative, False))
                continue
            if path.is_dir():
                if is_item_root and name in excluded:
                    continue
                resolved = _resolved(path)
                if layout.contains(layout.data, resolved) or resolved in seen_folders:
                    continue
                seen_folders.add(resolved)
                deferred.append((path, child_relative, False))
                continue
            if path.is_file():
                fingerprint, size = _file_fingerprint(path, child_fingerprint_name)
                yield _LegacyFile(path, child_relative, fingerprint, size)
        stack.extend(reversed(deferred))


def legacy_data_inventory(layout: WorkspaceLayout) -> LegacyDataInventory:
    """Discover workspace-local legacy data without changing the host."""

    roots = (
        ("workspace", layout.root),
        ("repository", layout.root / "Pandrator"),
    )
    items: list[LegacyDataItem] = []
    links: list[str] = []
    seen_sources: set[Path] = set()
    for origin, source_root in roots:
        for source_name, destination_name in LEGACY_DATA_PATHS:
            source = source_root / source_name
            if not os.path.lexists(source):
                continue
            resolved = _resolved(source)
            linked = is_link_or_junction(source)
            if not linked and not layout.contains(layout.root, resolved):
                # The folder it lies in is a link that leads out of here.
                links.append(str(source_root))
                continue
            if not linked and resolved in seen_sources:
                continue
            if (
                resolved == layout.data.resolve(strict=False)
                or layout.contains(layout.data, resolved)
            ):
                continue
            destination = (
                layout.data / Path(destination_name)
            ).resolve(strict=False)
            if not layout.contains(layout.data, destination):
                raise ManagerError(
                    "unsafe_legacy_data",
                    "A legacy data destination escapes the data root.",
                    {"path": str(destination)},
                    500,
                )
            entry = LegacyDataItem(
                source=source,
                destination=destination,
                origin=origin,
                relative_name=source_name,
                size_bytes=0,
                file_count=0,
                revision_digest="",
            )
            size_bytes = 0
            file_count = 0
            revision = hashlib.sha256()
            for found in _iter_item_files(layout, entry, links):
                size_bytes += found.size
                file_count += 1
                revision.update(
                    found.fingerprint.encode("utf-8", errors="surrogatepass")
                )
            items.append(
                LegacyDataItem(
                    source=source,
                    destination=destination,
                    origin=origin,
                    relative_name=source_name,
                    size_bytes=size_bytes,
                    file_count=file_count,
                    revision_digest=revision.hexdigest(),
                )
            )
            if not linked:
                seen_sources.add(resolved)
    inventory_revision = hashlib.sha256()
    for item in items:
        inventory_revision.update(
            (
                f"{item.source}\0{item.destination}\0{item.size_bytes}\0"
                f"{item.file_count}\0{item.revision_digest}\n"
            ).encode("utf-8", errors="surrogatepass")
        )
    return LegacyDataInventory(
        items=tuple(items),
        size_bytes=sum(item.size_bytes for item in items),
        file_count=sum(item.file_count for item in items),
        revision_digest=inventory_revision.hexdigest(),
        links=tuple(sorted(set(links))),
    )


def _digest(path: Path) -> str:
    value = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            value.update(chunk)
    return value.hexdigest()


def _same_file(first: Path, second: Path) -> bool:
    try:
        first_stat = first.stat()
        second_stat = second.stat()
    except OSError:
        return False
    return (
        first_stat.st_size == second_stat.st_size
        and _digest(first) == _digest(second)
    )


def _same_size(first: Path, second: Path) -> bool:
    try:
        return first.stat().st_size == second.stat().st_size
    except OSError:
        return False


def _back_up_sqlite(source_uri: str, destination: Path) -> None:
    # sqlite3.Connection's context manager commits or rolls back but does
    # not close the handle.  Explicit closing is required before the
    # atomic replace on Windows.
    with (
        closing(sqlite3.connect(source_uri, uri=True, timeout=30)) as source_db,
        closing(sqlite3.connect(destination)) as destination_db,
    ):
        source_db.backup(destination_db)
        check = destination_db.execute("PRAGMA quick_check").fetchone()
        if check is None or str(check[0]) != "ok":
            raise sqlite3.DatabaseError("copied database failed PRAGMA quick_check")


def _copy_sqlite(source: Path, destination: Path) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=destination.parent,
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        temporary.unlink()
        resolved = source.resolve(strict=True)
        try:
            _back_up_sqlite(resolved.as_uri() + "?mode=ro", temporary)
        except sqlite3.OperationalError:
            # A program that ended in the middle of a change left its journal.
            # SQLite undoes the change when it opens the database for writing:
            # that happens in a copy, the original stays as it is.
            journal = Path(f"{resolved}-journal")
            if not journal.is_file():
                raise
            with tempfile.TemporaryDirectory(
                prefix=f".{destination.name}.", dir=destination.parent
            ) as folder:
                copy = Path(folder) / resolved.name
                shutil.copyfile(resolved, copy)
                shutil.copyfile(journal, Path(f"{copy}-journal"))
                temporary.unlink(missing_ok=True)
                _back_up_sqlite(copy.as_uri(), temporary)
        # SQLite makes its copy readable for every account on the computer. A
        # library that was protected against writing is used from here on.
        temporary.chmod(
            stat.S_IMODE(resolved.stat().st_mode) | stat.S_IRUSR | stat.S_IWUSR
        )
        os.replace(temporary, destination)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.name in _SQLITE_NAMES:
        _copy_sqlite(source, destination)
        return
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=destination.parent,
    )
    temporary = Path(temporary_name)
    try:
        with (
            source.open("rb") as source_handle,
            os.fdopen(descriptor, "wb") as destination_handle,
        ):
            shutil.copyfileobj(
                source_handle,
                destination_handle,
                length=1024 * 1024,
            )
            destination_handle.flush()
            os.fsync(destination_handle.fileno())
        if not _same_file(source, temporary):
            raise RuntimeError(
                f"Legacy data copy verification failed: {source}"
            )
        os.replace(temporary, destination)
        shutil.copystat(
            source,
            destination,
            follow_symlinks=not is_link_or_junction(source),
        )
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


def _conflict_destination(
    layout: WorkspaceLayout,
    item: LegacyDataItem,
    relative: Path,
    source: Path,
) -> Path:
    base = (
        layout.data
        / "legacy-conflicts"
        / item.origin
        / item.relative_name
        / relative
    ).resolve(strict=False)
    if not layout.contains(layout.data, base):
        raise ManagerError(
            "unsafe_legacy_data",
            "A legacy conflict destination escapes the data root.",
            {"path": str(base)},
            500,
        )
    if not base.exists():
        return base
    if base.is_file() and _same_file(source, base):
        return base
    digest = _digest(source)[:12]
    return base.with_name(f"{base.name}.legacy-{digest}")


def _item_files(
    item: LegacyDataItem,
    layout: WorkspaceLayout,
) -> list[tuple[Path, Path]]:
    """The (source, relative) files one inventory item copies."""

    return [
        (found.source, found.relative)
        for found in _iter_item_files(layout, item)
        if not found.skipped_link
    ]


def legacy_item_copied(
    layout: WorkspaceLayout,
    item: LegacyDataItem,
    *,
    compare_contents: bool = True,
) -> bool:
    """True when every file of ``item`` already has an equal copy in ``layout.data``.

    A file that changed after the first import has its copy among the
    conflicts. A link in the data folder that leads out of it is no copy.
    With ``compare_contents`` false only the sizes are compared, so a plan
    can estimate space without reading the files.
    """

    same = _same_file if compare_contents else _same_size
    for source, relative in _item_files(item, layout):
        copy = item.destination if item.source.is_file() else item.destination / relative
        kept_paths = [copy.resolve(strict=False)]
        if compare_contents:
            kept_paths.append(
                _conflict_destination(layout, item, relative, source).resolve(
                    strict=False
                )
            )
        else:
            base = (
                layout.data
                / "legacy-conflicts"
                / item.origin
                / item.relative_name
                / relative
            )
            prefix = base.name + ".legacy-"
            try:
                siblings = list(base.parent.iterdir())
            except OSError:
                siblings = []
            kept_paths.append(base.resolve(strict=False))
            kept_paths.extend(
                candidate.resolve(strict=False)
                for candidate in siblings
                if candidate.name.startswith(prefix)
            )
        if not any(
            layout.contains(layout.data, kept) and kept.is_file() and same(source, kept)
            for kept in kept_paths
        ):
            return False
    return True


def reconcile_legacy_data(
    layout: WorkspaceLayout,
    *,
    inventory: LegacyDataInventory | None = None,
) -> dict[str, Any]:
    """Copy known legacy data into ``layout.data`` without overwrites."""

    selected = inventory or legacy_data_inventory(layout)
    layout.data.mkdir(parents=True, exist_ok=True)
    created: list[str] = []
    preserved: list[str] = []
    conflicts: list[dict[str, str]] = []
    links: list[str] = list(selected.links)
    try:
        for item in selected.items:
            for found in _iter_item_files(layout, item, links):
                if found.skipped_link:
                    continue
                source, relative = found.source, found.relative
                destination = (
                    item.destination
                    if item.source.is_file()
                    else item.destination / relative
                )
                destination = destination.resolve(strict=False)
                if not layout.contains(layout.data, destination):
                    raise ManagerError(
                        "unsafe_legacy_data",
                        "A legacy data copy destination escapes the data root.",
                        {"path": str(destination)},
                        500,
                    )
                if destination.exists():
                    if destination.is_file() and _same_file(
                        source,
                        destination,
                    ):
                        preserved.append(str(destination))
                        continue
                    conflict = _conflict_destination(
                        layout,
                        item,
                        relative,
                        source,
                    )
                    if conflict.exists() and _same_file(source, conflict):
                        preserved.append(str(conflict))
                        continue
                    _copy_file(source, conflict)
                    created.append(str(conflict))
                    conflicts.append(
                        {
                            "source": str(source),
                            "existing": str(destination),
                            "preserved_as": str(conflict),
                        }
                    )
                    continue
                _copy_file(source, destination)
                created.append(str(destination))
        result: dict[str, Any] = {
            "created": created,
            "preserved": preserved,
            "conflicts": conflicts,
            "source_bytes": selected.size_bytes,
            "source_files": selected.file_count,
            "sources_retained": True,
        }
        if links:
            result["links"] = sorted(set(links))
        return result
    except Exception:
        rollback_legacy_data(layout, {"created": created})
        raise


def rollback_legacy_data(
    layout: WorkspaceLayout,
    result: dict[str, Any],
) -> None:
    """Remove only paths created by the current reconciliation attempt."""

    data = layout.data.resolve(strict=False)
    parents: set[Path] = set()
    for raw in reversed(list(result.get("created") or [])):
        path = Path(str(raw)).resolve(strict=False)
        if not layout.contains(data, path):
            raise ManagerError(
                "unsafe_legacy_data",
                "Legacy data rollback encountered a path outside the data root.",
                {"path": str(path)},
                500,
            )
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except PermissionError:
            # Windows does not delete a copy that is as read-only as its original.
            path.chmod(stat.S_IRUSR | stat.S_IWUSR)
            path.unlink()
        parents.update(path.parents)
    for parent in sorted(
        (path for path in parents if path != data and layout.contains(data, path)),
        key=lambda path: len(path.parts),
        reverse=True,
    ):
        try:
            parent.rmdir()
        except OSError:
            pass
