"""When each assistant last called, for each account.

The MCP server names the program that asked it (``X-Pandrator-Assistant``). The
times live in installation settings under a key that no settings route reaches:
the general route writes workspace settings for a key it does not know.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from ..db.database import Database
from ..db.model_base import as_utc
from ..db.models import AppSetting, utcnow

HEADER = "X-Pandrator-Assistant"
#: A name is written down again after this long, not before.
INTERVAL = timedelta(minutes=10)
MAXIMUM_NAMES = 20
MAXIMUM_LENGTH = 80
_KEY = "assistants.calls:"
_LOGGER = logging.getLogger(__name__)


def parse_assistant(value: str) -> tuple[str, str] | None:
    """The program's name and version from the header, cleaned to printable ASCII."""

    cleaned = "".join(item for item in str(value or "") if " " <= item <= "~")
    name, _, version = cleaned.strip()[:MAXIMUM_LENGTH].partition("/")
    return (name.strip(), version.strip()) if name.strip() else None


def _stored(session: Session, user_id: str) -> list[dict[str, str]]:
    row = session.get(AppSetting, _KEY + user_id)
    return list((row.value_json or {}).get("calls") or []) if row is not None else []


def _recent(calls: list[dict[str, str]], name: str, now: datetime) -> bool:
    for call in calls:
        if call["name"] == name:
            # A time ahead of the clock means the clock stepped back.
            return abs(now - as_utc(datetime.fromisoformat(call["at"]))) < INTERVAL
    return False


class AssistantCalls:
    def __init__(self, database: Database):
        self.database = database
        self._tried: dict[tuple[str, str], datetime] = {}
        self._lock = threading.Lock()

    def read(self, user_id: str) -> list[dict[str, str]]:
        """Newest first."""
        with self.database.snapshot_session() as session:
            calls = _stored(session, user_id)
        return sorted(calls, key=lambda call: call["at"], reverse=True)

    def record(self, user_id: str, header: str) -> None:
        """Note a call, at most once per interval; a failure never fails the request."""

        parsed = parse_assistant(header)
        if parsed is None:
            return
        name, version = parsed
        now = utcnow()
        with self._lock:
            tried = self._tried.get((user_id, name))
            if tried is not None and abs(now - tried) < INTERVAL:
                return
            if len(self._tried) >= 500:
                self._tried.clear()
            self._tried[(user_id, name)] = now
        try:
            self._write(user_id, name, version, now)
        except Exception:
            _LOGGER.debug("The assistant's call was not written down.", exc_info=True)

    def _write(self, user_id: str, name: str, version: str, now: datetime) -> None:
        with self.database.snapshot_session() as session:
            if _recent(_stored(session, user_id), name, now):
                return
        with self.database.immediate_session(busy_timeout_ms=50, durable=False) as session:
            calls = _stored(session, user_id)
            if _recent(calls, name, now):
                return
            calls = [call for call in calls if call["name"] != name]
            calls.append({"name": name, "version": version, "at": now.isoformat()})
            calls.sort(key=lambda call: call["at"], reverse=True)
            row = session.get(AppSetting, _KEY + user_id)
            if row is None:
                row = AppSetting(key=_KEY + user_id, value_json={}, revision=0)
                session.add(row)
            row.value_json = {"calls": calls[:MAXIMUM_NAMES]}
            row.revision += 1
