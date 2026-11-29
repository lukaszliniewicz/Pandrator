"""A disposable store for the text pipeline's slow library answers.

NeMo's normaliser and the wtpsplit segmenter answer each unit of text as a
pure function of that text and of the library, model and settings asked.
Their answers are kept here per unit, so a book prepared again costs what
changed in it. Only the library's own answer is kept, never Pandrator's
rules around it, and never an answer that raised. Deleting the file costs
nothing but time.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sqlite3
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, TypeVar

__all__ = [
    "TextPipelineCache",
    "active",
    "identity_digest",
    "using",
]

logger = logging.getLogger(__name__)

_FORMAT = 1
_DEFAULT_MAX_ENTRIES = 200_000
_USED_BATCH = 500
_T = TypeVar("_T")

_ACTIVE: ContextVar[TextPipelineCache | None] = ContextVar(
    "text_pipeline_cache", default=None
)


def identity_digest(stage: str, identity: Mapping[str, Any]) -> str:
    """One digest of everything besides the text that decides an answer."""
    payload = json.dumps(
        {"format": _FORMAT, "stage": stage, "identity": identity},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class TextPipelineCache:
    """Answers kept in one SQLite file, written once when the job closes it."""

    def __init__(self, path: Path, *, max_entries: int = _DEFAULT_MAX_ENTRIES) -> None:
        self.path = path
        self.max_entries = max_entries
        self.hits = 0
        self.misses = 0
        self._connection: sqlite3.Connection | None = None
        self._unavailable = False
        self._pending: dict[str, tuple[str, str]] = {}
        self._used: set[str] = set()

    def _disable(self, action: str) -> None:
        logger.warning(
            "The text pipeline cache at %s could not %s; preparing without it.",
            self.path,
            action,
            exc_info=True,
        )
        self._unavailable = True
        self._pending.clear()
        self._used.clear()
        if self._connection is not None:
            try:
                self._connection.close()
            except sqlite3.Error:
                pass
            self._connection = None

    def _connect(self) -> sqlite3.Connection | None:
        if self._unavailable:
            return None
        if self._connection is not None:
            return self._connection
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=30.0)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS entries ("
                "key TEXT PRIMARY KEY, stage TEXT NOT NULL, "
                "value TEXT NOT NULL, used_at REAL NOT NULL) WITHOUT ROWID"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS entries_used_at ON entries (used_at)"
            )
            connection.commit()
        except (OSError, sqlite3.Error):
            self._connection = None
            self._disable("be opened")
            return None
        self._connection = connection
        return connection

    def _key(self, digest: str, text: str) -> str:
        return hashlib.sha256(f"{digest}\0{text}".encode()).hexdigest()

    def holds(self, digest: str, text: str) -> bool:
        """Whether an answer for ``text`` under ``digest`` is kept; counts nothing."""
        key = self._key(digest, text)
        if key in self._pending:
            return True
        connection = self._connect()
        if connection is None:
            return False
        try:
            row = connection.execute(
                "SELECT 1 FROM entries WHERE key = ?", (key,)
            ).fetchone()
        except sqlite3.Error:
            self._disable("be read")
            return False
        return row is not None

    def answer(
        self,
        stage: str,
        digest: str,
        text: str,
        compute: Callable[[str], _T],
    ) -> _T:
        """``compute(text)``, or the answer kept for it under ``digest``.

        ``compute`` may raise; nothing is kept then.
        """
        key = self._key(digest, text)
        pending = self._pending.get(key)
        if pending is not None:
            self.hits += 1
            return json.loads(pending[1])
        connection = self._connect()
        if connection is not None:
            try:
                row = connection.execute(
                    "SELECT value FROM entries WHERE key = ?", (key,)
                ).fetchone()
            except sqlite3.Error:
                self._disable("be read")
                row = None
            if row is not None:
                self.hits += 1
                self._used.add(key)
                return json.loads(row[0])
        self.misses += 1
        value = compute(text)
        if not self._unavailable:
            self._pending[key] = (stage, json.dumps(value, ensure_ascii=False))
        return value

    def close(self) -> None:
        """Write what this job computed, mark what it used, and let go."""
        connection = self._connect() if (self._pending or self._used) else self._connection
        if connection is None:
            return
        now = time.time()
        try:
            with connection:
                connection.executemany(
                    "INSERT OR REPLACE INTO entries (key, stage, value, used_at) "
                    "VALUES (?, ?, ?, ?)",
                    [
                        (key, stage, value, now)
                        for key, (stage, value) in self._pending.items()
                    ],
                )
                used = list(self._used)
                for start in range(0, len(used), _USED_BATCH):
                    batch = used[start : start + _USED_BATCH]
                    connection.execute(
                        f"UPDATE entries SET used_at = ? WHERE key IN "
                        f"({','.join('?' * len(batch))})",
                        (now, *batch),
                    )
                count = int(connection.execute("SELECT COUNT(*) FROM entries").fetchone()[0])
                if count > self.max_entries:
                    connection.execute(
                        "DELETE FROM entries WHERE key IN "
                        "(SELECT key FROM entries ORDER BY used_at LIMIT ?)",
                        (count - self.max_entries,),
                    )
        except sqlite3.Error:
            self._disable("be written")
            return
        finally:
            self._pending.clear()
            self._used.clear()
        connection.close()
        self._connection = None


def active() -> TextPipelineCache | None:
    """The cache the current preparation asked for, if any."""
    return _ACTIVE.get()


@contextmanager
def using(cache: TextPipelineCache | None) -> Iterator[TextPipelineCache | None]:
    """Make ``cache`` the one the pipeline's steps consult while inside."""
    token = _ACTIVE.set(cache)
    try:
        yield cache
    finally:
        _ACTIVE.reset(token)
