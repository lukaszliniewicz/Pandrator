"""Byte counts as the Manager's pages write them."""

from __future__ import annotations

# Used when an archive's unpacked size cannot be measured from a cache.
UNPACKED_ARCHIVE_FACTOR = 2.7


def unpacked_archive_bytes(archive_bytes: int, measured: int = 0) -> int:
    """The space an archive takes once unpacked, measured or estimated."""

    if measured > 0:
        return int(measured)
    return int(max(0, int(archive_bytes)) * UNPACKED_ARCHIVE_FACTOR)


def _approximate_size(value: int) -> str:
    """Format a byte count like the Manager page, or name an unknown size."""

    if not value:
        return "an unknown amount"
    units = ("B", "KB", "MB", "GB", "TB")
    amount = float(value)
    index = 0
    while amount >= 1024 and index < len(units) - 1:
        amount /= 1024
        index += 1
    formatted = (
        f"{amount:.0f}" if amount >= 10 or index == 0 else f"{amount:.1f}"
    )
    return f"{formatted} {units[index]}"


def _arrived_size(arrived: int, whole: int | None) -> str:
    """How far a download is: "12 MB of 34 MB", or "12 MB" of an unknown size."""

    part = _approximate_size(arrived) if arrived else "0 B"
    return f"{part} of {_approximate_size(whole)}" if whole else part
