"""The block table as it was before migration 0090 split it in two.

Frozen history, used only by migrations. The first migrations build their
tables from the current models, and every migration up to 0089 works on a
block table with one row per block and revision. They get that table from
here; 0090 turns it into today's ``generation_segments`` and
``generation_revision_blocks``, and its downgrade restores this shape.

Never change this module to follow the models.
"""

from __future__ import annotations

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    PrimaryKeyConstraint,
    String,
    Table,
    Text,
    UniqueConstraint,
)
from sqlalchemy.schema import SchemaItem

BLOCK_TABLE = "generation_segments"
REVISION_LIST_TABLE = "generation_revision_blocks"
# 0091 owns this table: nothing before it may create it.
BLOCK_PARENT_TABLE = "generation_block_parents"

BLOCK_INDEXES_BEFORE_0090: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_generation_segments_alignment_group", ("alignment_group",)),
    ("ix_generation_segments_marked", ("marked",)),
    ("ix_generation_segments_optimization_status", ("optimization_status",)),
    ("ix_generation_segments_plan_revision_id", ("plan_revision_id",)),
    (
        "ix_generation_segments_revision_removed_status",
        ("plan_revision_id", "removed", "status"),
    ),
    ("ix_generation_segments_status", ("status",)),
    ("ix_generation_segments_voice_id", ("voice_id",)),
)


def block_schema_before_0090() -> list[SchemaItem]:
    """Return fresh columns and constraints of the block table before 0090."""

    return [
        Column("id", String(36), nullable=False),
        Column("plan_revision_id", String(36), nullable=False),
        Column("ordinal", Integer, nullable=False),
        Column("source_segment_ids_json", JSON, nullable=False),
        Column("speech_block_provenance_json", JSON, nullable=False),
        Column("alignment_group", String(64)),
        Column("node_kind", String(40), nullable=False),
        Column("paragraph_break_after", Boolean, nullable=False),
        Column("speaker", String(160)),
        Column("text", Text, nullable=False),
        Column("optimized_text", Text),
        Column("speech_plan_json", JSON, nullable=False),
        Column("optimization_status", String(32), nullable=False),
        Column("optimization_source_hash", String(128)),
        Column("optimization_reviewed", Boolean, nullable=False),
        Column("optimization_model", String(255)),
        Column("voice_id", String(36)),
        Column("voice", String(255)),
        Column("language", String(40)),
        Column("silence_after_ms", Integer, nullable=False),
        Column("marked", Boolean, nullable=False),
        Column("removed", Boolean, nullable=False),
        Column("status", String(32), nullable=False),
        Column("revision", Integer, nullable=False),
        Column("created_at", DateTime(timezone=True), nullable=False),
        Column("updated_at", DateTime(timezone=True), nullable=False),
        PrimaryKeyConstraint("id"),
        ForeignKeyConstraint(
            ["plan_revision_id"], ["generation_plan_revisions.id"], ondelete="CASCADE"
        ),
        ForeignKeyConstraint(["voice_id"], ["voices.id"], ondelete="SET NULL"),
        UniqueConstraint(
            "plan_revision_id", "ordinal", name="uq_generation_segment_ordinal"
        ),
    ]


def metadata_before_0090(current: MetaData) -> MetaData:
    """Copy the current tables, with the block table as it was before 0090.

    ``generation_block_parents`` is left out as well: migration 0091 creates it.
    """

    metadata = MetaData()
    for table in current.tables.values():
        if table.name not in {BLOCK_TABLE, REVISION_LIST_TABLE, BLOCK_PARENT_TABLE}:
            table.to_metadata(metadata)
    blocks = Table(BLOCK_TABLE, metadata, *block_schema_before_0090())
    for name, columns in BLOCK_INDEXES_BEFORE_0090:
        Index(name, *(blocks.c[column] for column in columns))
    return metadata
