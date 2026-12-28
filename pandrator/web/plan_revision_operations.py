"""How a plan revision came to be, as its ``operation_json`` records it."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# A plan stored again over an active revision: the blocks that did not change
# are the same blocks, and ``lineage`` says what became of the others.
PREPARE_ACTION = "prepare"
# On such a revision, the source text of each block whose own text is a hand
# edit, by block ID. A block that is not in it had the source's text.
PREPARED_FROM_KEY = "prepared_from"
# Counts of edits of the earlier plan that the preparation could not carry.
NOT_CARRIED_KEY = "not_carried"


def not_carried_counts(operation: Mapping[str, Any] | None) -> dict[str, int]:
    """How many edits of the previous plan a preparation could not carry."""
    counts = operation.get(NOT_CARRIED_KEY) if isinstance(operation, Mapping) else None
    if not isinstance(counts, Mapping):
        return {}
    return {
        str(key): int(value)
        for key, value in counts.items()
        if isinstance(value, int) and not isinstance(value, bool) and value > 0
    }


def written_by_an_edit(operation: Mapping[str, Any] | None) -> bool:
    """Whether a person's edit wrote the revision, not a preparation."""

    return bool(operation) and (operation or {}).get("action") != PREPARE_ACTION
