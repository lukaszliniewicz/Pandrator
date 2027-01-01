"""Short default answers. What one leaves out, it says, with the way to get it.

An assistant reads every answer whole and pays for each word of it. So a list gives what
the next step needs, and one thing asked for by name comes with everything.
"""

from __future__ import annotations

from typing import Any

#: Up to this many languages are named; more are counted.
_LANGUAGES_NAMED = 12


def known(row: dict[str, Any]) -> dict[str, Any]:
    """A row without the fields that say nothing."""

    return {key: value for key, value in row.items() if value not in (None, "", [], {})}


def one_page(rows: list[Any], limit: int, offset: int = 0) -> dict[str, Any]:
    """One page of a list that is known whole, and where the next one begins."""

    shown = rows[offset : offset + limit]
    more = offset + len(shown) < len(rows)
    return {
        "items": shown,
        "total": len(rows),
        **({"next_offset": offset + len(shown)} if more else {}),
    }


def languages(codes: Any) -> list[str] | int | None:
    """A few languages by name, many as a number."""

    if not isinstance(codes, list) or not codes:
        return None
    return codes if len(codes) <= _LANGUAGES_NAMED else len(codes)


def sentence(text: Any, longest: int = 160) -> str | None:
    """The beginning of a description, ending with a whole word."""

    words = " ".join(str(text or "").split())
    if len(words) <= longest:
        return words or None
    return words[:longest].rsplit(" ", 1)[0].rstrip(",;:.") + "…"


def gigabytes(size: Any) -> float | None:
    return round(size / 1e9, 1 if size > 1e9 else 2) if isinstance(size, (int, float)) else None
