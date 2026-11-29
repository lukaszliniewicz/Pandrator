"""List the blocks of a plan revision in a table of their own.

Until now every plan revision held its own copy of every block, so an edit of
one block in a long book rewrote thousands of rows. A block's content stays in
``generation_segments`` and now belongs to a plan; where a revision lists it
(position, alignment group, removed) moves to ``generation_revision_blocks``.

The upgrade is one to one: every existing block row becomes one block and one
list row, with the same ID, so takes and everything else that points at a
block are untouched. Revisions start to share blocks only with later edits.

Revision ID: 0090_revision_block_lists
Revises: 0089_job_progress_state
"""

import logging

import sqlalchemy as sa
from alembic import op

from pandrator.web.block_table_history import (
    BLOCK_INDEXES_BEFORE_0090,
    block_schema_before_0090,
)

revision = "0090_revision_block_lists"
down_revision = "0089_job_progress_state"
branch_labels = None
depends_on = None

_log = logging.getLogger(__name__)

# Columns that stay on the block, in table order, between its key columns and
# its timestamps.
_CONTENT = (
    "source_segment_ids_json",
    "speech_block_provenance_json",
    "node_kind",
    "paragraph_break_after",
    "speaker",
    "text",
    "optimized_text",
    "speech_plan_json",
    "optimization_status",
    "optimization_source_hash",
    "optimization_reviewed",
    "optimization_model",
    "voice_id",
    "voice",
    "language",
    "silence_after_ms",
    "marked",
    "status",
    "revision",
)
_BLOCK_INDEXES = ("plan_id", "optimization_status", "voice_id", "marked", "status")

def _content_columns() -> list[sa.Column]:
    return [
        sa.Column("source_segment_ids_json", sa.JSON(), nullable=False),
        sa.Column("speech_block_provenance_json", sa.JSON(), nullable=False),
        sa.Column("node_kind", sa.String(length=40), nullable=False),
        sa.Column("paragraph_break_after", sa.Boolean(), nullable=False),
        sa.Column("speaker", sa.String(length=160), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("optimized_text", sa.Text(), nullable=True),
        sa.Column("speech_plan_json", sa.JSON(), nullable=False),
        sa.Column("optimization_status", sa.String(length=32), nullable=False),
        sa.Column("optimization_source_hash", sa.String(length=128), nullable=True),
        sa.Column("optimization_reviewed", sa.Boolean(), nullable=False),
        sa.Column("optimization_model", sa.String(length=255), nullable=True),
        sa.Column("voice_id", sa.String(length=36), nullable=True),
        sa.Column("voice", sa.String(length=255), nullable=True),
        sa.Column("language", sa.String(length=40), nullable=True),
        sa.Column("silence_after_ms", sa.Integer(), nullable=False),
        sa.Column("marked", sa.Boolean(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
    ]


def _count(table: str) -> int:
    return int(op.get_bind().execute(sa.text(f"SELECT COUNT(*) FROM {table}")).scalar_one())


def upgrade() -> None:
    # The longest step of an upgrade reports where it is: on a large
    # installation it runs for minutes and nothing else says so.
    blocks_before = _count("generation_segments")
    _log.info("Migrating %s plan blocks.", f"{blocks_before:,}")
    op.create_table(
        "generation_revision_blocks",
        sa.Column("revision_id", sa.String(length=36), nullable=False),
        sa.Column("block_id", sa.String(length=36), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("alignment_group", sa.String(length=64), nullable=True),
        sa.Column("removed", sa.Boolean(), nullable=False),
        sa.ForeignKeyConstraint(
            ["revision_id"], ["generation_plan_revisions.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(
            ["block_id"], ["generation_segments.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("revision_id", "block_id"),
        sa.UniqueConstraint(
            "revision_id", "ordinal", name="uq_generation_revision_block_ordinal"
        ),
    )
    _log.info("Filling the revision block lists.")
    op.execute(
        "INSERT INTO generation_revision_blocks "
        "(revision_id, block_id, ordinal, alignment_group, removed) "
        "SELECT s.plan_revision_id, s.id, s.ordinal, s.alignment_group, s.removed "
        "FROM generation_segments AS s "
        "JOIN generation_plan_revisions AS r ON r.id = s.plan_revision_id"
    )
    op.create_index(
        "ix_generation_revision_blocks_block_id",
        "generation_revision_blocks",
        ["block_id"],
    )

    _log.info("Copying the blocks.")
    op.create_table(
        "generation_segments_0090",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("plan_id", sa.String(length=36), nullable=False),
        *_content_columns(),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["plan_id"], ["generation_plans.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["voice_id"], ["voices.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    content = ", ".join(_CONTENT)
    op.execute(
        f"INSERT INTO generation_segments_0090 (id, plan_id, {content}, created_at, updated_at) "
        f"SELECT s.id, r.plan_id, {', '.join('s.' + name for name in _CONTENT)}, "
        "s.created_at, s.updated_at "
        "FROM generation_segments AS s "
        "JOIN generation_plan_revisions AS r ON r.id = s.plan_revision_id"
    )
    # A block whose revision is missing could not be listed anywhere. Refuse
    # rather than drop it: its takes would be left pointing at nothing.
    if (
        _count("generation_segments_0090") != blocks_before
        or _count("generation_revision_blocks") != blocks_before
    ):
        raise RuntimeError(
            "Cannot list plan blocks by revision: some blocks belong to no plan revision."
        )
    _log.info("Replacing the block table.")
    op.drop_table("generation_segments")
    op.rename_table("generation_segments_0090", "generation_segments")
    _log.info("Rebuilding the block indexes.")
    for column in _BLOCK_INDEXES:
        op.create_index(f"ix_generation_segments_{column}", "generation_segments", [column])


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text(
            "SELECT 1 FROM generation_revision_blocks "
            "GROUP BY block_id HAVING COUNT(*) > 1 LIMIT 1"
        )
    ).first():
        raise RuntimeError("Cannot give every plan revision its own blocks again.")
    if bind.execute(
        sa.text(
            "SELECT 1 FROM generation_segments AS s WHERE NOT EXISTS "
            "(SELECT 1 FROM generation_revision_blocks AS l WHERE l.block_id = s.id) LIMIT 1"
        )
    ).first():
        raise RuntimeError("Cannot discard plan blocks that no revision lists.")
    op.create_table("generation_segments_0089", *block_schema_before_0090())
    content = ", ".join(_CONTENT)
    op.execute(
        "INSERT INTO generation_segments_0089 "
        f"(id, plan_revision_id, ordinal, alignment_group, removed, {content}, "
        "created_at, updated_at) "
        "SELECT s.id, l.revision_id, l.ordinal, l.alignment_group, l.removed, "
        f"{', '.join('s.' + name for name in _CONTENT)}, s.created_at, s.updated_at "
        "FROM generation_segments AS s "
        "JOIN generation_revision_blocks AS l ON l.block_id = s.id"
    )
    op.drop_table("generation_revision_blocks")
    op.drop_table("generation_segments")
    op.rename_table("generation_segments_0089", "generation_segments")
    for name, index_columns in BLOCK_INDEXES_BEFORE_0090:
        op.create_index(name, "generation_segments", list(index_columns))
