"""Give the room that deletions left in the library's file back to the disk.

SQLite keeps the pages of deleted rows for later ones, so the file never becomes smaller by
itself. Writing it anew takes minutes for a large library and nobody can save meanwhile.
Therefore somebody asks for it, and it is done at the next start, before anything is open.
"""

from __future__ import annotations

import logging
import shutil
import sqlite3
from contextlib import closing
from typing import Any

from sqlalchemy import text

from pandrator.runtime import DataPaths, startup_status

from .database import Database
from .models import AppSetting
from .packing import pack_old_rows

logger = logging.getLogger(__name__)

_ASKED = "storage.compact_at_start"
_RESERVE = 512 * 1024**2


def library_file(database: Database, paths: DataPaths) -> dict[str, Any]:
    """The size of the library's file, and what compacting it would give back."""
    with database.snapshot_session() as session:
        page, pages, unused = (
            int(session.scalar(text(f"PRAGMA {name}")) or 0)
            for name in ("page_size", "page_count", "freelist_count")
        )
        asked = session.get(AppSetting, _ASKED) is not None
    needed = _needed((pages - unused) * page)
    free = shutil.disk_usage(paths.root).free
    return {
        "bytes": pages * page,
        "unused_bytes": unused * page,
        "free_disk_bytes": free,
        "needed_disk_bytes": needed,
        "enough_room": free >= needed,
        "compact_at_next_start": asked,
    }


def ask_for_compaction(database: Database, wanted: bool) -> None:
    with database.immediate_session() as session:
        row = session.get(AppSetting, _ASKED)
        if wanted and row is None:
            session.add(AppSetting(key=_ASKED, value_json={"asked": True}))
        elif not wanted and row is not None:
            session.delete(row)


def compact_if_asked(paths: DataPaths) -> int:
    """Write the library's file anew if somebody asked for it; returns the bytes given back.

    A program that stops in the middle leaves the file as it was. Whatever goes wrong, the
    library opens as before, and the next start does not try again by itself.
    """
    database = Database(paths.database)
    try:
        with database.immediate_session() as session:
            row = session.get(AppSetting, _ASKED)
            if row is None:
                return 0
            session.delete(row)
        startup_status.report(startup_status.COMPACTING)
        # What is stored as before first, or the file would soon have the same gaps again.
        pack_old_rows(database, seconds=float("inf"), alone=True)
    except Exception:
        logger.exception("The library's file could not be made smaller")
        return 0
    finally:
        database.dispose()
    try:
        return _compact(paths)
    except (OSError, sqlite3.Error):
        logger.exception("The library's file could not be made smaller")
        return 0


def _compact(paths: DataPaths) -> int:
    file = paths.database
    with closing(sqlite3.connect(file, timeout=10, isolation_level=None)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        before = file.stat().st_size
        page, pages, unused = (
            connection.execute(f"PRAGMA {name}").fetchone()[0]
            for name in ("page_size", "page_count", "freelist_count")
        )
        free, needed = shutil.disk_usage(paths.root).free, _needed((pages - unused) * page)
        if free < needed:
            logger.warning("Not enough room to compact the library: %d of %d", free, needed)
            return 0
        # The copy SQLite makes is as large as the library: beside it, not in the system's
        # folder for temporary files, which may lie in memory.
        folder = str(paths.temporary).replace("'", "''")
        connection.execute(f"PRAGMA temp_store_directory = '{folder}'")
        try:
            connection.execute("VACUUM")
        finally:
            connection.execute("PRAGMA temp_store_directory = ''")
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    given_back = before - file.stat().st_size
    logger.info("The library's file is %d MB smaller", given_back // 1024**2)
    return given_back


def _needed(used: int) -> int:
    """The room for the copy SQLite makes, and for its log until all is in the file."""
    return 2 * used + _RESERVE
