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


def written_by_an_edit(operation: Mapping[str, Any] | None) -> bool:
    """Whether a person's edit wrote the revision, not a preparation."""

    return bool(operation) and (operation or {}).get("action") != PREPARE_ACTION
