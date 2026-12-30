"""File names made of what people type, in every script and on every system."""

from __future__ import annotations

import re
import unicodedata

_FORBIDDEN = frozenset('<>:"/\\|?*')
_WINDOWS_DEVICES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"{prefix}{digit}" for prefix in ("COM", "LPT") for digit in "123456789¹²³"),
    }
)


def safe_file_stem(value: str, *, max_bytes: int, max_chars: int | None = None, empty: str) -> str:
    """Return a bounded stem that keeps the letters of every script.

    Dropped are control characters and what a file system forbids. A name that
    Windows keeps for a device gets an underscore, and the caps never cut a
    character in two.
    """
    kept = "".join(
        character
        for character in re.sub(r"\s+", "_", str(value or "").strip())
        if character not in _FORBIDDEN and unicodedata.category(character)[0] not in "CZ"
    )
    # After the filter: letters that stood apart may form one now, and the name of a
    # name has to be that name.
    kept = unicodedata.normalize("NFC", kept).strip("._-")
    kept = kept[:max_chars].encode("utf-8")[:max_bytes].decode("utf-8", "ignore")
    kept = kept.rstrip("._-")
    if not kept:
        return empty
    # Windows keeps "CON.v1" for the device as well.
    if kept.split(".", 1)[0].upper() in _WINDOWS_DEVICES:
        return f"_{kept}"
    return kept
