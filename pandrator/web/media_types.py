"""Media types of the files that Pandrator makes and takes in.

Python knows no type for M4B on any system, and finds the others only where the
system brings a table of its own. Registering them here makes every caller of
``mimetypes`` in the server and the worker agree on all systems. EbookLib
makes that table anew (``mimetypes.init()``) with the first EPUB it reads, so
files that Pandrator stores are asked about through ``media_type``, which looks
here first.
"""

from __future__ import annotations

import mimetypes
from pathlib import PurePath

_MEDIA_TYPES = {
    ".m4b": "audio/mp4",
    ".m4a": "audio/mp4",
    ".opus": "audio/ogg",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".mkv": "video/x-matroska",
    # A cover without a type is refused as no picture.
    ".webp": "image/webp",
    ".epub": "application/epub+zip",
}
for _suffix, _media_type in _MEDIA_TYPES.items():
    mimetypes.add_type(_media_type, _suffix)


def media_type(filename: str) -> str | None:
    return _MEDIA_TYPES.get(PurePath(filename).suffix.lower()) or mimetypes.guess_type(filename)[0]


def is_picture(mime_type: str | None, filename: str) -> bool:
    """Whether a stored file is a picture; before 0.22.2 Windows kept no type for WebP."""
    return (mime_type or media_type(filename) or "").startswith("image/")
