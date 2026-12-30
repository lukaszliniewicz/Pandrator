"""Copying the values of JSON columns."""

from __future__ import annotations

from typing import Any


def copy_json(value: Any) -> Any:
    """Copy lists and dictionaries, and what is in them.

    A subtitle's metadata holds its whole text in passages, about a megabyte for a
    film. ``deepcopy`` looks up every string and number in it; those never change.
    """
    if isinstance(value, dict):
        return {
            key: copy_json(item) if isinstance(item, (dict, list)) else item
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [copy_json(item) if isinstance(item, (dict, list)) else item for item in value]
    return value
