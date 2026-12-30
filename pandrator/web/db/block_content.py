"""The fields that make up a block's content, the hash of them, and its keeping.

A block's content is what it says and how, without where it sits in its
revision (``ordinal``, ``removed``) and without the two fields a saved project
speech reference supplies at read time (``voice``, ``voice_id``).

The hash is kept current by the block class itself: the mapper events below
recompute it whenever one of the ten fields changes and give it to a row
inserted without one. They live here rather than beside the class so that the
model module stays free of the application modules it would otherwise import.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy import event, inspect, select

from ..settings.settings_policy import stable_hash
from . import models as m

# A block's manual pause is ``silence_override_ms`` in its speech plan. When the
# first one is set, the block's stored pause before it is kept under this key,
# so clearing the manual pause gives the block back the pause it had.
PAUSE_BEFORE_OVERRIDE_KEY = "silence_before_override_ms"

# What a block's speech plan keeps about the block's end, whatever else rewrites the plan: its
# manual pause and the pause it had before one. A split, a merge, a segment edit and speech
# optimization all keep these keys.
BLOCK_END_PLAN_KEYS = (
    "silence_override_ms",
    "pause_kind",
    PAUSE_BEFORE_OVERRIDE_KEY,
)

CONTENT_FIELDS = (
    "text",
    "optimized_text",
    "node_kind",
    "speaker",
    "language",
    "silence_after_ms",
    "source_segment_ids_json",
    "speech_block_provenance_json",
    "speech_plan_json",
    "paragraph_break_after",
)


def block_content_hash(values: Mapping[str, Any]) -> str:
    """The hash of one block's own content.

    ``values`` carries the ten :data:`CONTENT_FIELDS` in any layout: an object,
    a row mapping or the row about to be written.
    """

    return stable_hash({field: values[field] for field in CONTENT_FIELDS})


def _inserted_values(target: m.GenerationSegment) -> dict[str, Any]:
    """The ten content fields of a block about to be inserted.

    A field the caller never set takes the value its column default gives the
    row, so a block built by hand hashes as it will read back.
    """

    state = inspect(target)
    values: dict[str, Any] = {}
    for name in CONTENT_FIELDS:
        if name in state.dict:
            values[name] = state.dict[name]
            continue
        column = getattr(m.GenerationSegment, name).property.columns[0]
        default = column.default
        if default is None:
            values[name] = None
        elif default.is_scalar:
            values[name] = default.arg
        else:
            values[name] = default.arg(None)
    return values


def _updated_values(connection, target: m.GenerationSegment) -> dict[str, Any] | None:
    """The ten content fields of an updated block, as the row will hold them.

    A field the session never loaded is unchanged, so it is read from the row
    through the flush's own connection; loading it through the object would
    issue a query the flush cannot see. ``None`` when the row is gone.
    """

    state = inspect(target)
    values = {name: state.dict[name] for name in CONTENT_FIELDS if name in state.dict}
    missing = [name for name in CONTENT_FIELDS if name not in values]
    if missing:
        blocks = m.generation_blocks_table
        # The class is mapped over the list and the block: revision, block.
        block_id = state.identity[1] if state.identity else None
        row = connection.execute(
            select(*[blocks.c[name] for name in missing]).where(blocks.c.id == block_id)
        ).one_or_none()
        if row is None:
            return None
        values.update(zip(missing, row, strict=True))
    return values


@event.listens_for(m.GenerationSegment, "before_insert")
def _block_stores_the_hash_of_its_content(_mapper, _connection, target) -> None:
    """Give a new block the hash of its own content.

    Whatever the caller left in the attribute is replaced: values copied from
    another block and then changed would otherwise keep that block's hash.
    """

    target.content_hash = block_content_hash(_inserted_values(target))


@event.listens_for(m.GenerationSegment, "before_update")
def _block_keeps_the_hash_of_its_content(_mapper, connection, target) -> None:
    """Recompute the hash when a content field changed, and only then."""

    state = inspect(target)
    if not any(state.attrs[name].history.has_changes() for name in CONTENT_FIELDS):
        return
    values = _updated_values(connection, target)
    target.content_hash = None if values is None else block_content_hash(values)
