"""Read what a child program writes into a file while it still writes."""

from __future__ import annotations

import os
import sys
from typing import BinaryIO


class ChildOutput:
    """The whole lines that have arrived since the last look. Close it after the last one.

    The child shares the position of the handle it writes to, and would go on writing in
    the wrong place if that moved. So the file is read by place, and on Windows through a
    handle of its own. A memory map will not do there: Python's begins with a seek to the
    start.
    """

    _CHUNK_BYTES = 64 * 1024

    def __init__(self, output: BinaryIO) -> None:
        self._output = output
        self._offset = 0
        self._pending = b""
        self._own: int | None = None
        if sys.platform == "win32":
            # Only with this flag can a temporary file be opened a second time.
            flags = os.O_RDONLY | os.O_BINARY | os.O_NOINHERIT | os.O_TEMPORARY
            self._own = os.open(output.name, flags)

    def close(self) -> None:
        own, self._own = self._own, None
        if own is not None:
            os.close(own)

    def lines(self, *, final: bool = False) -> list[str]:
        """At most 256 kB at a time; with ``final`` all the rest, a last line without end too."""
        found: list[bytes] = []
        end = os.fstat(self._output.fileno()).st_size
        if not final:
            end = min(end, self._offset + 4 * self._CHUNK_BYTES)
        while self._offset < end:
            data = self._read(min(self._CHUNK_BYTES, end - self._offset))
            if not data:
                break
            self._offset += len(data)
            whole = (self._pending + data).split(b"\n")
            self._pending = whole.pop()
            found += whole
        if final and self._pending:
            found.append(self._pending)
            self._pending = b""
        return [line.decode("utf-8", errors="replace").rstrip("\r") for line in found]

    def _read(self, count: int) -> bytes:
        if sys.platform == "win32":
            assert self._own is not None
            return os.read(self._own, count)
        return os.pread(self._output.fileno(), count, self._offset)
