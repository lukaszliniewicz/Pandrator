"""Finished model downloads kept from an installation that did not succeed.

Each package sits in ``downloads/audio_cpp/<package id>/models/...``, laid out
like a slot, so the next attempt takes it with the same verified reuse it
applies to the installed slot.
"""

from __future__ import annotations

import logging
import os
import shutil
import time
from collections.abc import Callable, Collection, Iterable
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


def keep_packages(
    layout: WorkspaceLayout,
    models_root: Path,
    packages: Iterable[AudioCppModelPackage],
    *,
    digest: Callable[[Path], str],
    verified: Collection[str] = (),
) -> None:
    """Move complete, verified packages out of a slot that is about to go.

    ``verified`` names packages whose digests were just checked. Keeping is a
    convenience: nothing here may turn one failure into another.
    """

    active = active_component_path(layout, "audio_cpp")
    for package in packages:
        try:
            if active is not None and _complete(active, package):
                continue
            slot = kept_slot(layout, package.id)
            if _complete(slot, package):
                continue
            sources = package.required_paths(models_root)
            if not all(path.is_file() for path in sources):
                continue
            if package.id not in verified and any(
                digest(path) != expected
                for path, expected in zip(sources, package.sha256, strict=True)
            ):
                continue
            targets = package.required_paths(slot / "models")
            for source, target in zip(sources, targets, strict=True):
                target.parent.mkdir(parents=True, exist_ok=True)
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
                layout.require_within(slot, roots=(layout.downloads,))
                shutil.rmtree(slot)
        except OSError:
            logging.warning("Could not remove the kept download %s", slot, exc_info=True)
