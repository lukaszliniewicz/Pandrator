"""What people and assistants change without a job, kept for a moment for open pages.

A job announces itself in the database. A save does not, so another tab, or the page
of somebody whose assistant is at work, went on showing the old state. Each request
that changed something leaves one entry here, in the memory of this process; the event
stream tells it to those who may read the project. An entry says what kind of data
changed and where, never what it is now.
"""

from __future__ import annotations

import secrets
import threading
from collections import deque
from collections.abc import Collection
from dataclasses import dataclass

from flask import g, has_request_context

KEPT_CHANGES = 2_000


@dataclass(frozen=True, slots=True)
class Change:
    number: int
    #: None when it belongs to no project, or to one that is gone.
    session_id: str | None
    user_id: str
    entities: tuple[str, ...]
    #: The browser tab that asked for it, which knows already.
    sender: str | None
    #: Without a project, those of this workspace hear of it as well as the account that
    #: made it. Folders are the same for all of them.
    workspace_id: str | None = None


class ChangeFeed:
    def __init__(self, kept: int = KEPT_CHANGES) -> None:
        #: Another process has another name, so a page notices that entries are missing.
        self.name = secrets.token_hex(4)
        self._lock = threading.Lock()
        self._changes: deque[Change] = deque(maxlen=kept)
        self._latest = 0

    @staticmethod
    def note_workspace(workspace_id: str | None) -> None:
        """This request's change belongs to a workspace, not to one of its projects."""
        if has_request_context():
            g.changed_session_id = None
            g.changed_workspace_id = workspace_id

    @property
    def latest(self) -> int:
        with self._lock:
            return self._latest

    def add(
        self,
        *,
        session_id: str | None,
        user_id: str,
        entities: Collection[str],
        sender: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        with self._lock:
            self._latest += 1
            self._changes.append(
                Change(self._latest, session_id, user_id, tuple(entities), sender, workspace_id)
            )

    def after(self, number: int) -> list[Change] | None:
        """The changes later than this one, or None when some of them are gone."""
        with self._lock:
            missing = self._latest - number
            if missing < 0 or missing > len(self._changes):
                return None
            return [change for change in self._changes if change.number > number]


@dataclass(frozen=True, slots=True)
class StreamCursor:
    """How far a page has heard: the last job event, and the last change of one process."""

    job_event: int
    #: Empty for a page from before this list existed, which sends the first number only.
    feed: str = ""
    change: int = 0

    @classmethod
    def parse(cls, value: str) -> StreamCursor | None:
        event, *rest = value.split(".")
        try:
            if not rest:
                return cls(max(0, int(event)))
            feed, change = rest
            return cls(max(0, int(event)), feed, int(change)) if feed else None
        except ValueError:
            return None

    def __str__(self) -> str:
        return f"{self.job_event}.{self.feed}.{self.change}"


def note_changed_session(session_id: str | None) -> None:
    """Name the project of this request's change where its address does not."""
    if has_request_context():
        g.changed_session_id = session_id


def note_replayed_answer() -> None:
    """This request gets the stored answer of an earlier one and changes nothing."""
    if has_request_context():
        g.answer_replayed = True
