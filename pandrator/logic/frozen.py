"""Read-only containers for the few large values the application shares.

The speech service catalogue is built once and read by every request, so the
heavy fields of a record (its model catalogue, voice metadata and the like) are
handed to every reader instead of being copied. A container that could be
changed in place would change what every other reader sees, so these refuse the
write and point at the supported way to get an owned, changeable value.

They stay ordinary ``dict`` and ``list`` subclasses, so ``isinstance`` checks,
``json.dumps``, ``dict(x)``, unpacking, ``.get``, iteration and equality with
plain containers all keep working. Copying them gives plain containers back:
``copy.copy`` a shallow one, ``copy.deepcopy`` a deep one, and pickle an
ordinary ``dict`` or ``list``.
"""

from __future__ import annotations

import copy
from typing import Any

READ_ONLY_MESSAGE = (
    "This catalogue record is read-only; copy.deepcopy() it to change it."
)


def _read_only() -> TypeError:
    return TypeError(READ_ONLY_MESSAGE)


class FrozenDict(dict):
    """A shared catalogue mapping that refuses every in-place change."""

    def __setitem__(self, key: Any, value: Any) -> None:
        raise _read_only()

    def __delitem__(self, key: Any) -> None:
        raise _read_only()

    def clear(self) -> None:
        raise _read_only()

    def pop(self, key: Any, default: Any = None) -> Any:
        raise _read_only()

    def popitem(self) -> Any:
        raise _read_only()

    def setdefault(self, key: Any, default: Any = None) -> Any:
        raise _read_only()

    def update(self, *args: Any, **kwargs: Any) -> None:
        raise _read_only()

    def __ior__(self, other: Any) -> Any:
        raise _read_only()

    def __copy__(self) -> dict:
        """Return an ordinary shallow copy, with the shared values as they are."""
        return dict(self)

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> dict:
        """Return an ordinary deep copy, thawed at every level."""
        if memo is None:
            memo = {}
        clone: dict[Any, Any] = {}
        memo[id(self)] = clone
        for key, value in self.items():
            clone[copy.deepcopy(key, memo)] = copy.deepcopy(value, memo)
        return clone

    def __reduce__(self) -> tuple:
        """Pickle as an ordinary dict, never as this class."""
        return (dict, (dict(self),))


class FrozenList(list):
    """A shared catalogue sequence that refuses every in-place change."""

    def __setitem__(self, index: Any, value: Any) -> None:
        raise _read_only()

    def __delitem__(self, index: Any) -> None:
        raise _read_only()

    def append(self, value: Any) -> None:
        raise _read_only()

    def extend(self, values: Any) -> None:
        raise _read_only()

    def insert(self, index: Any, value: Any) -> None:
        raise _read_only()

    def remove(self, value: Any) -> None:
        raise _read_only()

    def pop(self, index: Any = -1) -> Any:
        raise _read_only()

    def clear(self) -> None:
        raise _read_only()

    def sort(self, *args: Any, **kwargs: Any) -> None:
        raise _read_only()

    def reverse(self) -> None:
        raise _read_only()

    def __iadd__(self, values: Any) -> Any:
        raise _read_only()

    def __imul__(self, value: Any) -> Any:
        raise _read_only()

    def __copy__(self) -> list:
        """Return an ordinary shallow copy, with the shared values as they are."""
        return list(self)

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> list:
        """Return an ordinary deep copy, thawed at every level."""
        if memo is None:
            memo = {}
        clone: list[Any] = []
        memo[id(self)] = clone
        for value in self:
            clone.append(copy.deepcopy(value, memo))
        return clone

    def __reduce__(self) -> tuple:
        """Pickle as an ordinary list, never as this class."""
        return (list, (list(self),))


def freeze(value: Any) -> Any:
    """Return ``value`` with every nested ``dict`` and ``list`` frozen.

    Tuples, strings, numbers, ``None`` and any other value are kept as they
    are. The frozen containers are built from iterables of already frozen
    items, so no blocked method runs while freezing.
    """
    if isinstance(value, (FrozenDict, FrozenList)):
        return value
    if isinstance(value, dict):
        return FrozenDict((key, freeze(item)) for key, item in value.items())
    if isinstance(value, list):
        return FrozenList(freeze(item) for item in value)
    return value
