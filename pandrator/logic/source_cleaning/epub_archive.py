"""An EPUB opened for reading, held to what a book needs."""

from __future__ import annotations

import zipfile

_MEGABYTE = 1024 * 1024
FILE_LIMIT = 64 * _MEGABYTE
BOOK_LIMIT = 512 * _MEGABYTE


class EpubTooLarge(ValueError):
    """A part of the book, or all that was read of it, unpacks to too much."""


class EpubArchive(zipfile.ZipFile):
    """Somebody's file: an entry of a few kilobytes can unpack to gigabytes.

    Only what is read counts, so the pictures of a book do not. The size that
    the file states about itself is not believed.
    """

    _unpacked = 0

    def read(  # type: ignore[override]
        self, name: str, pwd: bytes | None = None, *, limit: int | None = None
    ) -> bytes:
        limit = FILE_LIMIT if limit is None else limit
        most = min(limit, BOOK_LIMIT - self._unpacked)
        with self.open(name, pwd=pwd) as entry:
            content = entry.read(most + 1)
        self._unpacked += len(content)
        if len(content) > most:
            raise EpubTooLarge(
                f"This EPUB is too large to read: {name} unpacks to more than "
                f"{limit // _MEGABYTE} MB."
                if most == limit
                else f"This EPUB is too large to read: its text unpacks to more than "
                f"{BOOK_LIMIT // _MEGABYTE} MB."
            )
        return content
