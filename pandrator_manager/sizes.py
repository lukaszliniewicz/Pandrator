"""Byte counts as the Manager's pages write them."""

from __future__ import annotations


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
