"""The sound a transcription works on: about 115 MB for an hour, and as much again for the voices."""

from __future__ import annotations

import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import select

from pandrator.runtime import DataPaths

from ..db.database import Database
from ..db.models import Artifact

logger = logging.getLogger(__name__)
_WEEK = 7 * 24 * 3600


@contextmanager
def without_working_sound(folder: Path) -> Iterator[None]:
    """Remove the sound files of a transcription, however it ends."""
    try:
        yield
    finally:
        for sound in folder.rglob("*.wav"):
            _remove(sound)


def remove_old_working_sound(database: Database, paths: DataPaths) -> int:
    """Remove what transcriptions up to 0.23.0 left in the projects. Returns the bytes."""
    before = time.time() - _WEEK
    removed = 0
    for sound in paths.sessions.glob("*/stage-runs/transcribe-*/*.wav"):
        found = sound.stat()
        if found.st_mtime >= before:
            continue
        with database.snapshot_session() as session:
            named = session.scalar(
                select(Artifact.id).where(
                    Artifact.relative_path == paths.relative_managed_path(sound)
                )
            )
        if named is None and _remove(sound):
            removed += found.st_size
    if removed:
        logger.info("Removed %.1f GB of sound that transcriptions had left behind", removed / 1e9)
    return removed


def _remove(sound: Path) -> bool:
    try:
        sound.unlink(missing_ok=True)
    except OSError as error:
        logger.warning("Could not remove %s: %s", sound.name, error)
        return False
    return True
