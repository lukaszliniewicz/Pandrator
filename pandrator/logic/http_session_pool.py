"""Thread-safe pooled requests.Session helper for outbound provider HTTP."""

from __future__ import annotations

import logging
import threading
import weakref
from http.cookiejar import DefaultCookiePolicy

import requests

logger = logging.getLogger(__name__)


def _safe_close(session: requests.Session) -> None:
    try:
        session.close()
    except Exception:
        logger.debug("Could not close pooled HTTP session", exc_info=True)


class _SessionSlot:
    """Thread-local holder whose finalizer closes its session on thread exit."""

    __slots__ = ("__weakref__", "_finalizer", "generation", "session")

    def __init__(self, generation: int, session: requests.Session) -> None:
        self.generation = generation
        self.session = session
        self._finalizer = weakref.finalize(self, _safe_close, session)


class ThreadLocalSessionPool:
    """Own per-thread reusable requests.Session instances with explicit close()."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._generation = 0
        self._sessions: weakref.WeakSet[requests.Session] = weakref.WeakSet()
        self._local = threading.local()

    def session(self) -> requests.Session:
        """Return this thread's pooled session, creating one lazily when needed."""

        slot: _SessionSlot | None = getattr(self._local, "slot", None)
        if slot is not None and slot.generation == self._generation:
            return slot.session
        with self._lock:
            generation = self._generation
            slot = getattr(self._local, "slot", None)
            if slot is not None and slot.generation == generation:
                return slot.session
            created = requests.Session()
            # Keep connection pooling without retaining cross-caller cookies.
            created.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
            self._sessions.add(created)
            self._local.slot = _SessionSlot(generation, created)
            return created

    def close(self) -> None:
        """Close all live sessions created by this pool and advance generation."""

        with self._lock:
            self._generation += 1
            sessions = list(self._sessions)
            self._sessions.clear()
        self._local.slot = None
        for pooled in sessions:
            _safe_close(pooled)


_DEFAULT_HTTP_SESSION_POOL = ThreadLocalSessionPool()


def default_http_session() -> requests.Session:
    """Return this thread's shared pooled requests.Session for stateless provider HTTP."""

    return _DEFAULT_HTTP_SESSION_POOL.session()
