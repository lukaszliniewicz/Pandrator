"""Search of names that people type, in any alphabet.

SQLite's ``lower()`` and ``LIKE`` fold only A to Z unless SQLite was built with
ICU, and neither matches a decomposed letter to its composed form nor "ss" to
"ß". Every connection of the engine registers ``casefold_text`` (see
``database.py``), and the helpers here fold both sides the same way, so a
search gives the same answer on any build of SQLite.
"""

from __future__ import annotations

import unicodedata
from typing import Any

from sqlalchemy import func, or_, true
from sqlalchemy.sql.elements import ColumnElement


def casefold_text(value: Any) -> str | None:
    """The text as it is compared: NFKC, then casefolded. ``None`` stays ``None``."""
    if value is None:
        return None
    return unicodedata.normalize("NFKC", str(value)).casefold()


def substring_pattern(text: str) -> str:
    """A LIKE pattern matching ``text`` anywhere; its ``%``, ``_`` and ``\\`` are literal."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def name_contains(query: str, *columns: Any) -> ColumnElement[bool]:
    """Rows where one of ``columns`` contains ``query``, folded on both sides.

    An empty query matches every row, as the searches did before.
    """
    folded = casefold_text(query) or ""
    if not folded:
        return true()
    pattern = substring_pattern(folded)
    return or_(*(func.casefold_text(column).like(pattern, escape="\\") for column in columns))
