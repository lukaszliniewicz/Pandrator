"""Media types of the audio files that Pandrator makes and takes in.

Python knows no type for M4B on any system, and finds the others only where the
system brings a table of its own. Registering them here makes every caller of
``mimetypes`` in the server and the worker agree on all systems.
"""

from __future__ import annotations

import mimetypes

for _suffix, _media_type in (
    (".m4b", "audio/mp4"),
    (".m4a", "audio/mp4"),
    (".opus", "audio/ogg"),
    (".flac", "audio/flac"),
):
    mimetypes.add_type(_media_type, _suffix)


def media_type(filename: str) -> str | None:
    return mimetypes.guess_type(filename)[0]
