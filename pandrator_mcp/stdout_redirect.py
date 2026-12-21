"""Keep tool output off stdout without making tool calls wait for each other."""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TextIO

_lock = threading.Lock()
_depth = 0
_saved_stdout: TextIO | None = None


@contextmanager
def stdout_to_stderr() -> Iterator[None]:
    """Send ``sys.stdout`` writes to stderr while any tool call runs.

    ``contextlib.redirect_stdout`` swaps a process-wide stream and restores
    the one it saw on entry, so calls that overlap on worker threads could
    restore the wrong stream; until now every call held one lock for its whole
    duration instead. Here the first call to enter swaps the stream, the last
    to leave restores it, and the lock is held only for that bookkeeping.
    """

    global _depth, _saved_stdout
    with _lock:
        if _depth == 0:
            _saved_stdout = sys.stdout
            sys.stdout = sys.stderr
        _depth += 1
    try:
        yield
    finally:
        with _lock:
            _depth -= 1
            if _depth == 0:
                saved = _saved_stdout
                _saved_stdout = None
                if saved is not None:
                    sys.stdout = saved
