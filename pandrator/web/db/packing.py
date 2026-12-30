"""Pack what earlier versions stored in full, a little every day."""

from __future__ import annotations

import json
import threading
import time
from typing import Any, cast

from sqlalchemy import text
from sqlalchemy.dialects import sqlite
from sqlalchemy.engine import CursorResult

from .database import Database
from .models import AppSetting, Base
from .packed_json import PackedJSON

_PLACE_KEY = "storage.packed_rows"
_DIALECT = sqlite.dialect()
_ROWS = 500
_BYTES = 4_000_000
# How long one write may keep others waiting, and how long they then have for their turn: SQLite
# looks every tenth of a second whether the lock is free.
_HOLD_SECONDS = 0.1
_TURN_SECONDS = 0.12


def packed_columns() -> list[tuple[str, str, PackedJSON]]:
    """Every column that keeps its large values packed."""
    return [
        (table.name, column.name, column.type)
        for _name, table in sorted(Base.metadata.tables.items())
        for column in table.columns
        if isinstance(column.type, PackedJSON)
    ]


def pack_old_rows(
    database: Database,
    stop: threading.Event | None = None,
    *,
    seconds: float = 300,
    alone: bool = False,
) -> int:
    """Go on where the last pass stopped, and return how many bytes became free.

    Rows written since this version are packed already, so each table is gone through once.
    A row is worked out before the write lock is taken and replaced only if nobody has
    changed it meanwhile; what somebody changed was packed by that.
    Others get their turn after each short write, unless the library is used by nobody else.
    """
    stop = stop or threading.Event()
    deadline = time.monotonic() + seconds
    freed, at_once = 0, _ROWS if alone else 32
    with database.snapshot_session() as session:
        saved = session.get(AppSetting, _PLACE_KEY)
        places = dict(saved.value_json) if saved else {}
    for table, column, kind in packed_columns():
        name = f"{table}.{column}"
        replace = text(
            f'UPDATE "{table}" SET "{column}" = :new WHERE rowid = :row AND "{column}" = :old'
        )
        while (place := places.get(name, 0)) is not None:
            end, changes = _next_changes(database, table, column, kind, place)
            while True:
                if stop.is_set() or time.monotonic() > deadline:
                    return freed
                now, changes = changes[:at_once], changes[at_once:]
                places[name] = now[-1][2] if changes else end
                with database.immediate_session(durable=False) as session:
                    since = time.monotonic()
                    for old, new, row in now:
                        done = session.execute(replace, {"new": new, "row": row, "old": old})
                        freed += (len(old) - len(new)) * cast("CursorResult[Any]", done).rowcount
                    session.merge(AppSetting(key=_PLACE_KEY, value_json=dict(places)))
                if not alone:
                    held = time.monotonic() - since
                    quick = held < _HOLD_SECONDS
                    at_once = min(_ROWS, at_once * 2) if quick else max(1, at_once // 2)
                    stop.wait(max(_TURN_SECONDS, held))
                if not changes:
                    break
    return freed


def _next_changes(
    database: Database, table: str, column: str, kind: PackedJSON, after: int
) -> tuple[int | None, list[tuple[str, str, int]]]:
    """The rows after one, up to a few megabytes, that become shorter; and where to go on."""
    changes, seen = [], 0
    with database.snapshot_session() as session:
        rows = session.execute(
            text(
                f'SELECT rowid, "{column}" FROM "{table}" '
                "WHERE rowid > :after ORDER BY rowid LIMIT :rows"
            ),
            {"after": after, "rows": _ROWS},
        )
        for count, (row, old) in enumerate(rows, 1):
            after, old = row, old or ""
            new = _packed(kind, old)
            if len(new) < len(old):
                changes.append((old, new, row))
            seen += len(old)
            if seen > _BYTES or count == _ROWS:
                return after, changes
    return None, changes


def _packed(kind: PackedJSON, stored: str) -> str:
    try:
        value = kind.process_result_value(json.loads(stored), _DIALECT)
    except ValueError:
        # Not for this pass to judge; it is read as before.
        return stored
    return json.dumps(kind.process_bind_param(value, _DIALECT))
