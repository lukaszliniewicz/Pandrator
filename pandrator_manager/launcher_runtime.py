"""Backend runtime selection, native launcher validation and command construction."""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
import stat
import sys
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import psutil
from packaging.version import InvalidVersion, Version

from ._version import __version__
from .auth import protect_path
from .context import WorkspaceLayout
from .control_files import atomic_json, is_link_or_junction
from .errors import ManagerError
from .file_lock import FileLock
from .tray_lifecycle import process_is_workspace_tray

LAUNCHER_METADATA_NAME = "launcher.json"

# A launcher moved aside because it was still running when it was replaced.
_REPLACED_SUFFIX = ".old"

LAUNCHER_SCHEMA_VERSION = 1

MAXIMUM_LAUNCHER_BYTES = 512 * 1024 * 1024

_LAUNCHER_LOCK_SECONDS = 60.0
# The one who starts the Manager waits thirty seconds for it to answer.
_REFRESH_LOCK_SECONDS = 2.0

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LauncherRuntime:
    """A runtime that can survive the operation it coordinates."""

    mode: Literal["native_launcher", "python"]
    executable: Path
    sha256: str | None = None
    version: str | None = None


def current_runtime_executable() -> Path:
    """Return the invocation path without dereferencing a virtualenv symlink."""

    return Path(os.path.abspath(os.path.expanduser(sys.executable)))


def launcher_filename() -> str:
    return "pandrator-manager-launcher.exe" if os.name == "nt" else "pandrator-manager-launcher"


def stable_launcher_path(layout: WorkspaceLayout) -> Path:
    return layout.bin / launcher_filename()


def launcher_metadata_path(layout: WorkspaceLayout) -> Path:
    return layout.bin / LAUNCHER_METADATA_NAME


def _require_real_directory(path: Path, *, create: bool = False) -> Path:
    if create and not os.path.lexists(path):
        path.mkdir(parents=True, mode=0o700)
    if not os.path.lexists(path) or is_link_or_junction(path) or not path.is_dir():
        raise ManagerError(
            "unsafe_stable_launcher",
            "The stable launcher directory is missing or redirected.",
            {"path": str(path)},
            409,
        )
    lexical = Path(os.path.abspath(os.fspath(path)))
    if path.resolve(strict=True) != lexical:
        raise ManagerError(
            "unsafe_stable_launcher",
            "The stable launcher directory resolves unexpectedly.",
            {"path": str(path)},
            409,
        )
    return path


def _require_regular_file(path: Path, *, description: str) -> None:
    if not os.path.lexists(path) or is_link_or_junction(path) or not path.is_file():
        raise ManagerError(
            "unsafe_stable_launcher",
            f"The {description} is not a regular file.",
            {"path": str(path)},
            409,
        )


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _protect_executable(path: Path) -> None:
    if os.name == "nt":
        protect_path(path)
        return
    path.chmod(stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)


def installed_launcher(
    layout: WorkspaceLayout,
    *,
    strict: bool = False,
) -> LauncherRuntime | None:
    """Return the installed launcher only when its local manifest matches."""

    executable = stable_launcher_path(layout)
    metadata = launcher_metadata_path(layout)
    if not os.path.lexists(executable) and (not strict or not os.path.lexists(metadata)):
        return None
    try:
        _require_real_directory(layout.bin)
        _require_regular_file(
            executable,
            description="stable launcher executable",
        )
        _require_regular_file(
            metadata,
            description="stable launcher metadata",
        )
        raw = json.loads(metadata.read_text(encoding="utf-8"))
        if (
            not isinstance(raw, dict)
            or raw.get("schema_version") != LAUNCHER_SCHEMA_VERSION
            or raw.get("filename") != executable.name
            or not isinstance(raw.get("sha256"), str)
            or len(raw["sha256"]) != 64
            or any(character not in "0123456789abcdef" for character in raw["sha256"])
            or not isinstance(raw.get("size_bytes"), int)
            or raw["size_bytes"] <= 0
            or raw["size_bytes"] > MAXIMUM_LAUNCHER_BYTES
        ):
            raise ValueError("launcher metadata is invalid")
        metadata_workspace = raw.get("workspace")
        if metadata_workspace is not None and (
            not isinstance(metadata_workspace, str)
            or Path(metadata_workspace).expanduser().resolve(strict=False) != layout.workspace
        ):
            raise ValueError("launcher workspace does not match metadata")
        if executable.stat().st_size != raw["size_bytes"]:
            raise ValueError("launcher size does not match metadata")
        digest = _sha256(executable)
        if digest != raw["sha256"]:
            raise ValueError("launcher digest does not match metadata")
        if os.name != "nt" and not os.access(executable, os.X_OK):
            raise ValueError("launcher is not executable")
        return LauncherRuntime(
            mode="native_launcher",
            executable=executable.resolve(strict=True),
            sha256=digest,
            version=str(raw.get("manager_version") or "") or None,
        )
    except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
        if strict:
            raise ManagerError(
                "invalid_stable_launcher",
                "The installed stable launcher failed validation.",
                {
                    "path": str(executable),
                    "reason": str(error),
                },
                409,
            ) from error
        return None


def _discard_replaced_launchers(destination: Path) -> None:
    """Delete launchers set aside earlier; one that still runs stays."""

    for leftover in destination.parent.glob(f".{destination.name}.*{_REPLACED_SUFFIX}"):
        try:
            leftover.unlink()
        except OSError:
            continue


def _replace_launcher(staged: Path, destination: Path) -> None:
    """Put ``staged`` in place of the launcher, even while that one runs.

    Windows refuses to overwrite a program that is running, and the tray and a
    newly installed Manager run from this very file. It lets the file be
    renamed, so the running one moves aside and is deleted by a later install.
    """

    try:
        os.replace(staged, destination)
        return
    except PermissionError:
        if not destination.exists():
            raise
    aside = destination.with_name(f".{destination.name}.{uuid.uuid4().hex}{_REPLACED_SUFFIX}")
    os.replace(destination, aside)
    try:
        os.replace(staged, destination)
    except BaseException:
        # Unlike replace, rename refuses on Windows when another setup has put
        # its launcher there meanwhile. That one stays.
        with contextlib.suppress(FileExistsError):
            os.rename(aside, destination)
        raise


def _is_same_launcher(destination: Path, *, size: int, digest: str) -> bool:
    if destination.is_symlink() or not destination.is_file():
        return False
    return destination.stat().st_size == size and _sha256(destination) == digest


def install_stable_launcher(
    layout: WorkspaceLayout,
    *,
    source: Path | None = None,
) -> LauncherRuntime:
    """Install the current frozen bootstrap atomically into ``bin``.

    ``source`` is injectable for packaging tests.  Production callers omit it;
    a source-mode Python interpreter is never copied and mislabeled as a native
    launcher.  An installed launcher recorded by a newer Manager is kept.
    """

    recorded = _recorded_version(layout)
    if recorded is not None and _newer_than(recorded, __version__):
        installed = installed_launcher(layout, strict=True)
        assert installed is not None
        return installed
    runtime = _install_launcher(layout, source, newer_than_recorded=False)
    assert runtime is not None
    return runtime


def _install_launcher(
    layout: WorkspaceLayout, source: Path | None, *, newer_than_recorded: bool
) -> LauncherRuntime | None:
    """Install this launcher; None when a newer or equal one is recorded."""

    if source is None:
        if not bool(getattr(sys, "frozen", False)):
            raise ManagerError(
                "native_bootstrap_required",
                "Installing the stable launcher requires the packaged native bootstrap executable.",
                {"executable": str(Path(sys.executable).resolve(strict=False))},
                409,
            )
        source = Path(sys.executable)
    selected_source = source.expanduser().resolve(strict=True)
    _require_regular_file(
        selected_source,
        description="bootstrap source executable",
    )
    size = selected_source.stat().st_size
    if size <= 0 or size > MAXIMUM_LAUNCHER_BYTES:
        raise ManagerError(
            "invalid_stable_launcher",
            "The bootstrap executable has an invalid size.",
            {"path": str(selected_source), "size_bytes": size},
            409,
        )
    source_digest = _sha256(selected_source)

    layout.bin.mkdir(parents=True, exist_ok=True, mode=0o700)
    _require_real_directory(layout.bin)
    protect_path(layout.bin, directory=True)
    with _launcher_lock(
        layout, timeout=_REFRESH_LOCK_SECONDS if newer_than_recorded else _LAUNCHER_LOCK_SECONDS
    ):
        if newer_than_recorded and not launcher_renewal_needed(layout):
            return None
        _discard_replaced_launchers(stable_launcher_path(layout))
        with _previous_launcher_kept(layout, size=size, digest=source_digest):
            return _put_launcher(layout, selected_source, size=size, source_digest=source_digest)


@contextlib.contextmanager
def _launcher_lock(layout: WorkspaceLayout, *, timeout: float) -> Iterator[None]:
    """One setup or Manager at a time changes the launcher and its record."""

    lock = FileLock(layout.bin / ".launcher.lock")
    if not lock.acquire(timeout=timeout):
        raise ManagerError(
            "stable_launcher_busy",
            "Another Pandrator is installing its launcher. Try again in a minute.",
            {"path": str(lock.path)},
            409,
        )
    try:
        yield
    finally:
        lock.release()


@contextlib.contextmanager
def _previous_launcher_kept(layout: WorkspaceLayout, *, size: int, digest: str) -> Iterator[None]:
    """Put the launcher and its record back when installing another one fails.

    The two are valid only together: the uninstall refuses a launcher that
    does not match its record. One that a setup without this lock, of 0.9.38
    or older, has put there meanwhile stays.
    """

    destination = stable_launcher_path(layout)
    metadata = launcher_metadata_path(layout)
    if not destination.is_file() or not metadata.is_file():
        yield
        return
    name = f".{destination.name}.{uuid.uuid4().hex}"
    kept = destination.with_name(name + _REPLACED_SUFFIX)
    kept_record = destination.with_name(f"{name}.json{_REPLACED_SUFFIX}")
    try:
        shutil.copy2(metadata, kept_record)
        try:
            os.link(destination, kept)
        except OSError:
            shutil.copy2(destination, kept)
        try:
            yield
        except BaseException:
            with contextlib.suppress(OSError):
                if _is_same_launcher(destination, size=size, digest=digest):
                    # The record first: if this ends in between, it names the
                    # older version, and the next start installs both again.
                    if metadata.read_bytes() != kept_record.read_bytes():
                        os.replace(kept_record, metadata)
                    _replace_launcher(kept, destination)
            raise
    finally:
        # Windows keeps a launcher that runs; a later install deletes it.
        for leftover in (kept, kept_record):
            with contextlib.suppress(OSError):
                leftover.unlink()


def _put_launcher(
    layout: WorkspaceLayout, selected_source: Path, *, size: int, source_digest: str
) -> LauncherRuntime:
    destination = stable_launcher_path(layout)
    if destination.resolve(strict=False) != selected_source and not _is_same_launcher(
        destination, size=size, digest=source_digest
    ):
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{destination.name}.",
            suffix=".tmp",
            dir=layout.bin,
        )
        os.close(descriptor)
        temporary = Path(temporary_name)
        try:
            shutil.copyfile(selected_source, temporary)
            with temporary.open("r+b") as handle:
                handle.flush()
                os.fsync(handle.fileno())
            _protect_executable(temporary)
            if temporary.stat().st_size != size or _sha256(temporary) != source_digest:
                raise RuntimeError("The staged launcher copy failed digest verification.")
            _replace_launcher(temporary, destination)
        finally:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
    _protect_executable(destination)
    atomic_json(
        launcher_metadata_path(layout),
        {
            "schema_version": LAUNCHER_SCHEMA_VERSION,
            "filename": destination.name,
            "sha256": source_digest,
            "size_bytes": size,
            "manager_version": __version__,
            "installed_at": datetime.now(timezone.utc).isoformat(),
            "authenticode_signed": False if os.name == "nt" else None,
            "workspace": str(layout.workspace),
        },
    )
    protect_path(launcher_metadata_path(layout))
    runtime = installed_launcher(layout, strict=True)
    assert runtime is not None
    return runtime


def _recorded_version(layout: WorkspaceLayout) -> str | None:
    """The version in the launcher's record, whether or not the launcher fits it."""

    try:
        record = json.loads(launcher_metadata_path(layout).read_text(encoding="utf-8"))
        return str(record["manager_version"]) or None
    except (OSError, KeyError, TypeError, ValueError):
        return None


def _newer_than(version: str, recorded: str) -> bool:
    try:
        return Version(version) > Version(recorded)
    except InvalidVersion:
        return False


def recorded_launcher_version(layout: WorkspaceLayout) -> str | None:
    """The Manager version recorded beside the installed launcher, if any."""

    return _recorded_version(layout)


def version_is_newer(version: str | None, than: str | None) -> bool:
    """Whether ``version`` is a later release than ``than``."""

    if not version or not than:
        return False
    return _newer_than(version, than)


def version_is_same(first: str | None, second: str | None) -> bool:
    """Whether two recorded release versions name the same release."""

    if not first or not second:
        return False
    try:
        return Version(first) == Version(second)
    except InvalidVersion:
        return False


def launcher_renewal_needed(layout: WorkspaceLayout) -> bool:
    """Whether bin's launcher is older than this Manager, or only half installed.

    The launcher is written before its record, and on Windows the one that
    runs is moved aside first. After a power cut in between, the record names
    an older version, or this very one without the launcher it describes, or
    it has not been written at all.
    """

    recorded = _recorded_version(layout)
    if recorded is None:
        # A record that cannot be read may be a newer Manager's.
        return os.path.lexists(stable_launcher_path(layout)) and not os.path.lexists(
            launcher_metadata_path(layout)
        )
    if _newer_than(__version__, recorded):
        return True
    return version_is_same(__version__, recorded) and not _launcher_has_its_size(layout)


def _launcher_has_its_size(layout: WorkspaceLayout) -> bool:
    """Whether the launcher can be the recorded one, without reading all of it."""

    try:
        record = json.loads(launcher_metadata_path(layout).read_text(encoding="utf-8"))
        return stable_launcher_path(layout).stat().st_size == record["size_bytes"]
    except (OSError, KeyError, TypeError, ValueError):
        return False


def _waits_for_another_tray(
    layout: WorkspaceLayout, process: psutil.Process, destination: str
) -> bool:
    """Whether this is the first process of a tray that now runs another program.

    A packaged program unpacks itself and waits for the process that does the
    work. When the tray has started again in place, only that wait is left.
    """

    try:
        return process_is_workspace_tray(layout, process) and any(
            process_is_workspace_tray(layout, child)
            and os.path.normcase(Path(child.exe()).resolve(strict=False)) != destination
            for child in process.children()
        )
    except (psutil.Error, OSError):
        return False


def _launcher_is_running(
    layout: WorkspaceLayout,
    *,
    include_tray: bool = True,
) -> bool:
    """Whether a program was started from bin's launcher and still runs."""

    destination = os.path.normcase(stable_launcher_path(layout).resolve(strict=False))
    for process in psutil.process_iter():
        try:
            executable = process.exe()
        except (psutil.Error, OSError):
            continue
        if (
            not executable
            or os.path.normcase(Path(executable).resolve(strict=False)) != destination
        ):
            continue
        if not include_tray and process_is_workspace_tray(layout, process):
            continue
        if _waits_for_another_tray(layout, process, destination):
            continue
        return True
    return False


def refresh_stable_launcher(
    layout: WorkspaceLayout,
    *,
    source: Path | None = None,
) -> LauncherRuntime | None:
    """Bring bin's launcher up to a packaged Manager that is newer than it.

    Only the setup command installed the launcher, so an update made inside
    the Manager left the first one in place. That one runs the uninstall and
    the next update, and fixes in those reach people only after a new
    download is opened. It never replaces a launcher recorded by a newer
    Manager, nor one that still runs: a packaged program reads its modules from
    its own file when it first needs them, so the tray, or the helper of an
    update that waits for this Manager, would find another program there.
    Nothing is installed when no launcher was installed before, or
    when this is not a packaged Manager. A renewal that a crash interrupted is
    completed. When a launcher cannot be replaced, the start goes on.
    """

    if source is None and not bool(getattr(sys, "frozen", False)):
        return None
    try:
        if not launcher_renewal_needed(layout):
            return None
        if _launcher_is_running(layout):
            _LOGGER.info(
                "The stable launcher %s is in use and stays for now.", _recorded_version(layout)
            )
            return None
        return _install_launcher(layout, source, newer_than_recorded=True)
    except (OSError, RuntimeError, ManagerError) as error:
        _LOGGER.warning("The stable launcher could not be refreshed: %s", error)
        return None


def external_cleanup_runtime(
    layout: WorkspaceLayout,
) -> LauncherRuntime | None:
    """Select a cleanup runtime that will remain after ``layout.root`` moves."""

    stable = installed_launcher(layout)
    frozen = bool(getattr(sys, "frozen", False))
    executable = current_runtime_executable()
    if frozen:
        recorded = _recorded_version(layout)
        if stable is None or recorded is None or _newer_than(__version__, recorded):
            return LauncherRuntime(
                mode="native_launcher",
                executable=executable,
                sha256=_sha256(executable),
                version=__version__,
            )
    if stable is not None:
        return stable
    if layout.contains(layout.root, executable):
        return None
    return LauncherRuntime(
        mode="python",
        executable=executable,
    )


def native_manager_installation(layout: WorkspaceLayout) -> bool:
    """Whether this workspace is controlled by the native release channel."""

    if installed_launcher(layout) is not None:
        return True
    executable = current_runtime_executable().resolve(strict=False)
    return layout.contains(layout.manager_versions, executable)


def stage_cleanup_launcher(
    runtime: LauncherRuntime,
    destination: Path,
) -> LauncherRuntime:
    """Copy a native launcher to an external, operation-specific path."""

    if runtime.mode != "native_launcher":
        raise ValueError("Only a native launcher can be staged for cleanup.")
    _require_regular_file(
        runtime.executable,
        description="cleanup launcher source",
    )
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _require_real_directory(destination.parent)
    if os.path.lexists(destination):
        _require_regular_file(
            destination,
            description="staged cleanup launcher",
        )
        digest = _sha256(destination)
        expected = runtime.sha256 or _sha256(runtime.executable)
        if digest != expected:
            raise ManagerError(
                "invalid_stable_launcher",
                "The existing staged cleanup launcher has another digest.",
                {"path": str(destination)},
                409,
            )
        _protect_executable(destination)
        return LauncherRuntime(
            mode="native_launcher",
            executable=destination.resolve(strict=True),
            sha256=digest,
        )

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.",
        suffix=".tmp",
        dir=destination.parent,
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        shutil.copyfile(runtime.executable, temporary)
        with temporary.open("r+b") as handle:
            handle.flush()
            os.fsync(handle.fileno())
        _protect_executable(temporary)
        expected = runtime.sha256 or _sha256(runtime.executable)
        digest = _sha256(temporary)
        if digest != expected:
            raise RuntimeError("The external cleanup launcher failed digest verification.")
        os.replace(temporary, destination)
        _protect_executable(destination)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
    return LauncherRuntime(
        mode="native_launcher",
        executable=destination.resolve(strict=True),
        sha256=digest,
    )


def runtime_command(
    runtime: LauncherRuntime,
    *,
    action: Literal["daemon", "handoff", "uninstall"],
    workspace: Path,
    operation_id: str | None = None,
) -> list[str]:
    if runtime.mode == "native_launcher":
        command = [
            str(runtime.executable),
            action,
            "--workspace",
            str(workspace),
        ]
    else:
        module = {
            "daemon": "pandrator_manager.daemon",
            "handoff": "pandrator_manager.releases.handoff",
            "uninstall": "pandrator_manager.uninstall",
        }[action]
        command = [
            str(runtime.executable),
            "-m",
            module,
            "--workspace",
            str(workspace),
        ]
    if operation_id is not None:
        command.extend(("--operation-id", operation_id))
    return command
