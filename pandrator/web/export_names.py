"""The one place that turns a project name into an export's file name."""

from __future__ import annotations

from pandrator.logic.file_names import safe_file_stem

EXPORT_STEM_MAX_CHARS = 80
EXPORT_STEM_MAX_BYTES = 180


def export_file_stem(name: str, fallback: str) -> str:
    """Return a safe, bounded file-name stem for a project's exports.

    Project names may be 255 characters. Exports append a track or mode, an
    extension and sometimes a version suffix. Windows counts the whole path
    against 260 characters, and Linux a name against 255 bytes.
    """
    return safe_file_stem(
        name,
        max_bytes=EXPORT_STEM_MAX_BYTES,
        max_chars=EXPORT_STEM_MAX_CHARS,
        empty=fallback,
    )
