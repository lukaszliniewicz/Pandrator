"""Finished model downloads kept from an installation that did not succeed.

Each package sits in ``downloads/audio_cpp/<package id>/models/...``, laid out
like a slot, so the next attempt takes it with the same verified reuse it
applies to the installed slot.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import time
from collections import Counter
from collections.abc import Callable
from pathlib import Path

from ..context import WorkspaceLayout
from .audiocpp import MODEL_PACKAGES, AudioCppModelPackage
from .slots import active_component_path

KEEP_SECONDS = 14 * 24 * 60 * 60


def _root(layout: WorkspaceLayout) -> Path:
    return layout.downloads / "audio_cpp"


def kept_slot(layout: WorkspaceLayout, package_id: str) -> Path:
    return _root(layout) / package_id


def _complete(slot: Path, package: AudioCppModelPackage) -> bool:
    return all(path.is_file() for path in package.required_paths(slot / "models"))


def is_kept(layout: WorkspaceLayout, package_id: str) -> bool:
    package = MODEL_PACKAGES.get(package_id)
    return package is not None and _complete(kept_slot(layout, package_id), package)


def drop(layout: WorkspaceLayout, package_id: str) -> None:
    """Remove a kept download, so a damaged one makes room for its replacement."""

    slot = kept_slot(layout, package_id)
    if slot.exists():
        layout.require_within(slot, roots=(layout.downloads,))
        shutil.rmtree(slot)


def _verified(slot: Path, package: AudioCppModelPackage) -> bool:
    """Whether the package's receipt says its files were checked in this slot."""

    try:
        receipt = json.loads(
            package.marker_path(slot / "models").read_text(encoding="utf-8")
        )
        provenance = receipt["provenance"]
        return provenance["digest_verified"] is True and provenance["sha256"] == dict(
            zip(package.files, package.sha256, strict=True)
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _holds(
    slot: Path,
    package: AudioCppModelPackage,
    sources: tuple[Path, ...],
    digest: Callable[[Path], str],
) -> bool:
    """Whether ``slot`` has the same package, whole and undamaged."""

    if not _complete(slot, package):
        return False
    paths = package.required_paths(slot / "models")
    # Reused files are usually the same file under two names.
    return all(
        path.samefile(source) or digest(path) == expected
        for path, source, expected in zip(paths, sources, package.sha256, strict=True)
    )


def keep_packages(
    layout: WorkspaceLayout, slot: Path, *, digest: Callable[[Path], str]
) -> None:
    """Move the verified packages out of a slot that is about to go.

    Keeping is a convenience: nothing here may turn one failure into another.
    """

    active = active_component_path(layout, "audio_cpp")
    keeping: list[tuple[AudioCppModelPackage, tuple[Path, ...]]] = []
    for package in MODEL_PACKAGES.values():
        try:
            if not _verified(slot, package) or not _complete(slot, package):
                continue
            sources = tuple(package.required_paths(slot / "models"))
            if (
                active is not None
                and active != slot
                and _holds(active, package, sources, digest)
            ):
                continue
        except OSError:
            logging.warning("Could not check the download of %s", package.id, exc_info=True)
            continue
        keeping.append((package, sources))
    # Two versions of a model can share files, such as the licence.
    needed = Counter(source for _, sources in keeping for source in sources)
    for package, sources in keeping:
        try:
            targets = package.required_paths(kept_slot(layout, package.id) / "models")
            for source, target in zip(sources, targets, strict=True):
                needed[source] -= 1
                target.parent.mkdir(parents=True, exist_ok=True)
                if not (target.is_file() and target.samefile(source)):
                    if needed[source]:
                        shutil.copy2(source, target)
                    else:
                        os.replace(source, target)
                # The fourteen days count from now, not from the download.
                os.utime(target)
        except OSError:
            logging.warning("Could not keep the download of %s", package.id, exc_info=True)


def tidy(layout: WorkspaceLayout, *, installed: bool) -> None:
    """Drop old downloads and, after a success, those now installed."""

    try:
        slots = [path for path in _root(layout).iterdir() if path.is_dir()]
    except OSError:
        return
    active = active_component_path(layout, "audio_cpp") if installed else None
    for slot in slots:
        try:
            package = MODEL_PACKAGES.get(slot.name)
            used = (
                active is not None and package is not None and _complete(active, package)
            )
            newest = max(
                (path.stat().st_mtime for path in slot.rglob("*") if path.is_file()),
                default=0.0,
            )
            if used or time.time() - newest > KEEP_SECONDS:
                drop(layout, slot.name)
        except OSError:
            logging.warning("Could not remove the kept download %s", slot, exc_info=True)
