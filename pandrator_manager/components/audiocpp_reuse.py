"""Reuse immutable, digest-verified model payloads between rollback-safe slots."""

from __future__ import annotations

import errno
import os
import shutil
from pathlib import Path
from typing import Callable

from .audiocpp import AudioCppModelPackage


def reuse_verified_package(
    active_slot: Path | None,
    models_root: Path,
    package: AudioCppModelPackage,
    digest: Callable[[Path], str],
    check_cancelled: Callable[[], None],
    *,
    disposable: bool = False,
) -> str | None:
    """Link complete verified packages, never expose shared files to the installer.

    Metadata stays private to each slot. A partial or corrupt package is not
    reused at all: the installer gets an empty destination and cannot truncate
    a payload still used by the active/rollback slot. Cross-device filesystems
    fall back to a private copy, still avoiding a network download. A disposable
    source on the same volume is moved instead, so it never needs room twice.
    """
    if active_slot is None:
        return None
    source_root = active_slot / "models"
    sources = package.required_paths(source_root)
    for source, expected in zip(sources, package.sha256, strict=True):
        check_cancelled()
        try:
            source.resolve().relative_to(active_slot.resolve())
            if not source.is_file() or digest(source) != expected:
                return None
        except (OSError, ValueError):
            return None

    mode = "hardlink"
    moved: list[tuple[Path, Path]] = []
    try:
        for source, target, expected in zip(
            sources, package.required_paths(models_root), package.sha256, strict=True
        ):
            check_cancelled()
            # Two versions of a model can share files; the first one brought them.
            if target.is_file() and digest(target) == expected:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(source.resolve(), target)
            except OSError as error:
                if error.errno == errno.ENOSPC:
                    raise
                if disposable and error.errno != errno.EXDEV:
                    origin = source.resolve()
                    try:
                        os.replace(origin, target)
                    except OSError:
                        pass
                    else:
                        moved.append((target, origin))
                        mode = "move"
                        continue
                # Do not overwrite an existing path, especially a shared inode.
                with source.open("rb") as reader, target.open("xb") as writer:
                    shutil.copyfileobj(reader, writer, length=1024 * 1024)
                mode = "copy"
    except BaseException:
        # Half a package is of no use to the next attempt: put it together again.
        for target, origin in moved:
            os.replace(target, origin)
        raise
    return mode
