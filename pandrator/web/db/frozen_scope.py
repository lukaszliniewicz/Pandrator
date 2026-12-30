"""Which blocks a run's frozen snapshot speaks for.

A run stores its per-block cast entries and performance annotations for the
blocks it froze. The scope of such a map names those blocks; a block outside
it is not a changed block but one the run never spoke for. The drawer and the
preview answer it as they answer when no run is selected: the adopted plan's
markup, and the current plan compiled. The block list, the revision history
and a stale-only start or preview judge its take under the run's settings
with the cast and the speaker plan as they are now, and a start freezes it so.

A snapshot without a scope speaks for every block, as every snapshot stored
before scopes existed does.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

OUTSIDE_FROZEN_SCOPE = "This run did not freeze this block."

# The per-block freezes a settings snapshot may hold, in no significant order.
_SCOPED_SNAPSHOTS = ("generation_control_snapshot", "performance_snapshot")

# Everything a run freezes from its plan: the two scoped maps and the context
# units. The revision they belong to is read from the first one present.
PLAN_FREEZES = (*_SCOPED_SNAPSHOTS, "semantic_context_snapshot")

# What a run's snapshot records about its own request. A start from the run's
# saved settings begins without them.
RUN_REQUEST_KEYS = (
    "selected_segment_override",
    "speech_plan_revision_id",
    "speech_plan_frozen",
    "speech_plan_signature",
    "speech_boundaries",
    "speech_boundary_keys",
    "generation_audio_identities",
    "generation_selection_guards",
    "generation_request_segment_ids",
    "generation_selection_scope",
    "completes_generation_run_id",
    "generation_selection_hash",
    "generation_selection_mode",
    "selection_hash",
    "selection_mode",
    "selection_settings_hash",
    "expected_selection_hash",
    "interrupted_generation_run_id",
    "stale_only",
    "missing_only",
)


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


def settings_beyond_scope(snapshot: Mapping[str, Any]) -> dict[str, Any]:
    """A run's settings, for a block the run did not freeze.

    Its snapshot without the record of its own request and without what it
    froze from the plan: what a start from the run's saved settings begins
    with. A reader that judges a block under these freezes the cast and the
    speaker plan for it as they are now, which is what such a start does.
    """
    return {
        key: value
        for key, value in snapshot.items()
        if key not in RUN_REQUEST_KEYS and key not in PLAN_FREEZES
    }
