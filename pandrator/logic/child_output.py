"""Read what a child program writes into a file while it still writes."""

from __future__ import annotations

import mmap
import os
from typing import BinaryIO


class ChildOutput:
    """The whole lines that have arrived since the last look.

    The file is mapped, never read through its handle: the child shares the position of
    that handle, and would go on writing in the wrong place.
    """

    _CHUNK_BYTES = 64 * 1024

    def __init__(self, output: BinaryIO) -> None:
        self._output = output
        self._offset = 0
        self._pending = b""

    def lines(self, *, final: bool = False) -> list[str]:
        """At most 256 kB at a time; with ``final`` all the rest, a last line without end too."""
        found: list[bytes] = []
        end = os.fstat(self._output.fileno()).st_size
        if not final:
            end = min(end, self._offset + 4 * self._CHUNK_BYTES)
        while self._offset < end:
            aligned = self._offset - self._offset % mmap.ALLOCATIONGRANULARITY
            count = min(self._CHUNK_BYTES, end - self._offset)
            with mmap.mmap(
                self._output.fileno(),
                self._offset - aligned + count,
                access=mmap.ACCESS_READ,
                offset=aligned,
            ) as window:
                data = window[self._offset - aligned : self._offset - aligned + count]
            self._offset += count
            whole = (self._pending + data).split(b"\n")
            self._pending = whole.pop()
            found += whole
        if final and self._pending:
            found.append(self._pending)
            self._pending = b""
        return [line.decode("utf-8", errors="replace").rstrip("\r") for line in found]
