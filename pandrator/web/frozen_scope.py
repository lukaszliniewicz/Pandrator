"""Which blocks a run's frozen snapshot speaks for.

A run stores its per-block cast entries and performance annotations for the
blocks it froze. The scope of such a map names those blocks; a block outside
it is not a changed block but one the run never spoke for, and a reader
answers it as it answers when no run is selected.

A snapshot without a scope speaks for every block, as every snapshot stored
before scopes existed does.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

OUTSIDE_FROZEN_SCOPE = "This run did not freeze this block."

# The per-block freezes a settings snapshot may hold, in no significant order.
_SCOPED_SNAPSHOTS = ("generation_control_snapshot", "performance_snapshot")


def _frozen_scope(frozen: Any) -> frozenset[str] | None:
    """One per-block freeze's scope, ``None`` when it speaks for every block."""
    if not isinstance(frozen, Mapping):
        return None
    value = frozen.get("scope")
    if value is None:
        return None
    if not isinstance(value, list) or any(type(item) is not str for item in value):
        raise ValueError("Invalid frozen scope.")
    return frozenset(value)


def frozen_block_scope(snapshot: Any) -> frozenset[str] | None:
    """The blocks a settings snapshot's per-block freezes speak for.

    ``None`` means every block. With both maps present this is their
    intersection: a reader of a block needs an entry in each one it reads.
    """
    if not isinstance(snapshot, Mapping):
        return None
    scopes = [
        scope
        for key in _SCOPED_SNAPSHOTS
        if (scope := _frozen_scope(snapshot.get(key))) is not None
    ]
    if not scopes:
        return None
    result = scopes[0]
    for scope in scopes[1:]:
        result &= scope
    return result


def outside_frozen_scope(frozen: Any, block_id: str) -> bool:
    """Whether one per-block freeze has a scope and leaves the block out."""
    scope = _frozen_scope(frozen)
    return scope is not None and str(block_id) not in scope
