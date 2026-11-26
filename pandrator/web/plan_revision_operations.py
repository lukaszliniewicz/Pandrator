"""How a plan revision came to be, as its ``operation_json`` records it."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# A plan stored again over an active revision: the blocks that did not change
# are the same blocks, and ``lineage`` says what became of the others.
PREPARE_ACTION = "prepare"


def written_by_an_edit(operation: Mapping[str, Any] | None) -> bool:
    """Whether a person's edit wrote the revision, not a preparation."""

    return bool(operation) and (operation or {}).get("action") != PREPARE_ACTION
