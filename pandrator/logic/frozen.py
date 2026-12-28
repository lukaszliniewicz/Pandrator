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

A value that only needs its own top-level keys, such as a settings record
that carries a catalogue record, is copied with ``copy_sharing_frozen``: the
frozen values in it are shared as they are instead of thawed, and anything
that tries to change one in place still gets the error.
"""

from __future__ import annotations

import copy
import hashlib
import json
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

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> Any:
        """Return an ordinary deep copy, thawed at every level; itself under a sharing memo."""
        if isinstance(memo, SharingMemo):
            return self
        if memo is None:
            memo = {}
        clone: dict[Any, Any] = {}
        memo[id(self)] = clone
        for key, value in self.items():
            clone[_thawed(key, memo)] = _thawed(value, memo)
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

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> Any:
        """Return an ordinary deep copy, thawed at every level; itself under a sharing memo."""
        if isinstance(memo, SharingMemo):
            return self
        if memo is None:
            memo = {}
        clone: list[Any] = []
        memo[id(self)] = clone
        for value in self:
            clone.append(_thawed(value, memo))
        return clone

    def __reduce__(self) -> tuple:
        """Pickle as an ordinary list, never as this class."""
        return (list, (list(self),))


def _thawed(value: Any, memo: dict[int, Any]) -> Any:
    # Most of a catalogue is text and numbers, which need no copy.
    if value is None or type(value) in (str, int, float, bool):
        return value
    return copy.deepcopy(value, memo)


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


class SharingMemo(dict):
    """A ``copy.deepcopy`` memo under which frozen containers copy as themselves.

    Everything else is copied as ``deepcopy`` copies it, with this memo, so
    aliasing inside the value is kept. Pass a new one to each copy.
    """


def copy_sharing_frozen(value: Any) -> Any:
    """``copy.deepcopy(value)``, sharing the frozen containers in it instead of thawing them."""
    return copy.deepcopy(value, SharingMemo())


def frozen_digest(value: FrozenDict | FrozenList) -> str:
    """The SHA-256 of a frozen value's sorted JSON, computed once per value.

    The frozen values are catalogue JSON: every container in one is frozen
    and every leaf immutable, so its digest cannot change, and it is kept on
    the value itself.
    """
    digest = value.__dict__.get("_frozen_digest")
    if digest is None:
        digest = hashlib.sha256(
            json.dumps(value, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()
        value.__dict__["_frozen_digest"] = digest
    return digest
